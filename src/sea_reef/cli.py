"""Command-line interface for sea-reef."""

from __future__ import annotations

import argparse
import contextlib
import json
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn, TextIO

if TYPE_CHECKING:
    from _typeshed import SupportsWrite

from sea_reef import __version__
from sea_reef.agent_guide import get_agent_guide
from sea_reef.canonical import encode_canonical_json, is_full_sha, is_int64
from sea_reef.errors import Finding, ReefError, dedup_findings
from sea_reef.evaluator import (
    EvalNode,
    EvalStatus,
    RestsOn,
    evaluate_store,
)
from sea_reef.output import (
    Emitter,
    OutputFormat,
    encode_label_segment,
    escape_json_line,
    escape_text_value,
    extract_format_from_argv,
    format_text_list,
    format_text_scalar,
    format_utc_ms,
    join_label,
)
from sea_reef.producers import AbortEmitError, InterruptGuard, RunInterrupted, get_run_producer
from sea_reef.records import (
    STORE_FORMAT,
    STORE_VERSION,
    make_manual_producer,
    make_tool_producer,
    make_trusted_producer,
)
from sea_reef.runner import RunBatchResult, SplitResult, run_producer_on_goals, split_goal
from sea_reef.store import GoalGraph, Store, SubgoalInput, TreeDerivation, TreeNode

_SUBCOMMANDS = frozenset(
    {
        "init",
        "add",
        "retire",
        "derive",
        "record",
        "run",
        "split",
        "show",
        "path",
        "tree",
        "leaves",
        "runs",
        "export",
        "import",
        "lint",
        "eval",
    }
)


class _ParserExit(Exception):
    """Internal exception raised when argparse exits cleanly (e.g., --help/--version)."""

    def __init__(
        self,
        status: int,
        message: str | None = None,
        *,
        kind: str = "help",
        prog: str = "sea-reef",
    ) -> None:
        super().__init__(message or "")
        self.status = status
        self.message = message
        self.kind = kind
        self.prog = prog


class _VersionAction(argparse.Action):
    """Argparse action raising _ParserExit so --version honors --format=jsonl."""

    def __init__(
        self,
        option_strings: Sequence[str],
        dest: str = argparse.SUPPRESS,
        default: str = argparse.SUPPRESS,
        help: str = "show program's version number and exit",
    ) -> None:
        super().__init__(
            option_strings=option_strings,
            dest=dest,
            default=default,
            nargs=0,
            help=help,
        )

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        raise _ParserExit(
            0,
            message=f"sea-reef {__version__}",
            kind="version",
            prog=parser.prog,
        )


def _require_valid_utf8(value: str, label: str) -> str:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ReefError("reef.usage", f"{label} is not valid UTF-8") from exc
    return value


class ReefArgumentParser(argparse.ArgumentParser):
    """ArgumentParser that raises ReefError('reef.usage', ...) instead of sys.exit(2)."""

    def __init__(
        self,
        *args: Any,
        stdout: TextIO | None = None,
        stderr: TextIO | None = None,
        **kwargs: Any,
    ) -> None:
        self._stdout = stdout
        self._stderr = stderr
        kwargs.setdefault("allow_abbrev", False)
        super().__init__(*args, **kwargs)

    def print_help(self, file: SupportsWrite[str] | None = None) -> None:
        raise _ParserExit(
            0,
            message=self.format_help().rstrip("\n"),
            kind="help",
            prog=self.prog,
        )

    def _print_message(self, message: str, file: SupportsWrite[str] | None = None) -> None:
        if not message:
            return
        if file is None or file is sys.stdout:
            target: SupportsWrite[str] = sys.stdout if self._stdout is None else self._stdout
        elif file is sys.stderr:
            target = sys.stderr if self._stderr is None else self._stderr
        else:
            target = file
        target.write(message)

    def exit(self, status: int = 0, message: str | None = None) -> NoReturn:
        if status == 0:
            raise _ParserExit(0, message)
        raise ReefError("reef.usage", (message or "invalid usage").strip())

    def error(self, message: str) -> NoReturn:
        raise ReefError("reef.usage", message)


def _add_common_options(parser: ReefArgumentParser) -> None:
    parser.add_argument(
        "--format",
        choices=("text", "jsonl"),
        default=argparse.SUPPRESS,
        help="output format (text or jsonl)",
    )
    parser.add_argument(
        "--agent",
        action="store_true",
        default=False,
        help="print terse agent guide for this command and exit",
    )


def _add_producer_options(parser: ReefArgumentParser) -> None:
    parser.add_argument("--manual", default=None, metavar="WHO", help="manual producer author")
    parser.add_argument("--note", default=None, metavar="TEXT", help="manual producer note")
    parser.add_argument("--trusted", default=None, metavar="REASON", help="trusted producer reason")
    parser.add_argument("--tool", default=None, metavar="NAME", help="tool producer name")
    parser.add_argument(
        "--producer-name",
        default=None,
        metavar="NAME",
        help="producer name override (requires --tool)",
    )
    parser.add_argument("--tool-version", default=None, metavar="VERSION", help="tool version")
    parser.add_argument(
        "--tool-sha256",
        default=None,
        metavar="SHA256",
        help='tool binary sha256 (compute with: sha256sum "$(command -v <tool>)")',
    )
    parser.add_argument(
        "--argv-file",
        default=None,
        metavar="FILE",
        help="JSON file containing tool argv list",
    )


def _load_json_file(path: Path, label: str) -> Any:
    if path.is_symlink() or not path.is_file():
        raise ReefError("reef.missing-file", f"{label} file not found: {path.name}")
    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ReefError("reef.io-error", f"cannot read {label} file {path.name}: {exc}") from exc
    except UnicodeDecodeError as exc:
        raise ReefError("reef.usage", f"invalid UTF-8 in {label} file: {path.name}") from exc
    try:
        return json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise ReefError("reef.usage", f"invalid JSON in {label} file: {path.name}") from exc
    except (ValueError, RecursionError) as exc:
        raise ReefError("reef.bad-record", f"unparseable value in {label} file: {exc}") from exc


def _load_argv_file(path: Path) -> list[str]:
    data = _load_json_file(path, "argv")
    if not isinstance(data, list) or not all(isinstance(item, str) for item in data):
        raise ReefError("reef.usage", "argv file must contain a JSON array of strings")
    return data


def _load_details_file(path: Path) -> dict[str, Any]:
    data = _load_json_file(path, "details")
    if not isinstance(data, dict):
        raise ReefError("reef.usage", "details file must contain a JSON object")
    return data


def _build_producer(ns: argparse.Namespace) -> dict[str, Any]:
    has_manual = ns.manual is not None or ns.note is not None
    has_trusted = ns.trusted is not None
    has_tool = any(
        val is not None
        for val in (ns.tool, ns.producer_name, ns.tool_version, ns.tool_sha256, ns.argv_file)
    )
    modes = int(has_manual) + int(has_trusted) + int(has_tool)
    if modes == 0:
        raise ReefError(
            "reef.usage",
            "must specify a producer (--manual/--note, --trusted, or --tool/...)",
        )
    if modes > 1:
        raise ReefError(
            "reef.usage",
            "conflicting producer options; choose one of --manual, --trusted, or --tool",
        )
    if has_manual:
        if ns.manual is None or ns.note is None:
            raise ReefError("reef.usage", "--manual and --note must be provided together")
        manual = _require_valid_utf8(ns.manual, "--manual")
        note = _require_valid_utf8(ns.note, "--note")
        if not manual:
            raise ReefError("reef.usage", "--manual must be a non-empty string")
        return make_manual_producer(manual, note)
    if has_trusted:
        trusted = _require_valid_utf8(ns.trusted, "--trusted")
        if not trusted:
            raise ReefError("reef.usage", "--trusted reason must be a non-empty string")
        return make_trusted_producer(trusted)

    missing = [
        flag
        for flag, val in (
            ("--tool", ns.tool),
            ("--tool-version", ns.tool_version),
            ("--tool-sha256", ns.tool_sha256),
            ("--argv-file", ns.argv_file),
        )
        if val is None
    ]
    tool_hint = ns.tool if isinstance(ns.tool, str) and ns.tool else "<tool>"
    sha_note = (f'compute with: sha256sum "$(command -v {tool_hint})"',)
    if missing:
        raise ReefError(
            "reef.usage",
            f"incomplete --tool producer; missing: {', '.join(missing)}",
            notes=sha_note if "--tool-sha256" in missing else (),
        )
    tool_name = _require_valid_utf8(ns.tool, "--tool")
    tool_version = _require_valid_utf8(ns.tool_version, "--tool-version")
    tool_sha256 = _require_valid_utf8(ns.tool_sha256, "--tool-sha256")
    argv_file = _require_valid_utf8(ns.argv_file, "--argv-file")
    if not tool_name:
        raise ReefError("reef.usage", "--tool must be a non-empty string")
    if ns.producer_name is not None:
        _require_valid_utf8(ns.producer_name, "--producer-name")
        if not ns.producer_name:
            raise ReefError("reef.usage", "--producer-name must be a non-empty string")
    if not is_full_sha(tool_sha256):
        raise ReefError(
            "reef.usage",
            "--tool-sha256 must be a 64-char lowercase hex sha256",
            notes=sha_note,
        )
    argv = _load_argv_file(Path(argv_file))
    producer_name = ns.producer_name if ns.producer_name is not None else tool_name
    return make_tool_producer(
        name=producer_name,
        argv=argv,
        tool_name=tool_name,
        tool_version=tool_version,
        tool_sha256=tool_sha256,
    )


