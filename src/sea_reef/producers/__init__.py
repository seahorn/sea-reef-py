"""Producer framework and registry for running external verification tools."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from sea_reef.canonical import is_int64
from sea_reef.errors import ReefError

_STRIPPED_ENV_VARS = ("SEA_LOG", "SEA_LOG_FILE", "SEA_MLIR_PROFILE_PATH")


class SanitizeDepthError(ValueError):
    """Raised when structured tool output exceeds sanitize_no_floats max_depth."""


class AbortEmitError(BaseException):
    """Raised on a second signal while flushing interrupted command output."""

    def __init__(self, signum: int) -> None:
        super().__init__(f"aborted output flush (signal {signum})")
        self.signum = signum


class RunCancelledError(Exception):
    """Internal exception raised when a running tool subprocess is cancelled."""


class RunInterrupted(Exception):
    """Raised when a producer batch or split is aborted by SIGINT, SIGTERM, or SIGHUP."""

    def __init__(
        self,
        exit_code: int,
        batch: Any = None,
        *,
        split_result: Any = None,
    ) -> None:
        super().__init__(f"run interrupted (exit {exit_code})")
        self.exit_code = exit_code
        self.batch = batch
        self.split_result = split_result


def _pgid_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


class RunCancel:
    """Thread-safe cancellation coordinator for active producer subprocesses."""

    def __init__(self, *, interrupt_check: Callable[[], bool] | None = None) -> None:
        self._cancelled = threading.Event()
        self._lock = threading.Lock()
        self._procs: dict[int, subprocess.Popen[bytes]] = {}
        self._active_pgids: set[int] = set()
        self._interrupt_check = interrupt_check

    def is_cancelled(self) -> bool:
        """Return True if cancellation has been requested."""
        if self._cancelled.is_set():
            return True
        if self._interrupt_check is not None and self._interrupt_check():
            self.request_cancel()
            return True
        return False

    def register(self, proc: subprocess.Popen[bytes]) -> bool:
        """Register an active tool subprocess unless already cancelled."""
        with self._lock:
            if self._cancelled.is_set():
                return False
            self._procs[proc.pid] = proc
            self._active_pgids.add(proc.pid)
            return True

    def unregister(self, proc: subprocess.Popen[bytes]) -> None:
        """Unregister a finished tool subprocess."""
        with self._lock:
            self._procs.pop(proc.pid, None)
            if not self._cancelled.is_set() or not _pgid_alive(proc.pid):
                self._active_pgids.discard(proc.pid)

    def _signal_pgid(self, pgid: int, sig: int) -> None:
        try:
            os.killpg(pgid, sig)
        except OSError:
            with self._lock:
                proc = self._procs.get(pgid)
            if proc is not None:
                try:
                    if sig == signal.SIGKILL:
                        proc.kill()
                    else:
                        proc.terminate()
                except OSError:
                    pass

    def request_cancel(self) -> None:
        """Mark run cancelled and send SIGTERM to all active tool process groups."""
        self._cancelled.set()
        with self._lock:
            pgids = set(self._active_pgids) | set(self._procs)
        for pgid in pgids:
            self._signal_pgid(pgid, signal.SIGTERM)

    def force_kill_remaining(self, timeout: float = 0.5) -> None:
        """Wait briefly for terminated process groups to exit, then SIGKILL any survivors."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                pgids = list(set(self._active_pgids) | set(self._procs))
            alive = [
                pgid
                for pgid in pgids
                if (pgid in self._procs and self._procs[pgid].poll() is None) or _pgid_alive(pgid)
            ]
            if not alive:
                with self._lock:
                    self._active_pgids.clear()
                return
            time.sleep(0.02)
        with self._lock:
            pgids = list(set(self._active_pgids) | set(self._procs))
        for pgid in pgids:
            self._signal_pgid(pgid, signal.SIGKILL)
        with self._lock:
            for pgid in list(self._active_pgids):
                if not _pgid_alive(pgid):
                    self._active_pgids.discard(pgid)


