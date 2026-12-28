"""State-machine tests for Per-Session SQLite Store & Event Spool (session-store)."""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading
import time
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "skills" / "token-optimizer" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from _measure import session_store_spool  # noqa: E402
import session_store  # noqa: E402
from session_store import SessionStore  # noqa: E402


def test_reachability_all_named_states(tmp_path, monkeypatch):
    """Drive SessionStore and spool through ABSENT -> INITIALIZED_V2 -> WRITING -> PENDING -> DEFERRED -> DRAINED -> SIZE_CAPPED."""
    snap = tmp_path / "snap"
    sid = "sess_sm_001"
    store = SessionStore(sid, snapshot_dir=snap)

    # 1. ABSENT -> INITIALIZED_V2
    assert not store.db_path.exists()
    conn = store._connect()
    assert store.db_path.exists()
    assert store.get_meta("_schema_version") == str(session_store._SCHEMA_VERSION)

    # 2. Spool PENDING -> DRAINED (intel + activity + decisions)
    session_store_spool.enqueue(store, {
        "kind": "intel", "tool_name": "Bash", "tool_use_id": "tuid-1",
        "summary": "ran tests", "output_chars": 100, "timestamp": time.time(),
    })
    session_store_spool.enqueue(store, {
        "kind": "decisions", "decisions": ["use WAL mode"],
    })
    spool_dir = store._store_dir / f"{sid}.spool"
    assert list(spool_dir.glob("*.pending")) == []
    rows = conn.execute("SELECT tool_use_id FROM context_intel_events").fetchall()
    assert [r[0] for r in rows] == ["tuid-1"]
    assert json.loads(store.get_meta("session_decisions")) == ["use WAL mode"]

    # 3. DEFERRED_NO_EPOCH: hint_serves with reset_epoch=None lands as .deferred and is NOT drained
    session_store_spool.enqueue(store, {
        "kind": "hint_serves", "reset_epoch": None, "paths": ["/a.py"], "timestamp": time.time(),
    })
    deferred = list(spool_dir.glob("*.deferred"))
    assert len(deferred) == 1
    session_store_spool.drain(store, conn)
    assert conn.execute("SELECT COUNT(*) FROM hint_serves").fetchone()[0] == 0

    # 4. Epoch-checked hint_serves: stale epoch is dropped, matching epoch is inserted (I-SS6)
    store.reset_context_state()  # epoch 0 -> 1
    session_store_spool.enqueue(store, {
        "kind": "hint_serves", "reset_epoch": 0, "paths": ["/stale.py"], "timestamp": time.time(),
    })
    assert conn.execute("SELECT COUNT(*) FROM hint_serves").fetchone()[0] == 0
    session_store_spool.enqueue(store, {
        "kind": "hint_serves", "reset_epoch": 1, "paths": ["/fresh.py"], "timestamp": time.time(),
    })
    assert conn.execute("SELECT file_path FROM hint_serves").fetchall()[0][0] == "/fresh.py"

    # 5. Invalid session_id isolation (I-SS4): never shares a static "unknown" DB
    s_bad1 = SessionStore("../evil", snapshot_dir=snap)
    s_bad2 = SessionStore("", snapshot_dir=snap)
    assert s_bad1.session_id.startswith("fallback-")
    assert s_bad2.session_id.startswith("fallback-")
    assert s_bad1.session_id != s_bad2.session_id

    # 6. Bound tool_output index size (I-SS5)
    huge = "A" * (session_store.MAX_TOOL_OUTPUT_INDEX_BYTES + 10000)
    bounded, trunc = session_store._bound_tool_output_index(huge)
    assert trunc == 1
    assert len(bounded.encode("utf-8")) <= session_store.MAX_TOOL_OUTPUT_INDEX_BYTES + 64
    store.close()


def test_crash_between_commit_and_unlink_is_exactly_once(tmp_path):
    """Invariant I-SS1: crashing after COMMIT before unlinking .pending never double-applies the ticket."""
    snap = tmp_path / "snap"
    sid = "sess_crash_spool"
    store = SessionStore(sid, snapshot_dir=snap)
    conn = store._connect()
    spool_dir = store._store_dir / f"{sid}.spool"
    spool_dir.mkdir(parents=True, exist_ok=True)

    # Plant a pending activity ticket manually and drain it once
    eid = "a" * 32
    ticket = spool_dir / f"{eid}.pending"
    payload = {
        "id": eid, "kind": "activity", "tool_name": "Read",
        "bucket": "read", "has_error": 0, "timestamp": time.time(),
    }
    ticket.write_text(json.dumps(payload), encoding="utf-8")

    # Simulate crash after COMMIT, before unlink: pre-insert receipt AND row, keep .pending on disk
    conn.execute("CREATE TABLE IF NOT EXISTS spool_receipts (id TEXT PRIMARY KEY)")
    conn.execute("INSERT INTO spool_receipts (id) VALUES (?)", (eid,))
    conn.execute("INSERT INTO activity_log (tool_name, tool_bucket, has_error, timestamp) VALUES ('Read', 'read', 0, ?)",
                 (payload["timestamp"],))
    conn.commit()

    # Next drain must NOT insert a second activity_log row, and must unlink ticket + sweep receipt
    session_store_spool.drain(store, conn)
    assert conn.execute("SELECT COUNT(*) FROM activity_log").fetchone()[0] == 1
    assert not ticket.exists()
    assert conn.execute("SELECT COUNT(*) FROM spool_receipts WHERE id=?", (eid,)).fetchone()[0] == 0

    # Orphan .writing file from dead PID older than 24h is cleaned by drain_collect
    orphan = spool_dir / (f"{'b' * 32}.99999999.writing")
    orphan.write_text("{partial", encoding="utf-8")
    old = time.time() - 90000
    os.utime(orphan, (old, old))
    session_store_spool.drain_collect(snap, seconds=0.5)
    assert not orphan.exists()
    store.close()


def test_concurrency_two_drainers_apply_each_ticket_once(tmp_path):
    """Two concurrent drainers racing over shared .pending tickets apply every ticket exactly once."""
    snap = tmp_path / "snap"
    sid = "sess_race_drain"
    s0 = SessionStore(sid, snapshot_dir=snap, busy_timeout_ms=500)
    s0._connect()
    spool_dir = s0._store_dir / f"{sid}.spool"
    spool_dir.mkdir(parents=True, exist_ok=True)
    for i in range(6):
        eid = f"{i:032x}"
        (spool_dir / f"{eid}.pending").write_text(json.dumps({
            "id": eid, "kind": "activity", "tool_name": "Bash",
            "bucket": "exec", "has_error": 0, "timestamp": time.time() + i,
        }), encoding="utf-8")
    s0.close()

    barrier = threading.Barrier(2)

    def drainer():
        st = SessionStore(sid, snapshot_dir=snap, busy_timeout_ms=500)
        try:
            barrier.wait(timeout=5)
            session_store_spool.drain_for_read(st, seconds=1.0)
        finally:
            st.close()

    t1 = threading.Thread(target=drainer)
    t2 = threading.Thread(target=drainer)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    check = SessionStore(sid, snapshot_dir=snap)
    try:
        count = check._connect().execute("SELECT COUNT(*) FROM activity_log").fetchone()[0]
        assert count == 6
        assert list(spool_dir.glob("*.pending")) == []
    finally:
        check.close()
