"""Append-only content-addressed store for sea-reef."""

from __future__ import annotations

import errno
import json
import os
import re
import secrets
from collections.abc import Callable, Iterator, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from sea_reef.canonical import (
    NotRecordError,
    encode_canonical_json,
    is_full_sha,
    is_hex_prefix,
    is_int64,
    is_valid_name,
    parse_canonical_record_bytes,
    sha256_bytes,
)
from sea_reef.errors import Finding, ReefError, dedup_findings
from sea_reef.output import (
    decode_label_segment,
    format_text_scalar,
    format_utc_ms,
    join_label,
)
from sea_reef.records import (
    KNOWN_KINDS,
    RECORD_VERSION,
    STORE_FORMAT,
    STORE_VERSION,
    make_add_record,
    make_derivation_record,
    make_record,
    make_retire_record,
    now_ms,
    validate_record,
)

_INDEX_DIRS = ("names", "retires", "derivations", "records")
_INDEX_SPECS: dict[str, tuple[Literal["add", "retire", "derivation", "record"], str]] = {
    "names": ("add", "name"),
    "retires": ("retire", "name"),
    "derivations": ("derivation", "goal"),
    "records": ("record", "goal"),
}
_STORE_SUBDIRS = ("objects", "names", "retires", "derivations", "records", "tmp")


@dataclass(frozen=True, slots=True)
class _MarkerCheckResult:
    """Result of evaluating one (index_name, bucket_name, marker_sha, raw) pair."""

    status: Literal["record", "unknown-record", "bad-marker", "bad-record"]
    object_type: Literal["add", "retire", "derivation", "record", "unknown-record"] | None
    obj: dict[str, Any] | None
    findings: tuple[Finding, ...]
    is_known_v1: bool


def _classify_marker_target(
    index_name: str,
    bucket_name: str,
    marker_sha: str,
    raw: bytes,
) -> _MarkerCheckResult:
    """Classify one indexed marker target using a single canonical rule across all commands."""
    expected_kind, bucket_key = _INDEX_SPECS[index_name]

    def _rel_tok() -> str:
        return format_text_scalar(f"{index_name}/{bucket_name}/{marker_sha}")

    def _bad_marker(msg: str) -> _MarkerCheckResult:
        return _MarkerCheckResult(
            status="bad-marker",
            object_type=None,
            obj=None,
            findings=(Finding("error", "reef.bad-marker", msg),),
            is_known_v1=False,
        )

    if index_name in ("derivations", "records") and marker_sha == bucket_name:
        return _bad_marker(f"marker {_rel_tok()} points to its own goal object")

    try:
        obj = parse_canonical_record_bytes(raw, marker_sha)
    except (NotRecordError, ReefError):
        return _bad_marker(f"marker {_rel_tok()} points to non-record object")

    kind = obj.get("kind")
    if not isinstance(kind, str) or not kind:
        return _bad_marker(f"marker {_rel_tok()} points to non-record object")

    if kind in KNOWN_KINDS and kind != expected_kind:
        return _bad_marker(
            f"marker {_rel_tok()}: expected {expected_kind!r} record, "
            f"got {format_text_scalar(kind)}"
        )

    if obj.get(bucket_key) != bucket_name:
        return _bad_marker(
            f"marker {_rel_tok()} has "
            f"{bucket_key}={format_text_scalar(str(obj.get(bucket_key)))}, "
            f"expected {format_text_scalar(bucket_name)}"
        )

    usable, rec_findings = validate_record(obj, expected_kind=expected_kind)
    mapped_findings: list[Finding] = []
    for finding in rec_findings:
        if finding.kind == "reef.bad-marker":
            mapped_findings.append(
                Finding(
                    finding.level,
                    finding.kind,
                    f"marker {_rel_tok()}: {finding.message}",
                    notes=finding.notes,
                    fields=finding.fields,
                )
            )
        elif finding.kind == "reef.unknown-record":
            msg = (
                finding.message
                if finding.message.startswith(f"object {marker_sha}: ")
                else f"object {marker_sha}: {finding.message}"
            )
            mapped_findings.append(Finding(finding.level, finding.kind, msg, notes=finding.notes))
        else:
            mapped_findings.append(finding)

    if any(f.level == "error" for f in rec_findings):
        return _MarkerCheckResult(
            status="bad-record",
            object_type=None,
            obj=None,
            findings=tuple(mapped_findings),
            is_known_v1=False,
        )

    is_known_v1 = (
        kind in KNOWN_KINDS
        and is_int64(obj.get("version"))
        and obj.get("version") == RECORD_VERSION
    )
    if usable:
        obj_type: Literal["add", "retire", "derivation", "record", "unknown-record"] = expected_kind
        return _MarkerCheckResult(
            status="record",
            object_type=obj_type,
            obj=obj,
            findings=tuple(mapped_findings),
            is_known_v1=is_known_v1,
        )
    return _MarkerCheckResult(
        status="unknown-record",
        object_type="unknown-record",
        obj=obj,
        findings=tuple(mapped_findings),
        is_known_v1=is_known_v1,
    )


@dataclass(frozen=True, slots=True)
class AddResult:
    """Result of adding a file to the store."""

    name: str
    goal: str
    add_sha: str
    created: bool
    source: str
    warnings: tuple[Finding, ...] = ()


@dataclass(frozen=True, slots=True)
class NameBinding:
    """Time-ordered name->goal binding summary (active or retired)."""

    goal: str
    add_sha: str
    source: str
    time_ms: int
    active: bool
    retired_at_ms: int | None = None
    retire_reason: str | None = None


@dataclass(frozen=True, slots=True)
class RetireResult:
    """Result of retiring a name binding."""

    name: str
    goal: str
    retire_sha: str
    created: bool
    reason: str | None
    warnings: tuple[Finding, ...] = ()


@dataclass(frozen=True, slots=True)
class PathScanMatch:
    """Absolute-looking path strings detected inside one stored object."""

    sha: str
    object_kind: str
    paths: tuple[str, ...]
    truncated: bool = False


@dataclass(frozen=True, slots=True)
class GoalGraphNode:
    """Flat O(|V|) node holding verified derivations and claim records for one goal."""

    goal: str
    names: tuple[str, ...]
    derivations: tuple[StoredRecord, ...]
    records: tuple[StoredRecord, ...]


@dataclass(frozen=True, slots=True)
class GoalGraph:
    """Flat O(|V| + |E|) goal graph returned by Store.load_goal_graph."""

    roots: tuple[str, ...]
    nodes: dict[str, GoalGraphNode]
    warnings: tuple[Finding, ...]
    store_wide: bool = False


@dataclass(frozen=True, slots=True)
class SubgoalInput:
    """Subgoal specification passed to Store.add_derivation."""

    role: str
    path: Path | None = None
    goal_sha: str | None = None
    fields: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class StoredRecord:
    """A verified JSON record read from the store alongside its exact bytes."""

    sha: str
    data: dict[str, Any]
    raw: bytes


@dataclass(frozen=True, slots=True)
class TreeSubgoal:
    """One labeled subgoal edge in a derivation tree."""

    role: str
    fields: dict[str, Any]
    node: TreeNode


@dataclass(frozen=True, slots=True)
class TreeDerivation:
    """One derivation node in a goal tree."""

    record: StoredRecord
    subgoals: tuple[TreeSubgoal, ...]


@dataclass(frozen=True, slots=True)
class TreeNode:
    """One goal node in a goal tree."""

    goal: str
    names: tuple[str, ...]
    derivations: tuple[TreeDerivation, ...]
    records: tuple[StoredRecord, ...]
    is_cycle: bool = False


@dataclass(frozen=True, slots=True)
class TreeResult:
    """Result of Store.walk_tree."""

    roots: tuple[TreeNode, ...]
    warnings: tuple[Finding, ...]


@dataclass(frozen=True, slots=True)
class LeafEntry:
    """One reachable leaf goal with its derivation role path and names."""

    goal: str
    label: str
    names: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class LeavesResult:
    """Result of Store.list_leaves."""

    leaves: tuple[str, ...]
    warnings: tuple[Finding, ...]
    entries: tuple[LeafEntry, ...] = ()


@dataclass(frozen=True, slots=True)
class ExportEntry:
    """One reachable object collected for export."""

    sha: str
    object_type: Literal["artifact", "add", "retire", "derivation", "record", "unknown-record"]
    raw: bytes
    data: dict[str, Any] | None


@dataclass(frozen=True, slots=True)
class ExportResult:
    """Result of Store.collect_export."""

    entries: tuple[ExportEntry, ...]
    warnings: tuple[Finding, ...]


@dataclass(frozen=True, slots=True)
class ShowResult:
    """Detailed view of one object (or ambiguous/retired name) referenced in the store."""

    sha: str
    object_type: Literal[
        "artifact", "add", "retire", "derivation", "record", "unknown-record", "name"
    ]
    size: int
    data: dict[str, Any] | None
    names: tuple[str, ...]
    derivations: tuple[StoredRecord, ...]
    records: tuple[StoredRecord, ...]
    warnings: tuple[Finding, ...]
    raw: bytes | None = None
    name: str | None = None
    bindings: tuple[NameBinding, ...] = ()


@dataclass(frozen=True, slots=True)
class ImportResult:
    """Summary of objects and markers merged from another store."""

    objects_copied: int
    objects_existing: int
    markers_copied: int
    markers_existing: int
    warnings: tuple[Finding, ...] = ()


def _validate_manifest(root: Path) -> None:
    manifest_path = root / "reef.json"
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise ReefError("reef.bad-store", "missing or invalid reef.json")
    try:
        obj = json.loads(manifest_path.read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError) as exc:
        raise ReefError("reef.bad-store", "reef.json is not valid JSON") from exc
    if not isinstance(obj, dict):
        raise ReefError("reef.bad-store", "reef.json must be a JSON object")
    if obj.get("format") != STORE_FORMAT:
        raise ReefError("reef.bad-store", f"unsupported store format: {obj.get('format')!r}")
    version = obj.get("version")
    if not is_int64(version) or version != STORE_VERSION:
        raise ReefError("reef.bad-store", f"unsupported store version: {version!r}")


def _fsync_dir(dir_path: Path) -> None:
    try:
        dir_fd = os.open(dir_path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    except OSError as exc:
        if exc.errno not in (errno.EBADF, errno.EINVAL, errno.ENOTSUP):
            raise
    finally:
        os.close(dir_fd)


def _raise_first_error(findings: Sequence[Finding], warnings: list[Finding] | None) -> None:
    prior = list(warnings) if warnings is not None else []
    for finding in findings:
        if finding.level == "error":
            raise ReefError(
                finding.kind,
                finding.message,
                notes=finding.notes,
                warnings=dedup_findings(prior),
            )
        prior.append(finding)
        if warnings is not None:
            warnings.append(finding)


_PATH_SEG = r"[^\s\"'<>|;,)}\]/\x00-\x1f]"
_PATH_CHAR = r"[^\s\"'<>|;,)}\]\x00-\x1f]"
_MAX_PATH_MATCH_LEN = 512
_MAX_PATHS_PER_OBJECT = 64
_MAX_PATH_SCAN_BYTES = 16 * 1024 * 1024
_ABS_PATH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(rf"file:///{_PATH_CHAR}+"),
    re.compile(rf"(?<![A-Za-z0-9._:/~-])/(?:{_PATH_SEG}+/)+{_PATH_SEG}+"),
    re.compile(rf"(?<![A-Za-z0-9._-])~[A-Za-z0-9._-]*/(?:{_PATH_SEG}+/)*{_PATH_SEG}+"),
    re.compile(r"(?<![A-Za-z0-9._-])[A-Za-z]:[\\/][A-Za-z0-9._\\/:-]+"),
)


