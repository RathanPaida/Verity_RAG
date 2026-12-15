"""Per-request time budget.

Cloud Run cuts a request off at its timeout (300 s), but the code behind it keeps running: the model gateway
can wait out rate limits for minutes while nobody is listening, still spending tokens. A deadline set at the
edge (`with deadline(240)`) travels with the request through a context variable, and every place that waits or
calls a model asks it first. Research threads copy the context, so they share the same deadline.
"""
from __future__ import annotations

import contextvars
import time
from contextlib import contextmanager

_deadline: contextvars.ContextVar[float | None] = contextvars.ContextVar("verity_deadline", default=None)


class DeadlineExceeded(Exception):
    """The request's time budget is spent (or would be spent by the next wait)."""


@contextmanager
def deadline(seconds: float | None):
    """Set the budget for this request. Nested deadlines can only shorten the outer one; None or 0 = unlimited."""
    outer = _deadline.get()
    at = time.monotonic() + seconds if seconds else None
    if at is not None and outer is not None:
        at = min(at, outer)
    token = _deadline.set(at if at is not None else outer)
    try:
        yield
    finally:
        _deadline.reset(token)


def remaining() -> float | None:
    """Seconds left, or None without a deadline."""
    at = _deadline.get()
    return None if at is None else at - time.monotonic()


def check(what: str = "request") -> None:
    left = remaining()
    if left is not None and left <= 0:
        raise DeadlineExceeded(f"time budget exhausted before {what}")


def sleep(seconds: float, what: str = "retry") -> None:
    """Sleep, or give up immediately when the wait would not leave time to use its result."""
    left = remaining()
    if left is not None and seconds >= left:
        raise DeadlineExceeded(f"waiting {seconds:.0f}s for {what} would exceed the time budget ({left:.0f}s left)")
    time.sleep(seconds)


def cap_timeout_ms(default_ms: int) -> int:
    """Per-call timeout: the configured one, or less when the request has less time left."""
    left = remaining()
    return default_ms if left is None else max(1000, min(default_ms, int(left * 1000)))
