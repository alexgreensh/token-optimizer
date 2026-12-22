"""State-machine, accounting, crash-safety, dashboard, and latency tests for
skills/token-optimizer/scripts/attachment_guard.py.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import sys
import time

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "skills" / "token-optimizer" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import attachment_guard as ag  # noqa: E402
from test_savings_story_render import base as story_base, render_savings, story  # noqa: E402
from test_userpromptsubmit_runner import _load_runner  # noqa: E402

SID = "55aa4317-a139-4d04-8bd2-8ac19a725600"
MODEL = "claude-sonnet-4-6"


def _stamp(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="milliseconds")


def _write_rows(path: Path, rows: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return path


def _asst_row(ts: float, *, context: int = 80_000, write: int = 2_000, model: str = MODEL) -> dict:
    return {
        "type": "assistant",
        "timestamp": _stamp(ts),
        "message": {
            "id": f"msg_{int(ts)}",
            "role": "assistant",
            "model": model,
            "content": [{"type": "text", "text": "Ok."}],
            "usage": {
                "input_tokens": 50,
                "output_tokens": 80,
                "cache_read_input_tokens": max(0, context - write - 50),
                "cache_creation_input_tokens": write,
                "cache_creation": {"ephemeral_1h_input_tokens": write, "ephemeral_5m_input_tokens": 0},
            },
        },
    }


def _att_row(ts: float, atype: str, content: str) -> dict:
    return {"type": "attachment", "timestamp": _stamp(ts), "attachment": {"type": atype, "content": content}}


def test_explicit_state_machine_all_eligible_states_and_rollback_guard() -> None:
    """Non-vacuous state-machine check: every named state is reachable and illegal/rollback transitions fail."""
    reached = {ag.STATE_CLEAN}
    valid_edges = [
        (ag.STATE_CLEAN, ag.STATE_DETECTED, 0, 1),
        (ag.STATE_DETECTED, ag.STATE_SUGGESTED, 1, 2),
        (ag.STATE_SUGGESTED, ag.STATE_APPLIED, 2, 3),
        (ag.STATE_APPLIED, ag.STATE_RESOLVED_SAVED, 3, 4),
        (ag.STATE_RESOLVED_SAVED, ag.STATE_RESOLVED_UNDONE, 4, 5),
        (ag.STATE_RESOLVED_UNDONE, ag.STATE_DETECTED, 5, 6),
        (ag.STATE_DETECTED, ag.STATE_RESOLVED_NO_CHANGE, 6, 7),
    ]
    for cur, nxt, g0, g1 in valid_edges:
        ag._validate_transition(cur, nxt, g0, g1)
        reached.add(nxt)
    assert reached == ag.VALID_STATES

    with pytest.raises(ag.InvalidStateTransition):
        ag._validate_transition(ag.STATE_CLEAN, ag.STATE_RESOLVED_SAVED, 0, 1)
    with pytest.raises(ag.InvalidStateTransition):
        ag._validate_transition(ag.STATE_SUGGESTED, ag.STATE_SUGGESTED, 2, 3)
    with pytest.raises(ag.InvalidStateTransition):
        ag._validate_transition(ag.STATE_DETECTED, ag.STATE_SUGGESTED, 4, 4)
    with pytest.raises(ag.InvalidStateTransition):
        ag._validate_transition("BOGUS", ag.STATE_DETECTED, 0, 1)


def test_scan_evaluate_resolve_savings_and_replay_idempotency(tmp_path: Path) -> None:
    """End-to-end CLEAN -> DETECTED -> SUGGESTED -> APPLIED -> RESOLVED_SAVED lifecycle with exact idempotency."""
    snap = tmp_path / "state"
    projects = tmp_path / "projects"
    pdir = projects / "-work-user-secret-proj"
    db = snap / "trends.db"
    t0 = 1_760_300_000.0
    blob = "const SecretEditorCode_8844 = 'never_persist_me';\n" * 80  # ~1.2K tokens per attachment

    rows = [
        _att_row(t0, "edited_text_file", blob),
        _asst_row(t0 + 1),
        _att_row(t0 + 10, "edited_text_file", blob),
        _asst_row(t0 + 11),
        _att_row(t0 + 20, "edited_text_file", blob),
        _asst_row(t0 + 21),
        _att_row(t0 + 30, "edited_text_file", blob),
        _asst_row(t0 + 31),
    ]
    tpath = _write_rows(pdir / f"{SID}.jsonl", rows)

    # 1. Off-hot-path scan detects repeated edited_text_file snapshots -> DETECTED.
    rec = ag.scan_transcript(tpath, session_id=SID, snapshot_dir=snap, now=t0 + 35)
    assert rec is not None
    assert rec["state"] == ag.STATE_DETECTED
    assert rec["att_class"] == "file_edited_snapshot"
    assert rec["repeat_events"] == 3

    # Privacy invariant: zero raw attachment content or project path in marker file.
    raw_marker = ag._marker_path(snap, SID).read_text(encoding="utf-8")
    assert "SecretEditorCode_8844" not in raw_marker
    assert "secret-proj" not in raw_marker

    # 2. Hot-path evaluate() emits ONE UI-only priced suggestion (DETECTED -> SUGGESTED).
    ev1 = ag.evaluate({"session_id": SID}, snapshot_dir=snap, now=t0 + 40, env={ag.ENV_MODE_KEY: "warn"})
    assert ev1["kind"] == "warn"
    assert ev1["state"] == ag.STATE_SUGGESTED
    assert "est. ~$" in ev1["text"]
    assert "Nothing was changed automatically" in ev1["text"]
    # Replay is idempotent -> PASS.
    ev2 = ag.evaluate({"session_id": SID}, snapshot_dir=snap, now=t0 + 41, env={ag.ENV_MODE_KEY: "warn"})
    assert ev2 == {"kind": "pass"}

    # 3. User acts, and says so: later turns after t0 + 40 have ZERO edited_text_file re-attachments!
    assert ag.record_action(
        snapshot_dir=snap, session_id=SID, att_class="file_edited_snapshot",
        baseline_per_turn_tokens=rec["baseline_per_turn_tokens"], project_name=pdir.name, now=t0 + 42,
    )["state"] == ag.STATE_APPLIED
    rows.extend([
        _asst_row(t0 + 100),
        _asst_row(t0 + 140),
        _asst_row(t0 + 180),
    ])
    _write_rows(tpath, rows)

    # 4. Off-hot-path resolve() verifies real drop and writes exactly 1 idempotent savings_events row.
    st1 = ag.resolve(snapshot_dir=snap, projects_dir=projects, trends_db=db, now=t0 + 400)
    assert st1["resolved_saved"] == 1
    assert st1["inserted_events"] == 1
    # Replay resolve() writes 0 duplicates!
    st2 = ag.resolve(snapshot_dir=snap, projects_dir=projects, trends_db=db, now=t0 + 410)
    assert st2["inserted_events"] == 0

    conn = sqlite3.connect(str(db))
    ev_rows = conn.execute(
        "SELECT event_type, tokens_saved, cost_saved_usd, unjoinable, detail FROM savings_events"
    ).fetchall()
    rcpts = conn.execute("SELECT receipt_key, savings_event_id FROM attachment_guard_receipts").fetchall()
    conn.close()
    assert len(ev_rows) == 1
    assert ev_rows[0][0] == ag.EVENT_TYPE
    assert ev_rows[0][1] > 0
    assert ev_rows[0][2] > 0.0
    assert ev_rows[0][3] == 0
    assert "file_edited_snapshot" in ev_rows[0][4]
    assert len(rcpts) == 1 and rcpts[0][1] is not None


def test_no_change_books_zero_and_undo_stops_accrual(tmp_path: Path) -> None:
    """Zero fabrication: if attachment waste does NOT drop, RESOLVED_NO_CHANGE writes 0 rows;
    undo_action transitions to RESOLVED_UNDONE."""
    snap = tmp_path / "state"
    projects = tmp_path / "projects"
    pdir = projects / "-work-user-proj"
    db = snap / "trends.db"
    t0 = 1_760_400_000.0
    blob = "IDE selection content repeating every turn.\n" * 80

    rows = [
        _att_row(t0, "opened_file_in_ide", blob), _asst_row(t0 + 1),
        _att_row(t0 + 10, "opened_file_in_ide", blob), _asst_row(t0 + 11),
        _att_row(t0 + 20, "opened_file_in_ide", blob), _asst_row(t0 + 21),
        _att_row(t0 + 30, "opened_file_in_ide", blob), _asst_row(t0 + 31),
    ]
    tpath = _write_rows(pdir / f"{SID}.jsonl", rows)
    ag.scan_transcript(tpath, session_id=SID, snapshot_dir=snap, now=t0 + 35)
    ag.evaluate({"session_id": SID}, snapshot_dir=snap, now=t0 + 40, env={ag.ENV_MODE_KEY: "warn"})

    # User did NOT turn off IDE context -> repeats keep arriving after suggestion!
    rows.extend([
        _att_row(t0 + 100, "opened_file_in_ide", blob), _asst_row(t0 + 101),
        _att_row(t0 + 120, "opened_file_in_ide", blob), _asst_row(t0 + 121),
    ])
    _write_rows(tpath, rows)

    st = ag.resolve(snapshot_dir=snap, projects_dir=projects, trends_db=db, now=t0 + 400)
    assert st["no_change"] == 1
    assert st["inserted_events"] == 0
    assert not db.exists()
    assert ag._read_marker(ag._marker_path(snap, SID))["state"] == ag.STATE_RESOLVED_NO_CHANGE

    # Record reversible action -> APPLIED, then undo -> RESOLVED_UNDONE.
    applied = ag.record_action(
        snapshot_dir=snap, session_id=SID, att_class="file_ide_context",
        baseline_per_turn_tokens=1500.0, project_name="-work-user-proj", model=MODEL, now=t0 + 450,
    )
    assert applied is not None and applied["state"] == ag.STATE_APPLIED
    assert ag.undo_action(snapshot_dir=snap, session_id=SID, now=t0 + 460) is True
    assert ag._read_marker(ag._marker_path(snap, SID))["state"] == ag.STATE_RESOLVED_UNDONE


def test_exact_epoch_additional_context_dedup_and_flush(tmp_path: Path) -> None:
    """Identical TO additionalContext in same epoch is suppressed once, resets on new epoch,
    and flushes idempotently to savings_events off-hot-path."""
    snap = tmp_path / "state"
    db = snap / "trends.db"
    ctx = "[Token Optimizer] Read cache already loaded src/app.py\n" * 20

    out1, dup1 = ag.dedup_additional_context(ctx, session_id=SID, epoch_id="ep0", snapshot_dir=snap, model=MODEL)
    out2, dup2 = ag.dedup_additional_context(ctx, session_id=SID, epoch_id="ep0", snapshot_dir=snap, model=MODEL)
    # New compaction epoch resets dedup window cleanly.
    out3, dup3 = ag.dedup_additional_context(ctx, session_id=SID, epoch_id="ep1", snapshot_dir=snap, model=MODEL)

    assert out1 == ctx and dup1 is False
    assert out2 is None and dup2 is True
    assert out3 == ctx and dup3 is False
    assert not db.exists()  # Zero SQLite on hot path!

    st1 = ag.resolve(snapshot_dir=snap, projects_dir=tmp_path / "projects", trends_db=db)
    st2 = ag.resolve(snapshot_dir=snap, projects_dir=tmp_path / "projects", trends_db=db)
    assert st1["dedup_inserted"] == 1
    assert st2["dedup_inserted"] == 0

    conn = sqlite3.connect(str(db))
    rows = conn.execute("SELECT event_type, tokens_saved, cost_saved_usd FROM savings_events").fetchall()
    conn.close()
    assert len(rows) == 1
    assert rows[0][0] == ag.EVENT_TYPE and rows[0][1] > 0 and rows[0][2] > 0.0


def test_fail_closed_corrupt_symlink_and_mode_roundtrip(tmp_path: Path) -> None:
    """Corrupt/symlinked markers fail closed to PASS; set_mode/undo_mode round-trip cleanly."""
    snap = tmp_path / "state"
    mpath = ag._marker_path(snap, SID)
    mpath.parent.mkdir(parents=True, exist_ok=True)
    mpath.write_text("{bad json", encoding="utf-8")
    assert ag.evaluate({"session_id": SID}, snapshot_dir=snap, env={ag.ENV_MODE_KEY: "warn"}) == {"kind": "pass"}

    mpath.unlink()
    target = tmp_path / "outside.json"
    target.write_text(json.dumps({"state": ag.STATE_DETECTED, "generation": 1}), encoding="utf-8")
    os.symlink(target, mpath)
    assert ag.evaluate({"session_id": SID}, snapshot_dir=snap, env={ag.ENV_MODE_KEY: "warn"}) == {"kind": "pass"}

    cfg = tmp_path / "config.json"
    receipt = ag.set_mode(cfg, "warn")
    assert ag.resolved_mode(cfg, env={}) == "warn"
    assert ag.undo_mode(cfg, receipt) is True
    assert ag.resolved_mode(cfg, env={}) == "off"


def test_dashboard_renders_attachment_waste_and_task_boundary_lines() -> None:
    """Both levers render on their own lines in savings_story.js AND legacy dashboard.html estItems."""
    s = story_base()
    data = {"savings": s}
    s["attachment_waste_estimated"] = {
        "events": 4, "tokens_saved": 48_000, "cost_saved_usd": 1.25, "label": "Attachment waste avoided",
    }
    s["task_boundary_restart_estimated"] = {
        "events": 3, "tokens_saved": 420_000, "cost_saved_usd": 4.50, "label": "Task-boundary clean restarts",
    }
    s["action_savings"]["estimates_usd"]["attachment_waste_estimated"] = 1.25
    s["action_savings"]["estimates_usd"]["task_boundary_restart_estimated"] = 4.50
    s["action_savings"]["estimated_usd"] = round(float(s["action_savings"]["estimated_usd"]) + 5.75, 4)

    story_html = story(data)
    assert "Attachment waste avoided" in story_html
    assert "Task-boundary clean restarts" in story_html

    legacy_html = render_savings(s, with_story=False)
    assert "Attachment waste avoided" in legacy_html
    assert "Task-boundary clean restarts" in legacy_html


def test_hot_path_speed_budget_and_runner_wiring(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Warm evaluate() stays far under the 40 ms p95 hook budget; default off is zero-cost."""
    snap = tmp_path / "state"
    t_off = []
    for _ in range(50):
        t0 = time.perf_counter()
        res = ag.evaluate({"session_id": SID}, snapshot_dir=snap, env={ag.ENV_MODE_KEY: "off"})
        t_off.append((time.perf_counter() - t0) * 1000.0)
        assert res == {"kind": "pass"}

    t_warm = []
    for _ in range(50):
        t0 = time.perf_counter()
        res = ag.evaluate({"session_id": SID}, snapshot_dir=snap, env={ag.ENV_MODE_KEY: "warn"})
        t_warm.append((time.perf_counter() - t0) * 1000.0)
        assert res == {"kind": "pass"}

    p95_warm = sorted(t_warm)[int(0.95 * len(t_warm))]
    assert p95_warm < 10.0, f"attachment_guard warm p95 too slow: {p95_warm:.2f} ms"

    runner = _load_runner(monkeypatch, tmp_path)
    assert hasattr(runner, "_sub_attachment_guard")
    assert runner._sub_attachment_guard({"session_id": SID}) is None