def _parse_role_file_pairs(
    items: Sequence[str],
    *,
    allow_duplicate_roles: bool,
) -> list[tuple[str, Path]]:
    pairs: list[tuple[str, Path]] = []
    seen_roles: set[str] = set()
    for item in items:
        _require_valid_utf8(item, "file argument")
        if "=" not in item:
            raise ReefError("reef.usage", f"expected <role>=<file>, got {item!r}")
        role, path_str = item.split("=", 1)
        if not role:
            raise ReefError("reef.usage", f"empty role in {item!r}")
        if not role.isascii():
            raise ReefError("reef.usage", f"role must be ASCII: {role!r}")
        if not path_str:
            raise ReefError("reef.usage", f"empty file path for role {role!r}")
        if not allow_duplicate_roles and role in seen_roles:
            raise ReefError("reef.usage", f"duplicate output role: {role!r}")
        path = Path(path_str)
        if path.is_symlink() or not path.is_file():
            raise ReefError("reef.usage", f"file not found for role {role!r}: {path.name}")
        seen_roles.add(role)
        pairs.append((role, path))
    return pairs


def _parse_under_args(values: Sequence[str]) -> list[str]:
    items: list[str] = []
    for raw in values:
        _require_valid_utf8(raw, "--under")
        for part in raw.split(","):
            if not part:
                raise ReefError("reef.usage", f"empty entry in --under: {raw!r}")
            items.append(part)
    return items


def _format_producer_brief(producer: dict[str, Any]) -> str:
    ptype = producer.get("type")
    if ptype == "tool":
        return f"tool:{producer.get('name', '?')}"
    if ptype == "manual":
        return f"manual:{producer.get('who', '?')}"
    if ptype == "trusted":
        return "trusted"
    return str(ptype)


def _tool_differs_from_producer(producer: dict[str, Any]) -> str | None:
    if producer.get("type") != "tool":
        return None
    tool_obj = producer.get("tool")
    if not isinstance(tool_obj, dict):
        return None
    tool_name = tool_obj.get("name")
    prod_name = producer.get("name")
    if isinstance(tool_name, str) and tool_name != prod_name:
        return tool_name
    return None


def _format_producer_tokens(producer: dict[str, Any]) -> str:
    tokens = f"producer={format_text_scalar(_format_producer_brief(producer))}"
    diff_tool = _tool_differs_from_producer(producer)
    if diff_tool is not None:
        tokens += f" tool={format_text_scalar(diff_tool)}"
    return tokens


def _format_tool_argv_tokens(producer: dict[str, Any]) -> str:
    if producer.get("type") != "tool":
        return ""
    argv = producer.get("argv", ())
    if not isinstance(argv, list):
        return ""
    return f" argv={format_text_list([str(a) for a in argv])}"


def _record_origin(data: dict[str, Any]) -> str:
    return str(data.get("origin", "record"))


def _build_parsers(
    stdout: TextIO | None,
    stderr: TextIO | None,
) -> tuple[ReefArgumentParser, ReefArgumentParser, dict[str, ReefArgumentParser]]:
    def make_parser(*args: Any, **kwargs: Any) -> ReefArgumentParser:
        return ReefArgumentParser(*args, stdout=stdout, stderr=stderr, **kwargs)

    top_flags = make_parser(prog="sea-reef", add_help=False)
    top_flags.add_argument("--format", choices=("text", "jsonl"), default=argparse.SUPPRESS)
    top_flags.add_argument("--version", action=_VersionAction)

    top = make_parser(
        prog="sea-reef",
        description=(
            "sea-reef cannot certify a proof. It is tool-agnostic: it records "
            "the trail -- how each artifact was produced, what each "
            "decomposition was for, and what each producer claimed -- and "
            "checks the store's structural form. Today, an agent or person "
            "reads the stored facts (`show`, `tree`, `export`) and decides "
            "what the reef shows; `eval` is an untrusted best-effort "
            "convenience that follows declared edges and producer readings "
            "on a reef you built and trust, never a verdict."
        ),
    )
    top.add_argument(
        "--format",
        choices=("text", "jsonl"),
        default=argparse.SUPPRESS,
        help="output format (text or jsonl)",
    )
    top.add_argument(
        "--agent",
        nargs="?",
        const="__TOP__",
        default=None,
        metavar="TOPIC",
        help="print terse agent guide (optional topic or 'all') and exit",
    )
    top.add_argument("--version", action=_VersionAction)

    sub = top.add_subparsers(dest="command", required=True)
    subparsers: dict[str, ReefArgumentParser] = {}

    def register(name: str, help_text: str) -> ReefArgumentParser:
        # Register on top parser for --help output, and build a standalone
        # subparser (without add_subparsers) so parse_intermixed_args works cleanly.
        p_help = sub.add_parser(name, help=help_text, allow_abbrev=False)
        p_exec = make_parser(prog=f"sea-reef {name}", description=help_text)
        _add_common_options(p_help)
        _add_common_options(p_exec)
        subparsers[name] = p_exec
        return p_exec

    def add_both(
        p_exec: ReefArgumentParser,
        p_help: argparse.ArgumentParser,
        *args: Any,
        **kwargs: Any,
    ) -> None:
        p_exec.add_argument(*args, **kwargs)
        p_help.add_argument(*args, **kwargs)

    # init
    p_init = register("init", "initialize or open a sea-reef store")
    add_both(p_init, sub.choices["init"], "dir", help="store directory path")

    # add
    p_add = register("add", "add a goal artifact to the store")
    add_both(p_add, sub.choices["add"], "store", help="store directory")
    add_both(p_add, sub.choices["add"], "file", help="input artifact file")
    add_both(p_add, sub.choices["add"], "--name", default=None, help="goal name (default: stem)")

    # retire
    p_retire = register("retire", "retire an active name binding in the store")
    add_both(p_retire, sub.choices["retire"], "store", help="store directory")
    add_both(p_retire, sub.choices["retire"], "name", help="goal name to retire")
    add_both(
        p_retire,
        sub.choices["retire"],
        "goal",
        nargs="?",
        default=None,
        help="optional goal reference when name has multiple active bindings",
    )
    add_both(
        p_retire,
        sub.choices["retire"],
        "--reason",
        default=None,
        help="optional retirement note",
    )

    # derive
    p_derive = register("derive", "record a derivation linking a goal to subgoals")
    for p in (p_derive, sub.choices["derive"]):
        p.add_argument("store", help="store directory")
        p.add_argument("goal", help="parent goal reference (name, sha, or prefix)")
        p.add_argument("--relation", required=True, help="derivation relation tag")
        p.add_argument(
            "--support",
            required=True,
            choices=("proves", "refutes", "exact", "context"),
            help="declared support relation",
        )
        p.add_argument("--notes", default=None, help="optional derivation notes")
        p.add_argument(
            "--discharges",
            action="append",
            default=[],
            metavar="LABEL",
            help="an `under` assumption the subgoals account for together (repeatable)",
        )
        p.add_argument(
            "--output",
            action="append",
            default=[],
            metavar="ROLE=FILE",
            help="auxiliary output artifact (repeatable)",
        )
        p.add_argument("subgoals", nargs="+", metavar="ROLE=FILE", help="subgoal role=file pairs")
    _add_producer_options(p_derive)
    _add_producer_options(sub.choices["derive"])

    # record
    p_record = register("record", "store a claim record about a goal")
    for p in (p_record, sub.choices["record"]):
        p.add_argument("store", help="store directory")
        p.add_argument("goal", help="goal reference (name, sha, or prefix)")
        p.add_argument(
            "--reading",
            required=True,
            choices=("claim-holds", "claim-fails", "evidence", "none"),
            help="producer reading of the facts",
        )
        p.add_argument(
            "--under",
            action="append",
            default=[],
            metavar="NAME,...",
            help="named assumptions (comma-separated, repeatable)",
        )
        p.add_argument("--reason", default=None, help="reason (required iff --reading=none)")
        p.add_argument("--details", default=None, metavar="JSON_FILE", help="JSON details file")
        p.add_argument(
            "--output",
            action="append",
            default=[],
            metavar="ROLE=FILE",
            help="output artifact (repeatable)",
        )
        p.add_argument("--host-label", default="unlabeled", help="host label (default: unlabeled)")
        p.add_argument("--wall-ms", type=int, default=0, help="elapsed milliseconds (default: 0)")
    _add_producer_options(p_record)
    _add_producer_options(sub.choices["record"])

    # run
    p_run = register("run", "run a built-in producer on goals")
    for p in (p_run, sub.choices["run"]):
        p.add_argument("store", help="store directory")
        p.add_argument(
            "goals",
            nargs="*",
            metavar="GOAL",
            help="goal references or root goals with --leaves",
        )
        p.add_argument(
            "--producer",
            required=True,
            metavar="PRODUCER",
            help="built-in producer name",
        )
        p.add_argument(
            "--leaves",
            action="store_true",
            default=False,
            help="expand goal args (or whole store) to reachable leaf goals",
        )
        p.add_argument(
            "--open",
            action="store_true",
            default=False,
            help="with --leaves, select only leaves without claim-holds or claim-fails",
        )
        p.add_argument(
            "--unrecorded",
            action="store_true",
            default=False,
            help="with --leaves, select only leaves with no claim record at all",
        )
        p.add_argument(
            "--jobs",
            type=int,
            default=1,
            metavar="N",
            help="number of parallel workers (default: 1)",
        )
        p.add_argument(
            "--host-label",
            default="unlabeled",
            metavar="LABEL",
            help="host label (default: unlabeled)",
        )
        p.add_argument(
            "--rerun",
            action="store_true",
            default=False,
            help="force execution even if a matching record exists",
        )

    # split
    p_split = register("split", "run a built-in split producer on a goal")
    for p in (p_split, sub.choices["split"]):
        p.add_argument("store", help="store directory")
        p.add_argument("goal", help="goal reference")
        p.add_argument(
            "--producer",
            required=True,
            metavar="PRODUCER",
            help="built-in split producer name",
        )
        p.add_argument(
            "--rerun",
            action="store_true",
            default=False,
            help="force splitting even if a matching derivation exists",
        )

    # show
    p_show = register("show", "inspect an object, goal, derivation, or record")
    add_both(p_show, sub.choices["show"], "store", help="store directory")
    add_both(p_show, sub.choices["show"], "ref", help="name, full sha256, or >=8-hex prefix")

    # path
    p_path = register("path", "print the object file path for a reference")
    add_both(p_path, sub.choices["path"], "store", help="store directory")
    add_both(p_path, sub.choices["path"], "ref", help="name, full sha256, or >=8-hex prefix")

    # tree
    p_tree = register("tree", "display goal, derivation, and record trees")
    add_both(p_tree, sub.choices["tree"], "store", help="store directory")
    add_both(
        p_tree, sub.choices["tree"], "goal", nargs="?", default=None, help="optional root goal"
    )

    # leaves
    p_leaves = register("leaves", "list leaf goals without derivations")
    add_both(p_leaves, sub.choices["leaves"], "store", help="store directory")
    add_both(
        p_leaves, sub.choices["leaves"], "goal", nargs="?", default=None, help="optional root goal"
    )
    add_both(
        p_leaves,
        sub.choices["leaves"],
        "--unrecorded",
        action="store_true",
        default=False,
        help="only show leaves that also have no claim record",
    )
    add_both(
        p_leaves,
        sub.choices["leaves"],
        "--open",
        action="store_true",
        default=False,
        help="only show leaves without claim-holds or claim-fails",
    )

    # runs
    p_runs = register("runs", "overview of runs per goal in time order")
    add_both(p_runs, sub.choices["runs"], "store", help="store directory")
    add_both(
        p_runs, sub.choices["runs"], "goal", nargs="?", default=None, help="optional root goal"
    )

    # export
    p_export = register("export", "stream reachable metadata as JSONL (not an input to import)")
    add_both(p_export, sub.choices["export"], "store", help="store directory")
    add_both(
        p_export, sub.choices["export"], "goal", nargs="?", default=None, help="optional root goal"
    )

    # import
    p_import = register(
        "import", "verify and union-merge objects and markers from another store directory"
    )
    add_both(p_import, sub.choices["import"], "store", help="destination store directory")
    add_both(p_import, sub.choices["import"], "other", help="source store directory")

    # lint
    p_lint = register("lint", "check structural integrity of a store")
    add_both(p_lint, sub.choices["lint"], "store", help="store directory")
    add_both(
        p_lint,
        sub.choices["lint"],
        "--check-paths",
        action="store_true",
        default=False,
        help="best-effort scan for objects containing absolute-looking local paths",
    )

    # eval
    p_eval = register("eval", "best-effort evaluation of goals in a store")
    add_both(p_eval, sub.choices["eval"], "store", help="store directory")
    add_both(
        p_eval, sub.choices["eval"], "goal", nargs="?", default=None, help="optional root goal"
    )
    add_both(
        p_eval,
        sub.choices["eval"],
        "--only",
        action="append",
        default=[],
        metavar="STATUS,...",
        help="filter displayed root trees by status (exit code still reflects all goals)",
    )

    return top, top_flags, subparsers


