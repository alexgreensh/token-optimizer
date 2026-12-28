"""A collector must never replace a busy, inaccessible or unrecognized ledger."""
import json
import sqlite3
from contextlib import closing

import pytest

from test_usage_counted_once import _load


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    m = _load(tmp_path, monkeypatch)
    monkeypatch.setattr(m, "runtime_opted_out", lambda runtime: False)
    import runtime_env
    monkeypatch.setattr(runtime_env, "antigravity_home", lambda: tmp_path)
    config = tmp_path / "token-optimizer" / "config.json"
    config.parent.mkdir()
    config.write_text(json.dumps({"antigravity_consent": True}))
    with closing(m._init_trends_db()) as db, db:
        db.execute("INSERT INTO session_log (jsonl_path,date) VALUES ('grok:original','2025-02-03')")
    return m


@pytest.mark.parametrize("runtime", ["cursor", "copilot", "grok", "antigravity", "hermes", "claude", "codex"])
def test_held_writer_defers_without_quarantine(ledger, runtime, monkeypatch):
    m = ledger
    monkeypatch.setattr(m, "detect_runtime", lambda: runtime)
    inode = m.TRENDS_DB.stat().st_ino
    with closing(sqlite3.connect(m.TRENDS_DB)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("UPDATE session_log SET input_tokens=782")

        def open_during_write():
            # Make the original initializer encounter real contention without a 5s wait.
            with closing(sqlite3.connect(m.TRENDS_DB, timeout=0)) as db:
                db.execute("BEGIN IMMEDIATE")
                pytest.fail("collector opened a replacement database")

        monkeypatch.setattr(m, "_init_trends_db", open_during_write)
        assert m.collect_sessions(days=30, quiet=True, rebuild=True) == 0
        assert m.TRENDS_DB.stat().st_ino == inode
        assert not list(m.TRENDS_DB.parent.glob("*.corrupt*"))
        writer.commit()
    with closing(sqlite3.connect(m.TRENDS_DB)) as reader:
        assert reader.execute("SELECT jsonl_path,input_tokens FROM session_log").fetchall() == [
            ("grok:original", 782)]


@pytest.mark.parametrize("message", ["disk I/O error", "file is not a database", "database disk image is malformed"])
def test_database_error_alone_cannot_authorize_replacement(ledger, monkeypatch, message):
    inode = ledger.TRENDS_DB.stat().st_ino

    def fail():
        raise sqlite3.DatabaseError(message)

    monkeypatch.setattr(ledger, "_init_trends_db", fail)
    with pytest.raises(sqlite3.DatabaseError, match=message):
        ledger._collect_cursor_sessions(quiet=True)
    assert ledger.TRENDS_DB.stat().st_ino == inode
    assert not list(ledger.TRENDS_DB.parent.glob("*.corrupt*"))


def test_verified_index_damage_requires_exclusive_access_and_preserves_rows(ledger):
    from _measure import history_migration

    # Build a syntactically valid index with the wrong values. A fresh SQLite
    # connection will use its real lower() and see a missing index entry.
    with closing(sqlite3.connect(ledger.TRENDS_DB)) as db, db:
        db.create_function("lower", 1, lambda s: "wrong", deterministic=True)
        db.execute("CREATE INDEX fixture_idx ON session_log(lower(jsonl_path))")

    uri = ledger.TRENDS_DB.as_uri() + "?mode=rw"
    with closing(sqlite3.connect(ledger.TRENDS_DB)) as writer:
        assert "missing from index fixture_idx" in writer.execute("PRAGMA integrity_check").fetchone()[0]
        writer.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            history_migration._repair_indexes(uri)
    assert history_migration._repair_indexes(uri)
    with closing(sqlite3.connect(ledger.TRENDS_DB)) as db:
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert db.execute("SELECT jsonl_path FROM session_log").fetchall() == [("grok:original",)]
    assert not history_migration._repair_indexes(uri)


@pytest.mark.parametrize("message", ["database is locked", "database table is locked", "database is busy"])
def test_lock_race_after_probe_defers_without_retry(ledger, monkeypatch, message):
    attempts = []

    def fail():
        attempts.append(1)
        raise sqlite3.OperationalError(message)

    monkeypatch.setattr(ledger, "_init_trends_db", fail)
    assert ledger._collect_grok_sessions(quiet=True) == 0
    assert attempts == [1]
    with closing(sqlite3.connect(ledger.TRENDS_DB)) as db:
        assert db.execute("SELECT jsonl_path FROM session_log").fetchall() == [("grok:original",)]