class InterruptGuard:
    """CLI-owned non-raising signal guard and shared store write gate."""

    def __init__(self) -> None:
        self.cancel = RunCancel(interrupt_check=lambda: self._signum is not None)
        self.store_write_lock = threading.Lock()
        self._signum: int | None = None
        self._signal_count: int = 0
        self._emit_phase: bool = False
        self._prev_handlers: dict[int, Any] = {}
        self._is_main = threading.current_thread() is threading.main_thread()

    def __enter__(self) -> InterruptGuard:
        if self._is_main:
            sigs: list[int] = [signal.SIGINT, signal.SIGTERM]
            if hasattr(signal, "SIGHUP"):
                sigs.append(signal.SIGHUP)
            for signum in sigs:
                prev = signal.getsignal(signum)
                if prev == signal.SIG_IGN:
                    continue
                self._prev_handlers[signum] = prev
                signal.signal(signum, self._on_signal)
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        if self._is_main and self._prev_handlers:
            for signum, handler in self._prev_handlers.items():
                signal.signal(signum, handler)
            self._prev_handlers.clear()

    def _on_signal(self, signum: int, _frame: Any) -> None:
        if self._signum is None:
            self._signum = signum
        self._signal_count += 1
        if self._emit_phase and self._signal_count >= 2:
            raise AbortEmitError(signum)

    @property
    def signum(self) -> int | None:
        """Return the first received signal number, if any."""
        return self._signum

    @property
    def exit_code(self) -> int | None:
        """Return 128 + signum if interrupted by a signal, else None."""
        sig = self._signum
        return None if sig is None else 128 + sig

    def is_interrupted(self) -> bool:
        """Return True if a signal was caught or cancellation was requested."""
        return self._signum is not None or self.cancel.is_cancelled()

    def begin_emit(self) -> None:
        """Switch to emit phase so a second signal aborts blocked output flushes."""
        self._emit_phase = True


def _close_proc_pipes(proc: subprocess.Popen[bytes]) -> None:
    """Close subprocess stdio pipes to unblock reader threads on teardown."""
    for pipe in (proc.stdin, proc.stdout, proc.stderr):
        if pipe is not None:
            with contextlib.suppress(OSError, ValueError):
                pipe.close()


def _kill_pgid_bounded(proc: subprocess.Popen[bytes], *, sigterm_first: bool = True) -> None:
    """Terminate proc's process group with a bounded 0.5s wait before SIGKILL."""
    if sigterm_first:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except OSError:
            with contextlib.suppress(OSError):
                proc.terminate()
    deadline = time.monotonic() + 0.5
    while time.monotonic() < deadline:
        if proc.poll() is not None and not _pgid_alive(proc.pid):
            return
        time.sleep(0.02)
    if proc.poll() is None or _pgid_alive(proc.pid):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            with contextlib.suppress(OSError):
                proc.kill()
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=0.5)


def run_tool_subprocess(
    cmd: Sequence[str],
    *,
    executable: Path,
    input_bytes: bytes | None,
    cwd: Path,
    env: Mapping[str, str],
    cancel: RunCancel | None = None,
) -> tuple[int, bytes, bytes]:
    """Run one tool subprocess in its own process group with cancellation support."""
    if cancel is not None and cancel.is_cancelled():
        raise RunCancelledError()
    proc = subprocess.Popen(
        list(cmd),
        executable=str(executable),
        stdin=subprocess.PIPE if input_bytes is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=cwd,
        env=dict(env),
        start_new_session=True,
    )
    if cancel is None:
        try:
            stdout_bytes, stderr_bytes = proc.communicate(input=input_bytes)
        except BaseException:
            _kill_pgid_bounded(proc, sigterm_first=True)
            _close_proc_pipes(proc)
            raise
        return proc.returncode, stdout_bytes, stderr_bytes

    if not cancel.register(proc):
        _kill_pgid_bounded(proc, sigterm_first=True)
        _close_proc_pipes(proc)
        raise RunCancelledError()

    done = threading.Event()
    stdout_stderr: tuple[bytes, bytes] | None = None
    comm_exc: BaseException | None = None

    def _communicate() -> None:
        nonlocal stdout_stderr, comm_exc
        try:
            stdout_stderr = proc.communicate(input=input_bytes)
        except BaseException as exc:
            comm_exc = exc
        finally:
            done.set()

    comm_thread = threading.Thread(target=_communicate, daemon=True)
    comm_thread.start()
    try:
        while not done.wait(0.02):
            if cancel.is_cancelled():
                break
    except BaseException:
        _kill_pgid_bounded(proc, sigterm_first=True)
        _close_proc_pipes(proc)
        done.wait(0.15)
        raise
    finally:
        cancel.unregister(proc)

    if cancel.is_cancelled():
        deadline = time.monotonic() + 0.5
        while not done.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            done.wait(min(0.02, remaining))
        if not done.is_set() or _pgid_alive(proc.pid):
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                with contextlib.suppress(OSError):
                    proc.kill()
            done.wait(0.15)
        if not done.is_set():
            _close_proc_pipes(proc)
            done.wait(0.15)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=0.5)
        raise RunCancelledError()

    if comm_exc is not None:
        _kill_pgid_bounded(proc, sigterm_first=True)
        _close_proc_pipes(proc)
        raise comm_exc
    if stdout_stderr is None:
        raise RuntimeError("subprocess communication ended without output")
    return proc.returncode, stdout_stderr[0], stdout_stderr[1]


