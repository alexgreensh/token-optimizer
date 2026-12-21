"""State-machine tests for Next Actions & Apply-Safe State (next-actions)."""
from __future__ import annotations

import json
import os
import sys
import threading
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "skills" / "token-optimizer" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from _measure import next_actions  # noqa: E402


def _make_facade(snap: Path):
    snap.mkdir(parents=True, exist_ok=True)
    return types.SimpleNamespace(
        SNAPSHOT_DIR=snap,
        DASHBOARD_PATH=snap / "dashboard.html",
        __file__=str(SCRIPTS_DIR / "measure.py"),
        _status_bar_dir=lambda: snap / "status-bar",
        _get_merged_savings=lambda days=30: {
            "period_days": 30,
            "output_waste": {"cost_saved_usd": 12.0},
            "stale_reads_reclaimable": {"cost_usd": 8.0},
            "model_routing": {"potential_cost_usd": 15.0},
        },
        _pid_is_running=lambda pid: False,
    )


def test_reachability_all_named_states_and_idempotency(tmp_path, monkeypatch):
    """Drive PREPARING -> REPORT_CACHED -> ACTION_DECLINED -> ACTION_RESTORED -> STATUS_BADGE_ACTIVE -> EXPIRED_7D -> REARMED_2X."""
    snap = tmp_path / "snap"
    facade = _make_facade(snap)
    monkeypatch.setattr(next_actions, "_call", lambda mod, fn, *a: (
        {"items": [{"id": "cold_guard:on", "kind": "cold_guard"}], "total_net_usd_month": 20.0}
        if (mod, fn) == ("apply_safe", "build_plan") else
        {"cost_saved_usd": 9.0} if (mod, fn) == ("cold_guard", "pool") else None
    ))

    # 1. PREPARING (no stored next_report.json yet)
    report, complete = next_actions._foreground_report(facade)
    assert complete is False and report["schema"] == 1

    # 2. REPORT_CACHED via _refresh()
    rc = next_actions._refresh(facade)
    assert rc == 0
    assert (snap / next_actions.REPORT_NAME).is_file()
    report2, complete2 = next_actions._foreground_report(facade)
    assert complete2 is True and report2["has_plan_items"] is True

    # 3. ACTION_DECLINED -> idempotent replay -> ACTION_RESTORED -> idempotent replay
    assert next_actions.main(facade, ["decline", "writes"]) == 0
    assert "writes" in json.loads((snap / "next_declined.json").read_text(encoding="utf-8"))
    # Idempotent decline replay
    assert next_actions.main(facade, ["decline", "writes"]) == 0
    res_declined = next_actions._result(facade, report2, show_all=True)
    assert any(h["id"] == "writes" and h["why"] == "declined" for h in res_declined["hidden"])

    assert next_actions.main(facade, ["restore", "writes"]) == 0
    assert "writes" not in json.loads((snap / "next_declined.json").read_text(encoding="utf-8"))
    # Idempotent restore replay
    assert next_actions.main(facade, ["restore", "writes"]) == 0

    # 4. STATUS_BADGE_ACTIVE -> EXPIRED_7D -> REARMED_2X
    t0 = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(next_actions, "_now", lambda: t0)
    summary = {"period_days": 30, "output_waste": {"cost_saved_usd": 12.0}}
    next_actions.on_savings_refresh(facade, summary)
    badge = next_actions.status_action(facade, "sess_1")
    assert badge is not None and badge["id"] == "apply_safe"

    # After 8 days at same amount -> STATUS_BADGE_EXPIRED_7D (empty output -> None)
    monkeypatch.setattr(next_actions, "_now", lambda: t0 + timedelta(days=8))
    next_actions.on_savings_refresh(facade, summary)
    assert next_actions.status_action(facade, "sess_1") is None

    # Amount doubles (20 -> 45) -> STATUS_BADGE_REARMED_2X
    monkeypatch.setattr(next_actions, "_call", lambda mod, fn, *a: (
        {"items": [{"id": "cold_guard:on", "kind": "cold_guard"}], "total_net_usd_month": 45.0}
        if (mod, fn) == ("apply_safe", "build_plan") else
        {"cost_saved_usd": 9.0} if (mod, fn) == ("cold_guard", "pool") else None
    ))
    monkeypatch.setattr(next_actions, "_now", lambda: t0 + timedelta(days=9))
    next_actions.on_savings_refresh(facade, summary)
    badge2 = next_actions.status_action(facade, "sess_1")
    assert badge2 is not None and badge2["id"] == "apply_safe"


