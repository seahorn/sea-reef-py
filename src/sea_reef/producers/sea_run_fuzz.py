"""Producer adapter for sea-run --fuzz."""

from __future__ import annotations

import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from sea_reef.canonical import is_int64
from sea_reef.errors import ReefError
from sea_reef.producers import (
    ProducerOutput,
    RunCancel,
    ToolInfo,
    clean_tool_env,
    parse_jsonl_lines_checked,
    run_tool_subprocess,
)
from sea_reef.records import now_ms

_STATUS_KEYS = ("halted", "assert-failed", "assume-blocked", "step-limit", "error")
_COVERAGE_KEYS = ("blocks", "blocks-total", "edges", "assumes", "assumes-total", "paths")


def _parse_int64_str(raw: str) -> int | None:
    try:
        val = int(raw, 10)
    except ValueError:
        return None
    return val if is_int64(val) else None


def _parse_value_tokens(rec: dict[str, Any]) -> tuple[str | None, dict[str, str]]:
    val = rec.get("value")
    if not isinstance(val, str):
        return None, {}
    tokens = val.split()
    if not tokens:
        return None, {}
    positional: str | None = None
    kv: dict[str, str] = {}
    start_idx = 0
    if "=" not in tokens[0]:
        positional = tokens[0]
        start_idx = 1
    for tok in tokens[start_idx:]:
        if "=" in tok:
            k, v = tok.split("=", 1)
            if k:
                kv[k] = v
    return positional, kv


def _extract_int_field(rec: dict[str, Any], kv: dict[str, str], key: str) -> int | None:
    direct = rec.get(key)
    if is_int64(direct):
        return direct
    if key in kv:
        return _parse_int64_str(kv[key])
    return None


def _extract_str_field(rec: dict[str, Any], kv: dict[str, str], key: str) -> str | None:
    direct = rec.get(key)
    if isinstance(direct, str) and direct:
        return direct
    raw = kv.get(key)
    if isinstance(raw, str) and raw:
        return raw
    return None


def _extract_seed_option(tool_options: Sequence[str]) -> int:
    seed = 0
    i = 0
    n = len(tool_options)
    while i < n:
        opt = tool_options[i]
        if opt.startswith("--seed="):
            parsed = _parse_int64_str(opt.split("=", 1)[1])
            if parsed is not None:
                seed = parsed
        elif opt == "--seed" and i + 1 < n:
            parsed = _parse_int64_str(tool_options[i + 1])
            if parsed is not None:
                seed = parsed
            i += 1
        i += 1
    return seed


