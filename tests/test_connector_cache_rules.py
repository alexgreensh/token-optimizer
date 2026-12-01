"""The conditions the connector records file is kept under.

Names and sizes only, owner-only, capped, removed by purge and cleanup. A
damaged file of ours is rebuilt; a file that is not positively ours is never
believed, changed or removed.
"""
import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import measure  # noqa: E402
from _measure import connector_cache, transcript_product  # noqa: E402

OLD = (1_700_000_000, 1_700_000_000)


def _write(path, *records):
    path.write_text("".join(json.dumps(r, separators=(",", ":")) + "\n" for r in records))
    os.utime(path, OLD)
    return path


def _listing(size, stamp="2026-11-30T10:00:00Z"):
    return {"type": "attachment", "timestamp": stamp, "attachment": {
        "type": "skill_listing", "isInitial": True, "skillCount": 3, "content": "x" * size}}


def _call(call_id, name="mcp__github__search", **arguments):
    return {"type": "assistant", "timestamp": "2026-11-30T10:00:00Z", "message": {"content": [
        {"type": "tool_use", "id": call_id, "name": name, "input": arguments}]}}


def _delta(kind, **fields):
    return {"type": "attachment", "timestamp": "2026-11-30T10:00:00Z", "attachment": dict(type=kind, **fields)}


def _ask(folder, path):
    """What a build gets from the store, then stores: None when it must read."""
    cache = connector_cache.Cache(folder, transcript_product.__file__)
    stat = path.stat()
    key = (path, stat.st_mtime_ns, stat.st_size)
    found = cache.get(*key)
    if found is None:
        cache.put(*key, transcript_product._read_events(path))
    cache.finish(True)
    return found


def _plain(folder):
    """Every stored byte, with the records decompressed."""
    import zlib

    out = b"".join(p.read_bytes() for p in folder.glob(connector_cache.NAME + "*"))
    conn = sqlite3.connect(folder / connector_cache.NAME)
    for row in conn.execute("SELECT * FROM records"):
        for value in row:
            if isinstance(value, bytes):
                try:
                    out += zlib.decompress(value)
                except zlib.error:
                    out += value
            else:
                out += str(value).encode()
    conn.close()
    return out


def test_no_text_no_path_no_arguments_no_call_ids(tmp_path):
    path = _write(tmp_path / "secret-project.jsonl", _listing(40), _call("toolu_PRIVATEID", query="argument-value"),
                  _delta("deferred_tools_delta", addedLines=["mcp__github__search the described purpose"]))
    _ask(tmp_path, path)
    assert _ask(tmp_path, path) is not None
    stored = _plain(tmp_path)
    assert b"github" in stored
    for private in (b"secret-project", b"toolu_PRIVATEID", b"argument-value", b"described purpose", b"xxxx",
                    str(tmp_path).encode()):
        assert private not in stored, private


@pytest.mark.parametrize("record", [
    _delta("mcp_instructions_delta", addedNames=["a sentence, with text a person wrote!"], addedBlocks=["b"]),
    _delta("mcp_instructions_delta", addedNames=["/Users/someone/private"], addedBlocks=["b"]),
    _delta("deferred_tools_delta", removedNames=["/Users/someone/private"]),
    _delta("deferred_tools_delta", removedNames=[{"k": "leak"}]),
    _delta("deferred_tools_delta", addedLines=["mcp__/Users/someone__x y"]),
    _call("id", name="mcp__" + "n" * 400 + "__x"),
    dict(_listing(4), attachment={"type": "skill_listing", "isInitial": True, "skillCount": "leak", "content": "x"}),
])
def test_a_record_with_anything_but_names_and_sizes_is_not_stored(tmp_path, record):
    path = _write(tmp_path / "s.jsonl", record)
    _ask(tmp_path, path)
    assert _ask(tmp_path, path) is None
    conn = sqlite3.connect(tmp_path / connector_cache.NAME)
    assert conn.execute("SELECT COUNT(*) FROM records").fetchone()[0] == 0
    conn.close()