def test_invalid_transitions_and_crash_atomic_write(tmp_path, monkeypatch):
    """Invalid action ID returns exit 2; corrupt JSON degrades safely; crash before os.replace preserves prior file."""
    snap = tmp_path / "snap"
    facade = _make_facade(snap)

    # Invalid action ID rejected without modifying next_declined.json
    assert next_actions.main(facade, ["decline", "nonexistent_action"]) == 2
    assert not (snap / "next_declined.json").exists()

    # Corrupt next_report.json and next_action.json fail open safely
    (snap / next_actions.REPORT_NAME).write_text("{corrupt", encoding="utf-8")
    (snap / "next_action.json").write_text("[]", encoding="utf-8")
    _, complete = next_actions._foreground_report(facade)
    assert complete is False
    assert next_actions.status_action(facade, "sess_1") is None

    # Simulated crash before os.replace preserves prior file intact and cleans temp file
    target = snap / "next_declined.json"
    next_actions._write(target, {"writes": "2026-06-01"})
    monkeypatch.setattr(os, "replace", lambda a, b: (_ for _ in ()).throw(OSError("simulated crash")))
    with pytest.raises(OSError, match="simulated crash"):
        next_actions._write(target, {"routing": "2026-06-02"})
    assert json.loads(target.read_text(encoding="utf-8")) == {"writes": "2026-06-01"}
    leftovers = [p.name for p in snap.iterdir() if p.name.startswith(".next_declined.json")]
    assert leftovers == []


def test_concurrency_refresh_lock_single_flight(tmp_path, monkeypatch):
    """While next_refresh.lock is held, _start_refresh spawns 0 duplicate workers."""
    snap = tmp_path / "snap"
    facade = _make_facade(snap)
    spawns = []
    monkeypatch.setattr(next_actions, "spawn_detached", lambda argv, **kw: spawns.append(argv) or True)

    lock = snap / next_actions.LOCK_NAME
    with next_actions._exclusive(lock, timeout=0) as held:
        assert held is True
        next_actions._start_refresh(facade)
        assert spawns == []

    # Once released, _start_refresh acquires and spawns once
    next_actions._start_refresh(facade)
    assert len(spawns) == 1


@pytest.mark.xfail(
    strict=True,
    reason="DEFECT D17: next_actions decline/restore does an unlocked read-modify-write on next_declined.json, losing concurrent user declines",
)
def test_defect_d17_concurrent_declines_lose_update(tmp_path, monkeypatch):
    """Invariant I-NA3: two concurrent decline commands must preserve both declined action IDs."""
    snap = tmp_path / "snap"
    facade = _make_facade(snap)
    barrier = threading.Barrier(2)
    real_read = next_actions._read

    def sync_read(path):
        res = real_read(path)
        if Path(path).name == "next_declined.json":
            barrier.wait(timeout=5)
        return res

    monkeypatch.setattr(next_actions, "_read", sync_read)

    t1 = threading.Thread(target=next_actions.main, args=(facade, ["decline", "writes"]))
    t2 = threading.Thread(target=next_actions.main, args=(facade, ["decline", "routing"]))
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)

    declined = json.loads((snap / "next_declined.json").read_text(encoding="utf-8"))
    assert "writes" in declined and "routing" in declined, f"Lost concurrent decline: {declined}"