def _cmd_init(ns: argparse.Namespace, emitter: Emitter) -> int:
    store = Store.init(Path(_require_valid_utf8(ns.dir, "store path")))
    store_str = str(store.root)
    emitter.emit(
        "init",
        f"store: {escape_text_value(store_str)}",
        store=store_str,
        format=STORE_FORMAT,
        version=STORE_VERSION,
    )
    return 0


def _cmd_add(ns: argparse.Namespace, emitter: Emitter) -> int:
    store_path = _require_valid_utf8(ns.store, "store path")
    file_arg = _require_valid_utf8(ns.file, "file name")
    name_arg = _require_valid_utf8(ns.name, "--name") if ns.name is not None else None
    store = Store.open(Path(store_path))
    res = store.add_file(Path(file_arg), name=name_arg)
    emitter.emit_findings(res.warnings)
    created_str = "true" if res.created else "false"
    text = (
        f"name: {escape_text_value(res.name)}\n"
        f"goal: {res.goal}\n"
        f"add: {res.add_sha}\n"
        f"created: {created_str}"
    )
    emitter.emit(
        "add",
        text,
        name=res.name,
        goal=res.goal,
        add=res.add_sha,
        created=res.created,
        source=res.source,
    )
    return 0


def _cmd_retire(ns: argparse.Namespace, emitter: Emitter) -> int:
    store = Store.open(Path(_require_valid_utf8(ns.store, "store path")))
    name_arg = _require_valid_utf8(ns.name, "name")
    goal_arg = _require_valid_utf8(ns.goal, "goal") if ns.goal is not None else None
    reason_arg = _require_valid_utf8(ns.reason, "--reason") if ns.reason is not None else None
    res = store.retire_name(name_arg, goal_arg, reason=reason_arg)
    emitter.emit_findings(res.warnings)
    created_str = "true" if res.created else "false"
    lines = [
        f"name: {escape_text_value(res.name)}",
        f"goal: {res.goal}",
        f"retire: {res.retire_sha}",
        f"created: {created_str}",
    ]
    if res.reason is not None:
        lines.append(f"reason: {escape_text_value(res.reason)}")
    emitter.emit(
        "retire",
        "\n".join(lines),
        name=res.name,
        goal=res.goal,
        retire=res.retire_sha,
        created=res.created,
        reason=res.reason,
    )
    return 0


def _cmd_derive(ns: argparse.Namespace, emitter: Emitter) -> int:
    store = Store.open(Path(_require_valid_utf8(ns.store, "store path")))
    goal_arg = _require_valid_utf8(ns.goal, "goal")
    relation = _require_valid_utf8(ns.relation, "--relation")
    if not relation:
        raise ReefError("reef.usage", "--relation must be a non-empty string")
    support = _require_valid_utf8(ns.support, "--support")
    notes = _require_valid_utf8(ns.notes, "--notes") if ns.notes is not None else None
    producer = _build_producer(ns)
    sub_pairs = _parse_role_file_pairs(ns.subgoals, allow_duplicate_roles=True)
    out_pairs = _parse_role_file_pairs(ns.output, allow_duplicate_roles=False)
    subgoals = [SubgoalInput(role=role, path=path) for role, path in sub_pairs]
    outputs = dict(out_pairs)
    discharges = [_require_valid_utf8(d, "--discharges") for d in ns.discharges]
    if any(not d for d in discharges):
        raise ReefError("reef.usage", "--discharges must be a non-empty string")

    warnings: list[Finding] = []
    goal_sha = store.resolve_goal_ref(goal_arg, warnings=warnings)
    emitter.emit_findings(warnings)

    deriv_sha, sub_shas, _ = store.add_derivation(
        goal_sha,
        relation,
        support,
        producer,
        subgoals,
        notes=notes,
        outputs=outputs,
        discharges=discharges,
    )
    text = (
        f"derivation: {deriv_sha}\n"
        f"goal: {goal_sha}\n"
        f"relation: {escape_text_value(relation)}\n"
        f"support: {escape_text_value(support)}\n"
        f"subgoals: {format_text_list(sub_shas)}"
    )
    emitter.emit(
        "derivation",
        text,
        derivation=deriv_sha,
        goal=goal_sha,
        relation=relation,
        support=support,
        subgoals=sub_shas,
    )
    return 0


def _cmd_record(ns: argparse.Namespace, emitter: Emitter) -> int:
    store = Store.open(Path(_require_valid_utf8(ns.store, "store path")))
    goal_arg = _require_valid_utf8(ns.goal, "goal")
    reason = _require_valid_utf8(ns.reason, "--reason") if ns.reason is not None else None
    host_label = _require_valid_utf8(ns.host_label, "--host-label")
    details_arg = _require_valid_utf8(ns.details, "--details") if ns.details is not None else None
    producer = _build_producer(ns)
    if ns.reading == "none":
        if not reason:
            raise ReefError("reef.usage", "--reason is required when --reading=none")
    elif reason is not None:
        raise ReefError("reef.usage", "--reason is only allowed when --reading=none")

    if not host_label:
        raise ReefError("reef.usage", "--host-label must be a non-empty string")
    if not is_int64(ns.wall_ms) or ns.wall_ms < 0:
        raise ReefError("reef.usage", "--wall-ms must be a non-negative 64-bit integer")

    under = _parse_under_args(ns.under)
    details = _load_details_file(Path(details_arg)) if details_arg is not None else None
    out_pairs = _parse_role_file_pairs(ns.output, allow_duplicate_roles=False)
    outputs = dict(out_pairs)

    warnings: list[Finding] = []
    goal_sha = store.resolve_goal_ref(goal_arg, warnings=warnings)
    emitter.emit_findings(warnings)

    rec_sha = store.add_record(
        goal_sha,
        ns.reading,
        producer,
        under=under,
        reason=reason,
        details=details,
        outputs=outputs,
        host=host_label,
        wall_ms=ns.wall_ms,
        origin="record",
    )
    text = f"record: {rec_sha}\ngoal: {goal_sha}\nreading: {escape_text_value(ns.reading)}"
    emitter.emit(
        "record",
        text,
        record=rec_sha,
        goal=goal_sha,
        reading=ns.reading,
    )
    return 0


