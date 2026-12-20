"""Parallel execution and skip-rule runner for sea-reef producers."""

from __future__ import annotations

import concurrent.futures
import contextlib
import shutil
import tempfile
import threading
from collections.abc import Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sea_reef.errors import Finding, ReefError, dedup_findings
from sea_reef.output import format_text_scalar
from sea_reef.producers import (
    InterruptGuard,
    RunCancel,
    RunCancelledError,
    RunInterrupted,
    ToolInfo,
    get_run_producer,
    get_split_producer,
    hash_file_sha256,
    probe_tool,
    probe_tool_version,
)
from sea_reef.records import make_tool_producer
from sea_reef.store import Store, StoredRecord, SubgoalInput


@dataclass(frozen=True, slots=True)
class RunItemResult:
    """Result for one goal in a producer run batch."""

    goal: str
    skipped: bool
    record: StoredRecord | None = None
    error: str | None = None
    error_kind: str | None = None

    @property
    def record_sha(self) -> str:
        """Return the stored claim record sha256 or empty string on error."""
        return self.record.sha if self.record is not None else ""

    @property
    def reading(self) -> str:
        """Return the stored reading or 'none' on error."""
        return str(self.record.data["reading"]) if self.record is not None else "none"

    @property
    def reason(self) -> str | None:
        """Return the stored reason or None."""
        return self.record.data.get("reason") if self.record is not None else None

    @property
    def under(self) -> tuple[str, ...]:
        """Return the stored assumption list."""
        return tuple(self.record.data.get("under", ())) if self.record is not None else ()

    @property
    def wall_ms(self) -> int:
        """Return recorded wall-clock milliseconds."""
        return int(self.record.data.get("wall_ms", 0)) if self.record is not None else 0

    @property
    def tool_sha256(self) -> str:
        """Return the stored tool binary sha256, if any."""
        if self.record is None:
            return ""
        prod = self.record.data.get("producer")
        tool_obj = prod.get("tool") if isinstance(prod, dict) else None
        return str(tool_obj.get("sha256", "")) if isinstance(tool_obj, dict) else ""


@dataclass(frozen=True, slots=True)
class RunBatchResult:
    """Summary of running one producer across a sequence of goals."""

    items: tuple[RunItemResult, ...]
    warnings: tuple[Finding, ...]
    has_errors: bool = False


@dataclass(frozen=True, slots=True)
class SplitSubgoalResult:
    """One child goal entry created or matched by split_goal."""

    role: str
    goal: str
    fields: dict[str, Any]


@dataclass(frozen=True, slots=True)
class SplitResult:
    """Summary of running a split producer on a single goal."""

    derivation: StoredRecord
    skipped: bool
    warnings: tuple[Finding, ...]
    created: bool = True

    @property
    def derivation_sha(self) -> str:
        """Return the stored derivation record sha256."""
        return self.derivation.sha

    @property
    def subgoals(self) -> tuple[SplitSubgoalResult, ...]:
        """Return subgoal entries decoded from the stored derivation."""
        return tuple(
            SplitSubgoalResult(
                role=str(sg["role"]),
                goal=str(sg["goal"]),
                fields=dict(sg.get("fields", {})),
            )
            for sg in self.derivation.data["subgoals"]
        )


def _find_matching_tool_record(
    records: Sequence[StoredRecord],
    producer_name: str,
    planned_argv: Sequence[str],
    tool_sha256: str,
    *,
    ignore_signal_none: bool = False,
    require_run_origin: bool = False,
) -> StoredRecord | None:
    expected_argv = list(planned_argv)
    for rec in records:
        if require_run_origin and rec.data.get("origin", "record") != "run":
            continue
        prod: Any = rec.data.get("producer")
        if not isinstance(prod, dict) or prod.get("type") != "tool":
            continue
        if prod.get("name") != producer_name or prod.get("argv") != expected_argv:
            continue
        tool_obj: Any = prod.get("tool")
        if not isinstance(tool_obj, dict) or tool_obj.get("sha256") != tool_sha256:
            continue
        if ignore_signal_none:
            reason = rec.data.get("reason")
            if (
                rec.data.get("reading") == "none"
                and isinstance(reason, str)
                and reason.startswith("signal-")
            ):
                continue
        return rec
    return None