class SeaRunFuzzProducer:
    """Run producer for sea-run --fuzz using JSONL output and scratch goal file."""

    name = "sea-run-fuzz"
    tool_name = "sea-run"

    def plan_argv(self, tool_options: Sequence[str]) -> list[str]:
        """Validate tool_options and return planned sea-run argv."""
        has_fuzz_mode = False
        for opt in tool_options:
            if (
                opt == "--format"
                or opt.startswith("--format=")
                or opt == "--fuzz-out"
                or opt.startswith("--fuzz-out=")
            ):
                raise ReefError(
                    "reef.usage",
                    f"option {opt!r} is reserved by the sea-run-fuzz producer",
                )
            if (
                opt == "--fuzz"
                or opt.startswith("--fuzz=")
                or opt == "--fuzz-time"
                or opt.startswith("--fuzz-time=")
            ):
                has_fuzz_mode = True

        opts = list(tool_options)
        if not has_fuzz_mode:
            opts.append("--fuzz=1000")
        return ["sea-run", "goal.mlir", *opts, "--fuzz-out=out", "--format=jsonl"]

    def run(
        self,
        tool: ToolInfo,
        goal_bytes: bytes,
        tool_options: Sequence[str],
        scratch_dir: Path,
        *,
        cancel: RunCancel | None = None,
    ) -> ProducerOutput:
        """Write goal.mlir in scratch_dir, run sea-run, and classify the fuzz run."""
        planned = self.plan_argv(tool_options)
        goal_file = scratch_dir / "goal.mlir"
        goal_file.write_bytes(goal_bytes)

        start_ms = now_ms()
        t0 = time.monotonic_ns()
        try:
            rc, stdout_bytes, stderr_bytes = run_tool_subprocess(
                [tool.name, *planned[1:]],
                executable=tool.binary,
                input_bytes=None,
                cwd=scratch_dir,
                env=clean_tool_env(),
                cancel=cancel,
            )
        except OSError as exc:
            raise ReefError("reef.tool-error", f"failed to run sea-run: {exc}") from exc
        wall_ms = max(0, (time.monotonic_ns() - t0) // 1_000_000)

        records, had_parse_error = parse_jsonl_lines_checked(stdout_bytes)

        trials = 0
        steps = 0
        has_status = False
        status_counts: dict[str, int] = {}
        coverage_counts: dict[str, int] = {}
        failure_info: tuple[int | None, str | None, str | None] | None = None
        failure_kind: str | None = None
        mem_safety_info: tuple[int | None, str | None, str | None] | None = None
        has_replay_mismatch = False

        for rec in records:
            kind = rec.get("kind")
            if kind == "diag":
                if rec.get("tag") == "fuzz.replay-mismatch":
                    has_replay_mismatch = True
                continue
            if kind != "stat":
                continue

            key = rec.get("key")
            positional, kv = _parse_value_tokens(rec)
            if key == "fuzz.trials":
                parsed_trials = _extract_int_field(rec, kv, "trials")
                if parsed_trials is None:
                    raw_val = rec.get("value")
                    if is_int64(raw_val):
                        parsed_trials = raw_val
                    elif positional is not None:
                        parsed_trials = _parse_int64_str(positional)
                if parsed_trials is not None:
                    trials = parsed_trials
                parsed_steps = _extract_int_field(rec, kv, "steps")
                if parsed_steps is not None:
                    steps = parsed_steps
            elif key == "fuzz.status":
                has_status = True
                status_counts = {
                    skey: (_extract_int_field(rec, kv, skey) or 0) for skey in _STATUS_KEYS
                }
                for opt_key in ("memory-error", "lemma-violated"):
                    opt_val = _extract_int_field(rec, kv, opt_key)
                    if opt_val is not None:
                        status_counts[opt_key] = opt_val
            elif key == "fuzz.coverage":
                coverage_counts = {
                    ckey: (_extract_int_field(rec, kv, ckey) or 0) for ckey in _COVERAGE_KEYS
                }
            elif key in ("fuzz.failure", "fuzz.lemma-violated"):
                if failure_info is None:
                    failure_info = (
                        _extract_int_field(rec, kv, "trial"),
                        _extract_str_field(rec, kv, "file"),
                        _extract_str_field(rec, kv, "at"),
                    )
                    failure_kind = (
                        "lemma-violated" if key == "fuzz.lemma-violated" else "assert-failed"
                    )
            elif key == "fuzz.memory-safety" and mem_safety_info is None:
                mem_safety_info = (
                    _extract_int_field(rec, kv, "trial"),
                    _extract_str_field(rec, kv, "file"),
                    _extract_str_field(rec, kv, "at"),
                )

        reading: str
        reason: str | None
        active_failure: tuple[int | None, str | None, str | None] | None = None

        if rc < 0:
            reading = "none"
            reason = f"signal-{-rc}"
        elif had_parse_error:
            reading = "none"
            reason = "parse-error"
        elif rc == 4 or mem_safety_info is not None:
            reading = "none"
            reason = "memory-safety"
            active_failure = mem_safety_info or failure_info
        elif has_replay_mismatch:
            reading = "none"
            reason = "replay-mismatch"
        elif failure_info is not None and rc == 0:
            active_failure = failure_info
            reading = "claim-fails"
            reason = None
        elif rc != 0:
            reading = "none"
            reason = "error"
        elif not has_status:
            reading = "none"
            reason = "no-summary"
        elif status_counts.get("memory-error", 0) > 0:
            reading = "none"
            reason = "memory-safety"
        elif (
            status_counts.get("assert-failed", 0) > 0 or status_counts.get("lemma-violated", 0) > 0
        ):
            reading = "none"
            reason = "unconfirmed-failure"
        elif status_counts.get("error", 0) > 0:
            reading = "none"
            reason = "error"
        elif status_counts.get("halted", 0) == 0:
            reading = "none"
            reason = "no-run-reached-the-end"
        else:
            reading = "evidence"
            reason = None

        details: dict[str, Any] = {
            "exit": rc,
            "seed": _extract_seed_option(tool_options),
            "trials": trials,
            "steps": steps,
            "status": status_counts,
            "coverage": coverage_counts,
        }
        if active_failure is not None:
            if active_failure[0] is not None:
                details["failure_trial"] = active_failure[0]
            if active_failure[2] is not None:
                details["failure_at"] = active_failure[2]
            if active_failure is failure_info and failure_kind is not None:
                details["failure_kind"] = failure_kind
        if rc < 0:
            details["signal"] = -rc
        if had_parse_error:
            details["parse_error"] = True

        outputs: dict[str, bytes] = {
            "stdout": stdout_bytes,
            "stderr": stderr_bytes,
        }

        return ProducerOutput(
            reading=reading,
            reason=reason,
            under=(),
            details=details,
            outputs=outputs,
            wall_ms=wall_ms,
            start_ms=start_ms,
        )