def _emit_run_batch(batch: RunBatchResult, emitter: Emitter) -> None:
    emitter.emit_findings(batch.warnings)
    for item in batch.items:
        if item.error is not None:
            continue
        assert item.record is not None
        d = item.record.data
        rec_sha = item.record.sha
        goal = str(d["goal"])
        reading = str(d["reading"])
        reason = d.get("reason")
        under = list(d.get("under", ()))
        wall_ms = int(d.get("wall_ms", 0))
        prod = d["producer"]
        producer_name = str(prod["name"])
        tool_obj = dict(prod["tool"])
        tool_name = str(tool_obj["name"])
        argv = list(prod["argv"])
        status = "skipped" if item.skipped else "recorded"
        under_str = format_text_list(under)
        producer_str = format_text_scalar(producer_name)
        tool_tok = f" tool={format_text_scalar(tool_name)}" if tool_name != producer_name else ""
        reading_str = format_text_scalar(reading)
        argv_tok = format_text_list([str(a) for a in argv])
        text = (
            f"run: {goal[:8]} record={rec_sha[:8]} "
            f"producer-reading={reading_str} "
            f"status={status} producer={producer_str}{tool_tok} "
            f"under={under_str} wall_ms={wall_ms} argv={argv_tok}"
        )
        if reason is not None:
            text += f" reason={format_text_scalar(str(reason))}"
        emitter.emit(
            "run",
            text,
            goal=goal,
            record=rec_sha,
            reading=reading,
            reason=reason,
            under=under,
            skipped=item.skipped,
            wall_ms=wall_ms,
            producer=producer_name,
            tool=tool_obj,
            argv=argv,
        )


def _flush_streams(emitter: Emitter) -> None:
    emitter.stdout.flush()
    emitter.stderr.flush()


def _emit_abort_interrupted(emitter: Emitter, label: str, exit_code: int) -> None:
    msg = f"{label} interrupted (exit {exit_code})"
    with contextlib.suppress(AbortEmitError, BrokenPipeError, OSError):
        if emitter.fmt == "text":
            emitter.diag("error", "reef.interrupted", msg, flush_stdout=False)
        else:
            # In jsonl mode stdout is the blocked stream on AbortEmitError; emit to stderr.
            print(f"Error: {escape_text_value(msg)} [reef.interrupted]", file=emitter.stderr)
            emitter.stderr.flush()


def _finish_guarded_emit(
    guard: InterruptGuard,
    emitter: Emitter,
    label: str,
    emit_fn: Callable[[], None],
    ok_exit: int,
    *,
    interrupted_exit: int | None = None,
) -> int:
    guard.begin_emit()
    diag_emitted = False
    try:
        emit_fn()
        if interrupted_exit is not None or guard.is_interrupted():
            exit_code = (
                interrupted_exit if interrupted_exit is not None else (guard.exit_code or 130)
            )
            emitter.diag("error", "reef.interrupted", f"{label} interrupted (exit {exit_code})")
            diag_emitted = True
            _flush_streams(emitter)
            return exit_code
        _flush_streams(emitter)
        return ok_exit
    except AbortEmitError as abort_exc:
        exit_code = interrupted_exit or guard.exit_code or (128 + abort_exc.signum)
        if not diag_emitted:
            _emit_abort_interrupted(emitter, label, exit_code)
        return exit_code


def _cmd_run(ns: argparse.Namespace, emitter: Emitter) -> int:
    if ns.jobs < 1:
        raise ReefError("reef.usage", "--jobs must be >= 1")
    store_path = _require_valid_utf8(ns.store, "store path")
    goals = [_require_valid_utf8(g, "goal") for g in ns.goals]
    use_leaves = bool(ns.leaves)
    want_open = bool(ns.open)
    want_unrec = bool(ns.unrecorded)
    if (want_open or want_unrec) and not use_leaves:
        raise ReefError("reef.usage", "--open and --unrecorded require --leaves")
    if want_open and want_unrec:
        raise ReefError("reef.usage", "--open and --unrecorded cannot be used together")
    if not use_leaves and not goals:
        raise ReefError("reef.usage", "at least one goal reference is required unless --leaves")
    producer_arg = _require_valid_utf8(ns.producer, "--producer")
    host_label = _require_valid_utf8(ns.host_label, "--host-label")
    tool_options: list[str] = [
        _require_valid_utf8(opt, "tool option") for opt in getattr(ns, "tool_options", [])
    ]

    with InterruptGuard() as guard:
        store = Store.open(Path(store_path))
        leaf_warnings: list[Finding] = []
        target_goals = goals
        if use_leaves:
            prod = get_run_producer(producer_arg)
            prod.plan_argv(tool_options)
            selected: list[str] = []
            seen_leaves: set[str] = set()
            roots_to_walk: Sequence[str | None] = goals if goals else (None,)
            for g_ref in roots_to_walk:
                lres = store.list_leaves(g_ref, unrecorded=want_unrec, open_only=want_open)
                leaf_warnings.extend(lres.warnings)
                for leaf_sha in lres.leaves:
                    if leaf_sha not in seen_leaves:
                        seen_leaves.add(leaf_sha)
                        selected.append(leaf_sha)
            if not selected:
                emitter.emit_findings(dedup_findings(leaf_warnings))
                return 0
            target_goals = selected

        def _emit_all(batch_res: RunBatchResult) -> None:
            if leaf_warnings:
                combined = RunBatchResult(
                    items=batch_res.items,
                    warnings=dedup_findings([*leaf_warnings, *batch_res.warnings]),
                    has_errors=batch_res.has_errors,
                )
                _emit_run_batch(combined, emitter)
            else:
                _emit_run_batch(batch_res, emitter)

        try:
            batch = run_producer_on_goals(
                store,
                target_goals,
                producer_arg,
                tool_options,
                jobs=ns.jobs,
                host_label=host_label,
                rerun=ns.rerun,
                guard=guard,
            )
        except RunInterrupted as exc:
            partial_batch = exc.batch
            return _finish_guarded_emit(
                guard,
                emitter,
                "run",
                lambda: _emit_all(partial_batch) if partial_batch is not None else None,
                0,
                interrupted_exit=exc.exit_code,
            )

        return _finish_guarded_emit(
            guard,
            emitter,
            "run",
            lambda: _emit_all(batch),
            1 if batch.has_errors else 0,
        )


def _emit_split_result(res: SplitResult, emitter: Emitter) -> None:
    emitter.emit_findings(res.warnings)
    d = res.derivation.data
    deriv_sha = res.derivation.sha
    goal = str(d["goal"])
    relation = str(d["relation"])
    support = str(d["support"])
    prod_obj = d["producer"]
    subgoals_meta = d["subgoals"]
    status = "skipped" if res.skipped else "recorded"
    subgoal_shas = [str(sg["goal"]) for sg in subgoals_meta]
    lines = [
        f"derivation: {deriv_sha}",
        f"goal: {goal}",
        f"relation: {escape_text_value(relation)}",
        f"support: {escape_text_value(support)}",
        f"producer: {escape_text_value(_format_producer_brief(prod_obj))}",
    ]
    diff_tool = _tool_differs_from_producer(prod_obj)
    if diff_tool is not None:
        lines.append(f"tool: {escape_text_value(diff_tool)}")
    lines.append(f"status: {status}")
    lines.append(f"created: {'true' if res.created else 'false'}")
    lines.append(f"subgoals: {format_text_list(subgoal_shas)}")
    emitter.emit(
        "split",
        "\n".join(lines),
        derivation=deriv_sha,
        goal=goal,
        relation=relation,
        support=support,
        producer=prod_obj,
        skipped=res.skipped,
        created=res.created,
        subgoals=subgoal_shas,
    )
    for sg in subgoals_meta:
        role = str(sg["role"])
        sg_goal = str(sg["goal"])
        fields = dict(sg["fields"])
        fields_json = encode_canonical_json(fields).decode("utf-8").rstrip("\n")
        sg_line = (
            f"subgoal: {format_text_scalar(role)} "
            f"goal={sg_goal} "
            f"fields={format_text_scalar(fields_json)}"
        )
        emitter.emit(
            "split.subgoal",
            sg_line,
            derivation=deriv_sha,
            role=role,
            goal=sg_goal,
            fields=fields,
        )


def _cmd_split(ns: argparse.Namespace, emitter: Emitter) -> int:
    store_path = _require_valid_utf8(ns.store, "store path")
    goal_arg = _require_valid_utf8(ns.goal, "goal")
    producer_arg = _require_valid_utf8(ns.producer, "--producer")
    tool_options: list[str] = [
        _require_valid_utf8(opt, "tool option") for opt in getattr(ns, "tool_options", [])
    ]

    with InterruptGuard() as guard:
        store = Store.open(Path(store_path))
        try:
            res = split_goal(
                store,
                goal_arg,
                producer_arg,
                tool_options,
                rerun=ns.rerun,
                guard=guard,
            )
        except RunInterrupted as exc:
            partial_split = exc.split_result
            return _finish_guarded_emit(
                guard,
                emitter,
                "split",
                lambda: (
                    _emit_split_result(partial_split, emitter)
                    if partial_split is not None
                    else None
                ),
                0,
                interrupted_exit=exc.exit_code,
            )

        return _finish_guarded_emit(
            guard,
            emitter,
            "split",
            lambda: _emit_split_result(res, emitter),
            0,
        )


