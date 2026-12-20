"""Producer adapter for `sea-opt --sea-split-lemmas`."""

from __future__ import annotations

import json
import os
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sea_reef.canonical import is_int64, validate_canonical_value
from sea_reef.errors import ReefError
from sea_reef.producers import (
    RunCancelledError,
    SplitOutput,
    SplitSubgoal,
    ToolCallOutput,
    ToolInfo,
    clean_tool_env,
    run_tool_subprocess,
)

if TYPE_CHECKING:
    from sea_reef.producers import RunCancel

_RESERVED_PREFIXES = ("--sea-split-lemmas=", "-o=", "--pass-pipeline=")
_RESERVED_EXACT = frozenset({"--sea-split-lemmas", "-o", "--pass-pipeline", "-"})
_LEMMA_OBLIGATIONS = "lemma-obligations"


def _discharges(subgoals: Sequence[SplitSubgoal]) -> tuple[str, ...]:
    """Name the assumption this split accounts for, if its parts cover it.

    A part's manifest `rests_on` lists the lemma parts whose proofs it assumes;
    `sea-vc` reports that assumption as `lemma-obligations`. When every role a
    part rests on is itself a part of this split, the split as a whole no
    longer rests on it.
    """
    roles = {sg.role for sg in subgoals}
    rested: set[str] = set()
    for sg in subgoals:
        rests = sg.fields.get("rests_on")
        if isinstance(rests, list):
            rested.update(r for r in rests if isinstance(r, str))
    if rested and rested <= roles:
        return (_LEMMA_OBLIGATIONS,)
    return ()


_OPTIONAL_PART_KEYS = ("rests_on", "axioms", "engine", "z3_params", "lemma", "program", "programs")


def _extra_print_flags(tool_options: Sequence[str]) -> list[str]:
    for opt in tool_options:
        if opt in ("--mlir-print-debuginfo", "--emit-bytecode"):
            return []
    return ["--mlir-print-debuginfo"]


def _stderr_notes(stderr_bytes: bytes, *, max_lines: int = 10) -> tuple[str, ...]:
    text = stderr_bytes.decode("utf-8", errors="replace")
    lines = [line.rstrip() for line in text.splitlines() if line.strip()]
    return tuple(lines[:max_lines])


def _is_valid_role(role: Any) -> bool:
    if not isinstance(role, str) or not role:
        return False
    for ch in role:
        code = ord(ch)
        if ch.isspace() or code < 0x20 or 0x7F <= code <= 0x9F or 0xD800 <= code <= 0xDFFF:
            return False
    return True


def _run_sea_opt(
    cmd: Sequence[str],
    *,
    executable: Path,
    input_bytes: bytes,
    scratch_dir: Path,
    cancel: RunCancel | None,
    call_label: str,
) -> tuple[bytes, bytes, int]:
    try:
        rc, stdout_bytes, stderr_bytes = run_tool_subprocess(
            cmd,
            executable=executable,
            input_bytes=input_bytes,
            cwd=scratch_dir,
            env=clean_tool_env(),
            cancel=cancel,
        )
    except OSError as exc:
        raise ReefError("reef.tool-error", f"failed to run sea-opt ({call_label}): {exc}") from exc

    if rc < 0:
        raise ReefError(
            "reef.tool-error",
            f"sea-opt ({call_label}) terminated by signal {-rc}",
            notes=_stderr_notes(stderr_bytes),
        )
    if rc != 0:
        raise ReefError(
            "reef.tool-error",
            f"sea-opt --sea-split-lemmas ({call_label}) failed with exit status {rc}",
            notes=_stderr_notes(stderr_bytes),
        )
    return stdout_bytes, stderr_bytes, rc


def _parse_manifest(raw: bytes) -> list[dict[str, Any]]:
    try:
        text = raw.decode("utf-8")
        obj = json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError) as exc:
        raise ReefError(
            "reef.tool-error", f"invalid sea-split-lemmas manifest JSON: {exc}"
        ) from exc

    if not isinstance(obj, dict):
        raise ReefError("reef.tool-error", "sea-split-lemmas manifest must be a JSON object")
    if obj.get("format") != "sea-split-lemmas":
        raise ReefError(
            "reef.tool-error",
            f"unexpected sea-split-lemmas manifest format: {obj.get('format')!r}",
        )
    if obj.get("version") != 1:
        raise ReefError(
            "reef.tool-error",
            f"unsupported sea-split-lemmas manifest version: {obj.get('version')!r}",
        )
    lemmas = obj.get("lemmas")
    if not is_int64(lemmas) or lemmas < 0:
        raise ReefError("reef.tool-error", "invalid sea-split-lemmas manifest lemmas count")
    parts = obj.get("parts")
    if not isinstance(parts, list):
        raise ReefError("reef.tool-error", "sea-split-lemmas manifest parts must be a list")

    has_lemma_part = any(
        isinstance(part, dict)
        and (
            "lemma" in part
            or (isinstance(part.get("role"), str) and part["role"].startswith("lemma."))
        )
        for part in parts
    )
    if lemmas == 0 or not has_lemma_part:
        raise ReefError("reef.split-no-lemmas", "module contains no sea.lemma to split")

    selected: list[dict[str, Any]] = []
    seen_roles: set[str] = set()
    for idx, part in enumerate(parts):
        if not isinstance(part, dict):
            raise ReefError("reef.tool-error", f"manifest parts[{idx}] must be an object")
        role = part.get("role")
        if not _is_valid_role(role):
            raise ReefError("reef.tool-error", f"invalid manifest part role: {role!r}")
        assert isinstance(role, str)
        if role in seen_roles:
            raise ReefError("reef.tool-error", f"duplicate manifest part role: {role!r}")
        seen_roles.add(role)
        if role == "main":
            programs = part.get("programs")
            if isinstance(programs, list) and len(programs) == 0:
                continue
        selected.append(part)

    if not selected:
        raise ReefError("reef.split-empty", "sea-split-lemmas produced no subgoal parts")
    return selected


