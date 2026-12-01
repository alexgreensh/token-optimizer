"""One answer per hook process: on time, or at the deadline, never both.

A runner buffers what its handlers print and writes it at the end. When a later
handler eats the shared deadline, ``HookDeadline`` ends the process; this hands
the host what the finished handlers said first.

Bounds. On time the write may block on a full pipe; the shared deadline ends it.
The late write never starts unless the whole answer fits in what the pipe or
socket can still hold, because a write cut off half way is half a JSON document.
An answer that does not fit is dropped. LATE_S bounds the wait for an on-time
write in progress, and the write; HookDeadline abandons the callback after 1 s.

A saving is counted only for an answer the host got in full: while a handler
runs, ``holding`` keeps the rows its writers (``hold``) would add, and
``delivered`` writes them after the write, before the process may end.
"""
from __future__ import annotations

import os
import stat
import struct
import sys
import threading
import time
from contextlib import contextmanager

LATE_S = 0.5
_held = None  # a list while a handler runs: its savings rows wait here


def hold(module, name, is_saving):
    """Make ``module.name`` keep a row ``is_saving(args, kwargs)`` while held."""
    write = getattr(module, name, None)
    if write is None or hasattr(write, "_held_write"):
        return

    def held(*args, **kwargs):
        rows = _held
        if rows is None or not is_saving(args, kwargs):
            return write(*args, **kwargs)
        rows.append(lambda: write(*args, **kwargs))
    held._held_write = write
    setattr(module, name, held)


@contextmanager
def holding():
    global _held
    _held = rows = []
    try:
        yield rows
    finally:
        _held = None


def write_rows(rows):
    for write in rows:
        try:
            write()
        except Exception:
            pass


def _room(fd):
    """Bytes that fit in ``fd`` now without a reader. None: no limit (a file)."""
    mode = os.fstat(fd).st_mode
    if stat.S_ISREG(mode):
        return None
    if os.name == "nt":
        return 4096  # the smallest anonymous pipe; this process wrote nothing yet
    import fcntl

    if stat.S_ISFIFO(mode):
        import termios

        queued = struct.unpack("i", fcntl.ioctl(fd, termios.FIONREAD, b"\0" * 4))[0]
        if queued:  # not ours: page accounting makes the rest unknowable
            return 0
        if sys.platform.startswith("linux"):
            return fcntl.fcntl(fd, 1032)  # F_GETPIPE_SZ
        return 65536 if sys.platform == "darwin" else 4096
    if stat.S_ISSOCK(mode):  # Node gives a hook a socket pair
        import socket

        sock = socket.socket(fileno=os.dup(fd))
        try:
            size = sock.getsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF)
        finally:
            sock.close()
        # Linux counts bookkeeping against the buffer; a quarter is safely text.
        return size // 4 if sys.platform.startswith("linux") else min(size, 8192)
    return 4096


def write_if_it_fits(fd, data, seconds=LATE_S):
    """Write all of ``data`` without waiting for a reader, or nothing."""
    room = _room(fd)
    if room is not None and len(data) > room:
        return False
    end = time.monotonic() + seconds
    was_blocking = None
    try:
        if room is not None and os.name != "nt":
            was_blocking = os.get_blocking(fd)
            os.set_blocking(fd, False)
        while data:
            try:
                data = data[os.write(fd, data):]
            except BlockingIOError:
                if time.monotonic() >= end:
                    return False
                time.sleep(0.005)
    finally:
        if was_blocking:
            os.set_blocking(fd, True)
    return True


class OneAnswer:
    """``render()`` returns the late answer as text; it runs on the deadline's
    thread while stdout is redirected, so it must not print."""

    def __init__(self, render, deadline, delivered=None):
        self._render, self._out = render, sys.stdout
        self._delivered = delivered or (lambda: None)
        self._lock, self._done = threading.Lock(), False
        if hasattr(deadline, "add_on_timeout"):
            deadline.add_on_timeout(self.late)

    def on_time(self, write, *args):
        with self._lock:  # held while writing: the deadline waits, then stays silent
            if self._done:
                return
            self._done = True
            try:
                write(*args)
                self._out.flush()
            except (OSError, ValueError):
                return  # not delivered in full: nothing it saved is counted
            self._delivered()

    def late(self):
        if not self._lock.acquire(timeout=LATE_S):
            return
        try:
            if self._done:
                return
            self._done = True
            text = self._render()
            if text and write_if_it_fits(self._out.fileno(), text.encode("utf-8", "replace")):
                self._delivered()
        except (OSError, ValueError):
            pass
        finally:
            self._lock.release()
