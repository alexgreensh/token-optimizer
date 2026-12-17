"""Bound one transcript scan that runs inside a hook (#378).

The UserPromptSubmit runner's shared deadline ends the process from a watchdog
thread, but a quality-score scan of a large transcript used to run unbounded
inside one phase: on an 81 MB transcript under disk pressure it took ~8.7 s on
its own and left almost no room before the host's 20 s kill. A caller arms a
bound around the scan; ``quality_checkpoint.lines`` checks it on every line.

Two limits, both optional:
  * ``seconds``: the scan stops once this much wall time has passed.
  * ``max_bytes``: the scan refuses up front when more than this many bytes are
    left to read, so a doomed scan costs one ``fstat`` instead of the IO.

A stopped scan raises ``ScanBudgetExceeded``. It is deliberately NOT an
``OSError`` (the parser turns those into an "unreadable" score it would cache):
a partial scan has no score, so the caller writes nothing and the next prompt,
SessionStart or PostToolUse refresh scores the session instead.

Unarmed (every caller outside the runner), ``check`` is a no-op.
"""
from __future__ import annotations

import os
import threading
import time
from contextlib import contextmanager

class _Bound(threading.local):
    # A class default keeps the unarmed per-line check a plain attribute read
    # (a getattr miss on a bare threading.local costs about twice as much).
    limit = None


_LOCAL = _Bound()


class ScanBudgetExceeded(Exception):
    """A bounded transcript scan ran out of time or bytes."""

    def __init__(self, reason: str, bytes_read: int):
        super().__init__(f"transcript scan stopped: {reason} after {bytes_read} bytes")
        self.reason = reason
        self.bytes_read = bytes_read


@contextmanager
def bounded(seconds: float | None = None, max_bytes: int | None = None):
    """Arm a bound for scans started on this thread inside the block."""
    previous = _LOCAL.limit
    end = time.monotonic() + max(0.0, float(seconds)) if seconds is not None else None
    cap = int(max_bytes) if max_bytes else None
    _LOCAL.limit = (end, cap)
    try:
        yield
    finally:
        _LOCAL.limit = previous


def armed() -> bool:
    return _LOCAL.limit is not None


def check_start(handle) -> None:
    """Refuse a scan whose unread remainder already exceeds the byte cap."""
    limit = _LOCAL.limit
    if limit is None or limit[1] is None:
        return
    try:
        left = os.fstat(handle.fileno()).st_size - handle.tell()
    except (OSError, AttributeError, ValueError):
        return
    if left > limit[1]:
        raise ScanBudgetExceeded("byte cap", 0)


def check(bytes_read: int) -> None:
    """Raise once the armed bound is spent. Cheap enough for every line."""
    limit = _LOCAL.limit
    if limit is None:
        return
    end, cap = limit
    if cap is not None and bytes_read > cap:
        raise ScanBudgetExceeded("byte cap", bytes_read)
    if end is not None and time.monotonic() >= end:
        raise ScanBudgetExceeded("deadline", bytes_read)
