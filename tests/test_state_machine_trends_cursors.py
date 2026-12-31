"""State-machine tests for Trends DB Cursors, Upgrade Drain, Holdout Fallback & Codemap Ledger (trends-cursors)."""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "skills" / "token-optimizer" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from _measure import compression_scan_checkpoint, holdout_fallback, upgrade_drain_control  # noqa: E402
import codemap_ledger  # noqa: E402


def test_reachability_upgrade_drain_and_monotonic_cursors(tmp_path):
    """Drive upgrade_drain_control IDLE -> CLAIMED -> PUBLISHED_CHILD -> RELEASED and monotonic SQLite cursors."""
    snap = tmp_path / "snap"
    facade = SimpleNamespace(SNAPSHOT_DIR=snap, _UPGRADE_DRAIN_LOCK_NAME="upgrade-drain.lock")

    # 1. Upgrade-drain claim/publish/release lifecycle
    assert upgrade_drain_control.claim(facade) is True
    # Second caller while live owner holds claim gets False
    assert upgrade_drain_control.claim(facade) is False
    upgrade_drain_control.publish_child(facade, os.getpid())
    upgrade_drain_control.release(facade)
    assert not (snap / "upgrade-drain.lock").exists()

    # Dead PID marker aged >= 1s is reclaimed cleanly
    marker = snap / "upgrade-drain.lock"
    marker.write_text("99999999", encoding="utf-8")
    old_t = time.time() - 5.0
    os.utime(marker, (old_t, old_t))
    assert upgrade_drain_control.claim(facade) is True
    upgrade_drain_control.release(facade)

    # 2. Monotonic marker cursor (I-TC2): smaller value never rolls back cursor
    conn = sqlite3.connect(str(tmp_path / "trends.db"))
    try:
        conn.execute("CREATE TABLE token_optimizer_meta (key TEXT PRIMARY KEY, value TEXT)")
        upgrade_drain_control.commit_marker_cursor(conn, "cur_k", "2026-05-10")
        upgrade_drain_control.commit_marker_cursor(conn, "cur_k", "2026-05-01")
        row = conn.execute("SELECT value FROM token_optimizer_meta WHERE key='cur_k'").fetchone()
        assert row[0] == "2026-05-10"
        upgrade_drain_control.commit_marker_cursor(conn, "cur_k", "2026-05-20")
        row2 = conn.execute("SELECT value FROM token_optimizer_meta WHERE key='cur_k'").fetchone()
        assert row2[0] == "2026-05-20"

        # 3. FixtureScan rejects mid-scan transcript mutation (I-TC7)
        tp = tmp_path / "tr.jsonl"
        tp.write_text("line1\n", encoding="utf-8")
        before = tp.stat()
        fs = compression_scan_checkpoint.FixtureScan(conn, ["git status"])
        fs.track(tp, before)
        assert fs.stable() is True
        tp.write_text("line1\nmutated\n", encoding="utf-8")
        assert fs.stable() is False
    finally:
        conn.close()


def test_reachability_holdout_fallback_states_and_concurrency(tmp_path):
    """Drive holdout_fallback UNASSIGNED -> PENDING_FILE -> first-write-wins -> COMMITTED_AND_SWEPT (I-TC3, I-TC4)."""
    snap = tmp_path / "snap"
    sid = "12345678-1234-5678-1234-567812345678"
    assert holdout_fallback.read(snap, sid) is None

    # Concurrent racers claiming opposing arms must agree on one arm (I-TC3)
    barrier = threading.Barrier(2)
    arms = []
    mu = threading.Lock()

    def claimer(arm):
        barrier.wait(timeout=5)
        res = holdout_fallback.claim(snap, sid, arm, 0.5)
        with mu:
            arms.append(res[0])

    t1 = threading.Thread(target=claimer, args=("control",))
    t2 = threading.Thread(target=claimer, args=("treatment",))
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    assert len(set(arms)) == 1
    chosen = arms[0]

    # Sweep does NOT delete before 30d or without matching trends.db row (I-TC4)
    conn = sqlite3.connect(str(tmp_path / "trends.db"))
    try:
        conn.execute("CREATE TABLE holdout_sessions (session_uuid TEXT PRIMARY KEY, arm TEXT)")
        pfile = snap / ".holdout-pending" / f"{sid}.json"
        old_t = time.time() - (35 * 86400)
        os.utime(pfile, (old_t, old_t))
        holdout_fallback.sweep(snap, conn)
        assert pfile.exists()  # not committed to trends.db yet

        conn.execute("INSERT INTO holdout_sessions VALUES (?, ?)", (sid, chosen))
        conn.commit()
        # One sweep stops after 10 ms and leaves the rest for the next, so a slow disk may need several.
        for _ in range(20):
            holdout_fallback.sweep(snap, conn)
            if not pfile.exists():
                break
        assert not pfile.exists()
    finally:
        conn.close()


def test_codemap_ledger_lifecycle_and_replay_idempotency(tmp_path, monkeypatch):
    """Drive codemap_ledger PENDING -> FOLLOWUP_TICKET -> RESOLVED and prove replay idempotency (I-TC5)."""
    snap = tmp_path / "snap"
    monkeypatch.setattr(codemap_ledger, "_snapshot_dir", lambda: snap)
    monkeypatch.setattr(codemap_ledger, "_trends_db", lambda: snap / "trends.db")
    monkeypatch.setattr(codemap_ledger, "_pending_path", lambda: snap / "codemap" / "pending.json")
    monkeypatch.setattr(codemap_ledger, "_book_savings", lambda *a, **kw: True)

    t0 = 1_700_000_000.0
    eid = codemap_ledger.log_lookup("symbols", 100, [("/a.py", 1000), ("/b.py", 1000)], session_id="s1", now=t0)
    assert eid is not None
    assert codemap_ledger.note_read("/a.py", now=t0 + 10) is True
    tickets = list((snap / "codemap" / "followups").glob("*.json"))
    assert len(tickets) == 1
    saved_ticket = tickets[0].read_bytes()

    # Resolve after window closes -> /a.py was read so only /b.py (1000) avoided, net 900
    res = codemap_ledger.resolve_pending(now=t0 + 700)
    assert res["resolved"] == 1
    assert res["avoided_tokens"] == 1000

    # Simulate crash-before-unlink by restoring ticket and re-running resolve_pending -> idempotent (I-TC5)
    tickets[0].write_bytes(saved_ticket)
    res2 = codemap_ledger.resolve_pending(now=t0 + 710)
    assert res2["resolved"] == 0
    assert res2["booked"] == 0


def test_defect_d6_codemap_write_pending_fixed_temp_collision(tmp_path, monkeypatch):
    """Invariant I-TC6: _write_pending must use a unique per-write temp file (not shared pending.tmp)."""
    snap = tmp_path / "snap"
    monkeypatch.setattr(codemap_ledger, "_pending_path", lambda: snap / "codemap" / "pending.json")
    seen_tmps = []
    real_replace = os.replace

    def spy_replace(src, dst):
        seen_tmps.append(Path(src).name)
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy_replace)
    codemap_ledger._write_pending({"paths": {"/a.py": [1]}, "until": 9999.0})
    codemap_ledger._write_pending({"paths": {"/b.py": [2]}, "until": 9999.0})
    assert len(set(seen_tmps)) == 2
