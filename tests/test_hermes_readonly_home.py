"""Hermes reads must still work when Hermes's home is read-only.

#387 switched the bulk reads (``recent_sessions``, ``session_skill_views``) to a
WAL-visible open so live sessions show up. That open needs the ``-shm`` side
file, which SQLite cannot create in a read-only directory (another user, a
container mount), so both reads returned nothing. They now fall back to the
checkpointed snapshot, which is what they read before #387.
"""
from __future__ import annotations

import json
import os
import sqlite3
import stat
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"))
import hermes_state  # noqa: E402

pytestmark = pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                                reason="needs POSIX permissions enforced for this user")


@pytest.fixture
def readonly_home(tmp_path, monkeypatch):
    home = tmp_path / "hermes"
    home.mkdir()
    db = home / "state.db"
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, model TEXT, started_at REAL, "
                 "message_count INTEGER, input_tokens INTEGER, output_tokens INTEGER)")
    conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, "
                 "tool_calls TEXT, timestamp REAL)")
    now = time.time()
    conn.execute("INSERT INTO sessions VALUES ('s1', 'gpt-4o', ?, 4, 100, 10)", (now - 60,))
    call = [{"function": {"name": "skill_view", "arguments": json.dumps({"name": "pdf"})}}]
    conn.execute("INSERT INTO messages (session_id, role, tool_calls, timestamp) VALUES ('s1', 'assistant', ?, ?)",
                 (json.dumps(call), now - 30))
    conn.commit()
    conn.close()  # last connection: WAL checkpointed, -wal/-shm removed
    assert not (home / "state.db-shm").exists()
    monkeypatch.setattr(hermes_state, "state_db_path", lambda home=None: db)
    home.chmod(stat.S_IRUSR | stat.S_IXUSR)
    try:
        yield home
    finally:
        home.chmod(stat.S_IRWXU)


def test_recent_sessions_reads_a_readonly_home(readonly_home):
    rows = hermes_state.recent_sessions(days=1)
    assert [r["id"] for r in rows] == ["s1"]


def test_skill_views_read_a_readonly_home(readonly_home):
    views = hermes_state.session_skill_views(days=1)
    assert sum(views.get("s1", {}).get(day, {}).get("pdf", 0) for day in views.get("s1", {})) == 1


def test_a_writable_home_still_reads_live(tmp_path, monkeypatch):
    db = tmp_path / "state.db"
    writer = sqlite3.connect(db)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("PRAGMA wal_autocheckpoint=0")
    writer.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, started_at REAL)")
    writer.commit()
    writer.execute("INSERT INTO sessions VALUES ('live', ?)", (time.time(),))
    writer.commit()  # committed to -wal only; the snapshot cannot see it yet
    monkeypatch.setattr(hermes_state, "state_db_path", lambda home=None: db)
    try:
        assert [r["id"] for r in hermes_state.recent_sessions(days=1)] == ["live"]
    finally:
        writer.close()