def test_the_same_call_in_two_files_counts_once_from_store_or_disk(tmp_path):
    a = _write(tmp_path / "a.jsonl", _call("same"))
    b = _write(tmp_path / "b.jsonl", _call("same"))
    _ask(tmp_path, a)
    stored, read = _ask(tmp_path, a), transcript_product._read_events(b)
    assert stored["calls"][0][1] == read["calls"][0][1]


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_an_existing_loose_file_is_made_owner_only(tmp_path):
    path = _write(tmp_path / "s.jsonl", _listing(4))
    _ask(tmp_path, path)
    os.chmod(tmp_path / connector_cache.NAME, 0o644)
    _ask(tmp_path, path)
    assert {oct(p.stat().st_mode & 0o777) for p in tmp_path.glob(connector_cache.NAME + "*")} == {"0o600"}


def _corrupt(path):
    path.write_bytes(b"not a database " * 400)


def _foreign(path):
    path.unlink()
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE records(path TEXT PRIMARY KEY, mtime_ns INTEGER, size INTEGER, code TEXT, data BLOB)")
    conn.execute("CREATE TABLE somebody_else(x)")
    conn.commit()
    conn.close()


def _truncated(path):
    path.write_bytes(path.read_bytes()[:5000])


def test_a_truncated_file_of_ours_is_rebuilt(tmp_path):
    path = _write(tmp_path / "s.jsonl", _listing(40))
    _ask(tmp_path, path)
    _truncated(tmp_path / connector_cache.NAME)
    _ask(tmp_path, path)
    assert _ask(tmp_path, path) == transcript_product._read_events(path)


@pytest.mark.parametrize("damage", [_corrupt, _foreign])
def test_a_file_without_our_mark_is_left_alone(tmp_path, damage):
    path = _write(tmp_path / "s.jsonl", _listing(40))
    _ask(tmp_path, path)
    name = tmp_path / connector_cache.NAME
    damage(name)
    os.chmod(name, 0o644)
    before, mode = name.read_bytes(), name.stat().st_mode
    cache = connector_cache.Cache(tmp_path, transcript_product.__file__)
    assert cache.conn is None and cache.skipped == [name]
    cache.finish(True)
    assert _ask(tmp_path, path) is None  # read from the transcript instead
    assert name.read_bytes() == before and name.stat().st_mode == mode
    assert sorted(p.name for p in tmp_path.iterdir()) == [connector_cache.NAME, "s.jsonl"]


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_a_link_in_its_place_and_its_target_are_left_alone(tmp_path):
    other = tmp_path / "theirs.db"
    other.write_bytes(b"theirs")
    (tmp_path / connector_cache.NAME).symlink_to(other)
    path = _write(tmp_path / "s.jsonl", _listing(40))
    _ask(tmp_path, path)
    assert other.read_bytes() == b"theirs"
    assert (tmp_path / connector_cache.NAME).is_symlink()
    assert _ask(tmp_path, path) is None


def test_an_altered_row_is_read_again_from_the_transcript(tmp_path):
    import zlib

    path = _write(tmp_path / "s.jsonl", _listing(40))
    _ask(tmp_path, path)
    conn = sqlite3.connect(tmp_path / connector_cache.NAME)
    row = json.loads(zlib.decompress(conn.execute("SELECT data FROM records").fetchone()[0]))
    row[1][0][1] = 999_999
    conn.execute("UPDATE records SET data=?", (zlib.compress(json.dumps(row).encode()),))
    conn.commit()
    conn.close()
    assert _ask(tmp_path, path) is None
    assert _ask(tmp_path, path)["listings"][0][1] == 40


def test_the_file_is_capped_and_drops_the_oldest(tmp_path, monkeypatch):
    monkeypatch.setattr(connector_cache, "MAX_BYTES", 2000, raising=False)
    cache = connector_cache.Cache(tmp_path, transcript_product.__file__)
    for i in range(60):
        path = _write(tmp_path / ("s%02d.jsonl" % i), _listing(40 + i))
        os.utime(path, (OLD[0] + i, OLD[1] + i))
        stat = path.stat()
        cache.get(path, stat.st_mtime_ns, stat.st_size)
        cache.put(path, stat.st_mtime_ns, stat.st_size, transcript_product._read_events(path))
    # Not a full pass: the cap must hold without the eviction that follows one.
    cache.finish(False)
    conn = sqlite3.connect(tmp_path / connector_cache.NAME)
    total, count, oldest = conn.execute("SELECT SUM(LENGTH(data)), COUNT(*), MIN(mtime_ns) FROM records").fetchone()
    newest = conn.execute("SELECT MAX(mtime_ns) FROM records").fetchone()[0]
    conn.close()
    assert total <= 2000 and 0 < count < 60
    assert oldest > OLD[0] * 10**9 and newest == (OLD[0] + 59) * 10**9


