"""Resume the full quality scan at the end of the last one.

``quality_checkpoint`` can only resume at a compaction, so a session that never
compacted was read from the start on every refresh: seconds on a long one, and
a prompt whose scan is time-bounded then never refreshed its score at all.
This keeps the scan's whole state next to the quality cache, so the next
refresh reads the new lines only and returns what a scan from the start would.

The state file is a cache. A missing, damaged or outdated one, or a transcript
that was replaced, truncated or changed in the last 4 KB before the bookmark,
means one scan from the start. An edit further back that keeps the file's inode
is not noticed, as with ``quality_checkpoint``: hosts only append.
Decision snippets are left out (their count is what the score uses).
"""
from __future__ import annotations

import contextlib
import json
import os
import tempfile
import threading
from pathlib import Path

from . import quality_checkpoint

VERSION = 1
# Rewriting the state costs about as much as re-reading this much transcript.
_MIN_NEW_BYTES = 64 * 1024
_ROWS = ("reads", "writes", "tool_results", "system_reminders", "messages",
         "agent_dispatches", "decisions")
_PLAIN = ("tool_result_meta", "tool_name_by_id", "context_tokens", "safe_pause", "window_offset")
_ACTIVE = threading.local()


def path_for(cache_path) -> Path:
    cache_path = Path(cache_path)
    return cache_path.with_name(cache_path.name.replace("quality-cache-", "quality-resume-", 1))


class _Slot:
    def __init__(self, path):
        self.path = path
        self.offset = None  # where the stored state ends; None: nothing usable stored

    def restore(self, handle):
        """Return the stored scan state with ``handle`` at its end, or None at 0."""
        try:
            if self.path.is_symlink():
                return None
            state = json.loads(self.path.read_text(encoding="utf-8"))
            if state["version"] != VERSION:
                return None
            window = state["window"]
            state["window"] = dict(
                {key: [tuple(row) for row in window[key]] for key in _ROWS},
                **{key: window[key] for key in _PLAIN})
            for key in ("idx", "compactions", "tool_calls", "model", "first_ts", "last_ts", "cwd", "boundary"):
                state[key]
        except (OSError, ValueError, KeyError, TypeError):
            return None
        rec = quality_checkpoint.restore(handle, state)
        if rec is None:
            return None
        state["rec"] = rec
        self.offset = state["offset"]
        return state

    def save(self, handle, rec, window, **values):
        """Store the state at ``handle``'s position. Only ever at a line end:
        a line still being written must be read again once it is whole."""
        offset = handle.tell()
        if not offset or (self.offset is not None and 0 <= offset - self.offset < _MIN_NEW_BYTES):
            return
        handle.seek(offset - 1)
        if handle.read(1) != b"\n":
            handle.seek(offset)
            return
        temporary = None
        try:
            window = dict(window, decisions=[(index, "") for index, _text in window["decisions"]])
            state = quality_checkpoint.save(handle, offset, rec, version=VERSION, window=window, **values)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, temporary = tempfile.mkstemp(dir=str(self.path.parent), suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(state, stream, separators=(",", ":"))
            os.replace(temporary, str(self.path))
            temporary = None
            self.offset = offset
        except (OSError, TypeError, ValueError):
            pass  # no state: the next refresh scans from the start
        finally:
            if temporary is not None:
                with contextlib.suppress(OSError):
                    os.unlink(temporary)


@contextlib.contextmanager
def beside(cache_path):
    """Scans on this thread inside the block resume from, and store, the state
    belonging to ``cache_path``. The caller holds that cache's lease."""
    previous = getattr(_ACTIVE, "slot", None)
    _ACTIVE.slot = _Slot(path_for(cache_path))
    try:
        yield
    finally:
        _ACTIVE.slot = previous


def keep_partial(records, store, handle):
    """Pass ``records`` on. When a hook's time bound (#378) stops the scan, store
    what was read first, so the next refresh goes on from there."""
    try:
        yield from records
    except quality_checkpoint.ScanBudgetExceeded:
        store(handle)
        raise


def active():
    return getattr(_ACTIVE, "slot", None)
