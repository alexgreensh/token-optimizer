"""Per-user savings accounting, idempotency, dashboard/pilot-report display, and
exact offline-oracle parity tests for all four combined savings levers.

Synthetic fixtures only; never reads real transcripts or /private/tmp.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib.util
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
ASSETS = REPO / "skills" / "token-optimizer" / "assets"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(REPO))

from helpers.measure_split import exec_source_module as _split_exec_module  # noqa: E402
from _measure import lever_savings, pilot_report, structural_ledger  # noqa: E402
import dashboard_assets  # noqa: E402
import scripts.oracle_cache_ttl as oracle_cache_ttl  # noqa: E402
import scripts.oracle_prefix_carry as oracle_prefix_carry  # noqa: E402
import scripts.oracle_workload_billing as oracle_billing  # noqa: E402

pytestmark = pytest.mark.usefixtures("aged_by_mtime")  # fixtures age files with os.utime
import scripts.oracle_workload_session as oracle_session  # noqa: E402


@pytest.fixture()
def measure(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("TOKEN_OPTIMIZER_PRICING_TIER", "anthropic")
    monkeypatch.syspath_prepend(str(SCRIPTS))
    sys.modules.pop("measure", None)
    spec = importlib.util.spec_from_file_location("measure", SCRIPTS / "measure.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["measure"] = mod
    _split_exec_module(mod)
    yield mod
    sys.modules.pop("measure", None)


def _node_eval(js_code: str, payload: dict) -> str:
    node = shutil.which("node")
    if not node:
        pytest.skip("Node required for dashboard JS rendering tests")
    res = subprocess.run(
        [node, "-", json.dumps(payload)],
        input=js_code,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return res.stdout


def _claude_assistant_row(
    *,
    ts: str,
    msg_id: str,
    model: str,
    inp: int = 10,
    cr: int = 0,
    cw1: int = 0,
    cw5: int = 0,
    out: int = 50,
    content: list | None = None,
    is_sidechain: bool = False,
) -> dict:
    row = {
        "type": "assistant",
        "timestamp": ts,
        "sessionId": "11111111-1111-4111-8111-111111111111",
        "message": {
            "id": msg_id,
            "role": "assistant",
            "model": model,
            "content": content if content is not None else [{"type": "text", "text": "ok"}],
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


# ====================================================================
# 1. State Machine, Zero Fabrication ("not measured yet"), Fail-Closed
# ====================================================================

def test_no_data_shows_not_measured_yet_never_zero_or_guess(measure):
    summary = measure._get_merged_savings(days=30)
    levers = summary["lever_savings"]
    assert set(levers.keys()) == set(lever_savings.LEVER_ORDER)
    for key in lever_savings.LEVER_ORDER:
        entry = levers[key]
        assert entry["status"] == "not_measured"
        assert entry["cost_saved_usd"] is None
        assert entry["events"] == 0
        assert entry["display_value"] == "not measured yet"

    # Pilot report renders all 4 levers as "not measured yet", <= 12 lines.
    report = pilot_report.collect(measure)
    lines = pilot_report.render(report)
    assert len(lines) <= 12
    text = "\n".join(lines)
    assert "Tool-result shrink: not measured yet" in text
    assert "Unused-setup trims: not measured yet" in text
    assert "Cache-write & breaks: not measured yet" in text
    assert "Keep-warm: not measured yet" in text


def test_unapplied_and_pending_trims_never_record_savings(measure):
    conn = measure._init_trends_db()
    try:
        sid = "11111111-1111-4111-8111-111111111111"
        base_dt = datetime.now(timezone.utc) - timedelta(hours=2)
        turns = [
            {
                "timestamp": base_dt.isoformat(),
                "model": "claude-sonnet-4-6",
                "input_tokens": 20,
                "cache_creation_1h": 50000,
                "cache_read": 0,
                "output_tokens": 100,
            }
        ]
        # State UNOBSERVED: 0 trims applied -> 0 rows.
        res0 = lever_savings.record_unused_setup_session(measure, conn, session_uuid=sid, turns=turns)
        assert res0["inserted"] == 0

        # Detected (unattributed, NOT user-applied) trim -> must NOT be counted.
        detected = structural_ledger.make_trim(
            "skills", "dormant", "global", 2000, 0,
            (base_dt - timedelta(hours=1)).isoformat(), "detected",
        )
        structural_ledger.record_trim(measure.SNAPSHOT_DIR, detected)
        res_det = lever_savings.record_unused_setup_session(measure, conn, session_uuid=sid, turns=turns)
        assert res_det["inserted"] == 0

        # Applied trim AFTER session started (APPLIED_PENDING_SESSIONS) -> 0 rows for earlier session.
        applied = structural_ledger.make_trim(
            "skills", "dormant-applied", "global", 2000, 0,
            (base_dt + timedelta(hours=1)).isoformat(), "apply_safe",
        )
        structural_ledger.record_trim(measure.SNAPSHOT_DIR, applied)
        res_pre = lever_savings.record_unused_setup_session(measure, conn, session_uuid=sid, turns=turns)
        assert res_pre["inserted"] == 0

        # Applied trim then UNDONE (SUPERSEDED_OR_UNDONE) -> post-close session records 0 rows.
        structural_ledger.close_trim(
            measure.SNAPSHOT_DIR, applied["id"], (base_dt + timedelta(hours=2)).isoformat(), "apply-safe undo"
        )
        post_undo_turns = [{**turns[0], "timestamp": (base_dt + timedelta(hours=3)).isoformat()}]
        res_closed = lever_savings.record_unused_setup_session(
            measure, conn, session_uuid="22222222-2222-4222-8222-222222222222", turns=post_undo_turns
        )
        assert res_closed["inserted"] == 0
        count = conn.execute("SELECT COUNT(*) FROM savings_events").fetchone()[0]
        assert count == 0
    finally:
        conn.close()


def test_cache_break_baseline_atomic_and_fail_closed(tmp_path):
    snap = tmp_path / "snap"
    # Absent -> None
    assert lever_savings.load_cache_break_baseline(snap) is None
    # Invalid inputs rejected
    with pytest.raises(ValueError):
        lever_savings.save_cache_break_baseline(
            snap, baseline_id="b0", applied_at="2026-12-21T00:00:00Z",
            baseline_rebuilt_tokens_per_session=0, baseline_break_events_per_session=0, pre_sessions=0,
        )
    # Atomic write leaves no temp sibling
    p = lever_savings.save_cache_break_baseline(
        snap, baseline_id="b1", applied_at="2026-12-21T00:00:00Z",
        baseline_rebuilt_tokens_per_session=20000, baseline_break_events_per_session=2.0, pre_sessions=3,
    )
    assert p.is_file()
    assert [f.name for f in snap.iterdir()] == [lever_savings.CACHE_BREAK_BASELINE_FILE]
    loaded = lever_savings.load_cache_break_baseline(snap)
    assert loaded["baseline_id"] == "b1" and loaded["baseline_rebuilt_tokens_per_session"] == 20000.0
    # Corrupt JSON -> fail-closed None
    p.write_text("{corrupt", encoding="utf-8")
    assert lever_savings.load_cache_break_baseline(snap) is None
    # Symlink -> fail-closed None
    real = tmp_path / "real.json"
    real.write_text(json.dumps({"baseline_id": "x", "applied_at": "2026-12-21T00:00:00Z",
                                "baseline_rebuilt_tokens_per_session": 5000}), encoding="utf-8")
    p.unlink()
    p.symlink_to(real)
    assert lever_savings.load_cache_break_baseline(snap) is None


# ====================================================================
# 2. Idempotency: Replaying the Same Session Twice Never Double-Counts
# ====================================================================

def test_idempotency_across_all_four_levers(measure, tmp_path, monkeypatch):
    conn = measure._init_trends_db()
    now_utc = datetime.now(timezone.utc) - timedelta(minutes=30)
    sid = "33333333-3333-4333-8333-333333333333"
    model = "claude-sonnet-4-6"

    # Lever 1 hot-path compression_log idempotency (same tool_use_id replayed twice)
    import compression_log
    monkeypatch.setattr(compression_log, "SNAPSHOT_DIR", Path(measure.SNAPSHOT_DIR))
    monkeypatch.setattr(compression_log, "TRENDS_DB", Path(measure.TRENDS_DB))
    for _ in range(2):
        compression_log.log_compression_event(
            feature="carry_file_read_shrink",
            original_tokens=4000,
            compressed_tokens=400,
            session_id=sid,
            command_pattern="cat foo.py",
            tier="measured",
            model=model,
            verified=True,
            idempotency_key=f"carry:{sid}:toolu_01:carry_file_read_shrink",
        )
    ce_cnt = conn.execute(
        "SELECT COUNT(*) FROM compression_events WHERE feature = 'carry_file_read_shrink'"
    ).fetchone()[0]
    assert ce_cnt == 1

    # Lever 1 savings_events replay idempotency
    turns = [
        {"timestamp": (now_utc + timedelta(seconds=10)).isoformat(), "model": model,
         "input_tokens": 10, "cache_creation_1h": 10000, "cache_read": 0},
        {"timestamp": (now_utc + timedelta(seconds=60)).isoformat(), "model": model,
         "input_tokens": 10, "cache_creation_1h": 0, "cache_read": 10000},
    ]
    ev1 = [{"id": "toolu_01", "timestamp": now_utc.isoformat(),
            "feature": "carry_file_read_shrink", "tokens_removed": 3600, "model": model}]
    r1a = lever_savings.record_carry_shrink_session(measure, conn, session_uuid=sid, events=ev1, turns=turns)
    r1b = lever_savings.record_carry_shrink_session(measure, conn, session_uuid=sid, events=ev1, turns=turns)
    assert r1a["inserted"] == 1 and r1a["cost_saved_usd"] > 0
    assert r1b["inserted"] == 0 and r1b["cost_saved_usd"] == 0.0

    # Lever 2 replay idempotency
    trim = structural_ledger.make_trim(
        "skills", "unused-x", "global", 1500, 0,
        (now_utc - timedelta(hours=1)).isoformat(), "audit_action",
    )
    structural_ledger.record_trim(measure.SNAPSHOT_DIR, trim)
    r2a = lever_savings.record_unused_setup_session(measure, conn, session_uuid=sid, turns=turns)
    r2b = lever_savings.record_unused_setup_session(measure, conn, session_uuid=sid, turns=turns)
    assert r2a["inserted"] == 1 and r2a["cost_saved_usd"] > 0
    assert r2b["inserted"] == 0 and r2b["cost_saved_usd"] == 0.0

    # Lever 3 replay idempotency (both TTL policy and avoidable cache-break baseline)
    sub_turns = [
        {"timestamp": now_utc.isoformat(), "model": model,
         "input_tokens": 10, "cache_creation_1h": 10000, "cache_read": 0},
        {"timestamp": (now_utc + timedelta(minutes=10)).isoformat(), "model": model,
         "input_tokens": 10, "cache_creation_1h": 0, "cache_read": 10000},
        {"timestamp": (now_utc + timedelta(minutes=20)).isoformat(), "model": model,
         "input_tokens": 10, "cache_creation_1h": 0, "cache_read": 10000},
    ]
    lever_savings.save_cache_break_baseline(
        Path(measure.SNAPSHOT_DIR),
        baseline_id="fix1",
        applied_at=(now_utc - timedelta(hours=1)).isoformat(),
        baseline_rebuilt_tokens_per_session=20000.0,
        baseline_break_events_per_session=2.0,
        pre_sessions=2,
    )
    r3a = lever_savings.record_cache_policy_session(
        measure, conn, session_uuid=sid, turns=sub_turns, is_subagent=True, subagent_1h_active=True
    )
    r3b = lever_savings.record_cache_policy_session(
        measure, conn, session_uuid=sid, turns=sub_turns, is_subagent=True, subagent_1h_active=True
    )
    assert r3a["inserted"] == 2 and r3a["cost_saved_usd"] > 0
    assert r3b["inserted"] == 0 and r3b["cost_saved_usd"] == 0.0

    # Lever 4 keepwarm replay idempotency (pause_key unique index)
    pk = measure._keepwarm_pause_key(sid, now_utc.timestamp())
    n4a = measure._keepwarm_log_realized_savings(0, 0.42, sid, detail="test", model=model, pause_key=pk)
    n4b = measure._keepwarm_log_realized_savings(0, 0.42, sid, detail="test", model=model, pause_key=pk)
    assert n4a == 1 and n4b == 0

    # Verify total savings_events rows: 1 (L1) + 1 (L2) + 2 (L3) + 1 (L4) = 5 (zero duplicates).
    rows = conn.execute("SELECT event_type, COUNT(*) FROM savings_events GROUP BY event_type").fetchall()
    counts = dict(rows)
    assert counts == {
        lever_savings.EVENT_CARRY_SHRINK: 1,
        lever_savings.EVENT_UNUSED_SETUP: 1,
        lever_savings.EVENT_CACHE_TTL: 1,
        lever_savings.EVENT_CACHE_BREAK: 1,
        lever_savings.EVENT_KEEPWARM: 1,
    }
    conn.close()

    # Verify zero double-count into raw measured total_cost_usd in _get_savings_summary.
    summ = measure._get_savings_summary(days=30)
    assert summ["total_cost_usd"] == 0.0
    assert summ["lever_savings"]["carry_result_shrink"]["status"] == "ok"
    assert summ["lever_savings"]["carry_result_shrink"]["tier"] == "measured"
    assert summ["lever_savings"]["unused_setup"]["status"] == "ok"
    assert summ["lever_savings"]["unused_setup"]["tier"] == "measured"
    assert summ["lever_savings"]["cache_write_policy"]["status"] == "ok"
    assert summ["lever_savings"]["cache_write_policy"]["tier"] == "estimated"


# ====================================================================
# 3. Exact Offline-Oracle Parity Tests for ALL FOUR Levers
# ====================================================================

def test_parity_lever1_carry_shrink_equals_offline_oracle(measure, tmp_path):
    """Per-user carry_result_shrink total equals scripts/oracle_workload_billing.score_call_persistence."""
    model = "claude-sonnet-4-6"
    t0 = datetime(2026, 12, 20, 10, 0, 0, tzinfo=timezone.utc)
    tool_text = "\n".join(f"line {i:04d} stable file content payload" for i in range(120))
    sid = "44444444-4444-4444-8444-444444444444"
    rows = [
        _claude_assistant_row(
            ts=(t0 + timedelta(seconds=1)).isoformat(), msg_id="m0", model=model,
            inp=50, cr=0, cw1=5000, out=30,
            content=[{"type": "tool_use", "id": "tu_read1", "name": "Bash", "input": {"command": "cat app.py"}}],
        ),
        {
            "type": "user", "timestamp": (t0 + timedelta(seconds=5)).isoformat(), "sessionId": sid,
            "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu_read1", "content": tool_text}]},
        },
        # Arrival request (1h cache write) + 3 warm cache_read turns before compaction + 1 post-compaction turn.
        _claude_assistant_row(ts=(t0 + timedelta(seconds=10)).isoformat(), msg_id="m1", model=model, inp=20, cr=5000, cw1=2000),
        _claude_assistant_row(ts=(t0 + timedelta(seconds=20)).isoformat(), msg_id="m2", model=model, inp=20, cr=7000, cw1=200),
        _claude_assistant_row(ts=(t0 + timedelta(seconds=30)).isoformat(), msg_id="m3", model=model, inp=20, cr=7200, cw1=200),
        _claude_assistant_row(ts=(t0 + timedelta(seconds=40)).isoformat(), msg_id="m4", model=model, inp=20, cr=7400, cw1=200),
        {"type": "system", "subtype": "compact_boundary", "timestamp": (t0 + timedelta(seconds=50)).isoformat(), "sessionId": sid},
        _claude_assistant_row(ts=(t0 + timedelta(seconds=60)).isoformat(), msg_id="m5", model=model, inp=20, cr=1000, cw1=2000),
    ]
    jsonl = _write_jsonl(tmp_path / "sess_l1.jsonl", rows)

    # Offline oracle calculation
    parsed = oracle_session.parse_session(jsonl)
    assert len(parsed.calls) == 1
    call = parsed.calls[0]
    removed_tokens = 1200  # suppose lossless shrink removed 1200 tokens net of pointer
    arr_u, lat_u, later_hits, _ = oracle_billing.score_call_persistence(
        removed_tokens, call.arrival_req_idx, call.epoch_any, parsed.requests
    )
    assert later_hits == 3  # m2, m3, m4 (stops at compact_boundary before m5!)
    oracle_units = arr_u + lat_u
    card = oracle_billing.resolve_model_card(model, full_input=7000)
    oracle_usd = oracle_units * float(card["input"]) / 1e6

    # Per-user lever_savings calculation on the SAME transcript
    conn = measure._init_trends_db()
    try:
        res = lever_savings.record_carry_shrink_session(
            measure,
            conn,
            session_uuid=sid,
            transcript_path=jsonl,
            events=[{
                "id": "tu_read1",
                "timestamp": (t0 + timedelta(seconds=5)).isoformat(),
                "feature": "carry_file_read_shrink",
                "tokens_removed": removed_tokens,
                "model": model,
            }],
        )
        assert res["inserted"] == 1
        assert res["reference_units"] == pytest.approx(oracle_units, rel=1e-4, abs=1e-4)
        assert res["cost_saved_usd"] == pytest.approx(oracle_usd, rel=1e-4, abs=1e-6)
        row = conn.execute(
            "SELECT tokens_saved, cost_saved_usd FROM savings_events WHERE event_type = ?",
            (lever_savings.EVENT_CARRY_SHRINK,),
        ).fetchone()
        assert row[0] == removed_tokens * (1 + later_hits)
        assert row[1] == pytest.approx(oracle_usd, rel=1e-4, abs=1e-6)
    finally:
        conn.close()


def test_parity_lever2_unused_setup_equals_offline_oracle(measure, tmp_path):
    """Per-user unused_setup_trim total equals scripts/oracle_prefix_carry per-request pricing."""
    model = "claude-opus-4-6"
    t0 = datetime(2026, 12, 20, 11, 0, 0, tzinfo=timezone.utc)
    sid = "55555555-5555-4555-8555-555555555555"
    trimmed_tokens = 2500

    rows = [
        # Req 0: first turn (1h cache write)
        _claude_assistant_row(ts=(t0 + timedelta(seconds=10)).isoformat(), msg_id="p0", model=model, inp=50, cr=0, cw1=30000),
        # Req 1: warm cache read
        _claude_assistant_row(ts=(t0 + timedelta(seconds=30)).isoformat(), msg_id="p1", model=model, inp=50, cr=30000, cw1=500),
        # Req 2: warm cache read
        _claude_assistant_row(ts=(t0 + timedelta(seconds=50)).isoformat(), msg_id="p2", model=model, inp=50, cr=30500, cw1=500),
        # Req 3: cold 5m rebuild (cache_read == 0, cache_write_5m > 0)
        _claude_assistant_row(ts=(t0 + timedelta(seconds=70)).isoformat(), msg_id="p3", model=model, inp=50, cr=0, cw5=31000),
    ]
    jsonl = _write_jsonl(tmp_path / "sess_l2.jsonl", rows)

    # Offline oracle pricing via oracle_prefix_carry helpers
    parsed = oracle_session.parse_session(jsonl)
    usage_reqs = [r for r in parsed.requests if r.has_usage]
    assert len(usage_reqs) == 4
    oracle_units = 0.0
    oracle_usd = 0.0
    for idx, req in enumerate(usage_reqs):
        card = oracle_billing.resolve_model_card(req.raw_model, full_input=req.full_input)
        mult, usd_per_tok = oracle_prefix_carry._request_prefix_usd_per_token(req, card, is_first=(idx == 0))
        oracle_units += trimmed_tokens * mult
        oracle_usd += trimmed_tokens * usd_per_tok

    # Per-user lever_savings calculation for an applied trim BEFORE session start
    trim = structural_ledger.make_trim(
        "mcp_tools", "giant_unused", "global", trimmed_tokens, 0,
        (t0 - timedelta(hours=1)).isoformat(), "apply_safe",
    )
    structural_ledger.record_trim(measure.SNAPSHOT_DIR, trim)
    turns = [
        {"timestamp": (t0 + timedelta(seconds=10)).isoformat(), "model": model, "input_tokens": 50, "cache_read": 0, "cache_creation_1h": 30000},
        {"timestamp": (t0 + timedelta(seconds=30)).isoformat(), "model": model, "input_tokens": 50, "cache_read": 30000, "cache_creation_1h": 500},
        {"timestamp": (t0 + timedelta(seconds=50)).isoformat(), "model": model, "input_tokens": 50, "cache_read": 30500, "cache_creation_1h": 500},
        {"timestamp": (t0 + timedelta(seconds=70)).isoformat(), "model": model, "input_tokens": 50, "cache_read": 0, "cache_creation_5m": 31000},
    ]
    conn = measure._init_trends_db()
    try:
        res = lever_savings.record_unused_setup_session(
            measure, conn, session_uuid=sid, turns=turns, observed_before_after_drop=trimmed_tokens
        )
        assert res["inserted"] == 1
        assert res["tokens_saved"] == trimmed_tokens * 4
        assert res["reference_units"] == pytest.approx(oracle_units, rel=1e-4, abs=1e-4)
        assert res["cost_saved_usd"] == pytest.approx(oracle_usd, rel=1e-4, abs=1e-6)
    finally:
        conn.close()


def test_parity_lever3_cache_ttl_and_breaks_equal_offline_oracle(measure, tmp_path):
    """Per-user Lever 3 (subagent 1h TTL + avoidable cache breaks) equals scripts/oracle_cache_ttl."""
    model = "claude-sonnet-4-6"
    t0 = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)
    card = oracle_billing.resolve_model_card(model, full_input=25000)
    inp_rate = float(card["input"])

    # --- 3a. Subagent 1h TTL policy parity ---
    sub_dir = tmp_path / "subagent_1h"
    sub_rows = [
        _claude_assistant_row(ts=t0.isoformat(), msg_id="s0", model=model, inp=10, cr=0, cw1=10000, is_sidechain=True),
        _claude_assistant_row(ts=(t0 + timedelta(minutes=10)).isoformat(), msg_id="s1", model=model, inp=10, cr=10000, cw1=0, is_sidechain=True),
        _claude_assistant_row(ts=(t0 + timedelta(minutes=20)).isoformat(), msg_id="s2", model=model, inp=10, cr=10000, cw1=0, is_sidechain=True),
    ]
    _write_jsonl(sub_dir / "agent-sub1.jsonl", sub_rows)
    oracle_sub, _ = oracle_cache_ttl.analyze_cache_ttl_folder(sub_dir)
    # Oracle counterfactual: switching this 1h subagent down to 5m would COST net_units (negative delta => 1h saved -net_units).
    cf_to_5m = oracle_sub["counterfactuals"]["b_main_1h_subagent_5m"]
    oracle_1h_net_units = -float(cf_to_5m["net_units"])
    oracle_1h_net_usd = oracle_1h_net_units * inp_rate / 1e6
    assert oracle_1h_net_units > 0  # 20k * 1.15 - 10k * 0.75 = 15,500 units

    sub_turns = [
        {"timestamp": t0.isoformat(), "model": model, "input_tokens": 10, "cache_read": 0, "cache_creation_1h": 10000},
        {"timestamp": (t0 + timedelta(minutes=10)).isoformat(), "model": model, "input_tokens": 10, "cache_read": 10000, "cache_creation_1h": 0},
        {"timestamp": (t0 + timedelta(minutes=20)).isoformat(), "model": model, "input_tokens": 10, "cache_read": 10000, "cache_creation_1h": 0},
    ]
    conn = measure._init_trends_db()
    try:
        res_ttl = lever_savings.record_cache_policy_session(
            measure, conn,
            session_uuid="66666666-6666-4666-8666-666666666666",
            turns=sub_turns,
            is_subagent=True,
            subagent_1h_active=True,
        )
        assert res_ttl["inserted"] == 1
        assert res_ttl["reference_units"] == pytest.approx(oracle_1h_net_units, rel=1e-4, abs=1e-2)
        assert res_ttl["cost_saved_usd"] == pytest.approx(oracle_1h_net_usd, rel=1e-4, abs=1e-6)

        # --- 3b. Avoidable within-TTL cache-break prevention parity ---
        br_dir = tmp_path / "breaks_pre"
        br_rows = [
            _claude_assistant_row(ts=t0.isoformat(), msg_id="b0", model=model, inp=20, cr=0, cw1=20000),
            # Within-TTL (2m) same-model full prefix break: cache_read drops to 0, 20k rebuilt at 1h write.
            _claude_assistant_row(ts=(t0 + timedelta(minutes=2)).isoformat(), msg_id="b1", model=model, inp=20, cr=0, cw1=20000),
        ]
        _write_jsonl(br_dir / "main-break.jsonl", br_rows)
        oracle_br, _ = oracle_cache_ttl.analyze_cache_ttl_folder(br_dir)
        cf_br = oracle_br["counterfactuals"]["d_avoidable_breaks_same_model"]
        assert cf_br["removed_break_events"] == 1
        assert cf_br["removed_break_tokens"] == 20000
        oracle_br_units = float(cf_br["net_units"])  # 20000 * (2.0 - 0.1) = 38000
        oracle_br_usd = oracle_br_units * inp_rate / 1e6

        # User records pre-fix baseline from that session, stabilizes prefix, then runs a clean post-fix session.
        lever_savings.save_cache_break_baseline(
            Path(measure.SNAPSHOT_DIR),
            baseline_id="stab-1",
            applied_at=(t0 + timedelta(hours=1)).isoformat(),
            baseline_rebuilt_tokens_per_session=20000.0,
            baseline_break_events_per_session=1.0,
            pre_sessions=1,
        )
        clean_post_turns = [
            {"timestamp": (t0 + timedelta(hours=2)).isoformat(), "model": model, "input_tokens": 20, "cache_read": 0, "cache_creation_1h": 20000},
            {"timestamp": (t0 + timedelta(hours=2, minutes=2)).isoformat(), "model": model, "input_tokens": 20, "cache_read": 20000, "cache_creation_1h": 0},
        ]
        res_br = lever_savings.record_cache_policy_session(
            measure, conn,
            session_uuid="77777777-7777-4777-8777-777777777777",
            turns=clean_post_turns,
            is_subagent=False,
        )
        assert res_br["inserted"] == 1
        assert res_br["tokens_saved"] == 20000
        assert res_br["reference_units"] == pytest.approx(oracle_br_units, rel=1e-4, abs=1e-2)
        assert res_br["cost_saved_usd"] == pytest.approx(oracle_br_usd, rel=1e-4, abs=1e-6)
    finally:
        conn.close()


def test_parity_lever4_keepwarm_equals_offline_oracle(measure, tmp_path):
    """Per-user keepwarm_estimated realized net equals scripts/oracle_cache_ttl._eval_keepwarm."""
    model = "claude-sonnet-4-6"
    t0 = datetime(2026, 12, 20, 14, 0, 0, tzinfo=timezone.utc)
    sid = "88888888-8888-4888-8888-888888888888"
    ctx = 150000
    card = oracle_billing.resolve_model_card(model, full_input=ctx)
    inp_rate = float(card["input"])

    # Offline oracle session: 150k 1h context, 75-min gap (>60m, <=120m) causing a full cold rebuild.
    kw_dir = tmp_path / "kw_oracle"
    kw_rows = [
        _claude_assistant_row(ts=t0.isoformat(), msg_id="k0", model=model, inp=20, cr=0, cw1=ctx),
        _claude_assistant_row(ts=(t0 + timedelta(minutes=75)).isoformat(), msg_id="k1", model=model, inp=20, cr=0, cw1=ctx),
    ]
    _write_jsonl(kw_dir / "main-kw.jsonl", kw_rows)
    oracle_kw, _ = oracle_cache_ttl.analyze_cache_ttl_folder(kw_dir)
    cf_kw = oracle_kw["counterfactuals"]["e_keepwarm_hindsight_60m_to_120m"]
    assert cf_kw["pings"] == 1 and cf_kw["avoided_cold_rebuilds"] == 1
    oracle_ping_usd = float(cf_kw["ping_cost_units"]) * inp_rate / 1e6
    oracle_net_usd = float(cf_kw["net_units"]) * inp_rate / 1e6

    # Product keepwarm_detect_realized on a warm-resumed pause after 1 ping at minute 55 (resumed at minute 75).
    warm_tp = _write_jsonl(
        tmp_path / "warm_resume.jsonl",
        [_claude_assistant_row(ts=t0.isoformat(), msg_id="w0", model=model, inp=20, cr=0, cw1=ctx)],
    )
    pre_size = warm_tp.stat().st_size
    with warm_tp.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(
            _claude_assistant_row(ts=(t0 + timedelta(minutes=75)).isoformat(), msg_id="w1", model=model, inp=20, cr=ctx, cw1=0)
        ) + "\n")
    arm_ts = t0.timestamp() + 10.0
    ping_ts = t0.timestamp() + 55 * 60.0
    now_ts = t0.timestamp() + 80 * 60.0
    pause_key = measure._keepwarm_pause_key(sid, arm_ts)
    measure._keepwarm_ledger_append({
        "session_id": sid,
        "ts": ping_ts,
        "status": "ok",
        "source": "keepwarm-headless",
        "action": "warm",
        "auto": True,
        "proof": True,
        "pause_key": pause_key,
        "model": model,
        "cost_usd": oracle_ping_usd,
    })
    rec = {
        "session_id": sid,
        "ts": arm_ts,
        "last_turn_ts": t0.timestamp(),
        "ttl_kind": "1h",
        "model": model,
        "prefix_proxy": ctx,
        "transcript_path": str(warm_tp),
        "byte_size": pre_size,
        "transcript_mtime": t0.timestamp(),
        "pings_fired": [ping_ts],
        "auto_warm": True,
        "terminal_turn": "old-turn",
    }
    res = measure.keepwarm_detect_realized(now=now_ts, records=[rec])
    assert res["realized"] == 1
    assert res["booked_usd"] == pytest.approx(oracle_net_usd, rel=1e-4, abs=1e-4)

    # Replaying keepwarm_detect_realized must be a no-op (idempotent).
    res2 = measure.keepwarm_detect_realized(now=now_ts + 10, records=[rec])
    assert res2["realized"] == 0 and res2["booked_usd"] == 0.0


# ====================================================================
# 4. Dashboard (Story + Legacy JS in Node) and Pilot Report Display
# ====================================================================

def test_dashboard_and_pilot_report_show_each_lever_with_tier_labels():
    lever_payload = {
        "carry_result_shrink": {
            "key": "carry_result_shrink", "label": "Lossless tool-result shrink",
            "pilot_label": "Tool-result shrink", "tier": "measured", "status": "ok",
            "events": 4, "tokens_saved": 120000, "cost_saved_usd": 1.85,
        },
        "unused_setup": {
            "key": "unused_setup", "label": "Unused-setup trims",
            "pilot_label": "Unused-setup trims", "tier": "measured", "status": "ok",
            "events": 2, "tokens_saved": 45000, "cost_saved_usd": 0.90,
        },
        "cache_write_policy": {
            "key": "cache_write_policy", "label": "Cache-write policy & breaks",
            "pilot_label": "Cache-write & breaks", "tier": "estimated", "status": "not_measured",
            "events": 0, "tokens_saved": 0, "cost_saved_usd": None,
        },
        "keepwarm": {
            "key": "keepwarm", "label": "Keep-warm across breaks",
            "pilot_label": "Keep-warm", "tier": "estimated", "status": "ok",
            "events": 3, "tokens_saved": 0, "cost_saved_usd": 2.40,
        },
    }
    # Verify dashboard template inlines lever_savings.js
    tpl = (ASSETS / "dashboard.html").read_text(encoding="utf-8")
    assert "/*@include lever_savings.js*/" in tpl
    inlined = dashboard_assets.inline(tpl, ASSETS)
    assert "function leverSavingsHtml(" in inlined

    # Render in Node via lever_savings.js + savings_story.js
    esc = (
        "const esc = x => String(x == null ? '' : x).replace(/[&<>\"']/g, "
        "c => ({'&':'&amp;','<':'&lt;','>':'&gt;','\"':'&quot;',\"'\":'&#39;'}[c]));\n"
    )
    js = (
        esc
        + (ASSETS / "lever_savings.js").read_text(encoding="utf-8") + "\n"
        + (ASSETS / "savings_story.js").read_text(encoding="utf-8") + "\n"
        + "const data = JSON.parse(process.argv[2]);\n"
        + "process.stdout.write(leverSavingsHtml(data));\n"
    )
    html = _node_eval(js, {"savings": {"lever_savings": lever_payload}})
    assert 'data-lever="carry_result_shrink"' in html
    assert "$1.85" in html and "[measured]" in html
    assert 'data-lever="unused_setup"' in html
    assert "$0.90" in html
    assert 'data-lever="cache_write_policy"' in html
    assert "not measured yet" in html
    assert 'data-lever="keepwarm"' in html
    assert "$2.40" in html and "[estimated]" in html

    # Pilot report lines
    report = {
        "version": "5.13.88",
        "install_date": "2026-10-01",
        "capacity_pct": 25,
        "saved_since_install_usd": 50.0,
        "saved_7d_usd": 12.0,
        "split": {"measured_usd": 30.0, "estimated_usd": 10.0, "routing_usd": 10.0},
        "split_7d": {"measured_usd": 8.0, "estimated_usd": 2.0, "routing_usd": 2.0},
        "routing": {"on": True, "since": "2026-10-05"},
        "setup_trims_applied": 2,
        "nudges": {"followed": 1, "total": 2},
        "levers": lever_savings.pilot_levers({"lever_savings": lever_payload}),
    }
    lines = pilot_report.render(report)
    assert len(lines) <= 12
    assert "Tool-result shrink: $1.85 [measured]" in lines
    assert "Unused-setup trims: $0.90 [measured]" in lines
    assert "Cache-write & breaks: not measured yet" in lines
    assert "Keep-warm: $2.40 [estimated]" in lines


def test_reconcile_carry_from_db_uses_counted_reread_and_is_idempotent(measure):
    """_get_savings_summary materializes carry_* compression_events + counted_reread once."""
    conn = measure._init_trends_db()
    ts = (datetime.now() - timedelta(hours=1)).isoformat()
    sid = "99999999-9999-4999-8999-999999999999"
    try:
        cur = conn.execute(
            "INSERT INTO compression_events "
            "(timestamp, session_id, session_uuid, feature, command_pattern, original_tokens, "
            "compressed_tokens, compression_ratio, quality_preserved, verified, model, tier) "
            "VALUES (?, ?, ?, 'carry_dup_block_shrink', 'cat a.py', 5000, 1000, 0.8, 1, 1, 'claude-sonnet-4-6', 'measured')",
            (ts, sid, sid),
        )
        ce_id = cur.lastrowid
        conn.execute(
            "INSERT OR REPLACE INTO counted_reread "
            "(event_key, source, session_uuid, event_ts, tokens, reread_tokens, oneshot_usd, "
            "reread_usd, turns_counted, transcript_mtime, computed_at) "
            "VALUES (?, 'ce', ?, ?, 4000, 16000, 0.024, 0.0048, 4, 1.0, ?)",
            (f"ce:{ce_id}", sid, ts, ts),
        )
        conn.commit()
    finally:
        conn.close()

    # First summary materializes the savings_events row; second summary must be idempotent.
    s1 = measure._get_savings_summary(days=30)
    s2 = measure._get_savings_summary(days=30)
    l1_first = s1["lever_savings"]["carry_result_shrink"]
    l1_second = s2["lever_savings"]["carry_result_shrink"]
    assert l1_first["status"] == "ok" and l1_first["tier"] == "measured"
    assert l1_first["events"] == 1
    assert l1_first["tokens_saved"] == 20000
    assert l1_first["cost_saved_usd"] == pytest.approx(0.0288, abs=1e-4)
    assert l1_second == l1_first
    # Raw savings_events measured total stays 0 (compression_events owns the arrival credit; no double count).
    assert s1["total_cost_usd"] == 0.0
    conn = measure._init_trends_db()
    try:
        cnt = conn.execute(
            "SELECT COUNT(*) FROM savings_events WHERE event_type = ?",
            (lever_savings.EVENT_CARRY_SHRINK,),
        ).fetchone()[0]
        assert cnt == 1
    finally:
        conn.close()


def test_apply_safe_dedupe_and_skill_listing_record_and_close_trims(measure, tmp_path, monkeypatch):
    """Applied Lever 2 recommendations record trims in structural_trims.jsonl and undo closes them."""
    from _measure import apply_safe
    claude_dir = tmp_path / ".claude"
    claude_dir.mkdir(parents=True)
    settings_path = claude_dir / "settings.json"
    settings_path.write_text(json.dumps({"mcpServers": {}}, indent=2) + "\n", encoding="utf-8")
    project_cwd = tmp_path / "project"
    project_cwd.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setattr(measure, "CLAUDE_DIR", claude_dir)
    monkeypatch.setattr(measure, "SETTINGS_PATH", settings_path)
    monkeypatch.setattr(measure, "HOME", tmp_path)
    monkeypatch.chdir(project_cwd)

    # Create a 40-day-old never-used skill with frontmatter
    skill_dir = claude_dir / "skills" / "dormant-lever-skill"
    skill_dir.mkdir(parents=True)
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_text(
        "---\nname: dormant-lever-skill\ndescription: A dormant skill whose frontmatter loads on every turn.\n---\nBody.\n",
        encoding="utf-8",
    )
    old_ts = (datetime.now() - timedelta(days=40)).timestamp()
    import os
    os.utime(skill_dir, (old_ts, old_ts))
    os.utime(skill_md, (old_ts, old_ts))
    os.utime(settings_path, (old_ts, old_ts))

    # Stub components/observations/activity so apply_safe plans trim_skill_listing
    monkeypatch.setattr(measure, "measure_components", lambda: {
        "skills": {"names": ["dormant-lever-skill"], "dir_to_name": {"dormant-lever-skill": "dormant-lever-skill"}},
        "skills_detail": {"dormant-lever-skill": {"frontmatter_tokens": 250}},
        "mcp_tools": {},
    })
    monkeypatch.setattr(measure, "detect_runtime", lambda: "claude")
    monkeypatch.setattr(measure, "_is_foreign_runtime", lambda: False)
    monkeypatch.setattr(measure, "_use_codex_session_adapter", lambda: False)
    monkeypatch.setattr(measure, "_find_all_jsonl_files", lambda *a, **kw: [("dummy.jsonl", 0, "")])
    monkeypatch.setattr(measure, "_find_subagent_jsonl_files", lambda p: [])
    today = datetime.now().date().isoformat()
    monkeypatch.setattr(
        measure, "_parse_session_jsonl",
        lambda p: {"daily_metrics": {today: {"skills": {}, "tool_calls": {}}}},
    )
    from _measure import prefix_cost, cold_guard, keepwarm_auto
    monkeypatch.setattr(apply_safe.transcript_product, "from_facade", lambda *_a, **_k: {
        "incomplete": False, "listed_skills": ["dormant-lever-skill"],
        "listing": {"at_cap": True}, "schema_costs": {},
        "unused_connectors": [], "unmatched_lookups": {"calls": 0}, "project_connectors": [],
    })
    monkeypatch.setattr(apply_safe.autocompact_advice, "recommend", lambda f: None)
    monkeypatch.setattr(cold_guard, "plan_item", lambda f: None)
    monkeypatch.setattr(keepwarm_auto, "plan_item", lambda f: None)
    monkeypatch.setattr(prefix_cost, "_ledger_activity", lambda *_a, **_k: {
        "requests_by_model": {"claude-sonnet-4-6": 100},
        "writes_events_by_model": {"claude-sonnet-4-6": 10},
        "denominator_units": 1_000_000.0,
        "unpriced_tokens": 0,
        "total_requests": 100,
        "sessions": 5,
    })
    # Seed trends.db with 30+ days of observed history so apply_safe sees complete coverage (0 uses of dormant-lever-skill).
    baseline_day = (datetime.now() - timedelta(days=31)).date().isoformat()
    conn = measure._init_trends_db()
    try:
        usage = {
            baseline_day: {"claude-sonnet-4-6": {"fresh_input": 100, "output": 100, "cache_read": 0, "cache_create_1h": 0, "requests": 1}},
            today: {"claude-sonnet-4-6": {"fresh_input": 500, "output": 1000, "cache_read": 100000, "cache_create_1h": 20000, "requests": 20}},
        }
        conn.execute(
            "INSERT INTO session_log (jsonl_path, date, last_activity_day, parent_daily_usage_json, daily_calls_json, daily_metrics_json) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (str(tmp_path / "s.jsonl"), baseline_day, today, json.dumps(usage), json.dumps({baseline_day: 1, today: 20}),
             json.dumps({baseline_day: {"tool_calls": {}}, today: {"tool_calls": {}}})),
        )
        conn.commit()
    finally:
        conn.close()

    plan = apply_safe.build_plan(measure)
    trim_items = [i for i in plan["items"] if i["id"] == "trim_skill_listing:dormant-lever-skill"]
    assert len(trim_items) == 1, f"plan={plan}"
    # Preview only -> ZERO trims recorded!
    assert structural_ledger.load_trims(measure.SNAPSHOT_DIR) == []

    # Apply approved item -> records 1 open trim with trim_id in receipt!
    tok = apply_safe.plan_token(trim_items)
    res = apply_safe.apply(measure, plan, ["trim_skill_listing:dormant-lever-skill"], tok)
    assert res["ok"] is True
    trims = structural_ledger.load_trims(measure.SNAPSHOT_DIR)
    assert len(trims) == 1
    assert trims[0]["component"] == "skills" and trims[0]["item"] == "dormant-lever-skill"
    assert trims[0]["tokens"] == 250 and trims[0]["closed_at"] is None

    # Undo -> closes the trim so future sessions stop accruing!
    u_res = apply_safe.undo(measure, res["receipt"]["receipt_id"])
    assert u_res["ok"] is True
    trims_after = structural_ledger.load_trims(measure.SNAPSHOT_DIR)
    assert len(trims_after) == 1 and trims_after[0]["closed_at"] is not None


# ====================================================================
# 5. Gap 2: Keep-Warm NET Value & Loss Display (Never Hidden/Clipped)
# ====================================================================

def test_keepwarm_negative_net_displays_as_loss_everywhere_never_hidden_or_clipped(measure, monkeypatch):
    """Avoided rewrite minus every ping's cost; negative net renders as loss across Python, CLI, JS, and Slack."""
    from _measure import keepwarm_economics
    now_ts = datetime.now(timezone.utc).timestamp()
    cutoff = (datetime.now() - timedelta(days=30)).isoformat()
    pk_win = "sess-win:1000"
    conn = measure._init_trends_db()
    try:
        conn.execute(
            "INSERT INTO savings_events (timestamp, event_type, tokens_saved, cost_saved_usd, "
            "session_id, detail, model, unjoinable, pause_key) VALUES (?, 'keepwarm_estimated', 0, 0.20, 'sess-win', 'warm', 'sonnet', 0, ?)",
            (datetime.now().isoformat(), pk_win),
        )
        conn.commit()
    finally:
        conn.close()
    ledger_rows = [
        {"status": "realized", "ts": now_ts - 600, "session_id": "sess-win", "pause_key": pk_win,
         "realized_usd": 0.40, "credit_capped": True, "model": "sonnet"},
        {"status": "ok", "ts": now_ts - 700, "session_id": "sess-win", "cost_usd": 0.20, "model": "sonnet"},
    ] + [{"status": "ok", "ts": now_ts - 500 - i * 10, "session_id": f"s-{i}", "cost_usd": 0.20, "model": "sonnet"} for i in range(5)]
    monkeypatch.setattr(measure, "keepwarm_detect_realized", lambda now=None: {"realized": 0, "loss": 0, "skipped": 0, "booked_usd": 0.0})
    monkeypatch.setattr(measure, "_keepwarm_load_ledger_rows", lambda: ledger_rows)

    pool = keepwarm_economics.headline_pool(measure, cutoff)
    assert pool is not None and pool["realized_usd"] == pytest.approx(0.40, abs=1e-6)
    assert pool["spend_usd"] == pytest.approx(1.20, abs=1e-6) and pool["cost_saved_usd"] == pytest.approx(-0.80, abs=1e-6)

    conn = measure._init_trends_db()
    try:
        summary = lever_savings.summarize(measure, conn, cutoff, keepwarm_pool=pool)
    finally:
        conn.close()
    kw = summary["keepwarm"]
    assert kw["status"] == "ok" and kw["is_loss"] is True and kw["cost_saved_usd"] == pytest.approx(-0.80, abs=1e-4)
    assert kw["avoided_rewrite_usd"] == pytest.approx(0.40, abs=1e-4) and kw["ping_cost_usd"] == pytest.approx(1.20, abs=1e-4)
    assert kw["display_value"] == "$0.00 [estimated]"  # shown at zero, stored signed

    # A loss below a cent has no minus either, and its amount stays in the data.
    tiny = lever_savings.summarize(
        measure, None, cutoff,
        keepwarm_pool={"events": 2, "tokens_saved": 0, "cost_saved_usd": -0.003,
                       "realized_usd": 0.0, "spend_usd": 0.003, "pings": 2, "realized_count": 0},
        reconcile=False,
    )["keepwarm"]
    assert tiny["is_loss"] is True and tiny["cost_saved_usd"] == -0.003 and tiny["display_value"] == "$0.00 [estimated]"
    pl = lever_savings.format_pilot_line(next(x for x in lever_savings.pilot_levers({"lever_savings": summary}) if x["key"] == "keepwarm"))
    assert pl == "Keep-warm: $0.00 (after its cost) [estimated]"

    esc = "const esc = x => String(x == null ? '' : x).replace(/[&<>\"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','\"':'&quot;',\"'\":'&#39;'}[c]));\n"
    js = (
        esc + (ASSETS / "lever_savings.js").read_text(encoding="utf-8") + "\n"
        + (ASSETS / "keepwarm_health.js").read_text(encoding="utf-8") + "\n"
        + (ASSETS / "savings_story.js").read_text(encoding="utf-8") + "\n"
        + "const data = JSON.parse(process.argv[2]); const bands = savingsStoryBands(data);\n"
        + "process.stdout.write(JSON.stringify({levers: leverSavingsHtml(data), health: keepwarmHealthHtml(data), "
        + "net7: keepwarmNetHtml(data), estimatedKeys: bands.estimated.map(r => [r.key, r.label, r.usd])}));\n"
    )
    payload = {
        "savings": {
            "lever_savings": summary, "keepwarm_estimated": pool,
            "action_savings": {"logged_usd": 5.0, "estimated_usd": 0.0,
                               "estimates_usd": {"keepwarm_estimated": -0.80, "behavioral_estimate": 0.80}},
        },
        "cache_health": {
            "keepwarm": {"state": "paused", "gate_reason": "negative-net", "pings_7d": 6, "pings_30d": 6,
                         "realized_usd": 0.40, "spend_usd": 1.20, "net_usd": -0.80},
            "keepwarm_auto": {"state": "on", "pings_7d": 6, "proof_failed_7d": 1, "net_usd_7d": -0.80},
        },
    }
    rendered = json.loads(_node_eval(js, payload))
    assert "after the cost of keeping it warm" in rendered["levers"]
    assert not any("1.20" in rendered[part] for part in ("levers", "health", "net7"))  # its cost is never an amount
    assert "Estimated net value: $0.00 at API rates (after the cost of keeping it warm)." in rendered["health"]
    assert "Keep-warm net over 7 days: $0.00 estimated at API rates" in rendered["net7"]
    assert not any("0.80" in rendered[part] or "loss" in rendered[part] for part in ("levers", "health", "net7"))
    assert ["keepwarm_estimated", "Keep-warm net", -0.8] in rendered["estimatedKeys"]  # signed until it is printed


