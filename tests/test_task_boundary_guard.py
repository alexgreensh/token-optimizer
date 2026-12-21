"""State-machine, accounting, crash-safety, speed, and integration tests for
skills/token-optimizer/scripts/task_boundary_guard.py.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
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

import task_boundary_guard as tbg  # noqa: E402
from test_userpromptsubmit_runner import _load_runner  # noqa: E402


OLD_SID = "44fd4317-a139-4d04-8bd2-8ac19a725600"
FRESH_SID = "88bd3b73-c8e0-40df-90c9-eac843d76581"
MODEL = "claude-opus-4-6"


def _stamp(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="milliseconds")


def _write_rows(path: Path, rows: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return path


def _usage_row(
    ts: float,
    *,
    sid: str = OLD_SID,
    context: int = 160_000,
    write: int = 2_000,
    model: str = MODEL,
    ttl: str = "1h",
    cwd: str = "/work/user/repo_alpha",
) -> dict:
    return {
        "type": "assistant",
        "sessionId": sid,
        "timestamp": _stamp(ts),
        "cwd": cwd,
        "isSidechain": False,
        "message": {
            "id": f"msg_{int(ts)}",
            "role": "assistant",
            "model": model,
            "content": [{"type": "text", "text": "Ready."}],
            "usage": {
                "input_tokens": 100,
                "output_tokens": 120,
                "cache_read_input_tokens": max(0, context - write - 100),
                "cache_creation_input_tokens": write,
                "cache_creation": {f"ephemeral_{ttl}_input_tokens": write},
            },
        },
    }


def _user_row(ts: float, text: str, *, cwd: str = "/work/user/repo_alpha") -> dict:
    return {
        "type": "user",
        "timestamp": _stamp(ts),
        "cwd": cwd,
        "message": {"role": "user", "content": text},
    }


def test_explicit_state_machine_transitions_and_rollback_guard() -> None:
    """Every valid transition succeeds; illegal transitions and generation rollbacks fail loudly."""
    tbg._validate_transition(tbg.STATE_CLEAN, tbg.STATE_WARNED, 0, 1)
    tbg._validate_transition(tbg.STATE_CLEAN, tbg.STATE_HELD, 0, 1)
    tbg._validate_transition(tbg.STATE_HELD, tbg.STATE_RESOLVED_FRESH, 1, 2)
    tbg._validate_transition(tbg.STATE_RESOLVED_FRESH, tbg.STATE_WARNED, 2, 3)

    with pytest.raises(tbg.InvalidStateTransition):
        tbg._validate_transition(tbg.STATE_CLEAN, tbg.STATE_RESOLVED_FRESH, 0, 1)
    with pytest.raises(tbg.InvalidStateTransition):
        tbg._validate_transition(tbg.STATE_HELD, tbg.STATE_HELD, 1, 2)
    with pytest.raises(tbg.InvalidStateTransition):
        tbg._validate_transition(tbg.STATE_WARNED, tbg.STATE_RESOLVED_FRESH, 3, 3)
    with pytest.raises(tbg.InvalidStateTransition):
        tbg._validate_transition("NONEXISTENT_STATE", tbg.STATE_WARNED, 0, 1)


def test_idle_100k_to_299k_warn_idempotency_and_privacy(tmp_path: Path) -> None:
    """Mid-to-large cold idle (160K, >60m) warns once, is idempotent on replay, and leaks zero raw prompt/paths."""
    snap = tmp_path / "state"
    projects = tmp_path / "projects" / "-work-user-repo-alpha"
    now = 1_760_100_000.0
    secret_prompt = "SecretPromptText_NeverPersist_9988"
    secret_cwd = "/work/user/secret_repo_alpha"
    tpath = _write_rows(projects / f"{OLD_SID}.jsonl", [
        _user_row(now - 7205, "Earlier work", cwd=secret_cwd),
        _usage_row(now - 7200, context=160_000, cwd=secret_cwd),
    ])
    hook_input = {
        "session_id": OLD_SID,
        "transcript_path": str(tpath),
        "cwd": secret_cwd,
        "prompt": secret_prompt,
    }

    res1 = tbg.evaluate(hook_input, snapshot_dir=snap, now=now, env={tbg.ENV_MODE_KEY: "warn"})
    assert res1["kind"] == "warn"
    assert res1["boundary_type"] == "long_idle_gt_60m"
    assert res1["state"] == tbg.STATE_WARNED
    assert "additionalContext" not in res1

    # Marker exists, valid state, generation=1, zero raw prompt or raw path persisted!
    mpath = tbg._marker_path(snap, OLD_SID)
    raw_marker = mpath.read_text(encoding="utf-8")
    assert secret_prompt not in raw_marker
    assert secret_cwd not in raw_marker
    marker = json.loads(raw_marker)
    assert marker["state"] == tbg.STATE_WARNED
    assert marker["generation"] == 1

    # Idempotency: replaying the exact same hook event returns PASS without modifying generation!
    res2 = tbg.evaluate(hook_input, snapshot_dir=snap, now=now + 5, env={tbg.ENV_MODE_KEY: "warn"})
    assert res2["kind"] == "pass"
    assert json.loads(mpath.read_text(encoding="utf-8"))["generation"] == 1


def test_ask_mode_hold_resolve_fresh_writes_idempotent_savings_event(tmp_path: Path) -> None:
    """Full lifecycle CLEAN -> HELD -> RESOLVED_FRESH writes ONE idempotent savings_events row."""
    snap = tmp_path / "state"
    projects_root = tmp_path / "projects"
    proj_dir = projects_root / "-work-user-repo-alpha"
    trends_db = snap / "trends.db"
    now = 1_760_200_000.0
    prompt_text = "Start the new migration pipeline now."

    tpath = _write_rows(proj_dir / f"{OLD_SID}.jsonl", [
        _user_row(now - 5000, "Old work"),
        _usage_row(now - 4800, context=180_000, write=2_000),
    ])
    hook_input = {
        "session_id": OLD_SID,
        "transcript_path": str(tpath),
        "cwd": "/work/user/repo_alpha",
        "prompt": prompt_text,
    }

    # Checkpoint failure must degrade ask -> warn (fail-closed: never hold without checkpoint!).
    degraded = tbg.evaluate(
        hook_input, snapshot_dir=snap, now=now,
        env={tbg.ENV_MODE_KEY: "ask"}, checkpoint_saver=lambda _p, _s: False,
    )
    assert degraded["kind"] == "warn"

    # Fresh session dir with verified checkpoint -> HELD.
    snap2 = tmp_path / "state2"
    trends_db2 = snap2 / "trends.db"
    held = tbg.evaluate(
        hook_input, snapshot_dir=snap2, now=now,
        env={tbg.ENV_MODE_KEY: "ask"}, checkpoint_saver=lambda _p, _s: True,
    )
    assert held["kind"] == "block"
    assert held["state"] == tbg.STATE_HELD

    # User follows /clear and resends the held prompt in FRESH_SID with lean 15K handover!
    fresh_path = _write_rows(proj_dir / f"{FRESH_SID}.jsonl", [
        _user_row(now + 40, prompt_text),
        _usage_row(now + 45, sid=FRESH_SID, context=15_000, write=14_900),
    ])
    os.utime(fresh_path, (now + 45, now + 45))

    # Resolve after choice window elapses.
    stats1 = tbg.resolve(snapshot_dir=snap2, projects_dir=projects_root, trends_db=trends_db2, now=now + 700)
    assert stats1["resolved_fresh"] == 1
    assert stats1["inserted_events"] == 1

    # Read back savings_events AND receipts directly from SQLite.
    conn = sqlite3.connect(str(trends_db2))
    rows = conn.execute(
        "SELECT event_type, tokens_saved, cost_saved_usd, session_id, session_uuid, detail, unjoinable "
        "FROM savings_events"
    ).fetchall()
    receipts = conn.execute("SELECT receipt_key, savings_event_id FROM task_boundary_receipts").fetchall()
    conn.close()
    assert len(rows) == 1
    assert rows[0][0] == "task_boundary_restart"
    assert rows[0][1] == 180_000 - 15_000
    assert rows[0][2] > 0.0
    assert rows[0][3] == OLD_SID
    assert rows[0][4] == FRESH_SID
    assert rows[0][6] == 0
    assert len(receipts) == 1 and receipts[0][1] is not None

    # Marker advanced to RESOLVED_FRESH with generation=2.
    marker = json.loads(tbg._marker_path(snap2, OLD_SID).read_text(encoding="utf-8"))
    assert marker["state"] == tbg.STATE_RESOLVED_FRESH
    assert marker["generation"] == 2

    # Replay resolve() -> 0 duplicate savings_events rows!
    stats2 = tbg.resolve(snapshot_dir=snap2, projects_dir=projects_root, trends_db=trends_db2, now=now + 800)
    assert stats2["inserted_events"] == 0
    conn = sqlite3.connect(str(trends_db2))
    assert conn.execute("SELECT COUNT(*) FROM savings_events").fetchone()[0] == 1
    conn.close()


def test_overlap_exclusion_prevents_double_credit_with_resume_lean(tmp_path: Path) -> None:
    """If resume_lean already credited this handover, resolve transitions to RESOLVED_OVERLAP_SKIPPED with 0 new rows."""
    snap = tmp_path / "state"
    projects_root = tmp_path / "projects"
    proj_dir = projects_root / "-work-user-repo-alpha"
    trends_db = snap / "trends.db"
    now = 1_760_300_000.0
    prompt_text = "Resume cleanly after break."

    tpath = _write_rows(proj_dir / f"{OLD_SID}.jsonl", [
        _user_row(now - 5000, "Prior work"),
        _usage_row(now - 4800, context=150_000, write=2_000),
    ])
    tbg.evaluate(
        {"session_id": OLD_SID, "transcript_path": str(tpath), "cwd": "/work/user/repo_alpha", "prompt": prompt_text},
        snapshot_dir=snap, now=now, env={tbg.ENV_MODE_KEY: "ask"}, checkpoint_saver=lambda _p, _s: True,
    )
    fresh_path = _write_rows(proj_dir / f"{FRESH_SID}.jsonl", [
        _user_row(now + 20, prompt_text),
        _usage_row(now + 25, sid=FRESH_SID, context=12_000, write=11_900),
    ])
    os.utime(fresh_path, (now + 25, now + 25))

    # Pre-seed an existing resume_lean savings_event for OLD_SID.
    trends_db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(trends_db))
    conn.executescript(tbg._SAVINGS_SCHEMA)
    conn.execute(
        "INSERT INTO savings_events (timestamp, event_type, tokens_saved, cost_saved_usd, session_id, session_uuid, detail, model, unjoinable, origin) "
        "VALUES (?, 'resume_lean', 100000, 0.5, ?, ?, 'existing', ?, 0, 'local')",
        (_stamp(now + 30), OLD_SID, FRESH_SID, MODEL),
    )
    conn.commit()
    conn.close()

    stats = tbg.resolve(snapshot_dir=snap, projects_dir=projects_root, trends_db=trends_db, now=now + 700)
    assert stats["overlap_skipped"] == 1
    assert stats["inserted_events"] == 0
    marker = json.loads(tbg._marker_path(snap, OLD_SID).read_text(encoding="utf-8"))
    assert marker["state"] == tbg.STATE_RESOLVED_OVERLAP_SKIPPED


def test_cwd_repo_switch_and_terminal_states_compact_continue_unknown(tmp_path: Path) -> None:
    """Reaches cwd_repo_switch -> RESOLVED_COMPACT, RESOLVED_CONTINUE, and RESOLVED_UNKNOWN cleanly."""
    now = 1_760_400_000.0

    # 1. CWD repo switch at 80K context -> compact in old session -> RESOLVED_COMPACT.
    snap_c = tmp_path / "sc"
    proj_c = tmp_path / "pc" / "-work-user-repo-alpha"
    tp_c = _write_rows(proj_c / f"{OLD_SID}.jsonl", [
        _user_row(now - 60, "Work in repo_alpha", cwd="/work/user/repo_alpha"),
        _usage_row(now - 50, context=80_000, cwd="/work/user/repo_alpha"),
    ])
    res = tbg.evaluate(
        {"session_id": OLD_SID, "transcript_path": str(tp_c), "cwd": "/work/user/repo_beta", "prompt": "Start repo_beta"},
        snapshot_dir=snap_c, now=now, env={tbg.ENV_MODE_KEY: "warn"},
    )
    assert res["kind"] == "warn"
    assert res["boundary_type"] == "cwd_repo_switch"
    with tp_c.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "system", "subtype": "compact_boundary", "timestamp": _stamp(now + 30)}) + "\n")
        fh.write(json.dumps(_usage_row(now + 35, context=25_000, cwd="/work/user/repo_beta")) + "\n")
    tbg.resolve(snapshot_dir=snap_c, projects_dir=tmp_path / "pc", trends_db=snap_c / "trends.db", now=now + 700)
    assert json.loads(tbg._marker_path(snap_c, OLD_SID).read_text())["state"] == tbg.STATE_RESOLVED_COMPACT

    # 2. Continue without compact -> RESOLVED_CONTINUE.
    snap_k = tmp_path / "sk"
    proj_k = tmp_path / "pk" / "-work-user-repo-alpha"
    tp_k = _write_rows(proj_k / f"{OLD_SID}.jsonl", [
        _user_row(now - 60, "Work", cwd="/work/user/repo_alpha"),
        _usage_row(now - 50, context=80_000, cwd="/work/user/repo_alpha"),
    ])
    tbg.evaluate(
        {"session_id": OLD_SID, "transcript_path": str(tp_k), "cwd": "/work/user/repo_beta", "prompt": "Start"},
        snapshot_dir=snap_k, now=now, env={tbg.ENV_MODE_KEY: "warn"},
    )
    with tp_k.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(_usage_row(now + 20, context=82_000, cwd="/work/user/repo_beta")) + "\n")
    tbg.resolve(snapshot_dir=snap_k, projects_dir=tmp_path / "pk", trends_db=snap_k / "trends.db", now=now + 700)
    assert json.loads(tbg._marker_path(snap_k, OLD_SID).read_text())["state"] == tbg.STATE_RESOLVED_CONTINUE

    # 3. No activity -> RESOLVED_UNKNOWN.
    snap_u = tmp_path / "su"
    proj_u = tmp_path / "pu" / "-work-user-repo-alpha"
    tp_u = _write_rows(proj_u / f"{OLD_SID}.jsonl", [
        _user_row(now - 60, "Work", cwd="/work/user/repo_alpha"),
        _usage_row(now - 50, context=80_000, cwd="/work/user/repo_alpha"),
    ])
    tbg.evaluate(
        {"session_id": OLD_SID, "transcript_path": str(tp_u), "cwd": "/work/user/repo_beta", "prompt": "Start"},
        snapshot_dir=snap_u, now=now, env={tbg.ENV_MODE_KEY: "warn"},
    )
    tbg.resolve(snapshot_dir=snap_u, projects_dir=tmp_path / "pu", trends_db=snap_u / "trends.db", now=now + 700)
    assert json.loads(tbg._marker_path(snap_u, OLD_SID).read_text())["state"] == tbg.STATE_RESOLVED_UNKNOWN


def test_disjoint_from_cold_guard_300k_and_corrupt_symlink_fail_closed(tmp_path: Path) -> None:
    """Idle >= 300K defers to cold_guard (PASS); corrupt or symlinked markers fail closed."""
    snap = tmp_path / "state"
    proj = tmp_path / "projects" / "-work-user-repo-alpha"
    now = 1_760_500_000.0
    tp = _write_rows(proj / f"{OLD_SID}.jsonl", [
        _user_row(now - 5000, "Huge session"),
        _usage_row(now - 4800, context=350_000),
    ])
    # >= 300K idle must PASS so cold_guard owns it without duplicate messages.
    res = tbg.evaluate(
        {"session_id": OLD_SID, "transcript_path": str(tp), "cwd": "/work/user/repo_alpha", "prompt": "Go"},
        snapshot_dir=snap, now=now, env={tbg.ENV_MODE_KEY: "warn"},
    )
    assert res["kind"] == "pass"

    # Corrupt JSON marker -> _read_marker returns None (fail-closed).
    mpath = tbg._marker_path(snap, OLD_SID)
    mpath.parent.mkdir(parents=True, exist_ok=True)
    mpath.write_text("{corrupt_half_written", encoding="utf-8")
    assert tbg._read_marker(mpath) is None

    # Symlinked marker -> rejected by O_NOFOLLOW.
    target = tmp_path / "evil.json"
    target.write_text(json.dumps({"state": "WARNED", "generation": 1}), encoding="utf-8")
    mpath.unlink()
    mpath.symlink_to(target)
    assert tbg._read_marker(mpath) is None


def test_set_mode_undo_and_userpromptsubmit_runner_integration(tmp_path: Path, monkeypatch, capsys) -> None:
    """Mode config set/undo roundtrips fail-closed, and UserPromptSubmit runner emits UI-only systemMessage."""
    cfg = tmp_path / "config.json"
    receipt = tbg.set_mode(cfg, "warn")
    assert receipt["ok"] is True and receipt["after"] == "warn"
    assert tbg.resolved_mode(cfg, env={}) == "warn"
    assert tbg.undo_mode(cfg, receipt) is True
    assert tbg.resolved_mode(cfg, env={}) == "off"
    # Second undo fails closed because current value != receipt['after'].
    assert tbg.undo_mode(cfg, receipt) is False

    # End-to-end UserPromptSubmit runner check (160K cold idle -> systemMessage, zero additionalContext!).
    runner = _load_runner(monkeypatch, tmp_path)
    facade = runner.measure
    snap = tmp_path / "snap_run"
    snap.mkdir()
    proj = tmp_path / "claude" / "projects" / "-work-ex"
    now = time.time()
    tp = _write_rows(proj / f"{OLD_SID}.jsonl", [
        _user_row(now - 5000, "Earlier"),
        _usage_row(now - 4800, context=160_000),
    ])
    monkeypatch.setattr(facade, "SNAPSHOT_DIR", snap)
    monkeypatch.setattr(facade, "CONFIG_PATH", snap / "config.json")
    monkeypatch.setenv(tbg.ENV_MODE_KEY, "warn")
    hook_input = {
        "hook_event_name": "UserPromptSubmit",
        "session_id": OLD_SID,
        "transcript_path": str(tp),
        "cwd": "/work/user/repo_alpha",
        "prompt": "Continue on new task",
    }
    monkeypatch.setattr(runner, "_read_hook_input", lambda: hook_input)
    monkeypatch.setattr(runner, "_check_consent", lambda: True)
    monkeypatch.setattr(runner, "_harness_only_context", lambda: False)
    for sub in ("cold_guard", "prompt_continuity", "verbosity_steer", "quality_cache_warn"):
        monkeypatch.setattr(runner, f"_sub_{sub}", lambda _inp: None)
    monkeypatch.setattr(runner, "_quality_cache_is_missing", lambda _inp: False)

    assert runner.main() == 0
    out = capsys.readouterr().out.strip()
    payload = json.loads(out)
    assert "systemMessage" in payload
    assert "additionalContext" not in (payload.get("hookSpecificOutput") or {})


def test_speed_budget_and_cold_compile_gate_clean(tmp_path: Path) -> None:
    """Warm-path evaluate() on a 2 MB Mac-shaped transcript stays << 40 ms p95; not in mandatory hook sources."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("mr_check", REPO_ROOT / "hooks" / "module_runner.py")
    mr = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mr)
    assert "task_boundary_guard.py" not in getattr(mr, "_MEASURE_PACKAGE_SOURCES", ())

    # Create a 2 MB Mac-shaped transcript with recent warm turn.
    snap = tmp_path / "state_perf"
    proj = tmp_path / "projects" / "-work-perf"
    now = time.time()
    filler = json.dumps(_user_row(now - 200, "x" * 2000)) + "\n"
    tp = proj / f"{OLD_SID}.jsonl"
    tp.parent.mkdir(parents=True, exist_ok=True)
    with tp.open("w", encoding="utf-8") as fh:
        fh.write(filler * 950)
        fh.write(json.dumps(_usage_row(now - 10, context=160_000)) + "\n")
    assert tp.stat().st_size > 1_800_000

    hook_input = {
        "session_id": OLD_SID,
        "transcript_path": str(tp),
        "cwd": "/work/user/repo_alpha",
        "prompt": "Next warm turn",
    }
    timings_ms: list[float] = []
    for _ in range(20):
        t0 = time.perf_counter()
        res = tbg.evaluate(hook_input, snapshot_dir=snap, now=now, env={tbg.ENV_MODE_KEY: "warn"})
        timings_ms.append((time.perf_counter() - t0) * 1000.0)
        assert res["kind"] == "pass"
    timings_ms.sort()
    p95 = timings_ms[int(len(timings_ms) * 0.95)]
    assert p95 < 15.0, f"warm-path p95 too slow: {p95:.2f} ms"


def test_format_notices_prices_net_savings_and_never_auto() -> None:
    """Both long_idle_gt_60m and cwd_repo_switch notices show net priced savings and never auto-act."""
    idle = tbg.format_notices("long_idle_gt_60m", 160_000, MODEL, 5400.0, "1h")
    assert "est. ~$" in idle["warn"] and "net savings at API rates" in idle["warn"]
    assert "Nothing was changed automatically" in idle["warn"]

    cwd = tbg.format_notices("cwd_repo_switch", 120_000, MODEL, 120.0, "1h")
    assert "est. ~$" in cwd["warn"] and "net savings at API rates" in cwd["warn"]
    assert "rewrite at API rates" not in cwd["warn"]

    # Fail-closed when model pricing is unknown: shows token count, no fabricated dollar figure.
    unknown = tbg.format_notices("long_idle_gt_60m", 160_000, "unknown-model-xyz", 5400.0, "1h")
    assert "160K tokens" in unknown["warn"]
    assert "$" not in unknown["warn"]