def _ordered_extra_cycle_goals(
    names_by_goal: Mapping[str, Sequence[str]],
    indexed_goals: Sequence[str],
) -> list[str]:
    """Order unvisited cycle entry points with named goals first (by name), then unnamed goals."""
    named = sorted(names_by_goal, key=lambda g: (names_by_goal[g][0], g))
    unnamed = [goal_sha for goal_sha in indexed_goals if goal_sha not in names_by_goal]
    return named + unnamed


def _compute_name_bindings(
    add_recs: Sequence[StoredRecord],
    retire_recs: Sequence[StoredRecord],
) -> list[NameBinding]:
    """Compute time-ordered bindings per goal for one name from its add/retire records."""
    latest_add: dict[str, tuple[int, StoredRecord]] = {}
    for rec in add_recs:
        goal_sha = str(rec.data["goal"])
        t_ms = int(rec.data["time_ms"])
        prev = latest_add.get(goal_sha)
        if prev is None or (t_ms, rec.sha) > (prev[0], prev[1].sha):
            latest_add[goal_sha] = (t_ms, rec)

    latest_retire: dict[str, tuple[int, StoredRecord]] = {}
    for rec in retire_recs:
        goal_sha = str(rec.data["goal"])
        t_ms = int(rec.data["time_ms"])
        prev = latest_retire.get(goal_sha)
        if prev is None or (t_ms, rec.sha) > (prev[0], prev[1].sha):
            latest_retire[goal_sha] = (t_ms, rec)

    bindings: list[NameBinding] = []
    for goal_sha, (add_ms, add_rec) in latest_add.items():
        ret_pair = latest_retire.get(goal_sha)
        if ret_pair is None or add_ms > ret_pair[0]:
            bindings.append(
                NameBinding(
                    goal=goal_sha,
                    add_sha=add_rec.sha,
                    source=str(add_rec.data["source"]),
                    time_ms=add_ms,
                    active=True,
                )
            )
        else:
            ret_ms, ret_rec = ret_pair
            bindings.append(
                NameBinding(
                    goal=goal_sha,
                    add_sha=add_rec.sha,
                    source=str(add_rec.data["source"]),
                    time_ms=add_ms,
                    active=False,
                    retired_at_ms=ret_ms,
                    retire_reason=ret_rec.data.get("reason"),
                )
            )
    return sorted(bindings, key=lambda b: (b.time_ms, b.goal))


def _format_ambiguous_binding_notes(active: Sequence[NameBinding]) -> tuple[str, ...]:
    return tuple(
        f"{b.goal} added={format_utc_ms(b.time_ms)} source={format_text_scalar(b.source)}"
        for b in active
    )


def _process_read_findings(findings: Sequence[Finding], warnings: list[Finding] | None) -> None:
    """Process marker scan findings for normal reads, skipping reef.bad-marker as a warning."""
    prior = list(warnings) if warnings is not None else []
    for finding in findings:
        if finding.kind == "reef.bad-marker":
            msg = (
                finding.message
                if finding.message.endswith("; skipped")
                else f"{finding.message}; skipped"
            )
            warn = Finding("warning", finding.kind, msg, notes=finding.notes, fields=finding.fields)
            prior.append(warn)
            if warnings is not None:
                warnings.append(warn)
            continue
        if finding.level == "error":
            raise ReefError(
                finding.kind,
                finding.message,
                notes=finding.notes,
                warnings=dedup_findings(prior),
            )
        prior.append(finding)
        if warnings is not None:
            warnings.append(finding)


@dataclass(slots=True)
class _WalkFrame:
    goal_sha: str
    names: tuple[str, ...]
    derivs: list[StoredRecord]
    recs: list[StoredRecord]
    deriv_idx: int
    sub_idx: int
    built_derivs: list[TreeDerivation]
    built_subs: list[TreeSubgoal]
    has_cycle: bool


