"""The connector cache never holds an unmarked file at its name, and never
removes a sidecar it cannot vouch for.

Each test fails on the code before the fix it guards (to86-fx3 findings 1 and
2). Invented data only.
"""
import os
import sqlite3
import sys
import time
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"
sys.path.insert(0, str(SCRIPTS))

from _measure import connector_cache, transcript_product  # noqa: E402

NAME = connector_cache.NAME
POSIX = pytest.mark.skipif(os.name == "nt", reason="POSIX owners, modes, links and folder handles")
OLD = time.time() - 3600


class Killed(BaseException):
    """Stands in for the process dying: no except clause catches it."""


def _folder(tmp_path, name="data"):
    folder = tmp_path / name
    folder.mkdir(mode=0o700)
    return folder


def _open(folder):
    return connector_cache.Cache(folder, transcript_product.__file__)


def _fresh(folder):
    _open(folder).close()
    return folder / NAME


def _foreign_db(path):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE notes(x)")
    conn.execute("INSERT INTO notes VALUES ('invented')")
    conn.commit()
    conn.close()
    return path.read_bytes()


def _temps(folder):
    return sorted(p.name for p in folder.iterdir() if p.name.endswith(".tmp"))


# Finding 1: the records name never holds a file without the mark.

def test_a_crash_before_the_mark_leaves_nothing_at_the_name(tmp_path, monkeypatch):
    folder = _folder(tmp_path)

    def killed(*_a, **_k):
        raise Killed

    monkeypatch.setattr(connector_cache.sqlite3, "connect", killed)
    with pytest.raises(Killed):
        _open(folder)
    monkeypatch.undo()
    assert not os.path.lexists(folder / NAME)
    cache = _open(folder)
    assert cache.conn is not None and cache.skipped == []
    cache.close()


@POSIX
def test_a_crash_after_linking_does_not_lock_the_cache_out(tmp_path):
    name = _fresh(_folder(tmp_path))
    leftover = name.parent / f".{NAME}.{'ab' * 8}.tmp"
    os.link(name, leftover)  # what a crash between link and temp cleanup leaves
    cache = _open(name.parent)
    assert cache.conn is not None and cache.skipped == []
    cache.close()
    assert not leftover.exists() and os.lstat(name).st_nlink == 1


def test_an_empty_leftover_temp_is_swept_and_an_unknown_one_is_kept(tmp_path):
    folder = _folder(tmp_path)
    empty = folder / f".{NAME}.{'01' * 8}.tmp"
    empty.write_bytes(b"")
    unknown = folder / f".{NAME}.{'02' * 8}.tmp"
    unknown.write_bytes(b"invented, not a database")
    young = folder / f".{NAME}.{'03' * 8}.tmp"
    young.write_bytes(b"")
    for path in (empty, unknown):
        os.utime(path, (OLD, OLD))
    _open(folder).close()
    assert _temps(folder) == sorted([unknown.name, young.name])
    assert unknown.read_bytes() == b"invented, not a database"


def test_a_stale_temp_is_swept_where_scandir_gives_no_file_id(tmp_path, monkeypatch):
    """Windows: DirEntry.stat() reports st_dev and st_ino as 0."""
    folder = _folder(tmp_path)
    temp = folder / f".{NAME}.{'a' * 16}.tmp"
    temp.write_bytes(b"")
    os.utime(temp, (OLD, OLD))
    real = os.scandir

    class Entry:
        def __init__(self, entry):
            self.name, self.path = entry.name, entry.path

        def stat(self, follow_symlinks=True):
            st = list(os.lstat(self.path))
            st[1] = st[2] = 0
            return os.stat_result(st)

    with monkeypatch.context() as patch:
        patch.setattr(connector_cache.os, "scandir", lambda folder: [Entry(e) for e in real(folder)])
        _open(folder).close()
    assert _temps(folder) == []


