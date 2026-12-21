"""Automatic session-end durable background materialization for Levers 2 & 3.

Covers:
  - Automatic materialization via session-end-flush-worker (no manual call),
    including when the 2-minute refresh throttle skips collect_sessions.
  - Automatic materialization via collect_sessions (and skip of fresh active
    transcripts during mid-session --trigger stop).
  - Explicit state machine transitions: WRITING -> PENDING -> APPLIED -> CLEANED,
    plus terminal CANCELED and FAILED states.
  - Crash consistency at every write step (mid-.writing, after publish, before
    commit, after commit before unlink) and idempotent double-replay.
  - Transient SQLite busy/locked retry (liveness).
  - Zero hot-path cost: no blocking hook file imports or calls lever_materialize.

Synthetic fixtures only; never reads real transcripts or /private/tmp.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import sys

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
HOOKS = REPO / "hooks"
sys.path.insert(0, str(SCRIPTS))

from helpers.measure_split import exec_source_module as _split_exec_module  # noqa: E402
from _measure import lever_materialize, lever_savings, session_store_spool, structural_ledger  # noqa: E402


@pytest.fixture()
def measure(tmp_path, monkeypatch):
    claude_dir = tmp_path / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    settings_path = claude_dir / "settings.json"
    settings_path.write_text(json.dumps({"mcpServers": {}}, indent=2) + "\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("FORCE_PROMPT_CACHING_5M", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_PROMPT_CACHE_TTL", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL", raising=False)
    monkeypatch.delenv("ENABLE_PROMPT_CACHING_1H", raising=False)
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("TOKEN_OPTIMIZER_PRICING_TIER", "anthropic")
    monkeypatch.setenv("TOKEN_OPTIMIZER_RUNTIME", "claude")
    monkeypatch.syspath_prepend(str(SCRIPTS))
    sys.modules.pop("measure", None)
    spec = importlib.util.spec_from_file_location("measure", SCRIPTS / "measure.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["measure"] = mod
    _split_exec_module(mod)
    monkeypatch.setattr(mod, "CLAUDE_DIR", claude_dir)
    monkeypatch.setattr(mod, "SETTINGS_PATH", settings_path)
    monkeypatch.setattr(mod, "HOME", tmp_path)
    yield mod
    sys.modules.pop("measure", None)


def _assistant_row(
    *,
    sid: str,
    ts: str,
    msg_id: str,
    model: str = "claude-sonnet-4-6",
    inp: int = 20,
    cr: int = 0,
    cw1: int = 0,
    cw5: int = 0,
    out: int = 80,
    is_sidechain: bool = False,
) -> dict:
    row = {
        "type": "assistant",
        "timestamp": ts,
        "sessionId": sid,
        "message": {
            "id": msg_id,
            "role": "assistant",
            "model": model,
            "content": [{"type": "text", "text": "ok"}],
            "usage": {
                "input_tokens": inp,
                "cache_read_input_tokens": cr,
                "cache_creation_input_tokens": cw1 + cw5,
                "cache_creation": {
                    "ephemeral_1h_input_tokens": cw1,
                    "ephemeral_5m_input_tokens": cw5,
                },
                "output_tokens": out,
            },
        },
    }
    if is_sidechain:
        row["isSidechain"] = True
    return row


def _write_jsonl(path: Path, rows: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return path


def _seed_lever2_and_lever3_controls(measure, base_dt: datetime) -> None:
    # Lever 2: user-applied global trim 1 hour before session start
    trim = structural_ledger.make_trim(
        "skills", "dormant-skill", "global", 2000, 0,
        (base_dt - timedelta(hours=1)).isoformat(), "apply_safe",
    )
    structural_ledger.record_trim(measure.SNAPSHOT_DIR, trim)
    # Lever 3a: subagent 1h cache marker set before session start
    measure._subagent_cache_write_marker({
        "state": "set",
        "set_at": (base_dt - timedelta(hours=1)).isoformat(),
    })
    # Lever 3b: recorded pre-fix cache-break baseline before session start
    lever_savings.save_cache_break_baseline(
        measure.SNAPSHOT_DIR,
        baseline_id="stab-1",
        applied_at=(base_dt - timedelta(hours=1)).isoformat(),
        baseline_rebuilt_tokens_per_session=25_000,
        baseline_break_events_per_session=2.0,
        pre_sessions=4,
    )


def _seed_session_and_subagent(tmp_path: Path, sid: str, base_dt: datetime) -> tuple[Path, Path]:
    proj_dir = tmp_path / ".claude" / "projects" / "-tmp-proj"
    main_tp = proj_dir / f"{sid}.jsonl"
    sub_tp = proj_dir / sid / "subagents" / "agent-sub1.jsonl"
    _write_jsonl(main_tp, [
        _assistant_row(sid=sid, ts=base_dt.isoformat(), msg_id="m1", cw1=50_000, cr=0),
        _assistant_row(sid=sid, ts=(base_dt + timedelta(seconds=30)).isoformat(), msg_id="m2", cw1=0, cr=50_000),
        _assistant_row(sid=sid, ts=(base_dt + timedelta(seconds=60)).isoformat(), msg_id="m3", cw1=0, cr=50_000),
    ])
    # Subagent gets 1h write then a cache read after a 15-minute gap (5m < 900s <= 60m)
    _write_jsonl(sub_tp, [
        _assistant_row(sid=sid, ts=(base_dt + timedelta(seconds=10)).isoformat(), msg_id="s1", cw1=20_000, cr=0, is_sidechain=True),
        _assistant_row(sid=sid, ts=(base_dt + timedelta(seconds=910)).isoformat(), msg_id="s2", cw1=0, cr=60_000, is_sidechain=True),
    ])
    return main_tp, sub_tp


def test_session_end_flush_worker_materializes_levers_2_and_3_without_manual_call(measure, tmp_path, monkeypatch):
    sid = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    base_dt = datetime.now(timezone.utc) - timedelta(minutes=20)
    _seed_lever2_and_lever3_controls(measure, base_dt)
    main_tp, _ = _seed_session_and_subagent(tmp_path, sid, base_dt)

    # Stub unrelated heavy side effects inside the flush worker so this test isolates session-end materialization.
    monkeypatch.setattr(measure, "generate_standalone_dashboard", lambda **kw: None)
    monkeypatch.setattr(measure, "_flush_capture_checkpoint", lambda args: None)
    monkeypatch.setattr(measure, "_cleanup_quality_cache", lambda: None)
    monkeypatch.setattr(measure, "reclaim_orphaned_plugin_data_dirs", lambda: None)
    monkeypatch.setattr(measure, "_rotate_checkpoint_events", lambda: None)
    monkeypatch.setattr(measure, "_prune_trends_db", lambda: None)
    monkeypatch.setattr(measure, "_session_refresh_due", lambda: True)

    # Run the real detached session-end flush worker — NO manual lever_savings call!
    args = [
        "session-end-flush-worker", "--trigger", "end", "--defer",
        "--session-id", sid, "--transcript-path", str(main_tp), "--cwd", str(tmp_path / "proj"),
    ]
    measure._run_session_end_flush_worker(args, budget_seconds=20)

    # Queue must be completely drained (CLEANED)
    qdir = lever_materialize.queue_dir(measure.SNAPSHOT_DIR)
    assert list(qdir.glob("*.pending")) == []
    assert list(qdir.glob("*.failed")) == []

    # Both Lever 2 and Lever 3 rows must exist in trends.db and surface in _get_merged_savings!
    conn = measure._init_trends_db()
    try:
        ev_types = {
            r[0] for r in conn.execute("SELECT event_type FROM savings_events").fetchall()
        }
        assert lever_savings.EVENT_UNUSED_SETUP in ev_types
        assert lever_savings.EVENT_CACHE_TTL in ev_types
        assert lever_savings.EVENT_CACHE_BREAK in ev_types
        receipts = conn.execute("SELECT state FROM lever_materialize_receipts").fetchall()
        assert receipts and all(r[0] == lever_materialize.STATE_APPLIED for r in receipts)
    finally:
        conn.close()

    merged = measure._get_merged_savings(days=30)
    assert merged["lever_savings"]["unused_setup"]["status"] == "ok"
    assert merged["lever_savings"]["unused_setup"]["cost_saved_usd"] > 0
    assert merged["lever_savings"]["cache_write_policy"]["status"] == "ok"
    assert merged["lever_savings"]["cache_write_policy"]["ttl_policy_events"] == 1
    assert merged["lever_savings"]["cache_write_policy"]["cache_break_events"] == 1


def test_session_end_under_refresh_throttle_still_materializes_via_durable_queue(measure, tmp_path, monkeypatch):
    sid = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    base_dt = datetime.now(timezone.utc) - timedelta(minutes=15)
    _seed_lever2_and_lever3_controls(measure, base_dt)
    main_tp, _ = _seed_session_and_subagent(tmp_path, sid, base_dt)

    # Throttle says refresh ran < 2 min ago, so collect_sessions is skipped.
    monkeypatch.setattr(measure, "_session_refresh_due", lambda: False)
    called_collect = []
    monkeypatch.setattr(measure, "collect_sessions", lambda **kw: called_collect.append(1))

    args = [
        "session-end-flush-worker", "--trigger", "end", "--defer",
        "--session-id", sid, "--transcript-path", str(main_tp), "--cwd", str(tmp_path / "proj"),
    ]
    measure._run_session_end_flush_worker(args, budget_seconds=20)
    assert called_collect == []  # confirmed throttle skipped collect_sessions

    merged = measure._get_merged_savings(days=30)
    assert merged["lever_savings"]["unused_setup"]["status"] == "ok"
    assert merged["lever_savings"]["cache_write_policy"]["status"] == "ok"


def test_collect_sessions_materializes_and_skips_fresh_mid_session_stop(measure, tmp_path, monkeypatch):
    sid = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
    base_dt = datetime.now(timezone.utc) - timedelta(minutes=10)
    _seed_lever2_and_lever3_controls(measure, base_dt)
    main_tp, _ = _seed_session_and_subagent(tmp_path, sid, base_dt)

    # Mid-session --trigger stop on a brand-new transcript must NOT prematurely enqueue it.
    monkeypatch.setattr(measure.sys, "argv", ["measure.py", "session-end-flush-worker", "--trigger", "stop"])
    measure.collect_sessions(days=30, quiet=True, rebuild=False)
    conn = measure._init_trends_db()
    try:
        cnt_stop = conn.execute(
            "SELECT COUNT(*) FROM savings_events WHERE event_type IN (?, ?, ?)",
            (lever_savings.EVENT_UNUSED_SETUP, lever_savings.EVENT_CACHE_TTL, lever_savings.EVENT_CACHE_BREAK),
        ).fetchone()[0]
        assert cnt_stop == 0
    finally:
        conn.close()

    # Now update transcript (new mtime) and run non-stop collect_sessions -> materializes automatically!
    with main_tp.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(_assistant_row(
            sid=sid, ts=(base_dt + timedelta(seconds=90)).isoformat(), msg_id="m4", cw1=0, cr=50_000,
        )) + "\n")
    monkeypatch.setattr(measure.sys, "argv", ["measure.py", "collect"])
    measure.collect_sessions(days=30, quiet=True, rebuild=False)
    merged = measure._get_merged_savings(days=30)
    assert merged["lever_savings"]["unused_setup"]["status"] == "ok"
    assert merged["lever_savings"]["cache_write_policy"]["status"] == "ok"


def test_crash_consistency_at_every_write_step_and_replay_twice(measure, tmp_path, monkeypatch):
    sid = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
    base_dt = datetime.now(timezone.utc) - timedelta(minutes=25)
    _seed_lever2_and_lever3_controls(measure, base_dt)
    main_tp, _ = _seed_session_and_subagent(tmp_path, sid, base_dt)
    qdir = lever_materialize.queue_dir(measure.SNAPSHOT_DIR)

    # 1. Crash during WRITING (before os.replace): no .pending, no stray .writing.
    with monkeypatch.context() as m:
        m.setattr(lever_materialize.os, "replace", lambda a, b: (_ for _ in ()).throw(OSError("simulated crash")))
        with pytest.raises(OSError):
            lever_materialize.enqueue_session(measure.SNAPSHOT_DIR, session_uuid=sid, transcript_path=main_tp)
    assert list(qdir.glob("*.pending")) == []
    assert list(qdir.glob("*.writing")) == []

    # Plant a dead-PID orphan .writing file (SIGKILL before cleanup) and verify drain sweeps it.
    qdir.mkdir(parents=True, exist_ok=True)
    orphan = qdir / "deadbeefdeadbeefdeadbeefdeadbeef.99999999.writing"
    orphan.write_text("{partial", encoding="utf-8")
    monkeypatch.setattr(lever_materialize, "owner_is_gone", lambda pid: pid == 99999999)

    # 2. Publish succeeds (PENDING state), then process dies before drain runs.
    job_id = lever_materialize.enqueue_session(measure.SNAPSHOT_DIR, session_uuid=sid, transcript_path=main_tp)
    assert job_id is not None
    pending_file = qdir / f"{job_id}.pending"
    assert pending_file.is_file()
    envelope = json.loads(pending_file.read_text(encoding="utf-8"))
    assert envelope["state"] == lever_materialize.STATE_PENDING

    # 3. Crash inside drain BEFORE conn.commit(): rollback preserves 0 rows & keeps .pending intact.
    real_record = lever_materialize._record_terminal_receipt
    with monkeypatch.context() as m:
        m.setattr(lever_materialize, "_record_terminal_receipt",
                  lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("crash before commit")))
        st_pre = lever_materialize.drain_queue(measure)
    assert not orphan.exists()  # orphan .writing swept
    assert pending_file.is_file()  # job survived crash before commit
    assert st_pre["applied"] == 0
    conn = measure._init_trends_db()
    try:
        assert conn.execute("SELECT COUNT(*) FROM savings_events").fetchone()[0] == 0
    finally:
        conn.close()

    # 4. Crash AFTER conn.commit() BEFORE pending.unlink(): rows + receipt land, .pending stays.
    real_unlink = Path.unlink
    with monkeypatch.context() as m:
        def fail_pending_unlink(self, *a, **kw):
            if self.suffix == ".pending":
                raise OSError("crash after commit before unlink")
            return real_unlink(self, *a, **kw)
        m.setattr(Path, "unlink", fail_pending_unlink)
        st_post = lever_materialize.drain_queue(measure)
    assert st_post["applied"] == 1
    assert pending_file.is_file()  # simulated crash before unlink

    # Next drain sees APPLIED receipt, inserts ZERO duplicates, unlinks .pending -> CLEANED!
    st_recover = lever_materialize.drain_queue(measure)
    assert st_recover["deduped"] == 1 and st_recover["applied"] == 0
    assert not pending_file.exists()

    # Capture exact totals after recovery.
    conn = measure._init_trends_db()
    try:
        before_rows = conn.execute(
            "SELECT event_type, tokens_saved, cost_saved_usd FROM savings_events ORDER BY event_type"
        ).fetchall()
    finally:
        conn.close()
    assert len(before_rows) == 3  # unused_setup + cache_ttl (subagent) + cache_break

    # 5. Replay enqueue + drain TWICE -> zero duplicate rows, identical totals!
    for _ in range(2):
        jid2 = lever_materialize.enqueue_session(measure.SNAPSHOT_DIR, session_uuid=sid, transcript_path=main_tp)
        assert jid2 == job_id
        st_rep = session_store_spool.drain_collect(measure.SNAPSHOT_DIR, seconds=2.0)
        assert not pending_file.exists()
    conn = measure._init_trends_db()
    try:
        after_rows = conn.execute(
            "SELECT event_type, tokens_saved, cost_saved_usd FROM savings_events ORDER BY event_type"
        ).fetchall()
    finally:
        conn.close()
    assert after_rows == before_rows


def test_sqlite_locked_retry_liveness_and_terminal_cancel_and_fail_loudly(measure, tmp_path, capsys):
    sid = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"
    base_dt = datetime.now(timezone.utc) - timedelta(minutes=10)
    _seed_lever2_and_lever3_controls(measure, base_dt)
    main_tp, _ = _seed_session_and_subagent(tmp_path, sid, base_dt)
    qdir = lever_materialize.queue_dir(measure.SNAPSHOT_DIR)

    # Ensure DB exists, then hold an exclusive write lock on a second connection.
    setup_conn = measure._init_trends_db()
    lever_materialize.ensure_receipt_schema(setup_conn)
    lever_savings.ensure_schema(setup_conn)
    setup_conn.commit()
    setup_conn.close()

    job_id = lever_materialize.enqueue_session(measure.SNAPSHOT_DIR, session_uuid=sid, transcript_path=main_tp)
    pending_file = qdir / f"{job_id}.pending"

    blocker = sqlite3.connect(str(measure.TRENDS_DB), timeout=0.05)
    try:
        blocker.execute("BEGIN IMMEDIATE")
        short_conn = sqlite3.connect(str(measure.TRENDS_DB), timeout=0.01)
        try:
            st_locked = lever_materialize.drain_queue(measure, conn=short_conn)
        finally:
            short_conn.close()
        assert st_locked["deferred_locked"] >= 1
        assert pending_file.is_file()  # stays durable for retry!
    finally:
        blocker.rollback()
        blocker.close()

    # Once unlocked, drain succeeds (liveness).
    st_ok = lever_materialize.drain_queue(measure)
    assert st_ok["applied"] == 1
    assert not pending_file.exists()

    # Missing transcript -> terminal CANCELED receipt + unlink (liveness).
    ghost_id = lever_materialize.enqueue_session(
        measure.SNAPSHOT_DIR, session_uuid="ghost-session", transcript_path=tmp_path / "missing.jsonl",
    )
    st_cancel = lever_materialize.drain_queue(measure)
    assert st_cancel["canceled"] == 1
    assert not (qdir / f"{ghost_id}.pending").exists()
    conn = measure._init_trends_db()
    try:
        row = conn.execute(
            "SELECT state FROM lever_materialize_receipts WHERE job_id = ?", (ghost_id,)
        ).fetchone()
        assert row == (lever_materialize.STATE_CANCELED,)
    finally:
        conn.close()

    # Corrupt .pending JSON -> fails loudly to .failed + stderr, unlinks .pending.
    bad_pending = qdir / "badjob01.pending"
    bad_pending.write_text("{corrupt", encoding="utf-8")
    st_fail = lever_materialize.drain_queue(measure)
    assert st_fail["failed"] == 1
    assert not bad_pending.exists()
    assert (qdir / "badjob01.failed").is_file()
    assert "lever_materialize job badjob01 failed" in capsys.readouterr().err


def test_zero_hot_path_cost_blocking_hooks_unchanged():
    blocking_hooks = [
        SCRIPTS / "session_end.py",
        SCRIPTS / "bash_compress_hook.py",
        HOOKS / "stop_runner.py",
        HOOKS / "posttooluse_runner.py",
        HOOKS / "userpromptsubmit_runner.py",
        HOOKS / "sessionstart_runner.py",
    ]
    for path in blocking_hooks:
        text = path.read_text(encoding="utf-8")
        assert "lever_materialize" not in text, f"{path.name} must not call lever_materialize on blocking hook path"
