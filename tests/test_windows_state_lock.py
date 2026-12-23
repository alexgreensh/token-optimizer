"""Windows has no fcntl. The state files' lock held nobody back there, and side-by-side hooks lost each other's work."""
from __future__ import annotations

import errno
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "skills" / "token-optimizer" / "scripts"))

import hook_state_markers as markers  # noqa: E402
import postcompact_reread as reread  # noqa: E402
import postcompact_restore as restore  # noqa: E402


@pytest.fixture(autouse=True)
def windows_lock(monkeypatch):
    """The real msvcrt on Windows; elsewhere one that answers like it, on a real file lock."""
    if os.name == "nt":
        return
    import fcntl

    def locking(fd, mode, size):
        assert size == 1 and os.lseek(fd, 0, os.SEEK_CUR) == 0
        try:
            fcntl.flock(fd, fcntl.LOCK_UN if mode == 0 else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise PermissionError(errno.EACCES, "Permission denied") from None

    monkeypatch.setitem(sys.modules, "msvcrt", SimpleNamespace(LK_NBLCK=2, LK_UNLCK=0, locking=locking))
    monkeypatch.setattr(markers, "_POSIX", False)


@pytest.mark.parametrize("lock", [
    lambda folder: reread._session_lock(folder, "s-1"),
    lambda folder: restore._marker_lock(folder, "s-1"),
    lambda folder: markers._marker_lock(folder / "x.lock"),
], ids=["reread", "restore", "markers"])
def test_one_at_a_time(tmp_path, monkeypatch, lock):
    monkeypatch.setattr(markers, "_WINDOWS_WAIT_S", 60)
    inside, most, done, gate = [], [], [], threading.Barrier(6)

    def hook():
        gate.wait()
        with lock(tmp_path):
            inside.append(1)
            most.append(len(inside))
            time.sleep(0.01)
            inside.pop()
        done.append(1)

    threads = [threading.Thread(target=hook) for _ in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(done) == 6 and max(most) == 1


def test_the_longest_wait_fits_into_the_limit_for_hooks():
    assert markers._WINDOWS_WAIT_S <= 0.1


def test_a_stuck_holder_does_not_hang_the_hook(tmp_path):
    with open(tmp_path / "x", "wb") as one, open(tmp_path / "x", "rb+") as two:
        assert markers.lock_fd(one.fileno()) is True
        assert markers.lock_fd(two.fileno()) is False
        markers.unlock_fd(one.fileno())
        assert markers.lock_fd(two.fileno()) is True
        markers.unlock_fd(two.fileno())


@pytest.mark.parametrize("refusals, works", [(2, True), (9, False)])
def test_a_file_somebody_reads_is_replaced_a_moment_later(tmp_path, monkeypatch, refusals, works):
    real, calls = os.replace, []

    def busy(src, dst):
        calls.append(src)
        if len(calls) <= refusals:
            raise PermissionError(errno.EACCES, "being used by another process")
        real(src, dst)

    monkeypatch.setattr(os, "replace", busy)
    target = tmp_path / "state.json"
    assert reread._atomic_write_json(target, {"a": 1}) is works
    assert target.exists() is works and len(calls) == (3 if works else 4)
    assert not list(tmp_path.glob("*.tmp")) and not list(tmp_path.glob(".*.tmp"))