@pytest.mark.parametrize("mode", ["net_negative_workload", "capacity_units_disagree"])
def test_pilot_report_worst_case_never_clips_any_lever_line(mode):
    """Worst-case 15-line combination collapses lower-priority lines first; all 9 lever lines survive <= 12."""
    lever_payload = {
        "carry_result_shrink": {"key": "carry_result_shrink", "label": "Lossless tool-result shrink",
                                "pilot_label": "Tool-result shrink", "tier": "measured", "status": "ok",
                                "events": 5, "tokens_saved": 80_000, "cost_saved_usd": 1.40},
        "tool_loading": {"key": "tool_loading", "label": "Tools loaded on demand", "pilot_label": "Tools on demand",
                         "tier": "measured", "status": "ok", "events": 4, "tokens_saved": 60_000, "cost_saved_usd": 0.90},
        "listing_trim": {"key": "listing_trim", "label": "Shorter MCP guides", "pilot_label": "Shorter MCP guides",
                         "tier": "measured", "status": "ok", "events": 4, "tokens_saved": 9_000, "cost_saved_usd": 0.12},
        "unused_setup": {"key": "unused_setup", "label": "Unused-setup trims", "pilot_label": "Unused-setup trims",
                         "tier": "estimated", "status": "ok", "events": 2, "tokens_saved": 20_000, "cost_saved_usd": 0.65},
        "cache_write_policy": {"key": "cache_write_policy", "label": "Cache-write policy & breaks",
                               "pilot_label": "Cache-write & breaks", "tier": "estimated", "status": "ok",
                               "events": 3, "tokens_saved": 15_000, "cost_saved_usd": 0.35},
        "keepwarm": {"key": "keepwarm", "label": "Keep-warm across breaks", "pilot_label": "Keep-warm",
                     "tier": "estimated", "status": "ok", "events": 7, "tokens_saved": 0, "cost_saved_usd": -0.80,
                     "avoided_rewrite_usd": 0.40, "ping_cost_usd": 1.20},
    }
    report = {
        "version": "5.13.88", "install_date": "2026-10-01",
        "transformation_state": "net_negative" if mode == "net_negative_workload" else "methods_disagree",
        "net_shortfall_usd": -14.25 if mode == "net_negative_workload" else None,
        "capacity_pct": None,
        "capacity_alt": None if mode == "net_negative_workload" else {"capacity_pct": 12, "window_days": 30},
        "capacity_units_disagree": (mode == "capacity_units_disagree"),
        "paired_unavailable": True,
        "paired": [
            {"feature": "bash_compress", "verdict": "inconclusive", "paused": None, "pairs": 2,
             "treatment": {"dropped": 0, "success": 2}, "control": {"dropped": 0, "success": 2},
             "net_tokens": -500, "net_usd": 0.02, "missing_tokens": 0, "missing_usd": 0,
             "median_token_change_pct": -5.0, "median_elapsed_change_pct": None,
             "unpaired": 0, "partial": 0, "crossovers": 0, "incomplete": 0},
            {"feature": "read_cache", "verdict": "inconclusive", "paused": None, "pairs": 1,
             "treatment": {"dropped": 0, "success": 1}, "control": {"dropped": 0, "success": 1},
             "net_tokens": -100, "net_usd": 0.01, "missing_tokens": 0, "missing_usd": 0,
             "median_token_change_pct": -2.0, "median_elapsed_change_pct": None,
             "unpaired": 0, "partial": 0, "crossovers": 0, "incomplete": 0},
        ],
        "saved_since_install_usd": 120.0, "saved_7d_usd": 18.0,
        "split": {"measured_usd": 80.0, "estimated_usd": 20.0, "routing_usd": 20.0},
        "split_7d": {"measured_usd": 12.0, "estimated_usd": 3.0, "routing_usd": 3.0},
        "routing_note": "routing started mid-window",
        "routing": {"on": True, "since": "2026-10-05"},
        "setup_trims_applied": 3, "nudges": {"followed": 4, "total": 6},
        "levers": lever_savings.pilot_levers({"lever_savings": lever_payload}),
    }
    lines = pilot_report.render(report)
    assert len(lines) <= 12
    assert lines[-9:] == [
        "Tool-result shrink: $1.40 [measured]",
        "Tools on demand: $0.90 [measured]",
        "Shorter MCP guides: $0.12 [measured]",
        "Unused-setup trims: $0.65 [estimated]",
        "Cache-write & breaks: $0.35 [estimated]",
        "Keep-warm: $0.00 (after its cost) [estimated]",
        "Shared session listings: not measured yet",
        "Unused prompt guesses: not measured yet",
        "Skill-listing policy: not measured yet",
    ]
    joined = "\n".join(lines)
    assert "Routing guidance: on since 2026-10-05" in joined and "Setup trims: 3 applied" in joined
    assert "See pilot-report --pairs for all 2 trials." in joined