@dataclass(frozen=True, slots=True)
class ToolInfo:
    """Resolved external tool binary metadata."""

    name: str
    binary: Path
    version: str
    sha256: str


@dataclass(frozen=True, slots=True)
class ProducerOutput:
    """Normalized result returned by a RunProducer execution."""

    reading: str
    reason: str | None
    under: tuple[str, ...]
    details: dict[str, Any]
    outputs: dict[str, bytes]
    wall_ms: int
    start_ms: int


@dataclass(frozen=True, slots=True)
class ToolCallOutput:
    """One executed tool invocation captured by a producer."""

    argv: tuple[str, ...]
    exit_code: int
    stdout: bytes
    stderr: bytes


@dataclass(frozen=True, slots=True)
class SplitSubgoal:
    """One child subgoal produced by a SplitProducer."""

    role: str
    goal_bytes: bytes
    fields: dict[str, Any]


@dataclass(frozen=True, slots=True)
class SplitOutput:
    """Normalized derivation result returned by a SplitProducer."""

    relation: str
    support: str
    subgoals: tuple[SplitSubgoal, ...]
    outputs: dict[str, bytes]
    notes: str | None = None
    calls: tuple[ToolCallOutput, ...] = ()
    discharges: tuple[str, ...] = ()


class RunProducer(Protocol):
    """Protocol implemented by run producers in sea_reef.producers."""

    name: str
    tool_name: str

    def plan_argv(self, tool_options: Sequence[str]) -> list[str]:
        """Validate tool_options and return the canonical planned argv."""
        ...

    def run(
        self,
        tool: ToolInfo,
        goal_bytes: bytes,
        tool_options: Sequence[str],
        scratch_dir: Path,
        *,
        cancel: RunCancel | None = None,
    ) -> ProducerOutput:
        """Execute tool on goal_bytes inside scratch_dir and classify the result."""
        ...


class SplitProducer(Protocol):
    """Protocol implemented by split producers in sea_reef.producers."""

    name: str
    tool_name: str

    def plan_argv(self, tool_options: Sequence[str]) -> list[str]:
        """Validate tool_options and return the canonical planned argv."""
        ...

    def split(
        self,
        tool: ToolInfo,
        goal_bytes: bytes,
        tool_options: Sequence[str],
        scratch_dir: Path,
        *,
        cancel: RunCancel | None = None,
    ) -> SplitOutput:
        """Execute tool on goal_bytes inside scratch_dir and return split parts."""
        ...


def clean_tool_env() -> dict[str, str]:
    """Return a copy of the environment without logging/profiling overrides."""
    env = dict(os.environ)
    for var in _STRIPPED_ENV_VARS:
        env.pop(var, None)
    return env


def find_tool_binary(tool_name: str) -> Path:
    """Locate an executable tool binary via SEA_BIN first, then PATH."""
    sea_bin = os.environ.get("SEA_BIN", "").strip()
    if sea_bin:
        candidate = Path(sea_bin) / tool_name
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    found = shutil.which(tool_name)
    if found is not None:
        candidate = Path(found)
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    raise ReefError("reef.tool-not-found", f"tool binary not found: {tool_name}")


def hash_file_sha256(binary: Path, tool_name: str | None = None) -> str:
    """Return the hex sha256 digest of a tool executable file."""
    label = tool_name if tool_name is not None else binary.name
    try:
        with binary.open("rb") as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest()
    except OSError as exc:
        raise ReefError("reef.tool-error", f"failed to read tool binary {label}: {exc}") from exc


def probe_tool_version(
    binary: Path,
    tool_name: str,
    *,
    cancel: RunCancel | None = None,
) -> str:
    """Run `<tool_name> --version` and return its first non-empty output line."""
    try:
        returncode, stdout_bytes, _stderr_bytes = run_tool_subprocess(
            [tool_name, "--version"],
            executable=binary,
            input_bytes=None,
            cwd=binary.parent,
            env=clean_tool_env(),
            cancel=cancel,
        )
    except OSError as exc:
        raise ReefError(
            "reef.tool-error", f"failed to execute {tool_name} --version: {exc}"
        ) from exc

    if returncode != 0:
        raise ReefError(
            "reef.tool-error",
            f"{tool_name} --version failed with exit status {returncode}",
        )

    stdout_text = stdout_bytes.decode("utf-8", errors="replace")
    for line in stdout_text.splitlines():
        stripped = line.strip()
        if stripped:
            return stripped
    return "unknown"


