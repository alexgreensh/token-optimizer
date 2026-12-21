"""State-machine tests for Runtime Thrash Guard (thrash-guard)."""
from __future__ import annotations

import os
import sqlite3
import sys
import time
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "skills" / "token-optimizer" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import session_store  # noqa: E402
from session_store import SessionStore  # noqa: E402
import thrash_guard  # noqa: E402


@pytest.fixture(autouse=True)
def _hermetic_thrash_env(tmp_path, monkeypatch):
    """Pin session_store and thrash_guard in sys.modules so earlier reloads never split them."""
    monkeypatch.syspath_prepend(str(SCRIPTS_DIR))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setitem(sys.modules, "session_store", session_store)
    monkeypatch.setitem(sys.modules, "thrash_guard", thrash_guard)


def _patch_store(monkeypatch, snap: Path, sid: str) -> None:
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(snap))
    monkeypatch.setenv("CLAUDE_SESSION_ID", sid)
    monkeypatch.setattr(session_store, "SNAPSHOT_DIR", snap)
    monkeypatch.setattr(session_store, "SESSION_STORE_DIR", snap / "session-store")


def test_reachability_all_named_states_and_redaction(tmp_path, monkeypatch):
    """Drive UNSEEN -> ACCUMULATING -> NUDGED_IDENTICAL -> COOLDOWN -> NUDGED_BURN -> NUDGED_INLINE -> STALE -> RESET_CLEARED."""
    snap = tmp_path / "snap"
    sid = "sess_tg_001"
    _patch_store(monkeypatch, snap, sid)
    t0 = 1_700_000_000.0

    # 1. Identical-output streak: 1, 2 silent; 3 fires; 4, 5 cooldown; 6 fires again
    secret = "sk-ant-api03-BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB"
    cmd = f"curl -H 'Authorization: Bearer {secret}' https://example.test"
    assert thrash_guard.check(cmd, "same output", now=t0) is None
    assert thrash_guard.check(cmd, "same output", now=t0 + 1) is None
    n3 = thrash_guard.check(cmd, "same output", now=t0 + 2)
    assert n3 is not None and "3 times" in n3
    # Invariant I-TG3: raw secret never persisted in SQLite or echoed in nudge
    assert secret not in n3
    st = SessionStore(sid, snapshot_dir=snap)
    stored_cmds = [r[0] for r in st._connect().execute("SELECT command_text FROM command_run_streaks").fetchall()]
    assert all(secret not in c for c in stored_cmds)

    assert thrash_guard.check(cmd, "same output", now=t0 + 3) is None
    assert thrash_guard.check(cmd, "same output", now=t0 + 4) is None
    n6 = thrash_guard.check(cmd, "same output", now=t0 + 5)
    assert n6 is not None and "6 times" in n6

    # 2. Workspace edit in bare activity_log resets identical streak
    st._connect().execute(
        "INSERT INTO activity_log (tool_name, tool_bucket, has_error, timestamp) VALUES ('Edit', 'edit', 0, ?)",
        (t0 + 6,),
    )
    st._connect().commit()
    assert thrash_guard.check(cmd, "same output", now=t0 + 7) is None  # streak reset to 1

    # 3. NUDGED_BURN: 3 consecutive failures with DIFFERENT output
    bcmd = "pytest tests/unit.py"
    assert thrash_guard.check(bcmd, "err A", now=t0 + 10, exit_code=1) is None
    assert thrash_guard.check(bcmd, "err B", now=t0 + 11, exit_code=1) is None
    burn = thrash_guard.check(bcmd, "err C", now=t0 + 12, exit_code=1)
    assert burn is not None and "failed 3 times" in burn

    # 4. NUDGED_INLINE: heredoc >= 300 chars run 8 times with changing output
    body = "x = 1\n" * 60
    icmd = f"python3 <<EOF\n{body}\nEOF"
    nudges = [thrash_guard.check(icmd, f"out-{i}", now=t0 + 20 + i, exit_code=0) for i in range(8)]
    assert all(n is None for n in nudges[:7])
    assert nudges[7] is not None and "inline script" in nudges[7]

    # 5. STALE_SECONDS (> 1800s) resets streak
    assert thrash_guard.check(cmd, "same output", now=t0 + 5000) is None

    # 6. RESET_CLEARED via /clear
    st.reset_context_state()
    assert st._connect().execute("SELECT COUNT(*) FROM command_run_streaks").fetchone()[0] == 0
    st.close()


def test_invalid_session_id_and_short_output_fail_open(tmp_path, monkeypatch):
    """Invariant I-TG5: invalid session_id or <2-char output returns None without creating DBs."""
    snap = tmp_path / "snap"
    _patch_store(monkeypatch, snap, "../bad/sid")
    assert thrash_guard.check("ls", "output", now=100.0) is None
    assert not (snap / "session-store").exists()

    _patch_store(monkeypatch, snap, "valid_sid")
    assert thrash_guard.check("ls", "x", now=100.0) is None


def test_defect_d13_unlocked_rmw_when_begin_immediate_fails(tmp_path, monkeypatch):
    """Invariant I-TG7: when BEGIN IMMEDIATE fails due to write contention, thrash_guard must not silently overwrite another writer's newer streak."""
    snap = tmp_path / "snap"
    sid = "sess_tg_race"
    _patch_store(monkeypatch, snap, sid)
    t0 = 1_700_000_000.0

    # Seed streak=1
    assert thrash_guard.check("git status", "clean", now=t0) is None

    # Simulate BEGIN IMMEDIATE failing while a sibling writer advances streak from 1 -> 2
    real_get = SessionStore.get_command_streak
    injected = {"done": False}

    class BusyOnceConn:
        def __init__(self, inner):
            self._inner = inner

        def execute(self, sql, *args, **kwargs):
            if sql == "BEGIN IMMEDIATE" and not injected["done"]:
                injected["done"] = True
                raise sqlite3.OperationalError("database is locked")
            return self._inner.execute(sql, *args, **kwargs)

        def __getattr__(self, name):
            return getattr(self._inner, name)

    real_connect = SessionStore._connect

    def wrapped_connect(self):
        return BusyOnceConn(real_connect(self))

    def racing_get(self, cmd_h):
        prior = real_get(self, cmd_h)
        if injected["done"]:
            # Another writer commits streak=2 BEFORE our unlocked upsert runs
            other = SessionStore(sid, snapshot_dir=snap)
            try:
                other.upsert_command_streak(cmd_h, "git status", prior["output_hash"], 2, None, t0 + 1, 0, None, 0, None)
            finally:
                other.close()
        return prior

    monkeypatch.setattr(SessionStore, "_connect", wrapped_connect)
    monkeypatch.setattr(SessionStore, "get_command_streak", racing_get)

    thrash_guard.check("git status", "clean", now=t0 + 2)

    check = SessionStore(sid, snapshot_dir=snap)
    try:
        rows = check._connect().execute("SELECT streak FROM command_run_streaks").fetchall()
        # With 3 runs total (1 seeded + 1 sibling + 1 current), streak must be 3 (never lost back to 2)
        assert rows[0][0] == 3
    finally:
        check.close()