class _ScratchTracker:
    """Thread-safe scratch directory allocator and cleanup registry under store/tmp."""

    def __init__(self, tmp_root: Path, prefix: str) -> None:
        tmp_root.mkdir(parents=True, exist_ok=True)
        self._tmp_root = tmp_root
        self._prefix = prefix
        self._lock = threading.Lock()
        self._active: set[Path] = set()

    @contextlib.contextmanager
    def dir(self) -> Any:
        scratch_dir = Path(tempfile.mkdtemp(prefix=self._prefix, dir=self._tmp_root))
        with self._lock:
            self._active.add(scratch_dir)
        try:
            yield scratch_dir
        finally:
            shutil.rmtree(scratch_dir, ignore_errors=True)
            with self._lock:
                self._active.discard(scratch_dir)

    def cleanup_all(self) -> None:
        with self._lock:
            remaining = list(self._active)
            self._active.clear()
        for sdir in remaining:
            shutil.rmtree(sdir, ignore_errors=True)


def _teardown_executor(
    executor: ThreadPoolExecutor,
    cancel: RunCancel,
    store_write_lock: threading.Lock,
    scratch: _ScratchTracker,
) -> None:
    cancel.request_cancel()
    executor.shutdown(wait=False, cancel_futures=True)
    cancel.force_kill_remaining(timeout=0.5)
    with store_write_lock:
        pass
    scratch.cleanup_all()


def _record_goal_error(
    target: str,
    label: str,
    goal_sha: str | None,
    kind: str,
    message: str,
    *,
    notes: tuple[str, ...] = (),
) -> tuple[RunItemResult, Finding]:
    err_notes = notes if goal_sha is None else (*notes, f"goal={goal_sha}")
    err_fields = (("goal", goal_sha),) if goal_sha is not None else ()
    finding = Finding("error", kind, f"goal {label}: {message}", notes=err_notes, fields=err_fields)
    return RunItemResult(goal=target, skipped=False, error=message, error_kind=kind), finding


def _probe_tool_or_interrupt(
    tool_name: str,
    guard: InterruptGuard,
    *,
    with_empty_batch: bool = False,
) -> ToolInfo:
    def _empty_batch() -> RunBatchResult | None:
        return RunBatchResult(items=(), warnings=(), has_errors=False) if with_empty_batch else None

    if guard.is_interrupted():
        raise RunInterrupted(guard.exit_code or 130, batch=_empty_batch())
    try:
        return probe_tool(tool_name, cancel=guard.cancel)
    except RunCancelledError as exc:
        raise RunInterrupted(guard.exit_code or 130, batch=_empty_batch()) from exc


