"""
Wall-clock timeouts for processing steps.

Uses SIGALRM, so it only enforces limits on Unix in the main thread; elsewhere
it runs the block without a limit and logs a warning once. Nested timeouts are
supported: the inner one never extends the outer deadline, and the outer
deadline is restored when the inner block ends.
"""
import logging
import signal
import threading
import time
from contextlib import contextmanager
from typing import Iterator

logger = logging.getLogger(__name__)
_warned = False


class TimeoutError(Exception):
    """Raised when a block runs past its time limit."""


def _can_use_alarm() -> bool:
    return hasattr(signal, "SIGALRM") and threading.current_thread() is threading.main_thread()


@contextmanager
def timeout_context(seconds: float) -> Iterator[None]:
    """Raise TimeoutError if the block runs longer than ``seconds`` (<= 0 means no limit)."""
    global _warned
    if seconds is None or seconds <= 0:
        yield
        return
    if not _can_use_alarm():
        if not _warned:
            logger.warning("Timeouts are not enforced outside the main thread on Unix")
            _warned = True
        yield
        return

    def handler(signum, frame):
        raise TimeoutError(f"Operation timed out after {seconds} seconds")

    start = time.monotonic()
    old_handler = signal.signal(signal.SIGALRM, handler)
    outer_remaining, _ = signal.setitimer(signal.ITIMER_REAL, 0)
    limit = seconds if outer_remaining <= 0 else min(seconds, outer_remaining)
    signal.setitimer(signal.ITIMER_REAL, limit)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old_handler)
        if outer_remaining > 0:
            # Re-arm the outer deadline minus the time spent here (at least a tick).
            left = outer_remaining - (time.monotonic() - start)
            signal.setitimer(signal.ITIMER_REAL, max(left, 0.001))


class TimeoutManager:
    """Tier timeouts taken from settings."""

    def __init__(self, settings):
        self.settings = settings

    def timeout_for_tier(self, tier: str) -> int:
        return self.settings.get_timeout_for_tier(tier)

    def timeout_context(self, seconds: float):
        return timeout_context(seconds)