class Store:
    """Append-only content-addressed sea-reef store."""

    def __init__(self, root: Path) -> None:
        self.root = root

    @classmethod
    def init(cls, root: Path) -> Store:
        """Initialize a new sea-reef store at root, or open an existing valid one."""
        if root.is_symlink():
            raise ReefError("reef.bad-store", "store root must not be a symlink")
        resolved_root = root.resolve()
        for ancestor in resolved_root.parents:
            if (ancestor / "reef.json").exists() or (ancestor / "reef.json").is_symlink():
                raise ReefError(
                    "reef.bad-store",
                    "cannot initialize a store inside an existing sea-reef store",
                )
        if root.exists():
            if not root.is_dir():
                raise ReefError("reef.bad-store", "store path exists and is not a directory")
            manifest = root / "reef.json"
            if manifest.exists():
                _validate_manifest(root)
                store = cls(root)
                for sub in _STORE_SUBDIRS:
                    sub_path = root / sub
                    if sub_path.exists():
                        if sub_path.is_symlink() or not sub_path.is_dir():
                            raise ReefError(
                                "reef.bad-store",
                                f"store subdirectory {sub} is not a directory",
                            )
                    else:
                        sub_path.mkdir(parents=True, exist_ok=True)
                return store
            if any(root.iterdir()):
                raise ReefError(
                    "reef.bad-store",
                    "directory is not empty and is not a sea-reef store",
                )
        else:
            root.mkdir(parents=True, exist_ok=True)

        for sub in _STORE_SUBDIRS:
            (root / sub).mkdir(parents=True, exist_ok=True)
        store = cls(root)
        manifest_bytes = encode_canonical_json({"format": STORE_FORMAT, "version": STORE_VERSION})
        staged = store._stage_temp_file(manifest_bytes)
        store._commit_staged_file(
            staged,
            root / "reef.json",
            lambda _existing: _validate_manifest(root),
        )
        return store

    @classmethod
    def open(cls, root: Path) -> Store:
        """Open and validate an existing sea-reef store at root."""
        if root.is_symlink():
            raise ReefError("reef.bad-store", "store root must not be a symlink")
        if not root.is_dir():
            raise ReefError("reef.bad-store", "store directory does not exist")
        _validate_manifest(root)
        for sub in _STORE_SUBDIRS:
            sub_path = root / sub
            if sub_path.exists() and (sub_path.is_symlink() or not sub_path.is_dir()):
                raise ReefError(
                    "reef.bad-store",
                    f"store subdirectory {sub} is not a directory",
                )
        return cls(root)

    def object_path(self, sha: str) -> Path:
        """Return the path under objects/ for a full 64-char sha256."""
        if not is_full_sha(sha):
            raise ReefError("reef.bad-ref", f"expected full sha256, got {sha!r}")
        return self.root / "objects" / sha[:2] / sha[2:]

    def _stage_temp_file(self, data: bytes) -> Path:
        tmp_dir = self.root / "tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = tmp_dir / f"{os.getpid()}-{secrets.token_hex(8)}.tmp"
        fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
        return tmp_path

    def _commit_staged_file(
        self,
        tmp_path: Path,
        dest: Path,
        verify_existing: Callable[[Path], None],
    ) -> bool:
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(tmp_path, dest)
        except FileExistsError:
            tmp_path.unlink(missing_ok=True)
            verify_existing(dest)
            return False
        except OSError as exc:
            tmp_path.unlink(missing_ok=True)
            raise ReefError(
                "reef.io-error",
                f"atomic link into store failed (hard links required): {exc}",
            ) from exc
        tmp_path.unlink(missing_ok=True)
        _fsync_dir(dest.parent)
        return True

    def _verify_existing_object(self, path: Path, expected_sha: str) -> None:
        if path.is_symlink() or not path.is_file():
            raise ReefError("reef.hash-mismatch", f"corrupt object entry for {expected_sha}")
        if sha256_bytes(path.read_bytes()) != expected_sha:
            raise ReefError(
                "reef.hash-mismatch", f"hash mismatch for existing object {expected_sha}"
            )

    def _verify_existing_marker(self, path: Path) -> None:
        if path.is_symlink() or not path.is_file() or path.stat().st_size != 0:
            raise ReefError("reef.bad-marker", f"corrupt non-empty marker {path.name}")

    def _put_bytes_with_created(self, data: bytes) -> tuple[str, bool]:
        sha = sha256_bytes(data)
        dest = self.object_path(sha)
        if dest.exists() or dest.is_symlink():
            self._verify_existing_object(dest, sha)
            return sha, False
        staged = self._stage_temp_file(data)
        created = self._commit_staged_file(
            staged,
            dest,
            lambda existing: self._verify_existing_object(existing, sha),
        )
        return sha, created

    def put_bytes(self, data: bytes) -> str:
        """Store raw artifact bytes in objects/ and return their sha256."""
        sha, _ = self._put_bytes_with_created(data)
        return sha

    def put_marker(self, marker_path: Path) -> bool:
        """Atomically create an empty marker file without overwriting existing ones."""
        rel = marker_path.relative_to(self.root)
        if not rel.parts or rel.parts[0] not in _INDEX_DIRS:
            raise ReefError("reef.bad-marker", "marker must reside under an index directory")
        if marker_path.exists() or marker_path.is_symlink():
            self._verify_existing_marker(marker_path)
            return False
        staged = self._stage_temp_file(b"")
        return self._commit_staged_file(staged, marker_path, self._verify_existing_marker)

    def _put_record_with_created(self, record: dict[str, Any]) -> tuple[str, bytes, bool]:
        usable, findings = validate_record(record)
        for finding in findings:
            if finding.level == "error":
                raise ReefError(finding.kind, finding.message, notes=finding.notes)
        if not usable:
            first = findings[0]
            raise ReefError(first.kind, first.message, notes=first.notes)
        raw = encode_canonical_json(record)
        sha, created = self._put_bytes_with_created(raw)
        return sha, raw, created

    def put_record(self, record: dict[str, Any]) -> tuple[str, bytes]:
        """Validate, canonically encode, and store a JSON record in objects/."""
        sha, raw, _ = self._put_record_with_created(record)
        return sha, raw

    def read_object_bytes(self, sha: str) -> bytes:
        """Read an object's bytes and verify its sha256 hash."""
        path = self.object_path(sha)
        if path.is_symlink() or not path.is_file():
            raise ReefError("reef.missing-object", f"missing object {sha}")
        raw = path.read_bytes()
        if sha256_bytes(raw) != sha:
            raise ReefError("reef.hash-mismatch", f"hash mismatch for object {sha}")
        return raw

    def read_json_object(self, sha: str) -> tuple[dict[str, Any], bytes]:
        """Read a verified JSON dict object and return (parsed_dict, raw_bytes)."""
        raw = self.read_object_bytes(sha)
        obj = parse_canonical_record_bytes(raw, sha)
        return obj, raw

    def _check_referenced_object(
        self,
        sha: str,
        label: str,
        *,
        corrupt_objects: set[str] | None = None,
        verified_objects: set[str] | None = None,
    ) -> list[Finding]:
        if corrupt_objects is not None and sha in corrupt_objects:
            return []
        if verified_objects is not None and sha in verified_objects:
            return []
        path = self.object_path(sha)
        if path.is_symlink() or not path.is_file():
            return [Finding("error", "reef.dangling", f"{label} references missing object {sha}")]
        if sha256_bytes(path.read_bytes()) != sha:
            return [Finding("error", "reef.hash-mismatch", f"hash mismatch for object {sha}")]
        if verified_objects is not None:
            verified_objects.add(sha)
        return []

    def _scan_marker_dir(
        self,
        marker_dir: Path,
        expected_kind: str,
        expected_key: str,
        expected_value: str,
        *,
        corrupt_objects: set[str] | None = None,
        verified_objects: set[str] | None = None,
    ) -> tuple[list[StoredRecord], list[str], list[Finding]]:
        """Read and validate all markers in one index directory.

        Returns (usable_records, unknown_record_shas, findings).
        """
        records: list[StoredRecord] = []
        unknown_shas: list[str] = []
        findings: list[Finding] = []
        if not marker_dir.exists():
            return records, unknown_shas, findings

        def get_rel_dir() -> str:
            try:
                return marker_dir.relative_to(self.root).as_posix()
            except ValueError:
                return marker_dir.name

        if marker_dir.is_symlink() or not marker_dir.is_dir():
            findings.append(
                Finding(
                    "error",
                    "reef.bad-marker",
                    f"invalid marker directory {format_text_scalar(get_rel_dir())}",
                )
            )
            return records, unknown_shas, findings

        rel_dir: str | None = None
        index_name = {
            "add": "names",
            "retire": "retires",
            "derivation": "derivations",
            "record": "records",
        }[expected_kind]
        for entry in sorted(marker_dir.iterdir(), key=lambda p: p.name):
            marker_sha = entry.name
            if (
                entry.is_symlink()
                or not entry.is_file()
                or entry.stat().st_size != 0
                or not is_full_sha(marker_sha)
            ):
                if rel_dir is None:
                    rel_dir = get_rel_dir()
                findings.append(
                    Finding(
                        "error",
                        "reef.bad-marker",
                        f"invalid marker {format_text_scalar(f'{rel_dir}/{marker_sha}')}",
                    )
                )
                continue
            if corrupt_objects is not None and marker_sha in corrupt_objects:
                continue
            obj_path = self.object_path(marker_sha)
            if obj_path.is_symlink() or not obj_path.is_file():
                if rel_dir is None:
                    rel_dir = get_rel_dir()
                findings.append(
                    Finding(
                        "error",
                        "reef.missing-object",
                        f"marker {format_text_scalar(f'{rel_dir}/{marker_sha}')} "
                        "points to missing object",
                    )
                )
                continue
            raw = obj_path.read_bytes()
            if sha256_bytes(raw) != marker_sha:
                findings.append(
                    Finding(
                        "error",
                        "reef.hash-mismatch",
                        f"hash mismatch for object {marker_sha}",
                    )
                )
                continue

            checked = _classify_marker_target(index_name, expected_value, marker_sha, raw)
            findings.extend(checked.findings)
            if checked.status in ("bad-marker", "bad-record"):
                continue

            assert checked.obj is not None
            if not checked.is_known_v1:
                unknown_shas.append(marker_sha)
                continue

            ref_errors = self._verify_record_references(
                expected_kind,
                checked.obj,
                corrupt_objects=corrupt_objects,
                verified_objects=verified_objects,
            )
            findings.extend(ref_errors)
            if not ref_errors:
                if checked.status == "record":
                    records.append(StoredRecord(sha=marker_sha, data=checked.obj, raw=raw))
                else:
                    unknown_shas.append(marker_sha)

        return records, unknown_shas, findings

    def _verify_record_references(
        self,
        kind: str,
        obj: dict[str, Any],
        *,
        corrupt_objects: set[str] | None = None,
        verified_objects: set[str] | None = None,
    ) -> list[Finding]:
        findings: list[Finding] = []
        for sha, label in _iter_record_ref_shas(kind, obj):
            findings.extend(
                self._check_referenced_object(
                    sha,
                    label,
                    corrupt_objects=corrupt_objects,
                    verified_objects=verified_objects,
                )
            )
        return findings

    def _read_add_records(
        self,
        name: str,
        *,
        warnings: list[Finding] | None = None,
    ) -> list[StoredRecord]:
        if not is_valid_name(name):
            raise ReefError("reef.bad-name", f"invalid goal name: {name!r}")
        name_dir = self.root / "names" / name
        records, _unknown, findings = self._scan_marker_dir(name_dir, "add", "name", name)
        _process_read_findings(findings, warnings)
        return records

    def _read_retire_records(
        self,
        name: str,
        *,
        warnings: list[Finding] | None = None,
    ) -> list[StoredRecord]:
        if not is_valid_name(name):
            raise ReefError("reef.bad-name", f"invalid goal name: {name!r}")
        retires_root = self.root / "retires"
        if retires_root.is_symlink() or (retires_root.exists() and not retires_root.is_dir()):
            raise ReefError("reef.bad-store", "retires is not a directory")
        retire_dir = retires_root / name
        records, _unknown, findings = self._scan_marker_dir(retire_dir, "retire", "name", name)
        _process_read_findings(findings, warnings)
        return records

    def get_name_bindings(
        self,
        name: str,
        *,
        warnings: list[Finding] | None = None,
    ) -> list[NameBinding]:
        """Return time-ordered active and retired bindings for name."""
        add_recs = self._read_add_records(name, warnings=warnings)
        retire_recs = self._read_retire_records(name, warnings=warnings)
        return _compute_name_bindings(add_recs, retire_recs)

    def get_named_goals(
        self,
        name: str,
        *,
        warnings: list[Finding] | None = None,
    ) -> list[str]:
        """Return sorted active distinct goal shas associated with name."""
        bindings = self.get_name_bindings(name, warnings=warnings)
        return sorted({b.goal for b in bindings if b.active})

    def all_named_goals(
        self,
        *,
        warnings: list[Finding] | None = None,
    ) -> dict[str, list[str]]:
        """Return mapping of every name in names/ to its sorted distinct goal shas."""
        names_dir = self.root / "names"
        if not names_dir.exists():
            return {}
        if names_dir.is_symlink() or not names_dir.is_dir():
            raise ReefError("reef.bad-store", "names is not a directory")
        result: dict[str, list[str]] = {}
        for entry in sorted(names_dir.iterdir(), key=lambda p: p.name):
            if entry.is_symlink() or not entry.is_dir() or not is_valid_name(entry.name):
                if warnings is not None:
                    name_rel = format_text_scalar(f"names/{entry.name}")
                    warnings.append(
                        Finding(
                            "warning",
                            "reef.bad-marker",
                            f"invalid name directory {name_rel}; skipped",
                        )
                    )
                continue
            goals = self.get_named_goals(entry.name, warnings=warnings)
            if goals:
                result[entry.name] = goals
        return result

    def _names_by_goal(
        self,
        *,
        warnings: list[Finding] | None = None,
    ) -> dict[str, list[str]]:
        by_goal: dict[str, list[str]] = {}
        for name, goals in self.all_named_goals(warnings=warnings).items():
            for goal in goals:
                by_goal.setdefault(goal, []).append(name)
        return by_goal

    def _ensure_goal_verified(
        self,
        goal_sha: str,
        verified_objects: set[str] | None,
    ) -> None:
        if verified_objects is not None and goal_sha in verified_objects:
            return
        self.read_object_bytes(goal_sha)
        if verified_objects is not None:
            verified_objects.add(goal_sha)

    def _read_goal_derivations(
        self,
        goal_sha: str,
        *,
        warnings: list[Finding] | None = None,
        verified_objects: set[str] | None = None,
    ) -> tuple[list[StoredRecord], list[str]]:
        self._ensure_goal_verified(goal_sha, verified_objects)
        deriv_dir = self.root / "derivations" / goal_sha
        records, unknown_shas, findings = self._scan_marker_dir(
            deriv_dir,
            "derivation",
            "goal",
            goal_sha,
            verified_objects=verified_objects,
        )
        _process_read_findings(findings, warnings)
        return records, unknown_shas

    def _read_goal_records(
        self,
        goal_sha: str,
        *,
        warnings: list[Finding] | None = None,
        verified_objects: set[str] | None = None,
    ) -> tuple[list[StoredRecord], list[str]]:
        self._ensure_goal_verified(goal_sha, verified_objects)
        rec_dir = self.root / "records" / goal_sha
        records, unknown_shas, findings = self._scan_marker_dir(
            rec_dir,
            "record",
            "goal",
            goal_sha,
            verified_objects=verified_objects,
        )
        _process_read_findings(findings, warnings)
        return records, unknown_shas

    def get_derivations(
        self,
        goal_sha: str,
        *,
        warnings: list[Finding] | None = None,
    ) -> list[StoredRecord]:
        """Return verified derivation records for goal_sha."""
        records, _unknown = self._read_goal_derivations(goal_sha, warnings=warnings)
        return records

    def get_records(
        self,
        goal_sha: str,
        *,
        warnings: list[Finding] | None = None,
    ) -> list[StoredRecord]:
        """Return verified claim records for goal_sha."""
        records, _unknown = self._read_goal_records(goal_sha, warnings=warnings)
        return records

    def add_file(self, file_path: Path, name: str | None = None) -> AddResult:
        """Add file_path as an artifact and bind it to name (idempotent for active same bytes)."""
        if file_path.is_symlink() or not file_path.is_file():
            raise ReefError("reef.missing-file", f"input file not found: {file_path.name}")
        target_name = file_path.stem if name is None else name
        if not is_valid_name(target_name):
            raise ReefError("reef.bad-name", f"invalid goal name: {target_name!r}")

        raw = file_path.read_bytes()
        goal_sha = self.put_bytes(raw)

        warnings: list[Finding] = []
        bindings = self.get_name_bindings(target_name, warnings=warnings)
        existing_active = {b.goal for b in bindings if b.active}
        for b in bindings:
            if b.goal == goal_sha and b.active:
                return AddResult(
                    name=target_name,
                    goal=goal_sha,
                    add_sha=b.add_sha,
                    created=False,
                    source=b.source,
                    warnings=dedup_findings(warnings),
                )

        retired_prev = [
            b.retired_at_ms for b in bindings if b.goal == goal_sha and b.retired_at_ms is not None
        ]
        add_time = now_ms()
        if retired_prev:
            add_time = max(add_time, max(retired_prev) + 1)

        add_rec = make_add_record(
            name=target_name,
            goal=goal_sha,
            source_basename=file_path.name,
            time_ms=add_time,
        )
        add_sha, _ = self.put_record(add_rec)
        self.put_marker(self.root / "names" / target_name / add_sha)
        all_active = sorted(existing_active | {goal_sha})
        if len(all_active) > 1:
            warnings.append(
                Finding(
                    "warning",
                    "reef.ambiguous-name",
                    f"name {format_text_scalar(target_name)} now refers to "
                    f"{len(all_active)} goals; pass a sha or run 'sea-reef retire'",
                    notes=tuple(all_active),
                )
            )
        return AddResult(
            name=target_name,
            goal=goal_sha,
            add_sha=add_sha,
            created=True,
            source=file_path.name,
            warnings=dedup_findings(warnings),
        )

    def retire_name(
        self,
        name: str,
        goal_ref: str | None = None,
        *,
        reason: str | None = None,
    ) -> RetireResult:
        """Retire an active name->goal binding without deleting any objects or markers."""
        if not is_valid_name(name):
            raise ReefError("reef.bad-name", f"invalid goal name: {name!r}")
        warnings: list[Finding] = []
        bindings = self.get_name_bindings(name, warnings=warnings)
        active = [b for b in bindings if b.active]

        if goal_ref is None:
            if not active:
                raise ReefError(
                    "reef.dangling",
                    f"name {format_text_scalar(name)} has no active bindings",
                    warnings=dedup_findings(warnings),
                )
            if len(active) > 1:
                raise ReefError(
                    "reef.ambiguous-name",
                    f"name {format_text_scalar(name)} refers to {len(active)} active goals; "
                    "specify which goal sha to retire",
                    notes=_format_ambiguous_binding_notes(active),
                    warnings=dedup_findings(warnings),
                )
            target_binding = active[0]
        else:
            target_sha = self.resolve_goal_ref(goal_ref, warnings=warnings)
            matching = [b for b in bindings if b.goal == target_sha]
            if not matching:
                raise ReefError(
                    "reef.dangling",
                    f"goal {target_sha[:12]} is not bound to name {format_text_scalar(name)}",
                    warnings=dedup_findings(warnings),
                )
            target_binding = matching[-1]
            if not target_binding.active:
                retire_recs = [
                    r
                    for r in self._read_retire_records(name, warnings=warnings)
                    if r.data["goal"] == target_sha
                ]
                latest = max(retire_recs, key=lambda r: (int(r.data["time_ms"]), r.sha))
                return RetireResult(
                    name=name,
                    goal=target_sha,
                    retire_sha=latest.sha,
                    created=False,
                    reason=latest.data.get("reason"),
                    warnings=dedup_findings(warnings),
                )

        retire_rec = make_retire_record(
            name=name,
            goal=target_binding.goal,
            reason=reason,
            time_ms=max(now_ms(), target_binding.time_ms),
        )
        retire_sha, _ = self.put_record(retire_rec)
        self.put_marker(self.root / "retires" / name / retire_sha)
        return RetireResult(
            name=name,
            goal=target_binding.goal,
            retire_sha=retire_sha,
            created=True,
            reason=reason,
            warnings=dedup_findings(warnings),
        )

    def _store_output_files(
        self,
        outputs: Mapping[str, Path] | None,
        output_shas: Mapping[str, str] | None,
    ) -> dict[str, str]:
        merged: dict[str, str] = {}
        if outputs is not None:
            for role, path in outputs.items():
                if path.is_symlink() or not path.is_file():
                    raise ReefError("reef.missing-file", f"output file not found: {path.name}")
                merged[role] = self.put_bytes(path.read_bytes())
        if output_shas is not None:
            for role, sha in output_shas.items():
                if role in merged:
                    raise ReefError("reef.bad-record", f"duplicate output role {role!r}")
                self.read_object_bytes(sha)
                merged[role] = sha
        return merged

    def add_derivation(
        self,
        goal_ref: str,
        relation: str,
        support: str,
        producer: dict[str, Any],
        subgoals: Sequence[SubgoalInput],
        *,
        notes: str | None = None,
        outputs: Mapping[str, Path] | None = None,
        output_shas: Mapping[str, str] | None = None,
        calls: Sequence[Mapping[str, Any]] | None = None,
        discharges: Sequence[str] | None = None,
    ) -> tuple[str, list[str], bool]:
        """Store subgoals/outputs/calls, write a derivation record, and return created flag."""
        goal_sha = self.resolve_goal_ref(goal_ref)
        if not subgoals:
            raise ReefError("reef.bad-derivation", "derivation must have at least one subgoal")

        subgoal_dicts: list[dict[str, Any]] = []
        subgoal_shas: list[str] = []
        for item in subgoals:
            if item.path is not None and item.goal_sha is not None:
                raise ReefError(
                    "reef.bad-derivation",
                    f"subgoal {item.role!r} cannot specify both path and goal_sha",
                )
            if item.path is not None:
                if item.path.is_symlink() or not item.path.is_file():
                    raise ReefError(
                        "reef.missing-file",
                        f"subgoal file not found: {item.path.name}",
                    )
                sub_sha = self.put_bytes(item.path.read_bytes())
                sub_fields = dict(item.fields)
                sub_fields.setdefault("source", item.path.name)
            elif item.goal_sha is not None:
                self.read_object_bytes(item.goal_sha)
                sub_sha = item.goal_sha
                sub_fields = dict(item.fields)
            else:
                raise ReefError(
                    "reef.bad-derivation",
                    f"subgoal {item.role!r} must specify path or goal_sha",
                )
            subgoal_shas.append(sub_sha)
            subgoal_dicts.append({"role": item.role, "goal": sub_sha, "fields": sub_fields})

        merged_outputs = self._store_output_files(outputs, output_shas)
        deriv_rec = make_derivation_record(
            goal=goal_sha,
            relation=relation,
            support=support,
            producer=producer,
            subgoals=subgoal_dicts,
            notes=notes,
            outputs=merged_outputs,
            calls=calls,
            discharges=discharges,
        )
        for call in deriv_rec.get("calls", ()):
            for stream in ("stdout", "stderr"):
                self.read_object_bytes(call[stream])
        deriv_sha, _, deriv_created = self._put_record_with_created(deriv_rec)
        marker_created = self.put_marker(self.root / "derivations" / goal_sha / deriv_sha)
        return deriv_sha, subgoal_shas, deriv_created or marker_created

    def add_record(
        self,
        goal_ref: str,
        reading: str,
        producer: dict[str, Any],
        *,
        under: Sequence[str] = (),
        reason: str | None = None,
        details: dict[str, Any] | None = None,
        outputs: Mapping[str, Path] | None = None,
        output_shas: Mapping[str, str] | None = None,
        host: str = "unlabeled",
        start_ms: int | None = None,
        wall_ms: int = 0,
        origin: str = "record",
    ) -> str:
        """Store output artifacts and write a claim record about goal_ref."""
        goal_sha = self.resolve_goal_ref(goal_ref)
        merged_outputs = self._store_output_files(outputs, output_shas)
        rec = make_record(
            goal=goal_sha,
            reading=reading,
            producer=producer,
            under=under,
            reason=reason,
            details=details,
            outputs=merged_outputs,
            host=host,
            start_ms=start_ms,
            wall_ms=wall_ms,
            origin=origin,
        )
        rec_sha, _ = self.put_record(rec)
        self.put_marker(self.root / "records" / goal_sha / rec_sha)
        return rec_sha

    def _resolve_file_ref(self, path_str: str) -> str:
        file_path = Path(path_str)
        if file_path.is_symlink() or not file_path.is_file():
            raise ReefError("reef.missing-file", f"file not found: {file_path.name}")
        file_sha = sha256_bytes(file_path.read_bytes())
        obj_path = self.object_path(file_sha)
        if not obj_path.exists() and not obj_path.is_symlink():
            raise ReefError(
                "reef.dangling",
                f"file {format_text_scalar(file_path.name)} (sha256 {file_sha[:12]}) "
                "is not in store; add it first",
                notes=(file_sha,),
            )
        self.read_object_bytes(file_sha)
        return file_sha

    def _resolve_base_ref(
        self,
        ref: str,
        *,
        warnings: list[Finding] | None = None,
    ) -> str:
        """Resolve a full sha, unique >=8-hex prefix, or unique active goal name."""
        if is_full_sha(ref):
            self.read_object_bytes(ref)
            return ref

        if is_hex_prefix(ref):
            objects_dir = self.root / "objects"
            if objects_dir.is_symlink():
                raise ReefError("reef.bad-store", "objects directory is a symlink")
            bucket = objects_dir / ref[:2]
            if bucket.is_symlink():
                raise ReefError("reef.bad-store", f"objects bucket {ref[:2]!r} is a symlink")
            matches: list[str] = []
            if bucket.is_dir():
                rest_prefix = ref[2:]
                for entry in sorted(bucket.iterdir(), key=lambda p: p.name):
                    candidate = ref[:2] + entry.name
                    if entry.name.startswith(rest_prefix) and is_full_sha(candidate):
                        matches.append(candidate)
            if not matches:
                raise ReefError("reef.dangling", f"no object matches prefix {ref}")
            if len(matches) > 1:
                raise ReefError(
                    "reef.ambiguous-ref",
                    f"prefix {ref} matches {len(matches)} objects",
                    notes=tuple(matches),
                )
            self.read_object_bytes(matches[0])
            return matches[0]

        if is_valid_name(ref):
            bindings = self.get_name_bindings(ref, warnings=warnings)
            active = [b for b in bindings if b.active]
            collected = dedup_findings(warnings) if warnings is not None else ()
            if not active:
                if Path(ref).is_file() or Path(ref).is_symlink():
                    return self._resolve_file_ref(ref)
                raise ReefError("reef.dangling", f"unknown reference {ref!r}", warnings=collected)
            if len(active) > 1:
                raise ReefError(
                    "reef.ambiguous-name",
                    f"name {ref!r} refers to {len(active)} goals; specify a sha",
                    notes=_format_ambiguous_binding_notes(active),
                    warnings=collected,
                )
            try:
                self.read_object_bytes(active[0].goal)
            except ReefError as exc:
                merged_warnings = dedup_findings([*collected, *exc.warnings])
                raise ReefError(
                    exc.kind,
                    exc.message,
                    notes=exc.notes,
                    exit_code=exc.exit_code,
                    warnings=merged_warnings,
                ) from exc
            return active[0].goal

        raise ReefError("reef.bad-ref", f"invalid reference: {ref!r}")

    def _walk_role_path(
        self,
        root_sha: str,
        raw_segments: Sequence[str],
        full_ref: str,
        *,
        warnings: list[Finding] | None = None,
    ) -> str:
        current: set[str] = {root_sha}
        for raw_seg in raw_segments:
            role = decode_label_segment(raw_seg)
            next_goals: set[str] = set()
            for goal_sha in sorted(current):
                for deriv in self.get_derivations(goal_sha, warnings=warnings):
                    for sub in deriv.data["subgoals"]:
                        if sub["role"] == role:
                            next_goals.add(str(sub["goal"]))
            if not next_goals:
                raise ReefError(
                    "reef.dangling",
                    f"no subgoal matches role path {format_text_scalar(full_ref)}",
                )
            current = next_goals
        if len(current) > 1:
            raise ReefError(
                "reef.ambiguous-ref",
                f"role path {format_text_scalar(full_ref)} matches {len(current)} goals; "
                "specify a sha",
                notes=tuple(sorted(current)),
            )
        resolved = next(iter(current))
        self.read_object_bytes(resolved)
        return resolved

    def resolve_ref(
        self,
        ref: str,
        *,
        warnings: list[Finding] | None = None,
    ) -> str:
        """Resolve a sha, prefix, name, role path (root/role...), or file path to a full sha."""
        if is_full_sha(ref) or is_hex_prefix(ref) or is_valid_name(ref):
            return self._resolve_base_ref(ref, warnings=warnings)

        if ref.startswith(("./", "../", "/", "\\")) or ref in (".", ".."):
            return self._resolve_file_ref(ref)

        if "/" in ref and not ref.startswith("-"):
            parts = ref.split("/")
            has_empty = any(not part for part in parts)
            if not has_empty:
                try:
                    root_sha = self._resolve_base_ref(parts[0], warnings=warnings)
                except ReefError:
                    if Path(ref).exists() or Path(ref).is_symlink():
                        return self._resolve_file_ref(ref)
                    if Path(parts[0]).is_dir():
                        return self._resolve_file_ref(ref)
                    raise
                if self.classify_object(root_sha) is not None:
                    raise ReefError(
                        "reef.bad-ref",
                        f"ref {format_text_scalar(parts[0])} is not a goal artifact",
                    )
                try:
                    return self._walk_role_path(root_sha, parts[1:], ref, warnings=warnings)
                except ReefError as exc:
                    if exc.kind == "reef.dangling" and (
                        Path(ref).is_file() or Path(ref).is_symlink()
                    ):
                        return self._resolve_file_ref(ref)
                    raise
            if Path(ref).exists() or Path(ref).is_symlink() or Path(parts[0]).is_dir():
                return self._resolve_file_ref(ref)

        if "\\" in ref and not ref.startswith("-"):
            return self._resolve_file_ref(ref)

        raise ReefError("reef.bad-ref", f"invalid reference: {ref!r}")

    def resolve_goal_ref(
        self,
        ref: str,
        *,
        warnings: list[Finding] | None = None,
    ) -> str:
        """Resolve ref to a full sha and refuse any classified reef record."""
        sha = self.resolve_ref(ref, warnings=warnings)
        try:
            obj_kind = self.classify_object(sha)
        except ReefError as exc:
            prior = dedup_findings(warnings) if warnings is not None else ()
            merged = dedup_findings([*prior, *exc.warnings])
            raise ReefError(
                exc.kind,
                exc.message,
                notes=exc.notes,
                exit_code=exc.exit_code,
                warnings=merged,
            ) from exc
        if obj_kind is not None:
            collected = dedup_findings(warnings) if warnings is not None else ()
            kind_label = (
                obj_kind if obj_kind in ("record", "unknown-record") else f"{obj_kind} record"
            )
            raise ReefError(
                "reef.bad-ref",
                f"ref {format_text_scalar(ref)} is a {kind_label}, not a goal artifact",
                warnings=collected,
            )
        return sha

    def _all_index_goal_shas(self, warnings: list[Finding] | None = None) -> list[str]:
        goals: set[str] = set()
        for bucket_name in ("derivations", "records"):
            bucket_dir = self.root / bucket_name
            if not bucket_dir.exists():
                continue
            if bucket_dir.is_symlink() or not bucket_dir.is_dir():
                raise ReefError("reef.bad-store", f"{bucket_name} is not a directory")
            for entry in sorted(bucket_dir.iterdir(), key=lambda p: p.name):
                if entry.is_symlink() or not entry.is_dir() or not is_full_sha(entry.name):
                    if warnings is not None:
                        goal_rel = format_text_scalar(f"{bucket_name}/{entry.name}")
                        warnings.append(
                            Finding(
                                "warning",
                                "reef.bad-marker",
                                f"invalid goal directory {goal_rel}; skipped",
                            )
                        )
                    continue
                goals.add(entry.name)
        return sorted(goals)

    def _select_root_goals(
        self,
        goal_ref: str | None,
        warnings: list[Finding],
        *,
        verified_objects: set[str] | None = None,
    ) -> tuple[list[str], dict[str, list[str]], dict[str, tuple[list[StoredRecord], list[str]]]]:
        names_by_goal = self._names_by_goal(warnings=warnings)
        derivs_cache: dict[str, tuple[list[StoredRecord], list[str]]] = {}
        if goal_ref is not None:
            resolved = self.resolve_goal_ref(goal_ref, warnings=warnings)
            if verified_objects is not None:
                verified_objects.add(resolved)
            return [resolved], names_by_goal, derivs_cache

        indexed_goals = self._all_index_goal_shas(warnings=warnings)
        all_goals = sorted(set(names_by_goal) | set(indexed_goals))
        if not all_goals:
            return [], names_by_goal, derivs_cache

        subgoal_targets: set[str] = set()
        for goal_sha in all_goals:
            derivs, unknown_derivs = self._read_goal_derivations(
                goal_sha, warnings=warnings, verified_objects=verified_objects
            )
            derivs_cache[goal_sha] = (derivs, unknown_derivs)
            for deriv in derivs:
                for sub in deriv.data["subgoals"]:
                    subgoal_targets.add(sub["goal"])

        named_roots = [
            g
            for g in sorted(names_by_goal, key=lambda g: (names_by_goal[g][0], g))
            if g not in subgoal_targets
        ]
        unnamed_roots = [
            g for g in indexed_goals if g not in names_by_goal and g not in subgoal_targets
        ]
        roots = named_roots + unnamed_roots
        return roots, names_by_goal, derivs_cache

    def load_goal_graph(self, goal_ref: str | None = None) -> GoalGraph:
        """Load the reachable goal graph once in O(|V| + |E|) without unfolding DAG/cycle paths."""
        warnings: list[Finding] = []
        verified_objects: set[str] = set()
        roots_shas, names_by_goal, derivs_cache = self._select_root_goals(
            goal_ref, warnings, verified_objects=verified_objects
        )
        nodes: dict[str, GoalGraphNode] = {}

        def visit_component(start_sha: str) -> None:
            stack: list[str] = [start_sha]
            while stack:
                goal_sha = stack.pop()
                if goal_sha in nodes:
                    continue
                if goal_sha not in derivs_cache:
                    derivs_cache[goal_sha] = self._read_goal_derivations(
                        goal_sha, warnings=warnings, verified_objects=verified_objects
                    )
                derivs = derivs_cache[goal_sha][0]
                recs, _ = self._read_goal_records(
                    goal_sha, warnings=warnings, verified_objects=verified_objects
                )
                nodes[goal_sha] = GoalGraphNode(
                    goal=goal_sha,
                    names=tuple(names_by_goal.get(goal_sha, ())),
                    derivations=tuple(derivs),
                    records=tuple(recs),
                )
                for deriv in reversed(derivs):
                    for sub in reversed(deriv.data["subgoals"]):
                        sub_sha = sub["goal"]
                        if sub_sha not in nodes:
                            stack.append(sub_sha)

        root_list = list(roots_shas)
        for root_sha in roots_shas:
            visit_component(root_sha)

        if goal_ref is None:
            indexed_goals = self._all_index_goal_shas(warnings=warnings)
            for extra_sha in _ordered_extra_cycle_goals(names_by_goal, indexed_goals):
                if extra_sha not in nodes:
                    root_list.append(extra_sha)
                    visit_component(extra_sha)

        return GoalGraph(
            roots=tuple(root_list),
            nodes=nodes,
            warnings=dedup_findings(warnings),
            store_wide=goal_ref is None,
        )

    def walk_tree(self, goal_ref: str | None = None) -> TreeResult:
        """Build the derivation and record tree for goal_ref or all root goals."""
        warnings: list[Finding] = []
        verified_objects: set[str] = set()
        roots_shas, names_by_goal, derivs_cache = self._select_root_goals(
            goal_ref, warnings, verified_objects=verified_objects
        )
        recs_cache: dict[str, list[StoredRecord]] = {}
        clean_memo: dict[str, TreeNode] = {}
        visited_any: set[str] = set()

        def cached_derivations(goal_sha: str) -> list[StoredRecord]:
            if goal_sha not in derivs_cache:
                derivs_cache[goal_sha] = self._read_goal_derivations(
                    goal_sha, warnings=warnings, verified_objects=verified_objects
                )
            return derivs_cache[goal_sha][0]

        def cached_records(goal_sha: str) -> list[StoredRecord]:
            if goal_sha not in recs_cache:
                recs, _ = self._read_goal_records(
                    goal_sha, warnings=warnings, verified_objects=verified_objects
                )
                recs_cache[goal_sha] = recs
            return recs_cache[goal_sha]

        def make_frame(goal_sha: str) -> _WalkFrame:
            visited_any.add(goal_sha)
            return _WalkFrame(
                goal_sha=goal_sha,
                names=tuple(names_by_goal.get(goal_sha, ())),
                derivs=cached_derivations(goal_sha),
                recs=cached_records(goal_sha),
                deriv_idx=0,
                sub_idx=0,
                built_derivs=[],
                built_subs=[],
                has_cycle=False,
            )

        def build_node(start_sha: str) -> TreeNode:
            if start_sha in clean_memo:
                return clean_memo[start_sha]

            active_set: set[str] = {start_sha}
            local_memo: dict[str, TreeNode] = {}
            stack: list[_WalkFrame] = [make_frame(start_sha)]
            while stack:
                frame = stack[-1]
                if frame.deriv_idx < len(frame.derivs):
                    deriv = frame.derivs[frame.deriv_idx]
                    subs = deriv.data["subgoals"]
                    if frame.sub_idx < len(subs):
                        sub = subs[frame.sub_idx]
                        frame.sub_idx += 1
                        sub_sha = sub["goal"]
                        sub_role = sub["role"]
                        sub_fields = dict(sub["fields"])
                        if sub_sha in active_set:
                            warnings.append(
                                Finding(
                                    "warning",
                                    "reef.cycle",
                                    f"cycle detected at goal {sub_sha}",
                                    notes=(sub_sha,),
                                )
                            )
                            cycle_node = TreeNode(
                                goal=sub_sha,
                                names=tuple(names_by_goal.get(sub_sha, ())),
                                derivations=(),
                                records=(),
                                is_cycle=True,
                            )
                            frame.built_subs.append(
                                TreeSubgoal(role=sub_role, fields=sub_fields, node=cycle_node)
                            )
                            frame.has_cycle = True
                        elif sub_sha in clean_memo:
                            frame.built_subs.append(
                                TreeSubgoal(
                                    role=sub_role, fields=sub_fields, node=clean_memo[sub_sha]
                                )
                            )
                        elif sub_sha in local_memo:
                            frame.built_subs.append(
                                TreeSubgoal(
                                    role=sub_role, fields=sub_fields, node=local_memo[sub_sha]
                                )
                            )
                        else:
                            active_set.add(sub_sha)
                            stack.append(make_frame(sub_sha))
                    else:
                        frame.built_derivs.append(
                            TreeDerivation(record=deriv, subgoals=tuple(frame.built_subs))
                        )
                        frame.deriv_idx += 1
                        frame.sub_idx = 0
                        frame.built_subs = []
                else:
                    active_set.remove(frame.goal_sha)
                    node = TreeNode(
                        goal=frame.goal_sha,
                        names=frame.names,
                        derivations=tuple(frame.built_derivs),
                        records=tuple(frame.recs),
                        is_cycle=False,
                    )
                    local_memo[frame.goal_sha] = node
                    if not frame.has_cycle:
                        clean_memo[frame.goal_sha] = node
                    stack.pop()
                    if not stack:
                        return node
                    parent = stack[-1]
                    parent.has_cycle = parent.has_cycle or frame.has_cycle
                    parent_sub = parent.derivs[parent.deriv_idx].data["subgoals"][
                        parent.sub_idx - 1
                    ]
                    parent.built_subs.append(
                        TreeSubgoal(
                            role=parent_sub["role"],
                            fields=dict(parent_sub["fields"]),
                            node=node,
                        )
                    )
            raise AssertionError("unreachable")  # pragma: no cover

        root_nodes = [build_node(sha) for sha in roots_shas]
        if goal_ref is None:
            indexed_goals = self._all_index_goal_shas(warnings=warnings)
            for extra_sha in _ordered_extra_cycle_goals(names_by_goal, indexed_goals):
                if extra_sha not in visited_any:
                    root_nodes.append(build_node(extra_sha))
        return TreeResult(roots=tuple(root_nodes), warnings=dedup_findings(warnings))

    def list_leaves(
        self,
        goal_ref: str | None = None,
        unrecorded: bool = False,
        open_only: bool = False,
    ) -> LeavesResult:
        """Return reachable leaf goals (no known derivation), optionally filtered."""
        graph = self.load_goal_graph(goal_ref)
        warnings = list(graph.warnings)
        seen_leaves: set[str] = set()
        state: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=done
        entries: list[LeafEntry] = []

        def leaf_matches(node: GoalGraphNode) -> bool:
            if unrecorded and node.records:
                return False
            if open_only:
                return not any(
                    r.data["reading"] in ("claim-holds", "claim-fails") for r in node.records
                )
            return True

        def child_label(parent_sha: str, parent_label: str, role: str, next_depth: int) -> str:
            if next_depth > 32:
                return f"@{parent_sha[:8]}/{role.replace('%', '%25').replace('/', '%2F')}"
            return join_label(parent_label, role)

        for root_sha in graph.roots:
            if state.get(root_sha, 0) != 0:
                continue
            state[root_sha] = 1
            node = graph.nodes[root_sha]
            root_label = node.names[0] if node.names else root_sha[:8]
            if not node.derivations:
                if leaf_matches(node) and root_sha not in seen_leaves:
                    seen_leaves.add(root_sha)
                    entries.append(LeafEntry(goal=root_sha, label=root_label, names=node.names))
                state[root_sha] = 2
                continue
            stack: list[tuple[str, str, int, int, int]] = [(root_sha, root_label, 0, 0, 0)]
            while stack:
                g_sha, g_label, g_depth, d_idx, s_idx = stack[-1]
                g_node = graph.nodes[g_sha]
                if d_idx < len(g_node.derivations):
                    subs = g_node.derivations[d_idx].data["subgoals"]
                    if s_idx < len(subs):
                        stack[-1] = (g_sha, g_label, g_depth, d_idx, s_idx + 1)
                        sub = subs[s_idx]
                        sub_sha = sub["goal"]
                        sub_state = state.get(sub_sha, 0)
                        if sub_state == 1:
                            warnings.append(
                                Finding(
                                    "warning",
                                    "reef.cycle",
                                    f"cycle detected at goal {sub_sha}",
                                    notes=(sub_sha,),
                                )
                            )
                        elif sub_state == 0:
                            sub_node = graph.nodes[sub_sha]
                            sub_lbl = child_label(g_sha, g_label, str(sub["role"]), g_depth + 1)
                            if not sub_node.derivations:
                                state[sub_sha] = 2
                                if leaf_matches(sub_node) and sub_sha not in seen_leaves:
                                    seen_leaves.add(sub_sha)
                                    entries.append(
                                        LeafEntry(goal=sub_sha, label=sub_lbl, names=sub_node.names)
                                    )
                            else:
                                state[sub_sha] = 1
                                stack.append((sub_sha, sub_lbl, g_depth + 1, 0, 0))
                    else:
                        stack[-1] = (g_sha, g_label, g_depth, d_idx + 1, 0)
                else:
                    state[g_sha] = 2
                    stack.pop()

        return LeavesResult(
            leaves=tuple(e.goal for e in entries),
            warnings=dedup_findings(warnings),
            entries=tuple(entries),
        )

    def _is_valid_zero_marker(self, marker: Path) -> bool:
        return (
            (marker.exists() or marker.is_symlink())
            and not marker.is_symlink()
            and marker.is_file()
            and marker.stat().st_size == 0
        )

    def _classify_stored_object(
        self, sha: str, raw: bytes
    ) -> tuple[_MarkerCheckResult | None, str | None, str | None]:
        """Classify a stored object using the strict canonical marker rule.

        Returns (marker_result_if_matched, index_name, rel_marker).
        When matched result is None, the object is an artifact.
        """
        try:
            parsed = parse_canonical_record_bytes(raw, sha)
        except (NotRecordError, ReefError):
            return None, None, None

        kind = parsed.get("kind")
        if not isinstance(kind, str) or not kind:
            return None, None, None

        candidates: list[tuple[str, str]] = []
        if kind == "add" or kind not in KNOWN_KINDS:
            name = parsed.get("name")
            if isinstance(name, str) and is_valid_name(name):
                candidates.append(("names", name))
        if kind == "retire" or kind not in KNOWN_KINDS:
            name = parsed.get("name")
            if isinstance(name, str) and is_valid_name(name):
                candidates.append(("retires", name))
        if kind == "derivation" or kind not in KNOWN_KINDS:
            goal = parsed.get("goal")
            if isinstance(goal, str) and is_full_sha(goal) and goal != sha:
                candidates.append(("derivations", goal))
        if kind == "record" or kind not in KNOWN_KINDS:
            goal = parsed.get("goal")
            if isinstance(goal, str) and is_full_sha(goal) and goal != sha:
                candidates.append(("records", goal))

        for idx_name, bucket in candidates:
            bdir = self.root / idx_name / bucket
            if bdir.is_dir() and not bdir.is_symlink() and self._is_valid_zero_marker(bdir / sha):
                res = _classify_marker_target(idx_name, bucket, sha, raw)
                if res.status in ("record", "unknown-record", "bad-record"):
                    return res, idx_name, f"{idx_name}/{bucket}/{sha}"
        return None, None, None

    def _collect_stray_markers(self, sha: str, valid_rel: str | None, raw: bytes) -> list[Finding]:
        out: list[Finding] = []
        for idx_name in _INDEX_DIRS:
            idx_dir = self.root / idx_name
            if not idx_dir.is_dir() or idx_dir.is_symlink():
                continue
            for entry in sorted(idx_dir.iterdir(), key=lambda p: p.name):
                if not entry.is_dir() or entry.is_symlink():
                    continue
                marker = entry / sha
                if marker.exists() or marker.is_symlink():
                    rel = f"{idx_name}/{entry.name}/{sha}"
                    if rel == valid_rel:
                        continue
                    if not self._is_valid_zero_marker(marker):
                        out.append(
                            Finding(
                                "warning",
                                "reef.bad-marker",
                                f"invalid marker {format_text_scalar(rel)}; skipped",
                            )
                        )
                        continue
                    checked = _classify_marker_target(idx_name, entry.name, sha, raw)
                    if checked.status != "bad-marker":
                        continue
                    bad_msg = next(
                        (f.message for f in checked.findings if f.kind == "reef.bad-marker"),
                        f"marker {format_text_scalar(rel)} stray marker",
                    )
                    out.append(Finding("warning", "reef.bad-marker", f"{bad_msg}; skipped"))
        return out

    def classify_object(self, sha: str) -> str | None:
        """Return 'add', 'retire', 'derivation', 'record', or 'unknown-record' if indexed."""
        raw = self.read_object_bytes(sha)
        checked, idx_name, _rel = self._classify_stored_object(sha, raw)
        if checked is None:
            return None
        if checked.object_type is not None:
            return checked.object_type
        if idx_name is not None:
            return _INDEX_SPECS[idx_name][0]
        return None

    def show(self, ref: str) -> ShowResult:
        """Inspect any goal, derivation, record, add/retire record, name, or artifact by ref.

        Note: Performs an O(buckets) linear scan across names/, retires/, derivations/,
        and records/ to surface any stray or invalid markers targeting a resolved SHA.
        """
        warnings: list[Finding] = []
        if is_valid_name(ref):
            bindings = self.get_name_bindings(ref, warnings=warnings)
            active = [b for b in bindings if b.active]
            if len(active) > 1 or (not active and bindings):
                return ShowResult(
                    sha="",
                    object_type="name",
                    size=0,
                    data=None,
                    names=(),
                    derivations=(),
                    records=(),
                    warnings=dedup_findings(warnings),
                    raw=None,
                    name=ref,
                    bindings=tuple(bindings),
                )
        sha = self.resolve_ref(ref, warnings=warnings)
        raw = self.read_object_bytes(sha)

        checked, idx_name, valid_rel = self._classify_stored_object(sha, raw)
        warnings.extend(self._collect_stray_markers(sha, valid_rel, raw))

        if checked is not None:
            for goal_idx_name in ("derivations", "records"):
                own_dir = self.root / goal_idx_name / sha
                if own_dir.exists() or own_dir.is_symlink():
                    warnings.append(
                        Finding(
                            "warning",
                            "reef.bad-marker",
                            f"record {sha} has {goal_idx_name}/{sha} goal index entries; skipped",
                        )
                    )
            _raise_first_error(checked.findings, warnings)
            assert checked.obj is not None and checked.object_type is not None and idx_name
            expected_kind = _INDEX_SPECS[idx_name][0]
            if checked.is_known_v1:
                ref_errors = self._verify_record_references(expected_kind, checked.obj)
                _raise_first_error(ref_errors, warnings)
            return ShowResult(
                sha=sha,
                object_type=checked.object_type,
                size=len(raw),
                data=checked.obj,
                names=(),
                derivations=(),
                records=(),
                warnings=dedup_findings(warnings),
                raw=raw,
            )

        names_by_goal = self._names_by_goal(warnings=warnings)
        derivs = tuple(self.get_derivations(sha, warnings=warnings))
        recs = tuple(self.get_records(sha, warnings=warnings))
        return ShowResult(
            sha=sha,
            object_type="artifact",
            size=len(raw),
            data=None,
            names=tuple(names_by_goal.get(sha, ())),
            derivations=derivs,
            records=recs,
            warnings=dedup_findings(warnings),
            raw=raw,
        )

    def collect_export(self, goal_ref: str | None = None) -> ExportResult:
        """Collect all reachable objects (artifacts, records, derivations, adds)."""
        warnings: list[Finding] = []
        roots_shas, names_by_goal, derivs_cache = self._select_root_goals(goal_ref, warnings)

        entries: list[ExportEntry] = []
        emitted: set[str] = set()

        def emit_entry(
            sha: str,
            object_type: Literal[
                "artifact", "add", "retire", "derivation", "record", "unknown-record"
            ],
            raw: bytes,
            data: dict[str, Any] | None,
        ) -> None:
            if sha in emitted:
                return
            emitted.add(sha)
            entries.append(ExportEntry(sha=sha, object_type=object_type, raw=raw, data=data))

        visited_goals: set[str] = set()
        active_set: set[str] = set()

        def visit_goal(start_sha: str) -> None:
            stack: list[tuple[str, Any]] = [("enter", start_sha)]
            while stack:
                op, payload = stack.pop()
                if op == "exit":
                    active_set.remove(payload)
                    continue
                if op == "emit_deriv":
                    deriv: StoredRecord = payload
                    emit_entry(deriv.sha, "derivation", deriv.raw, deriv.data)
                    for out_sha in deriv.data["outputs"].values():
                        emit_entry(out_sha, "artifact", self.read_object_bytes(out_sha), None)
                    for call in deriv.data.get("calls", ()):
                        for stream in ("stdout", "stderr"):
                            stream_sha = call[stream]
                            emit_entry(
                                stream_sha,
                                "artifact",
                                self.read_object_bytes(stream_sha),
                                None,
                            )
                    continue
                if op == "emit_recs":
                    recs_to_emit: list[StoredRecord] = payload
                    for rec in recs_to_emit:
                        emit_entry(rec.sha, "record", rec.raw, rec.data)
                        for out_sha in rec.data["outputs"].values():
                            emit_entry(out_sha, "artifact", self.read_object_bytes(out_sha), None)
                    continue

                goal_sha: str = payload
                if goal_sha in active_set:
                    warnings.append(
                        Finding(
                            "warning",
                            "reef.cycle",
                            f"cycle detected at goal {goal_sha}",
                            notes=(goal_sha,),
                        )
                    )
                    continue
                if goal_sha in visited_goals:
                    continue
                visited_goals.add(goal_sha)
                active_set.add(goal_sha)

                for name in names_by_goal.get(goal_sha, ()):
                    add_recs, unknown_adds, add_findings = self._scan_marker_dir(
                        self.root / "names" / name, "add", "name", name
                    )
                    _process_read_findings(add_findings, warnings)
                    for add_rec in add_recs:
                        if add_rec.data["goal"] == goal_sha:
                            emit_entry(add_rec.sha, "add", add_rec.raw, add_rec.data)
                    for u_add in unknown_adds:
                        uobj, uraw = self.read_json_object(u_add)
                        emit_entry(u_add, "unknown-record", uraw, uobj)
                    ret_recs, unknown_retires, ret_findings = self._scan_marker_dir(
                        self.root / "retires" / name, "retire", "name", name
                    )
                    _process_read_findings(ret_findings, warnings)
                    for ret_rec in ret_recs:
                        if ret_rec.data["goal"] == goal_sha:
                            emit_entry(ret_rec.sha, "retire", ret_rec.raw, ret_rec.data)
                    for u_ret in unknown_retires:
                        uobj, uraw = self.read_json_object(u_ret)
                        emit_entry(u_ret, "unknown-record", uraw, uobj)

                goal_raw = self.read_object_bytes(goal_sha)
                emit_entry(goal_sha, "artifact", goal_raw, None)

                if goal_sha not in derivs_cache:
                    derivs_cache[goal_sha] = self._read_goal_derivations(
                        goal_sha, warnings=warnings
                    )
                derivs, unknown_derivs = derivs_cache[goal_sha]
                for usha in unknown_derivs:
                    uobj, uraw = self.read_json_object(usha)
                    emit_entry(usha, "unknown-record", uraw, uobj)

                recs, unknown_recs = self._read_goal_records(goal_sha, warnings=warnings)
                for usha in unknown_recs:
                    uobj, uraw = self.read_json_object(usha)
                    emit_entry(usha, "unknown-record", uraw, uobj)

                stack.append(("exit", goal_sha))
                stack.append(("emit_recs", recs))
                for deriv in reversed(derivs):
                    for sub in reversed(deriv.data["subgoals"]):
                        stack.append(("enter", sub["goal"]))
                    stack.append(("emit_deriv", deriv))

        for root_sha in roots_shas:
            visit_goal(root_sha)

        if goal_ref is None:
            indexed_goals = self._all_index_goal_shas(warnings=warnings)
            for extra_sha in _ordered_extra_cycle_goals(names_by_goal, indexed_goals):
                if extra_sha not in visited_goals:
                    visit_goal(extra_sha)

        return ExportResult(entries=tuple(entries), warnings=dedup_findings(warnings))

    def _scan_objects_for_lint(self) -> tuple[set[str], set[str], list[Finding]]:
        """Scan objects/ and verify every object's sha256 against its path."""
        findings: list[Finding] = []
        valid_objects: set[str] = set()
        corrupt_objects: set[str] = set()

        objects_dir = self.root / "objects"
        if not objects_dir.exists():
            return valid_objects, corrupt_objects, findings
        if objects_dir.is_symlink() or not objects_dir.is_dir():
            findings.append(Finding("error", "reef.bad-store", "objects is not a directory"))
            return valid_objects, corrupt_objects, findings

        for bucket in sorted(objects_dir.iterdir(), key=lambda p: p.name):
            if (
                bucket.is_symlink()
                or not bucket.is_dir()
                or len(bucket.name) != 2
                or any(ch not in "0123456789abcdef" for ch in bucket.name)
            ):
                findings.append(
                    Finding(
                        "error",
                        "reef.bad-store",
                        f"invalid objects bucket {format_text_scalar(bucket.name)}",
                    )
                )
                continue
            for obj_file in sorted(bucket.iterdir(), key=lambda p: p.name):
                sha = bucket.name + obj_file.name
                if obj_file.is_symlink() or not obj_file.is_file() or not is_full_sha(sha):
                    bad_entry = format_text_scalar(f"{bucket.name}/{obj_file.name}")
                    findings.append(
                        Finding(
                            "error",
                            "reef.bad-store",
                            f"invalid object entry {bad_entry}",
                        )
                    )
                    continue
                raw = obj_file.read_bytes()
                if sha256_bytes(raw) != sha:
                    corrupt_objects.add(sha)
                    findings.append(
                        Finding("error", "reef.hash-mismatch", f"hash mismatch for object {sha}")
                    )
                else:
                    valid_objects.add(sha)

        return valid_objects, corrupt_objects, findings

    def lint(self) -> list[Finding]:
        """Check store structure, object hashes, markers, schemas, references, and cycles."""
        findings, _valid_objs, _kind_map = self.lint_with_objects()
        return findings

    def lint_with_objects(self) -> tuple[list[Finding], set[str], dict[str, str]]:
        """Check store invariants and also return verified object SHAs and record kind map."""
        findings: list[Finding] = []
        kind_map: dict[str, str] = {}
        try:
            _validate_manifest(self.root)
        except ReefError as exc:
            return [Finding("error", exc.kind, exc.message, exc.notes)], set(), kind_map

        for sub in ("objects", "names", "retires", "derivations", "records"):
            sub_path = self.root / sub
            if sub_path.exists() and (sub_path.is_symlink() or not sub_path.is_dir()):
                findings.append(Finding("error", "reef.bad-store", f"{sub} is not a directory"))
        tmp_path = self.root / "tmp"
        if tmp_path.exists():
            if tmp_path.is_symlink() or not tmp_path.is_dir():
                findings.append(Finding("error", "reef.bad-store", "tmp is not a directory"))
            else:
                for tmp_entry in sorted(tmp_path.iterdir(), key=lambda p: p.name):
                    findings.append(
                        Finding(
                            "warning",
                            "reef.stale-tmp",
                            f"temporary entry {format_text_scalar(f'tmp/{tmp_entry.name}')} "
                            "(may belong to a running command)",
                        )
                    )

        valid_objs, corrupt_objs, obj_findings = self._scan_objects_for_lint()
        findings.extend(obj_findings)

        referenced_goals: set[str] = set()
        adds_by_name: dict[str, list[StoredRecord]] = {}
        names_dir = self.root / "names"
        if names_dir.is_dir() and not names_dir.is_symlink():
            for entry in sorted(names_dir.iterdir(), key=lambda p: p.name):
                if entry.is_symlink() or not entry.is_dir() or not is_valid_name(entry.name):
                    findings.append(
                        Finding(
                            "error",
                            "reef.bad-marker",
                            f"invalid name directory {format_text_scalar(entry.name)}",
                        )
                    )
                    continue
                add_recs, unknown_adds, dir_findings = self._scan_marker_dir(
                    entry,
                    "add",
                    "name",
                    entry.name,
                    corrupt_objects=corrupt_objs,
                )
                adds_by_name[entry.name] = add_recs
                for rec in add_recs:
                    kind_map.setdefault(rec.sha, "add")
                    referenced_goals.add(rec.data["goal"])
                for usha in unknown_adds:
                    kind_map.setdefault(usha, "unknown-record")
                findings.extend(dir_findings)

        retires_by_name: dict[str, list[StoredRecord]] = {}
        retires_dir = self.root / "retires"
        if retires_dir.is_dir() and not retires_dir.is_symlink():
            for entry in sorted(retires_dir.iterdir(), key=lambda p: p.name):
                if entry.is_symlink() or not entry.is_dir() or not is_valid_name(entry.name):
                    findings.append(
                        Finding(
                            "error",
                            "reef.bad-marker",
                            f"invalid retire directory {format_text_scalar(entry.name)}",
                        )
                    )
                    continue
                ret_recs, unknown_retires, dir_findings = self._scan_marker_dir(
                    entry,
                    "retire",
                    "name",
                    entry.name,
                    corrupt_objects=corrupt_objs,
                )
                retires_by_name[entry.name] = ret_recs
                for rec in ret_recs:
                    kind_map.setdefault(rec.sha, "retire")
                    referenced_goals.add(rec.data["goal"])
                for usha in unknown_retires:
                    kind_map.setdefault(usha, "unknown-record")
                findings.extend(dir_findings)

        for name, add_recs in sorted(adds_by_name.items()):
            bindings = _compute_name_bindings(add_recs, retires_by_name.get(name, ()))
            distinct_goals = sorted({b.goal for b in bindings if b.active})
            if len(distinct_goals) > 1:
                findings.append(
                    Finding(
                        "warning",
                        "reef.ambiguous-name",
                        f"name {format_text_scalar(name)} refers to {len(distinct_goals)} goals",
                        notes=tuple(distinct_goals),
                    )
                )

        graph: dict[str, list[str]] = {}
        derivs_dir = self.root / "derivations"
        if derivs_dir.is_dir() and not derivs_dir.is_symlink():
            for entry in sorted(derivs_dir.iterdir(), key=lambda p: p.name):
                if entry.is_symlink() or not entry.is_dir() or not is_full_sha(entry.name):
                    findings.append(
                        Finding(
                            "error",
                            "reef.bad-marker",
                            f"invalid derivation goal directory {format_text_scalar(entry.name)}",
                        )
                    )
                    continue
                goal_sha = entry.name
                referenced_goals.add(goal_sha)
                findings.extend(
                    self._check_referenced_object(
                        goal_sha, "derivations bucket", corrupt_objects=corrupt_objs
                    )
                )
                deriv_recs, unknown_derivs, dir_findings = self._scan_marker_dir(
                    entry,
                    "derivation",
                    "goal",
                    goal_sha,
                    corrupt_objects=corrupt_objs,
                )
                for rec in deriv_recs:
                    kind_map.setdefault(rec.sha, "derivation")
                for usha in unknown_derivs:
                    kind_map.setdefault(usha, "unknown-record")
                findings.extend(dir_findings)
                edges = graph.setdefault(goal_sha, [])
                for deriv in deriv_recs:
                    for sub in deriv.data["subgoals"]:
                        sub_goal = sub["goal"]
                        edges.append(sub_goal)
                        referenced_goals.add(sub_goal)

        records_dir = self.root / "records"
        if records_dir.is_dir() and not records_dir.is_symlink():
            for entry in sorted(records_dir.iterdir(), key=lambda p: p.name):
                if entry.is_symlink() or not entry.is_dir() or not is_full_sha(entry.name):
                    findings.append(
                        Finding(
                            "error",
                            "reef.bad-marker",
                            f"invalid records goal directory {format_text_scalar(entry.name)}",
                        )
                    )
                    continue
                goal_sha = entry.name
                referenced_goals.add(goal_sha)
                findings.extend(
                    self._check_referenced_object(
                        goal_sha, "records bucket", corrupt_objects=corrupt_objs
                    )
                )
                rec_recs, unknown_recs, dir_findings = self._scan_marker_dir(
                    entry,
                    "record",
                    "goal",
                    goal_sha,
                    corrupt_objects=corrupt_objs,
                )
                for rec in rec_recs:
                    kind_map.setdefault(rec.sha, "record")
                for usha in unknown_recs:
                    kind_map.setdefault(usha, "unknown-record")
                findings.extend(dir_findings)

        for ref_goal_sha in sorted(referenced_goals):
            if ref_goal_sha in kind_map:
                rec_kind = kind_map[ref_goal_sha]
                kind_label = (
                    rec_kind if rec_kind in ("record", "unknown-record") else f"{rec_kind} record"
                )
                findings.append(
                    Finding(
                        "warning",
                        "reef.record-as-goal",
                        f"goal {ref_goal_sha} is a classified {kind_label}, not a goal artifact",
                        notes=(ref_goal_sha,),
                    )
                )

        findings.extend(_detect_graph_cycles(graph))
        return findings, valid_objs, kind_map

    def _build_marker_kind_map(self) -> dict[str, str]:
        kind_map: dict[str, str] = {}
        for index_name in _INDEX_DIRS:
            index_dir = self.root / index_name
            if not index_dir.is_dir() or index_dir.is_symlink():
                continue
            for entry in sorted(index_dir.iterdir(), key=lambda p: p.name):
                if not entry.is_dir() or entry.is_symlink():
                    continue
                for marker in sorted(entry.iterdir(), key=lambda p: p.name):
                    sha = marker.name
                    if sha in kind_map:
                        continue
                    if not is_full_sha(sha) or not self._is_valid_zero_marker(marker):
                        continue
                    obj_path = self.object_path(sha)
                    if obj_path.is_symlink() or not obj_path.is_file():
                        continue
                    checked = _classify_marker_target(
                        index_name, entry.name, sha, obj_path.read_bytes()
                    )
                    if checked.status in ("record", "unknown-record") and checked.object_type:
                        kind_map[sha] = checked.object_type
        return kind_map

    def scan_paths(
        self,
        *,
        valid_objects: AbstractSet[str] | None = None,
        kind_map: Mapping[str, str] | None = None,
        warnings: list[Finding] | None = None,
    ) -> list[PathScanMatch]:
        """Best-effort whole-object scan for objects holding absolute-looking path strings."""
        valid_objs: AbstractSet[str] = (
            self._scan_objects_for_lint()[0] if valid_objects is None else valid_objects
        )
        resolved_kind_map: Mapping[str, str] = (
            self._build_marker_kind_map() if kind_map is None else kind_map
        )
        matches: list[PathScanMatch] = []
        for sha in sorted(valid_objs):
            obj_path = self.object_path(sha)
            size = obj_path.stat().st_size
            if size > _MAX_PATH_SCAN_BYTES:
                if warnings is not None:
                    warnings.append(
                        Finding(
                            "warning",
                            "reef.check-paths-skipped",
                            f"skipped path-check for object {sha} "
                            f"({size} bytes exceeds {_MAX_PATH_SCAN_BYTES} byte limit)",
                        )
                    )
                continue
            text = obj_path.read_bytes().decode("utf-8", errors="ignore")
            found: set[str] = set()
            truncated = False
            for pat in _ABS_PATH_PATTERNS:
                for match in pat.finditer(text):
                    raw_val = match.group(0)
                    if raw_val == "/dev/null":
                        continue
                    if len(raw_val) > _MAX_PATH_MATCH_LEN:
                        truncated = True
                        val = raw_val[:_MAX_PATH_MATCH_LEN]
                    else:
                        val = raw_val
                    if val not in found:
                        if len(found) >= _MAX_PATHS_PER_OBJECT:
                            truncated = True
                            break
                        found.add(val)
                if truncated and len(found) >= _MAX_PATHS_PER_OBJECT:
                    break
            if found:
                matches.append(
                    PathScanMatch(
                        sha=sha,
                        object_kind=resolved_kind_map.get(sha, "artifact"),
                        paths=tuple(sorted(found)),
                        truncated=truncated,
                    )
                )
        return matches

    def _verify_import_ref(
        self,
        sha: str,
        label: str,
        other_objects: Mapping[str, bytes],
    ) -> None:
        if sha in other_objects:
            return
        dest_path = self.object_path(sha)
        if dest_path.is_symlink() or not dest_path.is_file():
            raise ReefError("reef.dangling", f"{label} references missing object {sha}")
        self._verify_existing_object(dest_path, sha)

    def _validate_import_marker(
        self,
        index_name: str,
        bucket_name: str,
        marker: Path,
        other_objects: Mapping[str, bytes],
    ) -> None:
        marker_sha = marker.name
        if (
            marker.is_symlink()
            or not marker.is_file()
            or marker.stat().st_size != 0
            or not is_full_sha(marker_sha)
        ):
            bad_marker_rel = format_text_scalar(f"{index_name}/{bucket_name}/{marker_sha}")
            raise ReefError(
                "reef.bad-marker",
                f"invalid source marker {bad_marker_rel}",
            )
        if marker_sha in other_objects:
            raw = other_objects[marker_sha]
        else:
            dest_target = self.object_path(marker_sha)
            if not dest_target.exists() and not dest_target.is_symlink():
                raise ReefError(
                    "reef.missing-object",
                    f"source marker {marker_sha} references missing object",
                )
            self._verify_existing_object(dest_target, marker_sha)
            raw = dest_target.read_bytes()

        checked = _classify_marker_target(index_name, bucket_name, marker_sha, raw)
        if checked.status in ("bad-marker", "bad-record"):
            err = next(
                (f for f in checked.findings if f.level == "error"),
                checked.findings[0],
            )
            raise ReefError(err.kind, err.message, notes=err.notes)

        assert checked.obj is not None
        expected_kind = _INDEX_SPECS[index_name][0]
        if checked.is_known_v1:
            for sha, label in _iter_record_ref_shas(expected_kind, checked.obj):
                self._verify_import_ref(sha, label, other_objects)

        dest_marker = self.root / index_name / bucket_name / marker_sha
        if dest_marker.exists() or dest_marker.is_symlink():
            self._verify_existing_marker(dest_marker)

    def import_from(self, other_root: Path) -> ImportResult:
        """Verify and union-merge objects and markers from other_root without overwriting."""
        try:
            other = Store.open(other_root)
        except ReefError as exc:
            raise ReefError(
                exc.kind,
                f"source store error: {exc.message}",
                notes=exc.notes,
                exit_code=exc.exit_code,
            ) from exc
        other_objects: dict[str, bytes] = {}

        other_objects_dir = other.root / "objects"
        if other_objects_dir.exists():
            if other_objects_dir.is_symlink() or not other_objects_dir.is_dir():
                raise ReefError("reef.bad-store", "source objects is not a directory")
            for bucket in sorted(other_objects_dir.iterdir(), key=lambda p: p.name):
                if (
                    bucket.is_symlink()
                    or not bucket.is_dir()
                    or len(bucket.name) != 2
                    or any(ch not in "0123456789abcdef" for ch in bucket.name)
                ):
                    raise ReefError(
                        "reef.bad-store",
                        f"invalid source objects bucket {format_text_scalar(bucket.name)}",
                    )
                for obj_file in sorted(bucket.iterdir(), key=lambda p: p.name):
                    sha = bucket.name + obj_file.name
                    if obj_file.is_symlink() or not obj_file.is_file() or not is_full_sha(sha):
                        bad_src_obj = format_text_scalar(f"{bucket.name}/{obj_file.name}")
                        raise ReefError(
                            "reef.bad-store",
                            f"invalid source object {bad_src_obj}",
                        )
                    raw = obj_file.read_bytes()
                    if sha256_bytes(raw) != sha:
                        raise ReefError(
                            "reef.hash-mismatch",
                            f"hash mismatch in source object {sha}",
                        )
                    dest_obj = self.object_path(sha)
                    if dest_obj.exists() or dest_obj.is_symlink():
                        self._verify_existing_object(dest_obj, sha)
                    other_objects[sha] = raw

        markers_to_copy: list[Path] = []
        imported_names: set[str] = set()
        for index_name in _INDEX_DIRS:
            src_index = other.root / index_name
            if not src_index.exists():
                continue
            if src_index.is_symlink() or not src_index.is_dir():
                raise ReefError("reef.bad-store", f"source {index_name} is not a directory")
            for bucket in sorted(src_index.iterdir(), key=lambda p: p.name):
                if bucket.is_symlink() or not bucket.is_dir():
                    bad_src_dir = format_text_scalar(f"{index_name}/{bucket.name}")
                    raise ReefError(
                        "reef.bad-marker",
                        f"invalid source directory {bad_src_dir}",
                    )
                if index_name in ("names", "retires"):
                    if not is_valid_name(bucket.name):
                        raise ReefError(
                            "reef.bad-marker",
                            f"invalid source name directory {format_text_scalar(bucket.name)}",
                        )
                    imported_names.add(bucket.name)
                elif not is_full_sha(bucket.name):
                    raise ReefError(
                        "reef.bad-marker",
                        f"invalid source goal bucket {format_text_scalar(bucket.name)}",
                    )

                for marker in sorted(bucket.iterdir(), key=lambda p: p.name):
                    self._validate_import_marker(index_name, bucket.name, marker, other_objects)
                    markers_to_copy.append(Path(index_name) / bucket.name / marker.name)

        objects_copied = 0
        objects_existing = 0
        for sha, raw in other_objects.items():
            dest_obj = self.object_path(sha)
            if dest_obj.exists():
                self._verify_existing_object(dest_obj, sha)
                objects_existing += 1
            else:
                self.put_bytes(raw)
                objects_copied += 1

        markers_copied = 0
        markers_existing = 0
        for rel_marker in markers_to_copy:
            dest_marker = self.root / rel_marker
            if dest_marker.exists():
                self._verify_existing_marker(dest_marker)
                markers_existing += 1
            else:
                self.put_marker(dest_marker)
                markers_copied += 1

        import_warnings: list[Finding] = []
        for name in sorted(imported_names):
            active_goals = self.get_named_goals(name, warnings=import_warnings)
            if len(active_goals) > 1:
                import_warnings.append(
                    Finding(
                        "warning",
                        "reef.ambiguous-name",
                        f"name {format_text_scalar(name)} now refers to "
                        f"{len(active_goals)} goals; pass a sha or run 'sea-reef retire'",
                        notes=tuple(active_goals),
                    )
                )

        return ImportResult(
            objects_copied=objects_copied,
            objects_existing=objects_existing,
            markers_copied=markers_copied,
            markers_existing=markers_existing,
            warnings=dedup_findings(import_warnings),
        )