class SeaSplitLemmasProducer:
    """Split producer wrapping `sea-opt --sea-split-lemmas`."""

    name = "sea-split-lemmas"
    tool_name = "sea-opt"

    def plan_argv(self, tool_options: Sequence[str]) -> list[str]:
        """Validate tool_options and return the exact executed list argv."""
        for opt in tool_options:
            if opt in _RESERVED_EXACT or opt.startswith(_RESERVED_PREFIXES):
                raise ReefError(
                    "reef.usage",
                    f"option {opt!r} is reserved by the sea-split-lemmas producer",
                )
        return [
            "sea-opt",
            "--sea-split-lemmas=which=list manifest=-",
            *tool_options,
            "-",
            "-o",
            os.devnull,
        ]

    def split(
        self,
        tool: ToolInfo,
        goal_bytes: bytes,
        tool_options: Sequence[str],
        scratch_dir: Path,
        *,
        cancel: RunCancel | None = None,
    ) -> SplitOutput:
        """Run sea-opt --sea-split-lemmas=which=list and each part on stdin."""
        list_argv = self.plan_argv(tool_options)
        extra_flags = _extra_print_flags(tool_options)

        manifest_bytes, list_stderr, list_rc = _run_sea_opt(
            [tool.name, *list_argv[1:]],
            executable=tool.binary,
            input_bytes=goal_bytes,
            scratch_dir=scratch_dir,
            cancel=cancel,
            call_label="list call",
        )
        calls: list[ToolCallOutput] = [
            ToolCallOutput(
                argv=tuple(list_argv),
                exit_code=list_rc,
                stdout=manifest_bytes,
                stderr=list_stderr,
            )
        ]
        if cancel is not None and cancel.is_cancelled():
            raise RunCancelledError()
        selected_parts = _parse_manifest(manifest_bytes)

        subgoals: list[SplitSubgoal] = []
        omitted_notes: list[str] = []
        for part in selected_parts:
            if cancel is not None and cancel.is_cancelled():
                raise RunCancelledError()
            role = str(part["role"])
            part_argv = [
                "sea-opt",
                *extra_flags,
                f"--sea-split-lemmas=which={role}",
                *tool_options,
                "-",
            ]
            part_bytes, part_stderr, part_rc = _run_sea_opt(
                [tool.name, *part_argv[1:]],
                executable=tool.binary,
                input_bytes=goal_bytes,
                scratch_dir=scratch_dir,
                cancel=cancel,
                call_label=f"part call for role {role!r}",
            )
            if not part_bytes:
                raise ReefError(
                    "reef.tool-error",
                    f"sea-opt part call for role {role!r} produced empty stdout",
                    notes=_stderr_notes(part_stderr),
                )
            calls.append(
                ToolCallOutput(
                    argv=tuple(part_argv),
                    exit_code=part_rc,
                    stdout=part_bytes,
                    stderr=part_stderr,
                )
            )
            fields: dict[str, Any] = {"argv": part_argv}
            try:
                validate_canonical_value(part_argv, base_depth=4)
            except ReefError as exc:
                raise ReefError(
                    "reef.tool-error",
                    f"part argv for role {role!r} is not canonical JSON: {exc.message}",
                ) from exc
            for key in _OPTIONAL_PART_KEYS:
                if key not in part:
                    continue
                val = part[key]
                try:
                    validate_canonical_value(val, base_depth=4)
                except ReefError as exc:
                    omitted_notes.append(
                        f"omitted non-canonical manifest field {role}.{key}: {exc.message}"
                    )
                    continue
                fields[key] = val
            subgoals.append(SplitSubgoal(role=role, goal_bytes=part_bytes, fields=fields))

        return SplitOutput(
            relation="lemma-split",
            support="exact",
            subgoals=tuple(subgoals),
            outputs={"manifest": manifest_bytes},
            notes="; ".join(omitted_notes) if omitted_notes else None,
            calls=tuple(calls),
            discharges=_discharges(subgoals),
        )