def _cmd_show(ns: argparse.Namespace, emitter: Emitter) -> int:
    store = Store.open(Path(_require_valid_utf8(ns.store, "store path")))
    res = store.show(_require_valid_utf8(ns.ref, "ref"))
    emitter.emit_findings(res.warnings)

    if res.object_type == "name":
        active_cnt = sum(1 for b in res.bindings if b.active)
        name_status = "ambiguous" if active_cnt > 1 else "retired"
        lines = [
            f"name: {escape_text_value(res.name or '')}",
            f"status: {name_status}",
            f"bindings: {len(res.bindings)}",
        ]
        binding_payloads: list[dict[str, Any]] = []
        for b in res.bindings:
            b_status = "active" if b.active else "retired"
            utc_str = format_utc_ms(b.time_ms)
            b_line = (
                f"binding: {b.goal} add={b.add_sha} "
                f"time={format_text_scalar(utc_str)} time_ms={b.time_ms} "
                f"source={format_text_scalar(b.source)} status={b_status}"
            )
            if not b.active and b.retired_at_ms is not None:
                ret_utc = format_utc_ms(b.retired_at_ms)
                b_line += f" retired={format_text_scalar(ret_utc)} retired_ms={b.retired_at_ms}"
            if b.retire_reason is not None:
                b_line += f" reason={format_text_scalar(b.retire_reason)}"
            lines.append(b_line)
            binding_payloads.append(
                {
                    "goal": b.goal,
                    "add": b.add_sha,
                    "source": b.source,
                    "time_ms": b.time_ms,
                    "utc": utc_str,
                    "active": b.active,
                    "retired_at_ms": b.retired_at_ms,
                    "reason": b.retire_reason,
                }
            )
        emitter.emit(
            "show",
            "\n".join(lines),
            object_kind="name",
            name=res.name,
            status=name_status,
            bindings=binding_payloads,
        )
        return 0

    obj_path = str(store.object_path(res.sha))
    lines = [
        f"sha256: {res.sha}",
        f"kind: {res.object_type}",
        f"size: {res.size}",
        f"path: {escape_text_value(obj_path)}",
    ]
    if res.object_type == "artifact":
        sorted_recs = sorted(res.records, key=lambda r: (int(r.data["start_ms"]), r.sha))
        lines.append(f"names: {format_text_list(res.names)}")
        lines.append(f"derivations: {len(res.derivations)}")
        for deriv in res.derivations:
            rel_str = format_text_scalar(str(deriv.data["relation"]))
            sup_str = format_text_scalar(str(deriv.data["support"]))
            lines.append(
                f"derivation: {deriv.sha} relation={rel_str} "
                f"support={sup_str} {_format_producer_tokens(deriv.data['producer'])} "
                f"subgoals={len(deriv.data['subgoals'])}"
            )
        lines.append(f"records: {len(sorted_recs)}")
        for rec in sorted_recs:
            read_str = format_text_scalar(str(rec.data["reading"]))
            origin_val = _record_origin(rec.data)
            argv_tok = _format_tool_argv_tokens(rec.data["producer"])
            lines.append(
                f"record: {rec.sha} reading={read_str} origin={origin_val} "
                f"{_format_producer_tokens(rec.data['producer'])}{argv_tok}"
            )
        emitter.emit(
            "show",
            "\n".join(lines),
            sha256=res.sha,
            object_kind=res.object_type,
            size=res.size,
            path=obj_path,
            names=list(res.names),
            derivations=[d.sha for d in res.derivations],
            records=[r.sha for r in sorted_recs],
        )
        return 0

    data = res.data or {}
    if res.object_type == "add":
        lines.append(f"name: {escape_text_value(str(data.get('name')))}")
        lines.append(f"goal: {escape_text_value(str(data.get('goal')))}")
        lines.append(f"source: {escape_text_value(str(data.get('source')))}")
        lines.append(f"time_ms: {data.get('time_ms')}")
    elif res.object_type == "retire":
        lines.append(f"name: {escape_text_value(str(data.get('name')))}")
        lines.append(f"goal: {escape_text_value(str(data.get('goal')))}")
        lines.append(f"time_ms: {data.get('time_ms')}")
        if data.get("reason") is not None:
            lines.append(f"reason: {escape_text_value(str(data.get('reason')))}")
    elif res.object_type == "derivation":
        prod_obj = data.get("producer", {})
        lines.append(f"goal: {escape_text_value(str(data.get('goal')))}")
        lines.append(f"relation: {escape_text_value(str(data.get('relation')))}")
        lines.append(f"support: {escape_text_value(str(data.get('support')))}")
        lines.append(f"producer: {escape_text_value(_format_producer_brief(prod_obj))}")
        diff_tool = _tool_differs_from_producer(prod_obj)
        if diff_tool is not None:
            lines.append(f"tool: {escape_text_value(diff_tool)}")
        lines.append(f"subgoals: {len(data.get('subgoals', []))}")
        if isinstance(data.get("calls"), list):
            lines.append(f"calls: {len(data['calls'])}")
        if data.get("discharges"):
            lines.append(f"discharges: {format_text_list(data['discharges'])}")
        if data.get("notes") is not None:
            lines.append(f"notes: {escape_text_value(str(data.get('notes')))}")
    elif res.object_type == "record":
        prod_obj = data.get("producer", {})
        lines.append(f"goal: {escape_text_value(str(data.get('goal')))}")
        lines.append(f"reading: {escape_text_value(str(data.get('reading')))}")
        under_list = [str(u) for u in data.get("under", [])]
        lines.append(f"under: {format_text_list(under_list)}")
        if data.get("reason") is not None:
            lines.append(f"reason: {escape_text_value(str(data.get('reason')))}")
        lines.append(f"origin: {_record_origin(data)}")
        lines.append(f"producer: {escape_text_value(_format_producer_brief(prod_obj))}")
        diff_tool = _tool_differs_from_producer(prod_obj)
        if diff_tool is not None:
            lines.append(f"tool: {escape_text_value(diff_tool)}")
        if prod_obj.get("type") == "tool":
            argv_vals = [str(a) for a in prod_obj.get("argv", ())]
            lines.append(f"argv: {format_text_list(argv_vals)}")
            tool_meta = prod_obj.get("tool", {})
            if isinstance(tool_meta, dict) and isinstance(tool_meta.get("version"), str):
                lines.append(f"tool-version: {escape_text_value(tool_meta['version'])}")
        details_obj = data.get("details", {})
        if isinstance(details_obj, dict) and is_int64(details_obj.get("exit")):
            lines.append(f"exit: {details_obj['exit']}")
        lines.append(f"host: {escape_text_value(str(data.get('host')))}")
        start_ms_val = data.get("start_ms")
        if is_int64(start_ms_val):
            lines.append(f"start: {format_utc_ms(start_ms_val)}")
        lines.append(f"wall_ms: {data.get('wall_ms')}")
        out_items = [f"{role}={sha}" for role, sha in sorted(dict(data.get("outputs", {})).items())]
        lines.append(f"outputs: {format_text_list(out_items)}")
    if res.raw is not None:
        raw_json_line = res.raw.rstrip(b"\n").decode("utf-8")
    else:
        raw_json_line = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    lines.append(f"record: {escape_json_line(raw_json_line)}")

    emitter.emit(
        "show",
        "\n".join(lines),
        sha256=res.sha,
        object_kind=res.object_type,
        size=res.size,
        path=obj_path,
        record=data,
    )
    return 0


def _cmd_path(ns: argparse.Namespace, emitter: Emitter) -> int:
    store = Store.open(Path(_require_valid_utf8(ns.store, "store path")))
    warnings: list[Finding] = []
    sha = store.resolve_ref(_require_valid_utf8(ns.ref, "ref"), warnings=warnings)
    emitter.emit_findings(warnings)
    obj_path = str(store.object_path(sha))
    emitter.emit("path", escape_text_value(obj_path), sha256=sha, path=obj_path)
    return 0


@dataclass(frozen=True, slots=True)
class _TreeNodeItem:
    node: TreeNode
    depth: int
    role: str | None
    source: str | None = None
    rests_on: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class _TreeDerivItem:
    parent_goal: str
    deriv: TreeDerivation
    depth: int


