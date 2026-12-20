"""Record constructors and structural validation for sea-reef."""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from typing import Any

from sea_reef.canonical import is_full_sha, is_int64, is_valid_name, validate_canonical_value
from sea_reef.errors import Finding, ReefError

STORE_FORMAT = "sea-reef"
STORE_VERSION = 1
RECORD_VERSION = 1

KNOWN_KINDS = frozenset({"add", "retire", "derivation", "record"})
KNOWN_SUPPORTS = frozenset({"proves", "refutes", "exact", "context"})
KNOWN_READINGS = frozenset({"claim-holds", "claim-fails", "evidence", "none"})
KNOWN_PRODUCER_TYPES = frozenset({"tool", "manual", "trusted"})
KNOWN_ORIGINS = frozenset({"run", "record"})


def now_ms() -> int:
    """Return current UTC Unix epoch timestamp in integer milliseconds."""
    return time.time_ns() // 1_000_000


def _normalize_outputs(outputs: Mapping[str, str] | None) -> Any:
    if outputs is None:
        return {}
    return dict(outputs) if isinstance(outputs, Mapping) else outputs


def _validate_built_record(rec: dict[str, Any], expected_kind: str) -> dict[str, Any]:
    _usable, findings = validate_record(rec, expected_kind=expected_kind)
    if findings:
        first = findings[0]
        raise ReefError(first.kind, first.message, notes=first.notes)
    return rec


def _validate_producer_or_raise(producer: dict[str, Any]) -> dict[str, Any]:
    findings: list[Finding] = []
    _validate_producer(producer, findings)
    if findings:
        first = findings[0]
        raise ReefError(first.kind, first.message, notes=first.notes)
    return producer


def make_tool_producer(
    name: str,
    argv: list[str],
    tool_name: str,
    tool_version: str,
    tool_sha256: str,
) -> dict[str, Any]:
    """Construct a tool producer descriptor."""
    argv_val: Any = list(argv) if isinstance(argv, list) else argv
    return _validate_producer_or_raise(
        {
            "type": "tool",
            "name": name,
            "argv": argv_val,
            "tool": {
                "name": tool_name,
                "version": tool_version,
                "sha256": tool_sha256,
            },
        }
    )


def make_manual_producer(who: str, note: str) -> dict[str, Any]:
    """Construct a manual producer descriptor."""
    return _validate_producer_or_raise({"type": "manual", "who": who, "note": note})


def make_trusted_producer(reason: str) -> dict[str, Any]:
    """Construct a trusted producer descriptor."""
    return _validate_producer_or_raise({"type": "trusted", "reason": reason})


def make_add_record(
    name: str,
    goal: str,
    source_basename: str,
    time_ms: int | None = None,
) -> dict[str, Any]:
    """Construct an 'add' record associating a name with a goal sha256."""
    if not isinstance(name, str) or not is_valid_name(name):
        raise ReefError("reef.bad-name", f"invalid goal name: {name!r}")
    return _validate_built_record(
        {
            "kind": "add",
            "version": RECORD_VERSION,
            "name": name,
            "goal": goal,
            "source": source_basename,
            "time_ms": now_ms() if time_ms is None else time_ms,
        },
        "add",
    )


def make_retire_record(
    name: str,
    goal: str,
    *,
    reason: str | None = None,
    time_ms: int | None = None,
) -> dict[str, Any]:
    """Construct a 'retire' record marking a name->goal binding as retired."""
    if not isinstance(name, str) or not is_valid_name(name):
        raise ReefError("reef.bad-name", f"invalid goal name: {name!r}")
    return _validate_built_record(
        {
            "kind": "retire",
            "version": RECORD_VERSION,
            "name": name,
            "goal": goal,
            "reason": reason,
            "time_ms": now_ms() if time_ms is None else time_ms,
        },
        "retire",
    )