@POSIX
def test_a_name_seen_between_link_and_cleanup_is_opened_not_reported(tmp_path, monkeypatch):
    folder = _folder(tmp_path)
    path = _fresh(folder)
    real, calls = connector_cache._marked, []

    def linked_once(target, dir_fd=None):
        if not calls:
            calls.append(1)
            os.link(path, folder / f".{NAME}.{'b' * 16}.tmp")
        return real(target, dir_fd)

    monkeypatch.setattr(connector_cache, "_marked", linked_once)
    cache = _open(folder)
    assert calls and cache.conn is not None and cache.skipped == []
    cache.close()
    assert _temps(folder) == []


def test_a_name_taken_during_creation_is_left_as_it_is(tmp_path, monkeypatch):
    folder = _folder(tmp_path)
    real = sqlite3.connect
    state = {}

    def racing(path, *a, **k):
        if not state:  # another program takes the name while ours is being built
            state["bytes"] = None
            state["bytes"] = _foreign_db(folder / NAME)
        return real(path, *a, **k)

    monkeypatch.setattr(connector_cache.sqlite3, "connect", racing)
    cache = _open(folder)
    monkeypatch.undo()
    assert cache.conn is None and folder / NAME in cache.skipped
    assert (folder / NAME).read_bytes() == state["bytes"]
    assert _temps(folder) == []


@POSIX
def test_a_new_cache_is_owner_only_and_marked(tmp_path):
    name = _fresh(_folder(tmp_path))
    st = os.lstat(name)
    assert st.st_mode & 0o777 == 0o600 and st.st_nlink == 1
    assert connector_cache._marked(name) is not None
    assert _temps(name.parent) == []


# Finding 2: a sidecar goes only from a private folder, beside a marked records
# file, and before that file.

def test_a_sidecar_of_an_unmarked_database_is_never_removed(tmp_path):
    folder = _folder(tmp_path)
    _foreign_db(folder / NAME)
    wal = folder / (NAME + "-wal")
    wal.write_bytes(b"invented")
    with pytest.raises(OSError):
        connector_cache.delete(wal)
    assert wal.read_bytes() == b"invented"


@POSIX
def test_a_sidecar_in_a_folder_others_can_write_is_left(tmp_path):
    name = _fresh(_folder(tmp_path))
    wal = name.parent / (NAME + "-wal")
    wal.write_bytes(b"invented")
    name.parent.chmod(0o777)
    try:
        with pytest.raises(OSError):
            connector_cache.delete(wal)
        assert wal.exists() and name.exists()
    finally:
        name.parent.chmod(0o700)


def test_sidecars_are_removed_before_the_records_file(tmp_path):
    name = _fresh(_folder(tmp_path))
    sidecars = [name.parent / (NAME + s) for s in ("-wal", "-shm")]
    for path in sidecars:
        path.write_bytes(b"")
    with pytest.raises(OSError):
        connector_cache.delete(name)  # its sidecars are still there
    assert name.exists()
    found = connector_cache._owned(name.parent, [])
    assert found[-1] == name and set(found[:-1]) == set(sidecars)
    for path in found:
        connector_cache.unlink(path)
    assert list(name.parent.iterdir()) == []


@POSIX
def test_a_folder_swapped_between_check_and_unlink_is_not_touched(tmp_path, monkeypatch):
    name = _fresh(_folder(tmp_path))
    folder = name.parent
    wal = folder / (NAME + "-wal")
    wal.write_bytes(b"ours")
    decoy = _folder(tmp_path, "decoy")
    decoy_bytes = _foreign_db(decoy / NAME)
    (decoy / (NAME + "-wal")).write_bytes(b"someone's")

    real, swapped = connector_cache._mine, []

    def swapping(st):
        if not swapped:  # the folder is replaced while the checks run
            folder.rename(tmp_path / "moved")
            decoy.rename(folder)
            swapped.append(True)
        return real(st)

    monkeypatch.setattr(connector_cache, "_mine", swapping)
    assert connector_cache.delete(wal) is True
    monkeypatch.undo()
    assert swapped
    assert (folder / (NAME + "-wal")).read_bytes() == b"someone's"
    assert (folder / NAME).read_bytes() == decoy_bytes
    assert not (tmp_path / "moved" / (NAME + "-wal")).exists()