def _emit_tree_node(
    emitter: Emitter,
    root: TreeNode,
    seen_goals: set[str],
    counts: dict[str, int],
) -> None:
    stack: list[_TreeNodeItem | _TreeDerivItem] = [_TreeNodeItem(node=root, depth=0, role=None)]
    while stack:
        item = stack.pop()
        if isinstance(item, _TreeDerivItem):
            counts["derivations"] += 1
            drec = item.deriv.record
            child_indent = "  " * item.depth
            relation = drec.data["relation"]
            support = drec.data["support"]
            deriv_text = (
                f"{child_indent}derivation: {drec.sha} "
                f"relation={format_text_scalar(str(relation))} "
                f"support={format_text_scalar(str(support))} "
                f"{_format_producer_tokens(drec.data['producer'])}"
            )
            discharges = list(drec.data.get("discharges", ()))
            if discharges:
                deriv_text += f" discharges={format_text_list(discharges)}"
            emitter.emit(
                "derivation",
                deriv_text,
                goal=item.parent_goal,
                derivation=drec.sha,
                relation=relation,
                support=support,
                producer=drec.data["producer"],
                discharges=discharges,
                depth=item.depth,
            )
            for sub in reversed(item.deriv.subgoals):
                raw_src = sub.fields.get("source")
                sub_source = raw_src if isinstance(raw_src, str) and raw_src else None
                raw_ro = sub.fields.get("rests_on")
                sub_ro = (
                    tuple(str(x) for x in raw_ro)
                    if isinstance(raw_ro, list) and all(isinstance(x, str) for x in raw_ro)
                    else ()
                )
                stack.append(
                    _TreeNodeItem(
                        node=sub.node,
                        depth=item.depth + 1,
                        role=sub.role,
                        source=sub_source,
                        rests_on=sub_ro,
                    )
                )
            continue

        node = item.node
        depth = item.depth
        role = item.role
        indent = "  " * depth
        names_str = format_text_list(node.names)
        extra_sub_tokens = ""
        extra_sub_fields: dict[str, Any] = {}
        if item.source is not None:
            extra_sub_tokens += f" source={format_text_scalar(item.source)}"
            extra_sub_fields["source"] = item.source
        if item.rests_on:
            extra_sub_tokens += f" rests-on={format_text_list(item.rests_on)}"
            extra_sub_fields["rests_on"] = list(item.rests_on)

        if not node.is_cycle and role is not None and node.goal in seen_goals:
            role_str = format_text_scalar(role)
            shared_text = (
                f"{indent}subgoal: {role_str} goal={node.goal} names={names_str}"
                f"{extra_sub_tokens} shared-ref={node.goal}"
            )
            emitter.emit(
                "goal",
                shared_text,
                goal=node.goal,
                names=list(node.names),
                role=role,
                depth=depth,
                cycle=False,
                shared_of=node.goal,
                **extra_sub_fields,
            )
            continue

        cycle_suffix = " cycle=true" if node.is_cycle else ""
        if role is None:
            text = f"{indent}goal: {node.goal} names={names_str}{cycle_suffix}"
        else:
            role_str = format_text_scalar(role)
            text = (
                f"{indent}subgoal: {role_str} goal={node.goal} names={names_str}"
                f"{extra_sub_tokens}{cycle_suffix}"
            )
        emitter.emit(
            "goal",
            text,
            goal=node.goal,
            names=list(node.names),
            role=role,
            depth=depth,
            cycle=node.is_cycle,
            **extra_sub_fields,
        )
        if node.is_cycle:
            continue

        seen_goals.add(node.goal)
        counts["goals"] += 1
        child_indent = "  " * (depth + 1)
        sorted_recs = sorted(node.records, key=lambda r: (int(r.data["start_ms"]), r.sha))
        for rec in sorted_recs:
            counts["records"] += 1
            reading = rec.data["reading"]
            under_list = rec.data["under"]
            under_str = format_text_list([str(u) for u in under_list])
            reason = rec.data["reason"]
            origin_val = _record_origin(rec.data)
            prod_obj = rec.data["producer"]
            start_ms_val = int(rec.data["start_ms"])
            rec_text = (
                f"{child_indent}record: {rec.sha} "
                f"reading={format_text_scalar(str(reading))} "
                f"origin={origin_val} "
                f"{_format_producer_tokens(prod_obj)}"
                f"{_format_tool_argv_tokens(prod_obj)} "
                f"under={under_str}"
            )
            if reason is not None:
                rec_text += f" reason={format_text_scalar(str(reason))}"
            emitter.emit(
                "record",
                rec_text,
                goal=node.goal,
                record=rec.sha,
                reading=reading,
                origin=origin_val,
                start_ms=start_ms_val,
                producer=prod_obj,
                under=under_list,
                reason=reason,
                depth=depth + 1,
            )

        for deriv in reversed(node.derivations):
            stack.append(
                _TreeDerivItem(
                    parent_goal=node.goal,
                    deriv=deriv,
                    depth=depth + 1,
                )
            )


def _cmd_tree(ns: argparse.Namespace, emitter: Emitter) -> int:
    store = Store.open(Path(_require_valid_utf8(ns.store, "store path")))
    goal_arg = _require_valid_utf8(ns.goal, "goal") if ns.goal is not None else None
    res = store.walk_tree(goal_arg)
    emitter.emit_findings(res.warnings)
    seen_goals: set[str] = set()
    counts = {"goals": 0, "derivations": 0, "records": 0}
    for root in res.roots:
        _emit_tree_node(emitter, root, seen_goals, counts)
    if res.roots:
        summary_text = (
            f"summary: roots={len(res.roots)} goals={counts['goals']} "
            f"derivations={counts['derivations']} records={counts['records']}"
        )
        emitter.emit(
            "tree.summary",
            summary_text,
            roots=len(res.roots),
            goals=counts["goals"],
            derivations=counts["derivations"],
            records=counts["records"],
        )
    return 0


def _cmd_leaves(ns: argparse.Namespace, emitter: Emitter) -> int:
    if ns.open and ns.unrecorded:
        raise ReefError("reef.usage", "--open and --unrecorded cannot be used together")
    store = Store.open(Path(_require_valid_utf8(ns.store, "store path")))
    goal_arg = _require_valid_utf8(ns.goal, "goal") if ns.goal is not None else None
    res = store.list_leaves(goal_arg, unrecorded=ns.unrecorded, open_only=ns.open)
    emitter.emit_findings(res.warnings)
    for entry in res.entries:
        emitter.emit(
            "leaf",
            f"{entry.goal} {format_text_scalar(entry.label)}",
            goal=entry.goal,
            label=entry.label,
            names=list(entry.names),
        )
    return 0


def _collect_parent_summaries(graph: GoalGraph) -> dict[str, list[str]]:
    parents_by_goal: dict[str, list[str]] = {}
    for g_node in graph.nodes.values():
        p_label = g_node.names[0] if g_node.names else g_node.goal[:8]
        for deriv in g_node.derivations:
            rel = str(deriv.data["relation"])
            sup = str(deriv.data["support"])
            for sub in deriv.data["subgoals"]:
                role = str(sub["role"])
                sub_goal = str(sub["goal"])
                parents_by_goal.setdefault(sub_goal, []).append(f"{role}@{p_label}:{rel}/{sup}")
    return {g: sorted(set(vals)) for g, vals in parents_by_goal.items()}


def _cmd_runs(ns: argparse.Namespace, emitter: Emitter) -> int:
    store = Store.open(Path(_require_valid_utf8(ns.store, "store path")))
    goal_arg = _require_valid_utf8(ns.goal, "goal") if ns.goal is not None else None
    graph = store.load_goal_graph(goal_arg)
    emitter.emit_findings(graph.warnings)
    parents_by_goal = _collect_parent_summaries(graph)
    goal_nodes = sorted(
        (n for n in graph.nodes.values() if n.records),
        key=lambda n: (n.names[0] if n.names else n.goal, n.goal),
    )
    for g_node in goal_nodes:
        parents = parents_by_goal.get(g_node.goal, [])
        emitter.emit(
            "runs.goal",
            f"goal: {g_node.goal} names={format_text_list(g_node.names)} "
            f"parents={format_text_list(parents)}",
            goal=g_node.goal,
            names=list(g_node.names),
            parents=parents,
        )
        sorted_recs = sorted(g_node.records, key=lambda r: (int(r.data["start_ms"]), r.sha))
        for rec in sorted_recs:
            d = rec.data
            reading = str(d["reading"])
            origin = _record_origin(d)
            under = [str(u) for u in d.get("under", ())]
            reason = d.get("reason")
            start_ms = int(d["start_ms"])
            start_utc = format_utc_ms(start_ms)
            wall_ms = int(d.get("wall_ms", 0))
            prod = d["producer"]
            line = (
                f"  run: {rec.sha} reading={format_text_scalar(reading)} "
                f"origin={origin} under={format_text_list(under)}"
            )
            if reason is not None:
                line += f" reason={format_text_scalar(str(reason))}"
            line += (
                f" start={format_text_scalar(start_utc)} wall_ms={wall_ms} "
                f"{_format_producer_tokens(prod)}{_format_tool_argv_tokens(prod)}"
            )
            emitter.emit(
                "runs.record",
                line,
                goal=g_node.goal,
                record=rec.sha,
                reading=reading,
                origin=origin,
                under=under,
                reason=reason,
                start_ms=start_ms,
                start=start_utc,
                wall_ms=wall_ms,
                producer=prod,
            )
    return 0


def _cmd_export(ns: argparse.Namespace, emitter: Emitter) -> int:
    store = Store.open(Path(_require_valid_utf8(ns.store, "store path")))
    goal_arg = _require_valid_utf8(ns.goal, "goal") if ns.goal is not None else None
    res = store.collect_export(goal_arg)
    emitter.emit_findings(res.warnings)

    names_by_goal: dict[str, set[str]] = {}
    for entry in res.entries:
        if entry.object_type == "add" and entry.data is not None:
            goal_sha = entry.data.get("goal")
            name = entry.data.get("name")
            if isinstance(goal_sha, str) and isinstance(name, str):
                names_by_goal.setdefault(goal_sha, set()).add(name)

    for entry in res.entries:
        if entry.object_type == "artifact":
            emitter.emit_raw_json(
                {
                    "kind": "artifact",
                    "sha256": entry.sha,
                    "size": len(entry.raw),
                    "path": f"objects/{entry.sha[:2]}/{entry.sha[2:]}",
                    "names": sorted(names_by_goal.get(entry.sha, ())),
                }
            )
        else:
            emitter.emit_raw_json(
                {
                    "kind": "object",
                    "sha256": entry.sha,
                    "object_kind": entry.object_type,
                    "size": len(entry.raw),
                    "record": entry.data,
                }
            )
    return 0