def _seed(folder):
    folder.mkdir(parents=True, exist_ok=True)
    folder.chmod(0o700)
    connector_cache.Cache(folder, transcript_product.__file__).close()
    for suffix in ("-wal", "-shm", "-journal"):
        (folder / (connector_cache.NAME + suffix)).write_bytes(b"x")
    (folder / "keep.txt").write_text("the user's own file")


def _left(folder):
    return sorted(p.name for p in folder.iterdir())


def test_purge_removes_it_from_an_overridden_data_dir(tmp_path, monkeypatch, capsys):
    folder = tmp_path / "custom"
    _seed(folder)
    monkeypatch.setattr(measure, "SNAPSHOT_DIR", folder)
    monkeypatch.setattr(measure, "DAEMON_LOG_DIR", tmp_path / "log")
    monkeypatch.setattr(measure, "_RESOLVED_PLUGIN_DATA", None)
    import runtime_env
    for name in ("claude_home", "codex_home", "hermes_home", "opencode_data_home"):
        monkeypatch.setattr(runtime_env, name, lambda: tmp_path / "nothing")
    measure._purge_all_data(confirm=False)
    assert len(_left(folder)) == 5
    monkeypatch.setattr("builtins.input", lambda *_: "PURGE")
    measure._purge_all_data(confirm=True)
    assert _left(folder) == ["keep.txt"]


@pytest.mark.parametrize("dry_run", [True, False])
def test_cleanup_removes_it(tmp_path, monkeypatch, dry_run, capsys):
    folder = tmp_path / "data"
    _seed(folder)
    monkeypatch.setattr(measure, "SNAPSHOT_DIR", folder)
    monkeypatch.setattr(measure, "CLAUDE_DIR", tmp_path / "claude")
    monkeypatch.setattr(measure, "PLIST_PATH", tmp_path / "none.plist")
    monkeypatch.setattr(measure, "setup_daemon", lambda **kw: None)
    monkeypatch.setattr(measure, "_daemon_snapshot_sandboxed", lambda: True)
    monkeypatch.setattr(measure, "_read_settings_json", lambda: ({}, None))
    monkeypatch.setattr(measure, "subagent_cache_disable", lambda: {})
    measure.cleanup(dry_run=dry_run)
    assert (_left(folder) == ["keep.txt"]) is (not dry_run)
    assert connector_cache.NAME in capsys.readouterr().out


@pytest.mark.skipif(os.name == "nt", reason="symlinks and POSIX permissions")
def test_permissions_are_set_on_the_opened_file_not_the_name(tmp_path, monkeypatch):
    theirs = tmp_path / "theirs"
    theirs.write_bytes(b"theirs")
    theirs.chmod(0o644)
    name, real, swapped = tmp_path / connector_cache.NAME, os.open, []

    def swap_after_open(path, *args, **kwargs):
        fd = real(path, *args, **kwargs)
        if str(path) == str(name) and not swapped:
            swapped.append(1)
            name.unlink()
            name.symlink_to(theirs)
        return fd

    monkeypatch.setattr(connector_cache.os, "open", swap_after_open)
    connector_cache.Cache(tmp_path, transcript_product.__file__).close()
    assert swapped
    assert theirs.stat().st_mode & 0o777 == 0o644
    assert theirs.read_bytes() == b"theirs"


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_a_swap_between_open_and_connect_writes_nothing_to_the_other_file(tmp_path, monkeypatch):
    theirs = tmp_path / "theirs.db"
    conn = sqlite3.connect(theirs)
    conn.execute("CREATE TABLE notes(x)")
    conn.commit()
    conn.close()
    before = theirs.read_bytes()
    name, real, swapped = tmp_path / connector_cache.NAME, sqlite3.connect, []

    def swap_before_connect(*args, **kwargs):
        if not swapped:
            swapped.append(1)
            name.unlink()
            name.symlink_to(theirs)
        return real(*args, **kwargs)

    monkeypatch.setattr(connector_cache.sqlite3, "connect", swap_before_connect)
    path = _write(tmp_path / "s.jsonl", _listing(40))
    _ask(tmp_path, path)
    assert swapped
    assert theirs.read_bytes() == before
    assert not (tmp_path / "theirs.db-wal").exists()