def make_derivation_record(
    goal: str,
    relation: str,
    support: str,
    producer: dict[str, Any],
    subgoals: list[dict[str, Any]],
    *,
    notes: str | None = None,
    outputs: dict[str, str] | None = None,
    calls: Sequence[Mapping[str, Any]] | None = None,
    discharges: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Construct a 'derivation' record (without timestamps)."""
    if not isinstance(support, str) or support not in KNOWN_SUPPORTS:
        raise ReefError("reef.bad-derivation", f"invalid derivation support: {support!r}")
    norm_subs: Any = (
        [
            {
                "role": sg.get("role"),
                "goal": sg.get("goal"),
                "fields": dict(sg["fields"])
                if isinstance(sg.get("fields"), dict)
                else sg.get("fields", {}),
            }
            if isinstance(sg, dict)
            else sg
            for sg in subgoals
        ]
        if isinstance(subgoals, list)
        else subgoals
    )
    rec: dict[str, Any] = {
        "kind": "derivation",
        "version": RECORD_VERSION,
        "goal": goal,
        "relation": relation,
        "support": support,
        "notes": notes,
        "producer": producer,
        "subgoals": norm_subs,
        "outputs": _normalize_outputs(outputs),
    }
    if calls is not None:
        if isinstance(calls, Sequence) and not isinstance(calls, (str, bytes)):
            rec["calls"] = [
                {
                    "argv": list(c["argv"])
                    if isinstance(c.get("argv"), Sequence)
                    and not isinstance(c.get("argv"), (str, bytes))
                    else c.get("argv"),
                    "exit": c.get("exit"),
                    "stdout": c.get("stdout"),
                    "stderr": c.get("stderr"),
                }
                if isinstance(c, Mapping)
                else c
                for c in calls
            ]
        else:
            rec["calls"] = calls
    if discharges:
        rec["discharges"] = sorted(set(discharges))
    return _validate_built_record(rec, "derivation")


def make_record(
    goal: str,
    reading: str,
    producer: dict[str, Any],
    *,
    under: Sequence[str] = (),
    reason: str | None = None,
    details: dict[str, Any] | None = None,
    outputs: dict[str, str] | None = None,
    host: str = "unlabeled",
    start_ms: int | None = None,
    wall_ms: int = 0,
    origin: str = "record",
) -> dict[str, Any]:
    """Construct a 'record' claim about a single goal."""
    if not isinstance(reading, str) or reading not in KNOWN_READINGS:
        raise ReefError("reef.bad-record", f"invalid reading: {reading!r}")
    if not isinstance(origin, str) or origin not in KNOWN_ORIGINS:
        raise ReefError("reef.bad-record", f"invalid record origin: {origin!r}")
    norm_under: Any = sorted(set(under)) if all(isinstance(u, str) for u in under) else list(under)
    return _validate_built_record(
        {
            "kind": "record",
            "version": RECORD_VERSION,
            "goal": goal,
            "reading": reading,
            "under": norm_under,
            "reason": reason,
            "producer": producer,
            "details": {}
            if details is None
            else (dict(details) if isinstance(details, dict) else details),
            "outputs": _normalize_outputs(outputs),
            "host": host,
            "start_ms": now_ms() if start_ms is None else start_ms,
            "wall_ms": wall_ms,
            "origin": origin,
        },
        "record",
    )


def _validate_producer(producer: Any, findings: list[Finding]) -> None:
    if not isinstance(producer, dict):
        findings.append(Finding("error", "reef.bad-record", "producer must be an object"))
        return
    ptype = producer.get("type")
    if not isinstance(ptype, str) or ptype not in KNOWN_PRODUCER_TYPES:
        findings.append(Finding("error", "reef.bad-record", f"invalid producer.type: {ptype!r}"))
        return
    if ptype == "tool":
        name = producer.get("name")
        argv = producer.get("argv")
        tool = producer.get("tool")
        if not isinstance(name, str) or not name:
            findings.append(
                Finding("error", "reef.bad-record", "producer.name must be a non-empty string")
            )
        if not isinstance(argv, list) or not all(isinstance(arg, str) for arg in argv):
            findings.append(
                Finding("error", "reef.bad-record", "producer.argv must be a list of strings")
            )
        if not isinstance(tool, dict):
            findings.append(Finding("error", "reef.bad-record", "producer.tool must be an object"))
        else:
            if not isinstance(tool.get("name"), str) or not tool["name"]:
                findings.append(
                    Finding(
                        "error",
                        "reef.bad-record",
                        "producer.tool.name must be a non-empty string",
                    )
                )
            if not isinstance(tool.get("version"), str):
                findings.append(
                    Finding("error", "reef.bad-record", "producer.tool.version must be a string")
                )
            if not isinstance(tool.get("sha256"), str) or not is_full_sha(tool["sha256"]):
                findings.append(
                    Finding(
                        "error",
                        "reef.bad-record",
                        "producer.tool.sha256 must be a full sha256",
                    )
                )
    elif ptype == "manual":
        if not isinstance(producer.get("who"), str) or not producer["who"]:
            findings.append(
                Finding("error", "reef.bad-record", "producer.who must be a non-empty string")
            )
        if not isinstance(producer.get("note"), str):
            findings.append(Finding("error", "reef.bad-record", "producer.note must be a string"))
    elif ptype == "trusted" and (
        not isinstance(producer.get("reason"), str) or not producer["reason"]
    ):
        findings.append(
            Finding("error", "reef.bad-record", "producer.reason must be a non-empty string")
        )


def _validate_outputs_field(obj: dict[str, Any], findings: list[Finding], prefix: str) -> None:
    if "outputs" not in obj:
        findings.append(Finding("error", "reef.bad-record", f"{prefix}.outputs is required"))
        return
    outputs = obj["outputs"]
    if not isinstance(outputs, dict):
        findings.append(Finding("error", "reef.bad-record", f"{prefix}.outputs must be an object"))
        return
    for role, sha in outputs.items():
        if not isinstance(role, str) or not role or not role.isascii():
            findings.append(
                Finding("error", "reef.bad-record", f"{prefix}.outputs has invalid role {role!r}")
            )
        if not isinstance(sha, str) or not is_full_sha(sha):
            findings.append(
                Finding(
                    "error",
                    "reef.bad-record",
                    f"{prefix}.outputs[{role!r}] must be a full sha256",
                )
            )


def _validate_add(obj: dict[str, Any], findings: list[Finding]) -> None:
    name = obj.get("name")
    if not isinstance(name, str) or not is_valid_name(name):
        findings.append(Finding("error", "reef.bad-record", f"add.name is invalid: {name!r}"))
    goal = obj.get("goal")
    if not isinstance(goal, str) or not is_full_sha(goal):
        findings.append(Finding("error", "reef.bad-record", "add.goal must be a full sha256"))
    source = obj.get("source")
    if not isinstance(source, str) or not source or "/" in source or "\\" in source:
        findings.append(
            Finding("error", "reef.bad-record", "add.source must be a non-empty basename")
        )
    time_ms = obj.get("time_ms")
    if not is_int64(time_ms) or time_ms < 0:
        findings.append(
            Finding("error", "reef.bad-record", "add.time_ms must be a non-negative 64-bit integer")
        )


def _validate_retire(obj: dict[str, Any], findings: list[Finding]) -> None:
    name = obj.get("name")
    if not isinstance(name, str) or not is_valid_name(name):
        findings.append(Finding("error", "reef.bad-record", f"retire.name is invalid: {name!r}"))
    goal = obj.get("goal")
    if not isinstance(goal, str) or not is_full_sha(goal):
        findings.append(Finding("error", "reef.bad-record", "retire.goal must be a full sha256"))
    if "reason" not in obj or (obj["reason"] is not None and not isinstance(obj["reason"], str)):
        findings.append(
            Finding("error", "reef.bad-record", "retire.reason must be a string or null")
        )
    time_ms = obj.get("time_ms")
    if not is_int64(time_ms) or time_ms < 0:
        findings.append(
            Finding(
                "error", "reef.bad-record", "retire.time_ms must be a non-negative 64-bit integer"
            )
        )


def _validate_derivation_calls(calls: Any, findings: list[Finding]) -> None:
    if not isinstance(calls, list) or not calls:
        findings.append(
            Finding(
                "error",
                "reef.bad-derivation",
                "derivation.calls must be a non-empty list",
            )
        )
        return
    for idx, call in enumerate(calls):
        if not isinstance(call, dict):
            findings.append(
                Finding(
                    "error",
                    "reef.bad-derivation",
                    f"derivation.calls[{idx}] must be an object",
                )
            )
            continue
        argv = call.get("argv")
        if not isinstance(argv, list) or not argv or not all(isinstance(arg, str) for arg in argv):
            findings.append(
                Finding(
                    "error",
                    "reef.bad-derivation",
                    f"derivation.calls[{idx}].argv must be a non-empty list of strings",
                )
            )
        if not is_int64(call.get("exit")):
            findings.append(
                Finding(
                    "error",
                    "reef.bad-derivation",
                    f"derivation.calls[{idx}].exit must be a 64-bit integer",
                )
            )
        stdout_sha = call.get("stdout")
        if not isinstance(stdout_sha, str) or not is_full_sha(stdout_sha):
            findings.append(
                Finding(
                    "error",
                    "reef.bad-derivation",
                    f"derivation.calls[{idx}].stdout must be a full sha256",
                )
            )
        stderr_sha = call.get("stderr")
        if not isinstance(stderr_sha, str) or not is_full_sha(stderr_sha):
            findings.append(
                Finding(
                    "error",
                    "reef.bad-derivation",
                    f"derivation.calls[{idx}].stderr must be a full sha256",
                )
            )


def _validate_derivation(obj: dict[str, Any], findings: list[Finding]) -> None:
    goal = obj.get("goal")
    if not isinstance(goal, str) or not is_full_sha(goal):
        findings.append(
            Finding("error", "reef.bad-record", "derivation.goal must be a full sha256")
        )
    relation = obj.get("relation")
    if not isinstance(relation, str) or not relation:
        findings.append(
            Finding("error", "reef.bad-record", "derivation.relation must be a non-empty string")
        )
    support = obj.get("support")
    if not isinstance(support, str) or not support:
        findings.append(
            Finding(
                "error",
                "reef.bad-derivation",
                "derivation.support must be a non-empty string",
            )
        )
    elif support not in KNOWN_SUPPORTS:
        findings.append(
            Finding(
                "warning",
                "reef.unknown-record",
                f"unknown derivation support: {support!r}",
            )
        )
    if "notes" not in obj or (obj["notes"] is not None and not isinstance(obj["notes"], str)):
        findings.append(
            Finding("error", "reef.bad-record", "derivation.notes must be a string or null")
        )
    if "origin" in obj:
        origin = obj["origin"]
        if not isinstance(origin, str) or origin not in KNOWN_ORIGINS:
            findings.append(
                Finding("error", "reef.bad-record", f"invalid record.origin: {origin!r}")
            )
    _validate_producer(obj.get("producer"), findings)
    subgoals = obj.get("subgoals")
    if not isinstance(subgoals, list) or not subgoals:
        findings.append(
            Finding(
                "error",
                "reef.bad-derivation",
                "derivation.subgoals must be a non-empty list",
            )
        )
    else:
        for idx, sub in enumerate(subgoals):
            if not isinstance(sub, dict):
                findings.append(
                    Finding(
                        "error",
                        "reef.bad-derivation",
                        f"derivation.subgoals[{idx}] must be an object",
                    )
                )
                continue
            role = sub.get("role")
            sub_goal = sub.get("goal")
            if not isinstance(role, str) or not role:
                findings.append(
                    Finding(
                        "error",
                        "reef.bad-derivation",
                        f"derivation.subgoals[{idx}].role must be a non-empty string",
                    )
                )
            if not isinstance(sub_goal, str) or not is_full_sha(sub_goal):
                findings.append(
                    Finding(
                        "error",
                        "reef.bad-derivation",
                        f"derivation.subgoals[{idx}].goal must be a full sha256",
                    )
                )
            if "fields" not in sub or not isinstance(sub["fields"], dict):
                findings.append(
                    Finding(
                        "error",
                        "reef.bad-derivation",
                        f"derivation.subgoals[{idx}].fields must be an object",
                    )
                )
    if "calls" in obj:
        _validate_derivation_calls(obj["calls"], findings)
    if "discharges" in obj:
        labels = obj["discharges"]
        if (
            not isinstance(labels, list)
            or not labels
            or not all(isinstance(x, str) and x for x in labels)
            or labels != sorted(set(labels))
        ):
            findings.append(
                Finding(
                    "error",
                    "reef.bad-derivation",
                    "derivation.discharges must be a non-empty sorted list of distinct "
                    "non-empty strings",
                )
            )
    _validate_outputs_field(obj, findings, "derivation")


def _validate_claim_record(obj: dict[str, Any], findings: list[Finding]) -> None:
    goal = obj.get("goal")
    if not isinstance(goal, str) or not is_full_sha(goal):
        findings.append(Finding("error", "reef.bad-record", "record.goal must be a full sha256"))
    reading = obj.get("reading")
    if not isinstance(reading, str) or not reading:
        findings.append(
            Finding("error", "reef.bad-record", "record.reading must be a non-empty string")
        )
    elif reading not in KNOWN_READINGS:
        findings.append(
            Finding("warning", "reef.unknown-record", f"unknown record reading: {reading!r}")
        )
    under = obj.get("under")
    if not isinstance(under, list) or not all(isinstance(u, str) and u for u in under):
        findings.append(
            Finding("error", "reef.bad-record", "record.under must be a list of non-empty strings")
        )
    if "reason" not in obj:
        findings.append(Finding("error", "reef.bad-record", "record.reason is required"))
    else:
        reason = obj["reason"]
        if reading == "none":
            if not isinstance(reason, str) or not reason:
                findings.append(
                    Finding(
                        "error",
                        "reef.bad-record",
                        "record.reason must be a non-empty string when reading=none",
                    )
                )
        elif isinstance(reading, str) and reading in KNOWN_READINGS:
            if reason is not None:
                findings.append(
                    Finding(
                        "error",
                        "reef.bad-record",
                        "record.reason must be null unless reading=none",
                    )
                )
        elif reason is not None and not isinstance(reason, str):
            findings.append(
                Finding("error", "reef.bad-record", "record.reason must be a string or null")
            )
    if "origin" in obj:
        origin = obj["origin"]
        if not isinstance(origin, str) or origin not in KNOWN_ORIGINS:
            findings.append(
                Finding("error", "reef.bad-record", f"invalid record.origin: {origin!r}")
            )
    _validate_producer(obj.get("producer"), findings)
    if "details" not in obj or not isinstance(obj["details"], dict):
        findings.append(Finding("error", "reef.bad-record", "record.details must be an object"))
    _validate_outputs_field(obj, findings, "record")
    host = obj.get("host")
    if not isinstance(host, str) or not host:
        findings.append(
            Finding("error", "reef.bad-record", "record.host must be a non-empty string")
        )
    start_ms = obj.get("start_ms")
    if not is_int64(start_ms) or start_ms < 0:
        findings.append(
            Finding(
                "error",
                "reef.bad-record",
                "record.start_ms must be a non-negative 64-bit integer",
            )
        )
    wall_ms = obj.get("wall_ms")
    if not is_int64(wall_ms) or wall_ms < 0:
        findings.append(
            Finding(
                "error",
                "reef.bad-record",
                "record.wall_ms must be a non-negative 64-bit integer",
            )
        )


def validate_record(obj: Any, expected_kind: str | None = None) -> tuple[bool, list[Finding]]:
    """Validate a parsed JSON record.

    Returns (is_known_usable, findings). Unknown extra keys on known v1 records
    are ignored. Unknown kind, version, reading, or support produce a
    reef.unknown-record warning and mark is_known_usable as False.
    """
    if not isinstance(obj, dict):
        return False, [Finding("error", "reef.bad-record", "record must be a JSON object")]

    kind = obj.get("kind")
    if not isinstance(kind, str) or not kind:
        return False, [
            Finding("error", "reef.bad-record", "record.kind must be a non-empty string")
        ]
    if kind not in KNOWN_KINDS:
        return False, [Finding("warning", "reef.unknown-record", f"unknown record kind: {kind!r}")]

    version = obj.get("version")
    if not is_int64(version):
        return False, [Finding("error", "reef.bad-record", "record.version must be an integer")]

    if expected_kind is not None and kind != expected_kind:
        return False, [
            Finding(
                "error",
                "reef.bad-marker",
                f"expected {expected_kind!r} record, got {kind!r}",
            )
        ]

    if version != RECORD_VERSION:
        return False, [
            Finding("warning", "reef.unknown-record", f"unknown record version: {version}")
        ]

    findings: list[Finding] = []
    try:
        validate_canonical_value(obj)
    except ReefError as exc:
        findings.append(Finding("error", exc.kind, exc.message, exc.notes))

    if kind == "add":
        _validate_add(obj, findings)
    elif kind == "retire":
        _validate_retire(obj, findings)
    elif kind == "derivation":
        _validate_derivation(obj, findings)
    elif kind == "record":
        _validate_claim_record(obj, findings)

    usable = not findings
    return usable, findings
