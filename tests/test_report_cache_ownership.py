"""Report caches touch only what Token Optimizer made, and never go stale.

Each test fails on the code before the fix it guards (findings 1, 4, 21, 22,
23, 24, 25 of the 5.13.86 final review). Invented data only.
"""
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import measure  # noqa: E402
from _measure import connector_cache, run_memo, transcript_product  # noqa: E402
from _measure import transcript_stream as stream  # noqa: E402

OLD = (1_700_000_000, 1_700_000_000)
POSIX = pytest.mark.skipif(os.name == "nt", reason="POSIX owners, modes and links")


def _write(path, *records):
    path.write_text("".join(json.dumps(r, separators=(",", ":")) + "\n" for r in records))
    os.utime(path, OLD)
    return path


def _call(call_id, name="mcp__github__search"):
    return {"type": "assistant", "timestamp": "2026-11-30T10:00:00Z", "message": {"content": [
        {"type": "tool_use", "id": call_id, "name": name, "input": {}}]}}


def _rows(folder):
    conn = sqlite3.connect(folder / connector_cache.NAME)
    try:
        return conn.execute("SELECT COUNT(*) FROM records").fetchone()[0]
    finally:
        conn.close()


def _fresh(folder):
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    connector_cache.Cache(folder, transcript_product.__file__).close()
    return folder / connector_cache.NAME


# Finding 1: opening a report never changes a file it does not own.

@POSIX
def test_a_hard_linked_cache_is_not_re_moded_through_its_other_name(tmp_path):
    name = _fresh(tmp_path / "data")
    other = tmp_path / "elsewhere.db"
    os.link(name, other)
    other.chmod(0o644)
    before = other.read_bytes()
    cache = connector_cache.Cache(name.parent, transcript_product.__file__)
    assert cache.conn is None and name in cache.skipped
    cache.close()
    assert other.stat().st_mode & 0o777 == 0o644 and other.read_bytes() == before


@POSIX
def test_a_folder_others_can_write_gets_no_cache(tmp_path):
    folder = tmp_path / "shared"
    folder.mkdir()
    folder.chmod(0o777)
    cache = connector_cache.Cache(folder, transcript_product.__file__)
    assert cache.conn is None
    assert list(folder.iterdir()) == []


def test_a_foreign_database_survives_a_report(tmp_path, monkeypatch, capsys):
    folder = tmp_path / "data"
    folder.mkdir(mode=0o700)
    theirs = folder / connector_cache.NAME
    conn = sqlite3.connect(theirs)
    conn.execute("CREATE TABLE notes(x)")
    conn.execute("INSERT INTO notes VALUES ('kept')")
    conn.commit()
    conn.close()
    before = theirs.read_bytes()

    class Facade:
        SNAPSHOT_DIR = folder
        CLAUDE_DIR = tmp_path / "claude"

        @staticmethod
        def detect_runtime():
            return "claude"

        @staticmethod
        def _find_all_jsonl_files(days=None):
            return []

    monkeypatch.delenv("SLASH_COMMAND_TOOL_CHAR_BUDGET", raising=False)
    transcript_product.from_facade(Facade)
    assert theirs.read_bytes() == before
    assert sorted(p.name for p in folder.iterdir()) == [connector_cache.NAME]
    assert str(theirs) in capsys.readouterr().err


# Finding 4: purge unlinks plain files of ours and never empties a folder.

def _purge_setup(tmp_path, monkeypatch):
    folder = tmp_path / "custom"
    _fresh(folder)
    monkeypatch.setattr(measure, "SNAPSHOT_DIR", folder)
    monkeypatch.setattr(measure, "DAEMON_LOG_DIR", tmp_path / "log")
    monkeypatch.setattr(measure, "_RESOLVED_PLUGIN_DATA", None)
    import runtime_env
    for name in ("claude_home", "codex_home", "hermes_home", "opencode_data_home"):
        monkeypatch.setattr(runtime_env, name, lambda: tmp_path / "nothing")
    return folder