def _iter_record_ref_shas(kind: str, obj: dict[str, Any]) -> Iterator[tuple[str, str]]:
    """Yield (sha, label) pairs referenced by a known v1 record."""
    if kind == "add":
        yield obj["goal"], "add.goal"
        return
    if kind == "retire":
        yield obj["goal"], "retire.goal"
        return
    if kind == "derivation":
        yield obj["goal"], "derivation.goal"
        for idx, sub in enumerate(obj["subgoals"]):
            yield sub["goal"], f"derivation.subgoals[{idx}].goal"
        for role, sha in obj["outputs"].items():
            yield sha, f"derivation.outputs[{role!r}]"
        calls_list = obj.get("calls")
        if isinstance(calls_list, list):
            for idx, call in enumerate(calls_list):
                if not isinstance(call, dict):
                    continue
                for stream in ("stdout", "stderr"):
                    stream_sha = call.get(stream)
                    if isinstance(stream_sha, str) and is_full_sha(stream_sha):
                        yield stream_sha, f"derivation.calls[{idx}].{stream}"
        return
    if kind == "record":
        yield obj["goal"], "record.goal"
        for role, sha in obj["outputs"].items():
            yield sha, f"record.outputs[{role!r}]"


def _detect_graph_cycles(graph: Mapping[str, Sequence[str]]) -> list[Finding]:
    """Detect cycles in a directed derivation graph via iterative 3-color DFS."""
    state: dict[str, int] = {}  # 0/absent=unvisited, 1=visiting, 2=done
    cycle_nodes: set[str] = set()
    findings: list[Finding] = []

    for start in sorted(graph):
        if state.get(start, 0) != 0:
            continue
        state[start] = 1
        stack: list[tuple[str, list[str], int]] = [(start, sorted(set(graph.get(start, ()))), 0)]
        while stack:
            node, neighbors, idx = stack[-1]
            if idx < len(neighbors):
                stack[-1] = (node, neighbors, idx + 1)
                nxt = neighbors[idx]
                nxt_state = state.get(nxt, 0)
                if nxt_state == 1:
                    if nxt not in cycle_nodes:
                        cycle_nodes.add(nxt)
                        findings.append(
                            Finding(
                                "warning",
                                "reef.cycle",
                                f"derivation cycle involving {nxt}",
                                notes=(node, nxt),
                            )
                        )
                elif nxt_state == 0 and nxt in graph:
                    state[nxt] = 1
                    stack.append((nxt, sorted(set(graph.get(nxt, ()))), 0))
            else:
                state[node] = 2
                stack.pop()
    return findings
