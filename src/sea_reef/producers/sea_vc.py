"""Producer adapter for sea-vc property verification."""

from __future__ import annotations

import json
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from sea_reef.canonical import is_int64
from sea_reef.errors import ReefError
from sea_reef.producers import (
    ProducerOutput,
    RunCancel,
    SanitizeDepthError,
    ToolInfo,
    clean_tool_env,
    parse_jsonl_lines_checked,
    run_tool_subprocess,
    sanitize_no_floats,
)
from sea_reef.records import now_ms

_IGNORED_ASSUME_FIELDS = frozenset({"kind", "key", "text", "brunch"})


def _is_positive_number(value: object) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return value > 0
    if isinstance(value, float):
        return value > 0.0
    return False


def _collect_under(records: Sequence[dict[str, Any]]) -> tuple[tuple[str, ...], str]:
    under_rec: dict[str, Any] | None = None
    for rec in records:
        if rec.get("kind") == "under" and isinstance(rec.get("names"), list):
            under_rec = rec

    if under_rec is not None:
        names = {str(n) for n in under_rec["names"] if isinstance(n, str) and n}
        return tuple(sorted(names)), "sea-vc"

    collected: set[str] = set()
    for rec in records:
        kind = rec.get("kind")
        if kind == "stat":
            key = rec.get("key")
            if isinstance(key, str) and (
                key.startswith("assume.") or key.startswith("unroll-cuts.assume.")
            ):
                if any(
                    _is_positive_number(val)
                    for field, val in rec.items()
                    if field not in _IGNORED_ASSUME_FIELDS
                ):
                    if key.startswith("assume."):
                        name = key.removeprefix("assume.")
                    else:
                        name = "unroll-cuts." + key.removeprefix("unroll-cuts.assume.")
                    if name:
                        collected.add(name)
            elif key == "vc.range-fold" and _is_positive_number(rec.get("wrap-flags")):
                collected.add("wrap-flags")
            elif key == "split-asserts.under":
                _add_split_asserts_under(rec, collected)
        elif kind == "diag":
            tag = rec.get("tag")
            if rec.get("level") == "warning" and isinstance(tag, str) and tag.endswith("-assume"):
                collected.add(tag)
        elif kind == "split-asserts.under":
            _add_split_asserts_under(rec, collected)

    return tuple(sorted(collected)), "producer"


def _add_split_asserts_under(rec: dict[str, Any], collected: set[str]) -> None:
    raw_val = rec.get("under")
    if raw_val is None:
        raw_val = rec.get("value")
    if isinstance(raw_val, list):
        for item in raw_val:
            if isinstance(item, str):
                stripped = item.strip()
                if stripped and stripped != "none":
                    collected.add(stripped)
        return
    if isinstance(raw_val, str):
        text = raw_val.strip()
        if not text or text == "none":
            return
        for part in text.split(","):
            stripped = part.strip()
            if stripped and stripped != "none":
                collected.add(stripped)


def _infer_unknown_reason(
    returncode: int,
    records: Sequence[dict[str, Any]],
    *,
    result_reason: str | None = None,
) -> str:
    has_timeout = False
    has_mem_limit = False
    has_budget = returncode == 8
    has_unroll_bound = returncode == 9
    has_uf_unconfirmed = result_reason == "uf-unconfirmed"
    has_summary_cex = result_reason == "summary-cex"

    for rec in records:
        kind = rec.get("kind")
        key = rec.get("key")
        if kind == "stat":
            if key == "solve-timeout":
                has_timeout = True
            elif key == "mem-limit":
                has_mem_limit = True
            elif key == "budget":
                has_budget = True
        elif kind == "diag":
            tag = rec.get("tag")
            if tag == "vc.solve-timeout":
                has_timeout = True
            elif tag == "uf.cex-unconfirmed":
                has_uf_unconfirmed = True
        elif kind == "budget":
            has_budget = True
        elif kind == "unroll-bound-reached":
            has_unroll_bound = True
        elif kind == "summary-cex":
            has_summary_cex = True
        elif kind == "uf-cex" and rec.get("value") == "unconfirmed":
            has_uf_unconfirmed = True

    if has_timeout:
        return "timeout"
    if has_mem_limit:
        return "mem-limit"
    if has_budget:
        return "budget"
    if has_unroll_bound:
        return "unroll-bound"
    if has_uf_unconfirmed:
        return "uf-unconfirmed"
    if has_summary_cex or returncode == 10:
        return "summary-cex"
    if result_reason:
        return result_reason
    return "unknown"


