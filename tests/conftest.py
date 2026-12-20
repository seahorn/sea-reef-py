"""Shared pytest fixtures, including per-test timeout guard."""

from __future__ import annotations

import os
import signal
from collections.abc import Iterator
from typing import Any

import pytest


class _TestTimeout(BaseException):
    """Unwind a hung test without tripping ``except OSError:`` handlers."""


@pytest.fixture(autouse=True)
def _per_test_timeout() -> Iterator[None]:
    """Fail fast with _TestTimeout if any single test hangs on POSIX."""
    if not hasattr(signal, "SIGALRM"):
        yield
        return
    timeout_s = int(os.environ.get("SEA_REEF_TEST_TIMEOUT", "60"))
    if timeout_s <= 0:
        yield
        return

    def _on_alarm(_signum: int, _frame: Any) -> None:
        raise _TestTimeout(f"test timed out after {timeout_s}s")

    prev_handler = signal.getsignal(signal.SIGALRM)
    prev_timer = signal.setitimer(signal.ITIMER_REAL, float(timeout_s))
    signal.signal(signal.SIGALRM, _on_alarm)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0.0)
        signal.signal(signal.SIGALRM, prev_handler)
        if prev_timer[0] > 0:
            signal.setitimer(signal.ITIMER_REAL, prev_timer[0], prev_timer[1])
