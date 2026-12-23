"""On Windows with Python 3.12+, os.stat gives a file's creation time as ctime and os.fstat
the time of its last change. An unchanged file has to count as delivered all the same.
"""
import hashlib
import os
import sys
import time
from types import SimpleNamespace

import pytest

from test_delta_negative_savings_guard import SCRIPTS

FIELDS = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns", "st_mode")
TEXT = "one line\nand another\n"


@pytest.fixture()
def note(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    path = tmp_path / "note.txt"
    path.write_bytes(TEXT.encode())
    real = os.fstat

    def windows_fstat(fd):
        info = real(fd)
        fields = {name: getattr(info, name) for name in FIELDS}
        return SimpleNamespace(**dict(fields, st_ctime_ns=info.st_ctime_ns + 100))

    monkeypatch.setattr(os, "fstat", windows_fstat)
    return path


def grown(path):
    path.write_bytes(TEXT.encode() + b"a third\n")


def newer(path):
    """Same size, another content, a newer time."""
    before = os.stat(path)
    path.write_bytes(TEXT.upper().encode())
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 10**9))


def restored(path):
    """Same size, another content, the old time put back. Only a path's ctime shows it."""
    before = os.stat(path)
    time.sleep(0.02)  # past one step of the clock that sets ctime
    path.write_bytes(TEXT.upper().encode())
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))


POSIX = pytest.mark.skipif(sys.platform == "win32", reason="a path's ctime is its creation time there")
CHANGES = [grown, newer, pytest.param(restored, marks=POSIX)]


def test_an_unchanged_file_is_accepted(note):
    import read_delivery
    assert read_delivery.snapshot(note, os.stat(note)) == TEXT


@pytest.mark.parametrize("change", CHANGES)
def test_a_changed_file_is_refused(note, change):
    import read_delivery
    before = os.stat(note)
    change(note)
    assert read_delivery.snapshot(note, before) is None


def quick_route(tmp_path, path, change=None):
    """What the short route after a Read stores; the file may change right after its first look."""
    import hook_posttool_fast
    import read_delivery
    from session_store import SessionStore
    sid, real, look = "windows-ctime", os.path.realpath(path), os.stat
    ticket = read_delivery.pending("toolu_a", 0, 0, look(real))
    store = SessionStore(sid, snapshot_dir=tmp_path)
    store.upsert_file_entry(real, {
        "mtime_ns": 0, "size_bytes": 0, "ranges_seen": [], "tokens_est": 0, "read_count": 1,
        "last_access": 0, "last_tool_use_id": "toolu_a", "pending_read": ticket})
    todo = [change] if change else []

    def stat(target, *args, **kwargs):
        info = look(target, *args, **kwargs)
        if todo and str(target) == real:
            todo.pop()(path)
        return info

    os.stat = stat
    try:
        hook_posttool_fast._fast_confirm_read(str(tmp_path), {
            "tool_name": "Read", "tool_use_id": "toolu_a", "session_id": sid,
            "tool_input": {"file_path": str(path)},
            "tool_response": TEXT if change in (None, grown) else TEXT.upper()})
    finally:
        os.stat = look
    assert not todo
    entry = store.get_file_entry(real)
    store.close()
    return entry


def test_the_short_route_confirms_an_unchanged_file(note, tmp_path):
    entry = quick_route(tmp_path, note)
    assert entry["ranges_seen"] == [[0, 0]] and not entry["pending_read"]
    assert entry["content_hash"] == hashlib.sha256(TEXT.encode()).hexdigest()


@pytest.mark.parametrize("change", CHANGES)
def test_the_short_route_does_not_confirm_a_changed_file(note, tmp_path, change):
    entry = quick_route(tmp_path, note, change)
    assert entry["ranges_seen"] == [] and entry["pending_read"] and not entry["content_hash"]