def _extract_solver_option(tool_options: Sequence[str]) -> str | None:
    solver: str | None = None
    for token in tool_options:
        if token.startswith("--solver=") and len(token) > len("--solver="):
            solver = token.split("=", 1)[1]
    return solver


def _encode_ledger(records: Sequence[dict[str, Any]]) -> bytes | None:
    assume_recs = [
        rec
        for rec in records
        if rec.get("kind") == "stat"
        and isinstance(rec.get("key"), str)
        and (rec["key"].startswith("assume.") or rec["key"].startswith("unroll-cuts.assume."))
    ]
    if not assume_recs:
        return None
    lines = [
        json.dumps(rec, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        for rec in assume_recs
    ]
    return ("\n".join(lines) + "\n").encode("utf-8")


class SeaVcProducer:
    """Run producer for sea-vc using JSONL output and stdin goal input."""

    name = "sea-vc"
    tool_name = "sea-vc"

    def plan_argv(self, tool_options: Sequence[str]) -> list[str]:
        """Validate tool_options and return planned sea-vc argv."""
        for opt in tool_options:
            if opt == "--format" or opt.startswith("--format=") or opt == "-":
                raise ReefError(
                    "reef.usage",
                    f"option {opt!r} is reserved by the sea-vc producer",
                )
        return ["sea-vc", *tool_options, "--format=jsonl", "-"]

    def run(
        self,
        tool: ToolInfo,
        goal_bytes: bytes,
        tool_options: Sequence[str],
        scratch_dir: Path,
        *,
        cancel: RunCancel | None = None,
    ) -> ProducerOutput:
        """Execute sea-vc on goal_bytes inside scratch_dir and classify the output."""
        planned = self.plan_argv(tool_options)
        start_ms = now_ms()
        t0 = time.monotonic_ns()
        try:
            rc, stdout_bytes, stderr_bytes = run_tool_subprocess(
                [tool.name, *planned[1:]],
                executable=tool.binary,
                input_bytes=goal_bytes,
                cwd=scratch_dir,
                env=clean_tool_env(),
                cancel=cancel,
            )
        except OSError as exc:
            raise ReefError("reef.tool-error", f"failed to run sea-vc: {exc}") from exc
        wall_ms = max(0, (time.monotonic_ns() - t0) // 1_000_000)

        records, had_parse_error = parse_jsonl_lines_checked(stdout_bytes)

        result_records: list[dict[str, Any]] = []
        replay_rec: dict[str, Any] | None = None
        validate_rec: dict[str, Any] | None = None
        program_rec: dict[str, Any] | None = None
        split_verdict_rec: dict[str, Any] | None = None
        uf_cex_rec: dict[str, Any] | None = None
        split_part_sat = False
        uf_model_sat = False
        has_replay_mismatch = False
        for rec in records:
            kind = rec.get("kind")
            if kind == "result":
                result_records.append(rec)
            elif kind == "replay":
                replay_rec = rec
            elif kind == "validate":
                validate_rec = rec
            elif kind == "program":
                program_rec = rec
            elif kind == "split-verdict":
                split_verdict_rec = rec
            elif kind == "uf-cex":
                uf_cex_rec = rec
                model_only = rec.get("model_only")
                table = rec.get("table")
                if (
                    rec.get("value") == "model"
                    or (isinstance(model_only, str) and bool(model_only))
                    or (isinstance(table, str) and bool(table))
                ):
                    uf_model_sat = True
            elif kind == "split-asserts.part":
                part_status = rec.get("status")
                if rec.get("result") == "sat" and (part_status is None or part_status == 0):
                    split_part_sat = True
                    if rec.get("uf") == "model":
                        uf_model_sat = True
            elif kind == "diag":
                tag = rec.get("tag")
                if isinstance(tag, str) and "replay-mismatch" in tag:
                    has_replay_mismatch = True

        result_rec = result_records[0] if len(result_records) == 1 else None
        collected_under, under_source = _collect_under(records)
        result_value = result_rec.get("value") if result_rec is not None else None
        result_reason = result_rec.get("reason") if result_rec is not None else None

        program_sanitized: Any = None
        result_sanitized: Any = None
        uf_cex_sanitized: Any = None
        try:
            if program_rec is not None:
                program_sanitized = sanitize_no_floats(program_rec)
            if result_rec is not None:
                result_sanitized = sanitize_no_floats(result_rec)
            if uf_cex_rec is not None:
                uf_cex_sanitized = sanitize_no_floats(uf_cex_rec)
        except SanitizeDepthError:
            program_sanitized = None
            result_sanitized = None
            uf_cex_sanitized = None
            had_parse_error = True

        status: str
        reading: str
        reason: str | None
        under: tuple[str, ...]

        if rc < 0:
            status = "crash"
            reading = "none"
            reason = f"signal-{-rc}"
            under = ()
        elif had_parse_error:
            status = "error"
            reading = "none"
            reason = "parse-error"
            under = ()
        elif len(result_records) > 1:
            status = "error"
            reading = "none"
            reason = "multiple-results"
            under = ()
        elif rc == 0:
            if result_value == "unsat":
                status = "unsat"
                reading = "claim-holds"
                reason = None
                under = collected_under
            elif result_value == "sat":
                status = "sat"
                split_sat_ok = (
                    split_verdict_rec.get("result") == "sat"
                    if split_verdict_rec is not None
                    else split_part_sat
                )
                replay_ok = (
                    replay_rec is not None and replay_rec.get("status") == "assert-failed"
                ) or (replay_rec is None and not has_replay_mismatch and split_sat_ok)
                validate_ok = True
                if validate_rec is not None:
                    mismatches = validate_rec.get("mismatches")
                    validate_ok = is_int64(mismatches) and mismatches == 0
                if replay_ok and validate_ok:
                    reading = "claim-fails"
                    reason = None
                    under = ("uf-model",) if uf_model_sat else ()
                else:
                    reading = "none"
                    reason = "unconfirmed-sat"
                    under = ()
            else:
                status = "error"
                reading = "none"
                reason = "no-verdict"
                under = ()
        elif result_value in ("sat", "unsat"):
            status = "untrusted"
            reading = "none"
            reason = "untrusted"
            under = ()
        elif rc in (3, 8, 9, 10):
            status = "unknown"
            reading = "none"
            reason = _infer_unknown_reason(
                rc,
                records,
                result_reason=result_reason if isinstance(result_reason, str) else None,
            )
            under = ()
        elif rc == 4:
            status = "inconclusive"
            reading = "none"
            reason = (
                result_reason
                if isinstance(result_reason, str) and result_reason
                else "inconclusive"
            )
            under = ()
        elif rc == 1:
            status = "error"
            reading = "none"
            reason = result_reason if isinstance(result_reason, str) and result_reason else "error"
            under = ()
        elif rc == 2:
            status = "bug"
            reading = "none"
            reason = "bug"
            under = ()
        elif rc in (5, 6, 7):
            status = "untrusted"
            reading = "none"
            reason = "untrusted"
            under = ()
        else:
            status = "crash"
            reading = "none"
            reason = "crash"
            under = ()

        details: dict[str, Any] = {
            "exit": rc,
            "status": status,
            "under_source": under_source,
        }
        solver = _extract_solver_option(tool_options)
        if solver is not None:
            details["solver"] = solver
        if program_sanitized is not None:
            details["program"] = program_sanitized
        if result_sanitized is not None:
            details["result"] = result_sanitized
        elif len(result_records) > 1:
            details["result_count"] = len(result_records)
        if uf_cex_sanitized is not None:
            details["uf_cex"] = uf_cex_sanitized
        if replay_rec is not None:
            replay_status = replay_rec.get("status")
            if isinstance(replay_status, str) and replay_status:
                details["replay_status"] = replay_status
        if rc < 0:
            details["signal"] = -rc
        if had_parse_error:
            details["parse_error"] = True

        outputs: dict[str, bytes] = {
            "stdout": stdout_bytes,
            "stderr": stderr_bytes,
        }
        ledger_bytes = _encode_ledger(records)
        if ledger_bytes is not None:
            outputs["ledger"] = ledger_bytes

        return ProducerOutput(
            reading=reading,
            reason=reason,
            under=under,
            details=details,
            outputs=outputs,
            wall_ms=wall_ms,
            start_ms=start_ms,
        )