def _cmd_import(ns: argparse.Namespace, emitter: Emitter) -> int:
    store_path = _require_valid_utf8(ns.store, "store path")
    other_path = _require_valid_utf8(ns.other, "source store path")
    try:
        store = Store.open(Path(store_path))
    except ReefError as exc:
        raise ReefError(
            exc.kind,
            f"destination store error: {exc.message}",
            notes=exc.notes,
            exit_code=exc.exit_code,
        ) from exc
    res = store.import_from(Path(other_path))
    emitter.emit_findings(res.warnings)
    text = (
        f"objects_copied: {res.objects_copied}\n"
        f"objects_existing: {res.objects_existing}\n"
        f"markers_copied: {res.markers_copied}\n"
        f"markers_existing: {res.markers_existing}"
    )
    emitter.emit(
        "import",
        text,
        objects_copied=res.objects_copied,
        objects_existing=res.objects_existing,
        markers_copied=res.markers_copied,
        markers_existing=res.markers_existing,
    )
    return 0


def _cmd_lint(ns: argparse.Namespace, emitter: Emitter) -> int:
    store = Store.open(Path(_require_valid_utf8(ns.store, "store path")))
    check_paths = bool(getattr(ns, "check_paths", False))
    if check_paths:
        findings, valid_objects, kind_map = store.lint_with_objects()
    else:
        findings = store.lint()
        valid_objects = set()
        kind_map = {}
    emitter.emit_findings(findings)
    if check_paths:
        scan_warnings: list[Finding] = []
        matches = store.scan_paths(
            valid_objects=valid_objects, kind_map=kind_map, warnings=scan_warnings
        )
        emitter.emit_findings(scan_warnings)
        for match in matches:
            trunc_tok = " truncated=true" if match.truncated else ""
            emitter.emit(
                "lint.path",
                f"path-check: {match.sha} kind={format_text_scalar(match.object_kind)} "
                f"paths={format_text_list(match.paths)}{trunc_tok}",
                sha256=match.sha,
                object_kind=match.object_kind,
                paths=list(match.paths),
                truncated=match.truncated,
            )
    if findings:
        emitter.emit(
            "lint",
            f"lint: {len(findings)} findings",
            findings=len(findings),
            ok=False,
        )
        return 6
    emitter.emit("lint", "lint: ok", findings=0, ok=True)
    return 0


def _rests_on_payload(rests_on: RestsOn) -> dict[str, Any]:
    return {
        "tools": [
            {
                "producer": t.producer,
                "name": t.name,
                "version": t.version,
                "sha256": t.sha256,
            }
            for t in rests_on.tools
        ],
        "under": list(rests_on.under),
        "manual": [{"who": m.who, "note": m.note} for m in rests_on.manual],
        "trusted": [{"reason": t.reason} for t in rests_on.trusted],
        "hand_declared": [
            {
                "kind": h.kind,
                "sha256": h.sha,
                "relation": h.relation,
                "reading" if h.kind == "record" else "support": h.support,
                "producer_type": h.producer_type,
            }
            for h in rests_on.hand_declared
        ],
    }


def _format_eval_node_text(
    node: EvalNode,
    path_label: str,
    *,
    conflict_way: int | None = None,
) -> str:
    label = format_text_scalar(path_label)
    base = f"node: {label} {node.goal} status={node.status} eval=best-effort"
    if conflict_way is not None:
        base += f" conflict-way={conflict_way}"
    if node.ignored_cycles > 0 and node.way_kind != "cycle":
        base += f" cycle-ignored={node.ignored_cycles}"
    if node.way_kind == "derivation" and node.derivation is not None:
        way_val = format_text_scalar(f"derivation:{node.derivation.data['relation']}")
        support = format_text_scalar(str(node.derivation.data["support"]))
        prod_tokens = _format_producer_tokens(node.derivation.data["producer"])
        line = f"{base} way={way_val} support={support} {prod_tokens}"
        discharges = node.derivation.data.get("discharges")
        if discharges:
            line += f" discharges={format_text_list(list(discharges))}"
        return line
    if node.way_kind == "record" and node.record is not None:
        way_val = format_text_scalar(f"record:{node.record.sha[:8]}")
        origin_val = _record_origin(node.record.data)
        prod_tokens = _format_producer_tokens(node.record.data["producer"])
        under_str = format_text_list([str(u) for u in node.record.data["under"]])
        line = f"{base} way={way_val} origin={origin_val} {prod_tokens} under={under_str}"
        reason = node.record.data["reason"]
        if reason is not None:
            line += f" reason={format_text_scalar(str(reason))}"
        return line
    if node.way_kind == "cycle":
        return f"{base} way=cycle"
    if node.way_kind == "conflict":
        return f"{base} way=conflict"
    return f"{base} way=none"


def _emit_eval_node(emitter: Emitter, root: EvalNode, seen_goals: set[str]) -> None:
    root_label = root.label
    # Stack items: (node, path_label, depth, conflict_way)
    stack: list[tuple[EvalNode, str, int, int | None]] = [(root, root_label, 0, None)]
    while stack:
        node, path_label, depth, conflict_way = stack.pop()
        is_conflict_way = conflict_way is not None
        if not is_conflict_way and node.way_kind != "cycle" and node.goal in seen_goals:
            label_tok = format_text_scalar(path_label)
            shared_text = (
                f"node: {label_tok} {node.goal} status={node.status} "
                f"eval=best-effort way=shared:{node.goal}"
            )
            emitter.emit(
                "eval.node",
                shared_text,
                evaluator="best-effort",
                goal=node.goal,
                label=path_label,
                status=node.status,
                way_kind="shared",
                shared_of=node.goal,
            )
            continue

        if not is_conflict_way and node.way_kind != "cycle":
            seen_goals.add(node.goal)

        producer_obj: dict[str, Any] | None = None
        record_sha: str | None = None
        deriv_sha: str | None = None
        relation: str | None = None
        support: str | None = None
        reading: str | None = None
        reason: str | None = None
        origin: str | None = None
        under_list: list[str] = []
        if node.derivation is not None:
            deriv_sha = node.derivation.sha
            relation = node.derivation.data["relation"]
            support = node.derivation.data["support"]
            producer_obj = node.derivation.data["producer"]
        elif node.record is not None:
            record_sha = node.record.sha
            reading = node.record.data["reading"]
            reason = node.record.data.get("reason")
            origin = _record_origin(node.record.data)
            producer_obj = node.record.data["producer"]
            under_list = list(node.record.data["under"])

        extra_fields: dict[str, Any] = {}
        if origin is not None:
            extra_fields["origin"] = origin
        if conflict_way is not None:
            extra_fields["conflict_way"] = conflict_way
        if node.ignored_cycles > 0 and node.way_kind != "cycle":
            extra_fields["ignored_cycles"] = node.ignored_cycles

        emitter.emit(
            "eval.node",
            _format_eval_node_text(node, path_label, conflict_way=conflict_way),
            evaluator="best-effort",
            goal=node.goal,
            label=path_label,
            names=list(node.names),
            status=node.status,
            way_kind=node.way_kind,
            record=record_sha,
            derivation=deriv_sha,
            relation=relation,
            support=support,
            reading=reading,
            reason=reason,
            producer=producer_obj,
            under=under_list,
            **extra_fields,
        )
        for way_idx in range(len(node.conflict_ways) - 1, -1, -1):
            stack.append((node.conflict_ways[way_idx], path_label, depth, way_idx + 1))
        if node.children:
            subgoals_meta = node.derivation.data["subgoals"] if node.derivation is not None else ()
            next_depth = depth + 1
            for idx in range(len(node.children) - 1, -1, -1):
                child = node.children[idx]
                if idx < len(subgoals_meta):
                    role_str = str(subgoals_meta[idx]["role"])
                    if next_depth > 32:
                        child_label = f"@{node.goal[:8]}/{encode_label_segment(role_str)}"
                    else:
                        child_label = join_label(path_label, role_str)
                else:
                    child_label = child.label
                stack.append((child, child_label, next_depth, None))


def _format_rests_on_text(rests_on: RestsOn) -> str:
    tools_str = format_text_list(
        list(dict.fromkeys(f"{t.name}@{t.sha256[:12]}" for t in rests_on.tools))
    )
    under_str = format_text_list(rests_on.under)
    manual_str = format_text_list(sorted({m.who for m in rests_on.manual}))
    trusted_str = format_text_list([t.reason for t in rests_on.trusted])
    hand_str = format_text_list([f"{h.relation}@{h.sha[:8]}" for h in rests_on.hand_declared])
    return (
        f"rests-on: tools={tools_str} under={under_str} "
        f"manual={manual_str} trusted={trusted_str} hand-declared={hand_str}"
    )


_EVAL_SUMMARY_ORDER: tuple[EvalStatus, ...] = (
    "claim-holds",
    "claim-holds-under",
    "evidence",
    "open",
    "claim-fails",
    "conflict",
)


_EVAL_STATUS_MAP: dict[str, EvalStatus] = {s: s for s in _EVAL_SUMMARY_ORDER}


def _parse_eval_only(values: Sequence[str]) -> set[EvalStatus]:
    selected: set[EvalStatus] = set()
    valid = ", ".join(_EVAL_SUMMARY_ORDER)
    for raw in values:
        _require_valid_utf8(raw, "--only")
        for part in raw.split(","):
            if not part:
                raise ReefError("reef.usage", f"empty entry in --only: {raw!r}")
            status_val = _EVAL_STATUS_MAP.get(part)
            if status_val is None:
                raise ReefError(
                    "reef.usage",
                    f"invalid status in --only: {part!r} (choose from {valid})",
                )
            selected.add(status_val)
    return selected