def test_purge_leaves_a_folder_at_a_sidecar_name(tmp_path, monkeypatch, capsys):
    folder = _purge_setup(tmp_path, monkeypatch)
    sidecar = folder / (connector_cache.NAME + "-wal")
    sidecar.mkdir()
    (sidecar / "child.txt").write_text("someone's")
    monkeypatch.setattr("builtins.input", lambda *_: "PURGE")
    measure._purge_all_data(confirm=True)
    assert (sidecar / "child.txt").read_text() == "someone's"
    assert str(sidecar) in capsys.readouterr().out


def test_purge_leaves_a_folder_at_the_records_name(tmp_path, monkeypatch, capsys):
    folder = _purge_setup(tmp_path, monkeypatch)
    name = folder / connector_cache.NAME
    name.unlink()
    name.mkdir()
    (name / "child.txt").write_text("someone's")
    monkeypatch.setattr("builtins.input", lambda *_: "PURGE")
    measure._purge_all_data(confirm=True)
    assert (name / "child.txt").read_text() == "someone's"
    assert str(name) in capsys.readouterr().out


def test_a_folder_swapped_in_after_listing_is_not_emptied(tmp_path):
    name = _fresh(tmp_path / "data")
    name.unlink()
    name.mkdir()
    (name / "child.txt").write_text("someone's")
    with pytest.raises(OSError):
        connector_cache.delete(name)
    assert (name / "child.txt").exists()
    assert connector_cache.delete(tmp_path / "data" / "other.db") is False


# Finding 21: a database replaced under its name is not answered from memory.

@pytest.mark.skipif(os.name == "nt", reason="Windows does not replace a file this run holds open")
def test_a_replaced_trends_db_is_read_again(tmp_path):
    db = tmp_path / "trends.db"

    def make(path, value):
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE t(v)")
        conn.execute("INSERT INTO t VALUES (?)", (value,))
        conn.commit()
        conn.close()

    def read():
        conn = sqlite3.connect(db)
        try:
            return conn.execute("SELECT v FROM t").fetchone()[0]
        finally:
            conn.close()

    make(db, "old")
    run_memo.begin(["savings"])
    try:
        assert run_memo.db_memo("t", db, None, read) == "old"
        run = run_memo._active()
        run.clean[str(db)] = run_memo._version(run, db)
        make(tmp_path / "new.db", "new")
        os.replace(tmp_path / "new.db", db)
        assert run_memo.db_memo("t", db, None, read) == "new"
        assert run.clean[str(db)] != run_memo._version(run, db)  # migrations run again
    finally:
        run_memo.end()


# Finding 22: a session started during a report is found by a later lookup.

def test_a_session_created_after_the_index_is_found(tmp_path):
    folder = tmp_path / "-proj"
    folder.mkdir()
    (folder / "first.jsonl").write_text("")
    run_memo.begin(["dashboard"])
    try:
        assert run_memo.project_transcripts(tmp_path, "first")
        assert run_memo.project_transcripts(tmp_path, "later") == []
        (folder / "later.jsonl").write_text("")
        assert run_memo.project_transcripts(tmp_path, "later") == [folder / "later.jsonl"]
    finally:
        run_memo.end()


# Finding 23: a full pass keeps the records of unchanged transcripts.

def test_memory_hits_count_as_seen(tmp_path):
    data = tmp_path / "data"
    data.mkdir(mode=0o700)
    a = _write(tmp_path / "a-unchanged.jsonl", _call("a1"))
    b = _write(tmp_path / "b-unchanged.jsonl", _call("b1"))
    cache = connector_cache.Cache(data, transcript_product.__file__)
    transcript_product.scan([a, b], cache=cache, now=None)
    cache.finish(True)
    assert _rows(data) == 2
    c = _write(tmp_path / "c-new.jsonl", _call("c1"))
    cache = connector_cache.Cache(data, transcript_product.__file__)
    transcript_product.scan([a, b, c], cache=cache)  # a and b come from memory
    cache.finish(True)
    assert _rows(data) == 3