def run_producer_on_goals(
    store: Store,
    goal_refs: Sequence[str],
    producer_name: str,
    tool_options: Sequence[str],
    *,
    jobs: int = 1,
    host_label: str = "unlabeled",
    rerun: bool = False,
    guard: InterruptGuard | None = None,
) -> RunBatchResult:
    """Run a registered producer on goal_refs, applying the skip rule and --jobs."""
    if jobs < 1:
        raise ReefError("reef.usage", "jobs must be at least 1")
    if not goal_refs:
        raise ReefError("reef.usage", "at least one goal reference is required")
    if not host_label:
        raise ReefError("reef.usage", "host label must be a non-empty string")

    producer = get_run_producer(producer_name)
    planned_argv = producer.plan_argv(tool_options)

    with contextlib.ExitStack() as stack:
        active_guard = guard if guard is not None else stack.enter_context(InterruptGuard())
        cancel = active_guard.cancel
        store_write_lock = active_guard.store_write_lock

        tool = _probe_tool_or_interrupt(producer.tool_name, active_guard, with_empty_batch=True)

        warnings: list[Finding] = []
        results: list[RunItemResult | None] = [None] * len(goal_refs)
        committed: list[RunItemResult | None] = [None] * len(goal_refs)
        pending: list[tuple[int, str, bytes]] = []
        seen_pending_goal: dict[str, int] = {}
        duplicate_of: dict[int, int] = {}
        has_errors = False

        for idx, ref in enumerate(goal_refs):
            if active_guard.is_interrupted():
                break
            goal_sha: str | None = None
            try:
                goal_sha = store.resolve_goal_ref(ref, warnings=warnings)
                goal_bytes = store.read_object_bytes(goal_sha)
                existing_records = store.get_records(goal_sha, warnings=warnings)
            except ReefError as exc:
                warnings.extend(exc.warnings)
                item, finding = _record_goal_error(
                    ref, format_text_scalar(ref), goal_sha, exc.kind, exc.message, notes=exc.notes
                )
                warnings.append(finding)
                results[idx] = item
                has_errors = True
                continue
            except OSError as exc:
                err_kind = (
                    "reef.missing-file" if isinstance(exc, FileNotFoundError) else "reef.io-error"
                )
                item, finding = _record_goal_error(
                    ref, format_text_scalar(ref), goal_sha, err_kind, str(exc)
                )
                warnings.append(finding)
                results[idx] = item
                has_errors = True
                continue

            if not rerun:
                matched = _find_matching_tool_record(
                    existing_records,
                    producer.name,
                    planned_argv,
                    tool.sha256,
                    ignore_signal_none=True,
                    require_run_origin=True,
                )
                if matched is not None:
                    warnings.append(
                        Finding(
                            "warning",
                            "reef.run-skipped",
                            f"skipped goal {goal_sha[:8]}: matching record {matched.sha[:8]}",
                            notes=(f"goal={goal_sha} record={matched.sha}",),
                            fields=(("goal", goal_sha), ("record", matched.sha)),
                        )
                    )
                    skipped_item = RunItemResult(goal=goal_sha, skipped=True, record=matched)
                    results[idx] = skipped_item
                    committed[idx] = skipped_item
                    continue
                if goal_sha in seen_pending_goal:
                    duplicate_of[idx] = seen_pending_goal[goal_sha]
                    continue
                seen_pending_goal[goal_sha] = idx
            pending.append((idx, goal_sha, goal_bytes))

        tool_lock = threading.Lock()
        current_tool = tool
        current_tool_producer = make_tool_producer(
            producer.name, planned_argv, tool.name, tool.version, tool.sha256
        )
        init_stat = tool.binary.stat()
        last_stat_sig = (
            init_stat.st_size,
            init_stat.st_mtime_ns,
            init_stat.st_ctime_ns,
            init_stat.st_ino,
        )

        def _make_batch(items_seq: Sequence[RunItemResult | None]) -> RunBatchResult:
            return RunBatchResult(
                items=tuple(item for item in items_seq if item is not None),
                warnings=dedup_findings(warnings),
                has_errors=has_errors,
            )

        scratch = _ScratchTracker(store.root / "tmp", f"run-{producer.name}-")

        def current_tool_snapshot() -> tuple[ToolInfo, dict[str, Any]]:
            nonlocal current_tool, current_tool_producer, last_stat_sig
            st = tool.binary.stat()
            stat_sig = (st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino)
            with tool_lock:
                if stat_sig != last_stat_sig:
                    actual_sha = hash_file_sha256(tool.binary, tool.name)
                    if actual_sha != current_tool.sha256:
                        new_version = probe_tool_version(tool.binary, tool.name, cancel=cancel)
                        current_tool = ToolInfo(
                            name=tool.name,
                            binary=tool.binary,
                            version=new_version,
                            sha256=actual_sha,
                        )
                        current_tool_producer = make_tool_producer(
                            producer.name,
                            planned_argv,
                            current_tool.name,
                            current_tool.version,
                            current_tool.sha256,
                        )
                    last_stat_sig = stat_sig
                return current_tool, current_tool_producer

        def execute_one(
            idx: int, goal_sha: str, goal_bytes: bytes
        ) -> tuple[RunItemResult, Finding | None]:
            try:
                with scratch.dir() as scratch_dir:
                    run_tool, tool_producer = current_tool_snapshot()
                    output = producer.run(
                        run_tool,
                        goal_bytes,
                        tool_options,
                        scratch_dir,
                        cancel=cancel,
                    )
                    with store_write_lock:
                        if cancel.is_cancelled():
                            raise RunCancelledError()
                        output_shas = {
                            role: store.put_bytes(blob) for role, blob in output.outputs.items()
                        }
                        rec_sha = store.add_record(
                            goal_sha,
                            output.reading,
                            tool_producer,
                            under=output.under,
                            reason=output.reason,
                            details=output.details,
                            output_shas=output_shas,
                            host=host_label,
                            start_ms=output.start_ms,
                            wall_ms=output.wall_ms,
                            origin="run",
                        )
                        stored_data, stored_raw = store.read_json_object(rec_sha)
                        item = RunItemResult(
                            goal=goal_sha,
                            skipped=False,
                            record=StoredRecord(sha=rec_sha, data=stored_data, raw=stored_raw),
                        )
                        committed[idx] = item
                    return item, None
            except RunCancelledError:
                return (
                    RunItemResult(
                        goal=goal_sha,
                        skipped=False,
                        error="cancelled",
                        error_kind="reef.interrupted",
                    ),
                    None,
                )
            except ReefError as exc:
                return _record_goal_error(
                    goal_sha, goal_sha[:8], goal_sha, exc.kind, exc.message, notes=exc.notes
                )
            except OSError as exc:
                err_kind = (
                    "reef.missing-file" if isinstance(exc, FileNotFoundError) else "reef.io-error"
                )
                return _record_goal_error(goal_sha, goal_sha[:8], goal_sha, err_kind, str(exc))

        if pending:
            executor = ThreadPoolExecutor(max_workers=min(jobs, len(pending)))
            completed_all = False
            try:
                future_to_idx: dict[Future[tuple[RunItemResult, Finding | None]], int] = {
                    executor.submit(execute_one, idx, goal_sha, goal_bytes): idx
                    for idx, goal_sha, goal_bytes in pending
                }
                unfinished = set(future_to_idx)
                while unfinished and not active_guard.is_interrupted():
                    done, unfinished = concurrent.futures.wait(
                        unfinished, timeout=0.05, return_when=concurrent.futures.FIRST_COMPLETED
                    )
                    for done_fut in done:
                        item, err_finding = done_fut.result()
                        results[future_to_idx[done_fut]] = item
                        if err_finding is not None:
                            warnings.append(err_finding)
                            has_errors = True
                completed_all = not active_guard.is_interrupted() and not unfinished
                if completed_all:
                    executor.shutdown(wait=True)
            except BaseException:
                if not completed_all:
                    _teardown_executor(executor, cancel, store_write_lock, scratch)
                raise
            if not completed_all:
                _teardown_executor(executor, cancel, store_write_lock, scratch)
                raise RunInterrupted(active_guard.exit_code or 130, batch=_make_batch(committed))

    for dup_idx, first_idx in duplicate_of.items():
        first_res = results[first_idx]
        assert first_res is not None
        if first_res.error is not None:
            results[dup_idx] = RunItemResult(
                goal=first_res.goal,
                skipped=False,
                error=first_res.error,
                error_kind=first_res.error_kind or "reef.tool-error",
            )
            continue
        assert first_res.record is not None
        warnings.append(
            Finding(
                "warning",
                "reef.run-skipped",
                f"skipped goal {first_res.goal[:8]}: matching record {first_res.record_sha[:8]}",
                notes=(f"goal={first_res.goal} record={first_res.record_sha}",),
                fields=(("goal", first_res.goal), ("record", first_res.record_sha)),
            )
        )
        results[dup_idx] = RunItemResult(goal=first_res.goal, skipped=True, record=first_res.record)

    return _make_batch(results)