def _cmd_eval(ns: argparse.Namespace, emitter: Emitter) -> int:
    eval_emitter = emitter.with_diag_context(
        diag_prefix="best-effort",
        extra_diag_fields={"evaluator": "best-effort"},
    )
    try:
        only_statuses = _parse_eval_only(getattr(ns, "only", []))
        store = Store.open(Path(_require_valid_utf8(ns.store, "store path")))
        pre_warnings: list[Finding] = []
        target_ref: str | None = (
            _require_valid_utf8(ns.goal, "goal") if ns.goal is not None else None
        )
        if target_ref is not None:
            try:
                target_ref = store.resolve_goal_ref(target_ref, warnings=pre_warnings)
            except ReefError as exc:
                merged_w = dedup_findings([*pre_warnings, *exc.warnings])
                raise ReefError(
                    exc.kind,
                    exc.message,
                    notes=exc.notes,
                    exit_code=exc.exit_code,
                    warnings=merged_w,
                ) from exc
        res = evaluate_store(store, target_ref)
    except ReefError as exc:
        eval_emitter.emit_findings(dedup_findings(exc.warnings))
        eval_emitter.diag("error", exc.kind, exc.message, notes=exc.notes)
        return exc.exit_code
    eval_emitter.emit("eval.header", "eval: best-effort", evaluator="best-effort")
    eval_emitter.emit_findings(dedup_findings([*pre_warnings, *res.warnings]))
    if not res.roots:
        eval_emitter.emit(
            "eval.status",
            "status: open eval=best-effort reason=no-goals",
            evaluator="best-effort",
            status="open",
            goal=None,
            reason="no-goals",
            rests_on=_rests_on_payload(RestsOn.empty()),
        )
        return res.exit_code

    seen_goals: set[str] = set()
    shown_roots = [r for r in res.roots if not only_statuses or r.status in only_statuses]
    for root in shown_roots:
        _emit_eval_node(eval_emitter, root, seen_goals)
        goal_label = format_text_scalar(root.label)
        status_text = (
            f"status: {root.status} eval=best-effort goal={goal_label} "
            f"{root.goal} {_format_rests_on_text(root.rests_on)}"
        )
        eval_emitter.emit(
            "eval.status",
            status_text,
            evaluator="best-effort",
            goal=root.goal,
            label=root.label,
            names=list(root.names),
            status=root.status,
            rests_on=_rests_on_payload(root.rests_on),
        )
    counts = {s: sum(1 for r in res.roots if r.status == s) for s in _EVAL_SUMMARY_ORDER}
    summary_text = f"summary: eval=best-effort roots={len(res.roots)} " + " ".join(
        f"{s}={counts[s]}" for s in _EVAL_SUMMARY_ORDER
    )
    if only_statuses:
        summary_text += f" shown={len(shown_roots)}"
    eval_emitter.emit(
        "eval.summary",
        summary_text,
        evaluator="best-effort",
        roots=len(res.roots),
        shown=len(shown_roots),
        counts=counts,
    )
    return res.exit_code


_HANDLERS = {
    "init": _cmd_init,
    "add": _cmd_add,
    "retire": _cmd_retire,
    "derive": _cmd_derive,
    "record": _cmd_record,
    "run": _cmd_run,
    "split": _cmd_split,
    "show": _cmd_show,
    "path": _cmd_path,
    "tree": _cmd_tree,
    "leaves": _cmd_leaves,
    "runs": _cmd_runs,
    "export": _cmd_export,
    "import": _cmd_import,
    "lint": _cmd_lint,
    "eval": _cmd_eval,
}


def _find_subcommand_split(argv: Sequence[str]) -> tuple[int | None, bool, str | None, list[str]]:
    """Locate subcommand or top-level --agent in argv up to '--'.

    Returns (cmd_index, top_agent_requested, top_agent_topic, remaining_top_flags).
    """
    dd_idx = argv.index("--") if "--" in argv else len(argv)
    before_dd = argv[:dd_idx]
    top_flags: list[str] = []
    agent_requested = False
    agent_topic: str | None = None

    i = 0
    while i < len(before_dd):
        tok = before_dd[i]
        if tok == "--format":
            top_flags.append(tok)
            if i + 1 < len(before_dd):
                top_flags.append(before_dd[i + 1])
                i += 2
                continue
            i += 1
            continue
        if tok.startswith("--format=") or tok in ("-h", "--help", "--version"):
            top_flags.append(tok)
            i += 1
            continue
        if tok == "--agent":
            agent_requested = True
            if i + 1 < len(before_dd) and not before_dd[i + 1].startswith("-"):
                agent_topic = before_dd[i + 1]
                i += 2
                continue
            i += 1
            continue
        if tok.startswith("--agent="):
            agent_requested = True
            agent_topic = tok.split("=", 1)[1]
            i += 1
            continue
        if tok.startswith("-"):
            top_flags.append(tok)
            i += 1
            continue
        return i, agent_requested, agent_topic, top_flags

    return None, agent_requested, agent_topic, top_flags


def _validate_format_flags_before_dd(argv: Sequence[str]) -> None:
    """Validate any --format flags up to '--' without running full subcommand validation."""
    dd_idx = argv.index("--") if "--" in argv else len(argv)
    i = 0
    while i < dd_idx:
        tok = argv[i]
        if tok.startswith("--format="):
            val = tok.split("=", 1)[1]
            if val not in ("text", "jsonl"):
                raise ReefError(
                    "reef.usage",
                    f"argument --format: invalid choice: {val!r} (choose from 'text', 'jsonl')",
                )
        elif tok == "--format":
            if i + 1 >= dd_idx:
                raise ReefError("reef.usage", "argument --format: expected one argument")
            val = argv[i + 1]
            if val not in ("text", "jsonl"):
                raise ReefError(
                    "reef.usage",
                    f"argument --format: invalid choice: {val!r} (choose from 'text', 'jsonl')",
                )
            i += 1
        i += 1


def _has_subcommand_agent_flag(after_cmd: Sequence[str]) -> bool:
    dd_idx = after_cmd.index("--") if "--" in after_cmd else len(after_cmd)
    for tok in after_cmd[:dd_idx]:
        if tok == "--agent":
            return True
        if tok.startswith("--agent="):
            raise ReefError("reef.usage", "--agent does not take a topic on subcommands")
    return False


def main(
    argv: Sequence[str] | None = None,
    *,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    """Run the sea-reef CLI and return the process exit code."""
    try:
        argv_list = list(sys.argv[1:] if argv is None else argv)
        fmt: OutputFormat = extract_format_from_argv(argv_list)
        emitter = Emitter(fmt, stdout=stdout, stderr=stderr)
        top_parser, top_flags_parser, subparsers = _build_parsers(emitter.stdout, emitter.stderr)
    except KeyboardInterrupt:
        return 130

    try:
        cmd_idx, top_agent, top_topic, top_flags = _find_subcommand_split(argv_list)
        if top_agent:
            top_flags_parser.parse_args(top_flags)
            if cmd_idx is not None:
                raise ReefError(
                    "reef.usage",
                    f"unexpected argument with --agent: {argv_list[cmd_idx]}",
                )
            guide = get_agent_guide(top_topic)
            print(guide, file=emitter.stdout)
            return 0

        if cmd_idx is None:
            top_parser.parse_args(argv_list)
            return 0  # pragma: no cover

        cmd = argv_list[cmd_idx]
        if cmd not in _SUBCOMMANDS:
            top_parser.parse_args(argv_list)
            return 1  # pragma: no cover

        top_ns = top_flags_parser.parse_args(argv_list[:cmd_idx])
        after_cmd = argv_list[cmd_idx + 1 :]

        if _has_subcommand_agent_flag(after_cmd):
            _validate_format_flags_before_dd(after_cmd)
            guide = get_agent_guide(cmd)
            print(guide, file=emitter.stdout)
            return 0

        tool_options: list[str] = []
        if cmd in ("run", "split") and "--" in after_cmd:
            dd_idx = after_cmd.index("--")
            before_dd = after_cmd[:dd_idx]
            tool_options = list(after_cmd[dd_idx + 1 :])
            sub_ns = subparsers[cmd].parse_intermixed_args(before_dd)
        else:
            sub_ns = subparsers[cmd].parse_intermixed_args(after_cmd)
        sub_ns.tool_options = tool_options
        final_fmt: OutputFormat = getattr(sub_ns, "format", getattr(top_ns, "format", "text"))
        if final_fmt != emitter.fmt:
            emitter = Emitter(final_fmt, stdout=stdout, stderr=stderr)

        return _HANDLERS[cmd](sub_ns, emitter)
    except _ParserExit as exc:
        if exc.message:
            if exc.kind == "version":
                emitter.emit("version", exc.message, version=__version__)
            else:
                emitter.emit("help", exc.message, prog=exc.prog)
        return exc.status
    except AbortEmitError as exc:
        return 128 + exc.signum
    except BrokenPipeError:
        return 141
    except KeyboardInterrupt:
        return 130
    except ReefError as exc:
        emitter.emit_findings(exc.warnings)
        emitter.diag("error", exc.kind, exc.message, notes=exc.notes)
        return exc.exit_code
    except OSError as exc:
        kind = "reef.missing-file" if isinstance(exc, FileNotFoundError) else "reef.io-error"
        emitter.diag("error", kind, str(exc))
        return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