def probe_tool(tool_name: str, *, cancel: RunCancel | None = None) -> ToolInfo:
    """Resolve tool_name, hash its binary bytes, and read its --version line."""
    binary = find_tool_binary(tool_name)
    binary_sha = hash_file_sha256(binary, tool_name)
    version = probe_tool_version(binary, tool_name, cancel=cancel)
    return ToolInfo(name=tool_name, binary=binary, version=version, sha256=binary_sha)


def _contains_surrogate(value: Any) -> bool:
    """Return True if any string key or value in a decoded JSON tree has a surrogate."""
    if isinstance(value, str):
        if value.isascii():
            return False
        try:
            value.encode("utf-8")
            return False
        except UnicodeEncodeError:
            return True
    if isinstance(value, list):
        return any(_contains_surrogate(item) for item in value)
    if isinstance(value, dict):
        return any(_contains_surrogate(k) or _contains_surrogate(v) for k, v in value.items())
    return False


def parse_jsonl_lines_checked(raw: bytes) -> tuple[list[dict[str, Any]], bool]:
    """Decode UTF-8 JSONL bytes, returning (object_lines, had_parse_error)."""
    records: list[dict[str, Any]] = []
    had_parse_error = False
    for line in raw.decode("utf-8", errors="replace").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except (json.JSONDecodeError, ValueError, RecursionError):
            had_parse_error = True
            continue
        if isinstance(obj, dict) and not _contains_surrogate(obj):
            records.append(obj)
        else:
            had_parse_error = True
    return records, had_parse_error


def _sanitize_str(text: str) -> str:
    return text.encode("utf-8", errors="replace").decode("utf-8")


def sanitize_no_floats(value: Any, *, max_depth: int = 48) -> Any:
    """Recursively sanitize values so derived dicts remain canonical-JSON safe and bounded."""

    def _sanitize(val: Any, depth: int) -> Any:
        if val is None or isinstance(val, bool):
            return val
        if isinstance(val, str):
            return _sanitize_str(val)
        if isinstance(val, int):
            return val if is_int64(val) else str(val)
        if isinstance(val, float):
            return None
        if not isinstance(val, (list, dict)):
            return _sanitize_str(str(val))
        if depth >= max_depth:
            raise SanitizeDepthError(f"value exceeds max depth ({max_depth})")
        if isinstance(val, dict):
            return {
                k: _sanitize(v, depth + 1)
                for k, v in val.items()
                if isinstance(k, str) and k.isascii() and not isinstance(v, float)
            }
        return [_sanitize(item, depth + 1) for item in val if not isinstance(item, float)]

    return _sanitize(value, 0)


from sea_reef.producers.sea_run_fuzz import SeaRunFuzzProducer  # noqa: E402
from sea_reef.producers.sea_split_lemmas import SeaSplitLemmasProducer  # noqa: E402
from sea_reef.producers.sea_vc import SeaVcProducer  # noqa: E402

_RUN_PRODUCERS: dict[str, RunProducer] = {
    "sea-run-fuzz": SeaRunFuzzProducer(),
    "sea-vc": SeaVcProducer(),
}

_SPLIT_PRODUCERS: dict[str, SplitProducer] = {
    "sea-split-lemmas": SeaSplitLemmasProducer(),
}


def get_run_producer(name: str) -> RunProducer:
    """Return the registered RunProducer for name or raise reef.usage."""
    producer = _RUN_PRODUCERS.get(name)
    if producer is None:
        raise ReefError("reef.usage", f"unknown producer: {name}")
    return producer


def list_run_producers() -> tuple[str, ...]:
    """Return sorted names of registered run producers."""
    return tuple(sorted(_RUN_PRODUCERS))


def get_split_producer(name: str) -> SplitProducer:
    """Return the registered SplitProducer for name or raise reef.usage."""
    producer = _SPLIT_PRODUCERS.get(name)
    if producer is None:
        raise ReefError("reef.usage", f"unknown split producer: {name}")
    return producer


def list_split_producers() -> tuple[str, ...]:
    """Return sorted names of registered split producers."""
    return tuple(sorted(_SPLIT_PRODUCERS))


__all__ = [
    "AbortEmitError",
    "InterruptGuard",
    "ProducerOutput",
    "RunCancel",
    "RunCancelledError",
    "RunInterrupted",
    "RunProducer",
    "SanitizeDepthError",
    "SplitOutput",
    "SplitProducer",
    "SplitSubgoal",
    "ToolCallOutput",
    "ToolInfo",
    "clean_tool_env",
    "find_tool_binary",
    "get_run_producer",
    "get_split_producer",
    "hash_file_sha256",
    "list_run_producers",
    "list_split_producers",
    "parse_jsonl_lines_checked",
    "probe_tool",
    "probe_tool_version",
    "run_tool_subprocess",
    "sanitize_no_floats",
]
