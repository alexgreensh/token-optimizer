"""State-machine tests for Cursor Bridge State (bridge-cursor)."""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "skills" / "token-optimizer" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import cursor_bridge_rollup  # noqa: E402
import cursor_hook_bridge  # noqa: E402
import cursor_read_cache  # noqa: E402


def _make_py_file(path: Path) -> Path:
    lines = [
        f"def helper_{i}(value: int, scale: int = 2) -> int:\n"
        f'    """Compute scaled helper value for item {i}."""\n'
        f"    total = value * {i} + scale\n"
        f"    return total\n"
        for i in range(120)
    ]
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def test_reachability_tally_and_restore_claim_states(tmp_path, monkeypatch):
    """Drive Cursor tally ABSENT -> ACTIVE -> RESTORE_PENDING -> RESTORE_CLAIMED -> FINAL -> reopened ACTIVE."""
    home = tmp_path / ".cursor"
    monkeypatch.setattr(cursor_hook_bridge, "cursor_home", lambda: home)
    fields = {
        "conversation_id": "conv_cur_001", "cwd": str(tmp_path),
        "workspace_roots": [str(tmp_path)], "model": "claude-sonnet-4-6",
        "tool_name": "Read", "cursor_version": "1.0", "transcript_path": None,
    }

    # 1. ABSENT -> ACTIVE
    tally, nudged = cursor_hook_bridge._update_tally(fields, count_tool=True, bump_nudge=True)
    assert tally is not None and tally["tool_calls"] == 1 and nudged is False

    # 2. RESTORE_PENDING -> concurrent _claim_restore yields AT MOST ONE winner (I-BC1)
    cursor_hook_bridge._update_tally(fields, compact_checkpoint="/cp/one.md", restore_pending=True)
    barrier = threading.Barrier(2)
    claimed = []
    mu = threading.Lock()

    def claimer():
        barrier.wait(timeout=5)
        cp = cursor_hook_bridge._claim_restore(fields)
        with mu:
            claimed.append(cp)

    t1 = threading.Thread(target=claimer)
    t2 = threading.Thread(target=claimer)
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    assert claimed.count("/cp/one.md") == 1
    assert claimed.count(None) == 1

    # 3. FINAL -> non-terminal hook reopens to ACTIVE
    t_end, _ = cursor_hook_bridge._update_tally(fields, terminal=True, end_reason="sessionEnd")
    assert t_end["final"] is True
    t_reopen, _ = cursor_hook_bridge._update_tally(fields, count_tool=True)
    assert t_reopen["final"] is False


def test_reachability_cursor_read_cache_and_rollup_fail_closed(tmp_path, monkeypatch):
    """Drive Cursor Read Cache UNREAD -> STAGED_PENDING -> CONFIRMED -> DENY_STREAK -> warn degrade -> EPOCH_CLEARED, plus fail-closed rollup."""
    home = tmp_path / ".cursor"
    monkeypatch.setattr(cursor_read_cache, "_home", lambda: home)
    monkeypatch.setattr(cursor_read_cache, "_claude_to_hooks_present", lambda *a: False)
    (home / "token-optimizer").mkdir(parents=True)
    (home / "token-optimizer" / "read-cache.json").write_text(json.dumps({"mode": "soft_block"}), encoding="utf-8")

    src = _make_py_file(tmp_path / "mod.py")
    base_fields = {
        "tool_name": "Read", "conversation_id": "conv_rc_01",
        "agent_id": "main", "cwd": str(tmp_path), "workspace_roots": [str(tmp_path)],
        "tool_args": {"file_path": str(src)},
    }

    # 1. UNREAD -> STAGED_PENDING
    r1 = cursor_read_cache.evaluate({**base_fields, "tool_use_id": "id1"})
    assert r1 is not None and r1["observed"]["decision"] == "first_read"
    # Confirm read -> CONFIRMED
    cursor_read_cache.confirm_read({**base_fields, "tool_use_id": "id1"})

    # 2. DENY_STREAK (3 denies, 4th degrades to warn)
    for i in range(3):
        ri = cursor_read_cache.evaluate({**base_fields, "tool_use_id": f"d{i}"})
        assert ri["emit"]["permission"] == "deny"
    r4 = cursor_read_cache.evaluate({**base_fields, "tool_use_id": "d3"})
    assert "permission" not in r4["emit"]  # degraded to warn

    # 3. EPOCH_CLEARED via clear_session_reads -> next read is fresh first_read
    cursor_read_cache.clear_session_reads("conv_rc_01")
    r_after = cursor_read_cache.evaluate({**base_fields, "tool_use_id": "id_post"})
    assert r_after["observed"]["decision"] == "first_read"

    # 4. Stop rollup throttle fails CLOSED when atomic write fails (I-BC2)
    state = home / "token-optimizer" / ".stop-rollup-last.json"
    assert cursor_bridge_rollup._stop_rollup_due_locked(state, 1000.0, lambda p, o: False) is False
    assert cursor_bridge_rollup._stop_rollup_due_locked(state, 1000.0, lambda p, o: bool(p.write_text(json.dumps(o)))) is True
    assert cursor_bridge_rollup._stop_rollup_due_locked(state, 1050.0, lambda p, o: True) is False


@pytest.mark.xfail(
    strict=True,
    reason="DEFECT D12: cursor_bridge_rollup._sweep_stale_locks only globs *.lock and .*.lock.candidate-*, leaking aged .*.lock.reclaim-* artifacts forever",
)
def test_defect_d12_sweep_stale_locks_misses_reclaim_artifacts(tmp_path):
    """Invariant I-BC6: _sweep_stale_locks must clean aged LeaseLock .reclaim-* and .stale-* files too."""
    to_dir = tmp_path / "to"
    locks = to_dir / ".locks"
    locks.mkdir(parents=True)
    old_t = time.time() - (10 * 86400)
    cand = locks / ".sess1.lock.candidate-deadbeef"
    reclaim = locks / ".sess1.lock.reclaim-deadbeef"
    for p in (cand, reclaim):
        p.write_text("{}", encoding="utf-8")
        os.utime(p, (old_t, old_t))

    cursor_bridge_rollup._sweep_stale_locks(to_dir)
    assert not cand.exists()
    assert not reclaim.exists(), "Aged .reclaim-* artifact was leaked by _sweep_stale_locks"