def test_a_full_pass_keeps_records_outside_its_window(tmp_path):
    data = tmp_path / "data"
    data.mkdir(mode=0o700)
    a = _write(tmp_path / "a.jsonl", _call("a1"))
    b = _write(tmp_path / "b.jsonl", _call("b1"))
    cache = connector_cache.Cache(data, transcript_product.__file__)
    for path in (a, b):
        st = path.stat()
        cache.get(path, st.st_mtime_ns, st.st_size)
        cache.put(path, st.st_mtime_ns, st.st_size, transcript_product._read_events(path))
    cache.finish(True)
    cache = connector_cache.Cache(data, transcript_product.__file__)
    cache.seen(a)
    cache.finish(True, since_ns=time.time_ns() - 86_400 * 10**9)  # b is older than the window
    assert _rows(data) == 2
    cache = connector_cache.Cache(data, transcript_product.__file__)
    cache.seen(a)
    cache.finish(True, since_ns=0)  # b would be listed if it still existed
    assert _rows(data) == 1


# Finding 24: an oversized record never stops later records on slow storage.

def test_an_oversized_record_is_skipped_across_slow_passes(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(tmp_path / "index"))
    monkeypatch.setattr(stream, "LINE_BYTES", 1000)
    now = [0.0]

    def monotonic():
        now[0] += 0.3
        return now[0]
    monkeypatch.setattr(stream, "time", type("Clock", (), {"monotonic": staticmethod(monotonic)}))
    small = json.dumps({"type": "assistant", "timestamp": "2026-11-30T10:00:00Z",
                        "message": {"content": []}}) + "\n"
    path = tmp_path / "s.jsonl"
    path.write_bytes((small + "x" * 2_000_000 + "\n" + small * 3).encode())
    for _ in range(60):
        values, info = stream.records(path, seconds=1.0)
        found = list(values)
        if info["indexed_bytes"] == info["source_bytes"]:
            break
    assert info["indexed_bytes"] == info["source_bytes"]
    assert len(found) == 4 and info["skipped_records"] == 1


def test_a_record_cut_mid_way_still_resumes_after_growth(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(tmp_path / "index"))
    monkeypatch.setattr(stream, "LINE_BYTES", 1000)
    small = json.dumps({"type": "assistant", "message": {"content": []}}) + "\n"
    path = tmp_path / "s.jsonl"
    path.write_bytes((small + "y" * 5000).encode())  # oversized and still being written
    values, info = stream.records(path, seconds=1.0)
    assert len(list(values)) == 1 and info["skipped_records"] == 1
    with path.open("ab") as handle:
        handle.write(("y" * 10 + "\n" + small).encode())
    values, info = stream.records(path, seconds=1.0)
    assert len(list(values)) == 2 and info["skipped_records"] == 1
    assert info["indexed_bytes"] == info["source_bytes"]


# Finding 25: a credential-shaped connector name is never persisted.

def test_a_credential_in_a_connector_name_is_not_stored(tmp_path):
    data = tmp_path / "data"
    data.mkdir(mode=0o700)
    token = "ghp_" + "Q7" * 18  # invented, the shape only
    path = _write(tmp_path / "s.jsonl", _call("c1", name="mcp__" + token + "__run"))
    assert transcript_product._read_events(path)["calls"][0][2] == token
    cache = connector_cache.Cache(data, transcript_product.__file__)
    st = path.stat()
    cache.put(path, st.st_mtime_ns, st.st_size, transcript_product._read_events(path))
    cache.finish(False)
    assert _rows(data) == 0
    stored = b"".join(p.read_bytes() for p in data.iterdir())
    assert token.encode() not in stored
