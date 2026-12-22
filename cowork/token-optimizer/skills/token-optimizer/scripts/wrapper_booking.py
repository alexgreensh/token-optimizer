"""Book a command wrapper's saving after its output is out.

Cursor, Grok, Copilot and Antigravity wait for the wrapper process, and the
row's writer lives in measure.py, whose import costs a second or more on a busy
machine. So the wrapper prints, forks and exits; the fork writes the row. A
fork keeps the command's output in memory: nothing extra reaches disk.

If the host kills the fork the row is lost. That under-reports, never over.
"""
from __future__ import annotations

import os
import sys


def _vm_may_vanish():
    """A cloud VM can stop with the wrapper, so its row is written first."""
    try:
        from hook_bg_queue import _is_ephemeral_vm
        return _is_ephemeral_vm()
    except Exception:
        return False


def _leave_host():
    """Drop every stream the host may be waiting on, then its process group."""
    os.setsid()
    null = os.open(os.devnull, os.O_RDWR)
    for fd in (0, 1, 2):
        os.dup2(null, fd)
    os.closerange(3, 1024)


def book(write, *, detach):
    """Run write(). With detach the caller goes on at once and a fork runs it."""
    if detach and hasattr(os, "fork") and not _vm_may_vanish():
        try:
            sys.stdout.flush()
            sys.stderr.flush()
            if os.fork():
                return
        except OSError:
            pass  # no process to spare: book in this one
        else:
            try:
                _leave_host()
                write()
            except BaseException:
                pass
            finally:
                os._exit(0)
    try:
        write()
    except Exception:
        pass