def split_goal(
    store: Store,
    goal_ref: str,
    producer_name: str,
    tool_options: Sequence[str],
    *,
    rerun: bool = False,
    guard: InterruptGuard | None = None,
) -> SplitResult:
    """Split a goal using a registered split producer and record a derivation."""
    producer = get_split_producer(producer_name)
    planned_argv = producer.plan_argv(tool_options)
    warnings: list[Finding] = []
    goal_sha = store.resolve_goal_ref(goal_ref, warnings=warnings)
    goal_bytes = store.read_object_bytes(goal_sha)
    existing_derivs = store.get_derivations(goal_sha, warnings=warnings)

    with contextlib.ExitStack() as stack:
        active_guard = guard if guard is not None else stack.enter_context(InterruptGuard())
        cancel = active_guard.cancel
        store_write_lock = active_guard.store_write_lock

        tool = _probe_tool_or_interrupt(producer.tool_name, active_guard)

        if not rerun:
            matched = _find_matching_tool_record(
                existing_derivs, producer.name, planned_argv, tool.sha256
            )
            if matched is not None:
                warnings.append(
                    Finding(
                        "warning",
                        "reef.split-skipped",
                        f"goal {goal_sha} already split by {producer.name} "
                        "with matching argv and tool sha256",
                        fields=(("goal", goal_sha), ("derivation", matched.sha)),
                    )
                )
                return SplitResult(
                    derivation=matched,
                    skipped=True,
                    warnings=dedup_findings(warnings),
                    created=False,
                )

        scratch = _ScratchTracker(store.root / "tmp", "split-")
        committed_result: SplitResult | None = None

        def _run_and_record() -> SplitResult:
            nonlocal committed_result
            with scratch.dir() as scratch_dir:
                split_out = producer.split(
                    tool,
                    goal_bytes,
                    tool_options,
                    scratch_dir,
                    cancel=cancel,
                )
                with store_write_lock:
                    if cancel.is_cancelled():
                        raise RunCancelledError()
                    subgoal_inputs = [
                        SubgoalInput(
                            role=sg.role, goal_sha=store.put_bytes(sg.goal_bytes), fields=sg.fields
                        )
                        for sg in split_out.subgoals
                    ]
                    output_shas = {
                        role: store.put_bytes(data) for role, data in split_out.outputs.items()
                    }
                    call_entries = [
                        {
                            "argv": list(c.argv),
                            "exit": c.exit_code,
                            "stdout": store.put_bytes(c.stdout),
                            "stderr": store.put_bytes(c.stderr),
                        }
                        for c in split_out.calls
                    ]
                    prod_dict = make_tool_producer(
                        producer.name, planned_argv, tool.name, tool.version, tool.sha256
                    )
                    deriv_sha, _sub_shas, created = store.add_derivation(
                        goal_sha,
                        split_out.relation,
                        split_out.support,
                        prod_dict,
                        subgoal_inputs,
                        notes=split_out.notes,
                        output_shas=output_shas,
                        calls=call_entries if call_entries else None,
                        discharges=split_out.discharges,
                    )
                    stored_data, stored_raw = store.read_json_object(deriv_sha)
                    res = SplitResult(
                        derivation=StoredRecord(sha=deriv_sha, data=stored_data, raw=stored_raw),
                        skipped=False,
                        warnings=dedup_findings(warnings),
                        created=created,
                    )
                    committed_result = res
                return res

        executor = ThreadPoolExecutor(max_workers=1)
        completed_ok = False
        try:
            fut = executor.submit(_run_and_record)
            while not fut.done() and not active_guard.is_interrupted():
                concurrent.futures.wait([fut], timeout=0.05)
            if fut.done() and not active_guard.is_interrupted():
                try:
                    result = fut.result()
                    completed_ok = True
                    executor.shutdown(wait=True)
                    return result
                except RunCancelledError as exc:
                    _teardown_executor(executor, cancel, store_write_lock, scratch)
                    raise RunInterrupted(
                        active_guard.exit_code or 130, split_result=committed_result
                    ) from exc
        except BaseException as exc:
            if not isinstance(exc, RunInterrupted):
                _teardown_executor(executor, cancel, store_write_lock, scratch)
            raise
        if not completed_ok:
            _teardown_executor(executor, cancel, store_write_lock, scratch)
        raise RunInterrupted(active_guard.exit_code or 130, split_result=committed_result)
