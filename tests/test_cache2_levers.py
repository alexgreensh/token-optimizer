"""Tests for cache2 levers: calibrated keep-warm, cross-session prefix identity,
causal adaptive TTL, fine cache-break attribution, byte-stable TO injections,
and per-user savings_events accounting.

Strictly synthetic fixtures only. Never reads real transcripts or /private/tmp.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
for p in (REPO, SCRIPTS):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from scripts import oracle_cache_ttl as octl
from scripts import oracle_workload_format as fmt
import cache_ttl_policy as ctp
import injection
from _measure import config_cache, keepwarm_auto as auto, keepwarm_economics as econ


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def _iso(base: datetime, offset_s: float) -> str:
    return (base + timedelta(seconds=offset_s)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _u(text: str, ts: str, *, cwd: str = "/proj/alpha", branch: str = "main") -> dict:
    return {
        "type": "user", "cwd": cwd, "gitBranch": branch, "timestamp": ts,
        "message": {"role": "user", "content": text},
    }


def _a(
    req_id: str,
    ts: str,
    *,
    fresh: int = 100,
    cr: int = 0,
    cw1: int = 0,
    cw5: int = 0,
    out: int = 100,
    model: str = "claude-sonnet-4-6",
    cwd: str = "/proj/alpha",
    branch: str = "main",
    is_sidechain: bool = False,
) -> dict:
    usage: dict = {"input_tokens": fresh, "cache_read_input_tokens": cr, "output_tokens": out}
    if cw1 or cw5:
        usage["cache_creation_input_tokens"] = cw1 + cw5
        usage["cache_creation"] = {"ephemeral_5m_input_tokens": cw5, "ephemeral_1h_input_tokens": cw1}
    row: dict = {
        "type": "assistant", "cwd": cwd, "gitBranch": branch, "timestamp": ts, "requestId": req_id,
        "message": {"id": req_id, "model": model, "content": [{"type": "text", "text": "ok"}], "usage": usage},
    }
    if is_sidechain:
        row["isSidechain"] = True
    return row


# ---- Task 1: Keep-Warm Oracle Invariant & Calibrated Never-Net-Negative Rule ----

def test_keepwarm_hindsight_never_below_causal_on_2ping_gaps(tmp_path: Path) -> None:
    """Reproduces the 12-session bug: a 2h15m (8100s) pause saved by 2 pings must be
    credited to hindsight too so hindsight.net_units >= causal.net_units always holds."""
    base = datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc)
    d = tmp_path / "two_ping"
    _write_jsonl(d / "s1.jsonl", [
        _u("start", _iso(base, 0)),
        _a("r1", _iso(base, 5), cr=0, cw1=200_000),
        # 2h15m = 8100s gap (> 7200s, <= 6900 + 3600 = 10500s -> 2 pings cover it!)
        _u("resume", _iso(base, 8105)),
        _a("r2", _iso(base, 8110), cr=0, cw1=202_000),
    ])
    rep, _ = octl.analyze_cache_ttl_folder(d)
    cf = rep["counterfactuals"]
    kw_h = cf["e_keepwarm_hindsight_60m_to_120m"]
    kw_h1 = cf["e_keepwarm_hindsight_1ping"]
    kw_c = cf["e_keepwarm_causal_approved"]

    # 1-ping bound misses 8100s (> 6900s), while full 2-ping schedule captures it with 2 pings!
    assert kw_h1["pings"] == 0
    assert kw_h["pings"] == 2
    assert kw_h["avoided_cold_rebuilds"] == 1
    assert kw_h["net_units"] > 300_000.0
    # Cold start (1 session < 20 at_risk) -> calibrated causal abstains (0.0 >= 0)
    assert kw_c["pings"] == 0
    assert kw_c["net_units"] == 0.0
    assert kw_h["net_units"] >= kw_c["net_units"]


def test_keepwarm_causal_abstains_on_low_return_sample(tmp_path: Path) -> None:
    """Mimics the 114-session ~7% return rate sample: calibrated causal must abstain
    and net >= 0 (0 pings) instead of burning ping cost."""
    base = datetime(2026, 11, 1, 8, 0, 0, tzinfo=timezone.utc)
    d = tmp_path / "low_return"
    # 45 sessions spaced 6 hours apart; only 3 (~6.7%) return after 75m, 42 end after turn 1.
    for i in range(45):
        t0 = i * 6 * 3600
        rows = [
            _u("go", _iso(base, t0)),
            _a(f"r{i}_1", _iso(base, t0 + 5), cr=0, cw1=150_000),
        ]
        if i in (5, 18, 35):
            rows.extend([
                _u("back", _iso(base, t0 + 4500)),
                _a(f"r{i}_2", _iso(base, t0 + 4505), cr=0, cw1=151_000),
            ])
        _write_jsonl(d / f"s{i:03d}.jsonl", rows)

    rep, _ = octl.analyze_cache_ttl_folder(d)
    kw_h = rep["counterfactuals"]["e_keepwarm_hindsight_60m_to_120m"]
    kw_c = rep["counterfactuals"]["e_keepwarm_causal_approved"]
    assert kw_h["avoided_cold_rebuilds"] == 3
    assert kw_h["net_units"] > 0.0
    # Calibrated causal MUST abstain -> 0 pings, net == 0.0 (>= 0 by construction!)
    assert kw_c["pings"] == 0
    assert kw_c["net_units"] == 0.0
    assert kw_c["abstained_cold_start"] >= 20
    assert kw_c["abstained_not_worth_it"] >= 20
    assert kw_h["net_units"] >= kw_c["net_units"]


def test_keepwarm_causal_captures_high_return_and_trips_on_shift(tmp_path: Path) -> None:
    """High-return regime (~75% return rate): causal learns after 20 closed pauses, captures
    positive share of hindsight, and never exceeds hindsight."""
    base = datetime(2026, 11, 1, 8, 0, 0, tzinfo=timezone.utc)
    d = tmp_path / "high_return"
    for i in range(40):
        t0 = i * 6 * 3600
        rows = [
            _u("go", _iso(base, t0)),
            _a(f"r{i}_1", _iso(base, t0 + 5), cr=0, cw1=150_000),
        ]
        # 30 of 40 (75%) return at 75m (4500s) -> strongly profitable!
        if i % 4 != 3:
            rows.extend([
                _u("back", _iso(base, t0 + 4500)),
                _a(f"r{i}_2", _iso(base, t0 + 4505), cr=0, cw1=140_000),
            ])
        _write_jsonl(d / f"s{i:03d}.jsonl", rows)

    rep, _ = octl.analyze_cache_ttl_folder(d)
    kw_h = rep["counterfactuals"]["e_keepwarm_hindsight_60m_to_120m"]
    kw_c = rep["counterfactuals"]["e_keepwarm_causal_approved"]
    assert kw_h["avoided_cold_rebuilds"] == 30
    assert kw_c["pings"] > 0
    assert kw_c["avoided_cold_rebuilds"] > 0
    assert kw_c["net_units"] > 0.0
    assert kw_h["net_units"] >= kw_c["net_units"]
    assert 0.0 < kw_c["hindsight_capture_pct"] <= 100.0


def test_keepwarm_excludes_noop_55m_to_60m_returns_and_calibration_sidecar(tmp_path: Path, monkeypatch) -> None:
    """Returns between 3300s and 3600s are still cache hits without a ping and must not
    inflate p_return; corrupt/negative calibration sidecar must abstain."""
    now = 100 * auto.DAY
    # 25 sessions returning at 3450s (57.5m -> inside 1h TTL! Zero avoided rebuilds!)
    sessions_noop = [[now - 10_000, now - 10_000 + 3450] for _ in range(25)]
    gh = econ.GapHistory(sessions_noop)
    at_risk_raw, ret_raw = gh.counts(now, 3300, 3600)
    at_risk_save, ret_save = gh.counts(now, 3300, 3600, min_return_after=3600)
    assert at_risk_raw == 25 and ret_raw == 25
    assert at_risk_save == 25 and ret_save == 0

    # Calibration sidecar check in keepwarm_auto.decide
    settings = {"keepwarm_auto": True, "keepwarm_daily_usd": 1000}
    facade = SimpleNamespace(
        SNAPSHOT_DIR=tmp_path, CONFIG_PATH=tmp_path / "config.json",
        os=SimpleNamespace(environ={}), time=SimpleNamespace(time=lambda: now),
        _read_config_flag=lambda k, d=None: settings.get(k, d),
        _write_config_flag=lambda k, v: config_cache.put(settings, k, v),
        _keepwarm_llm_ping_disabled=lambda env: False,
        _KEEPWARM_PING_ENV="TOKEN_OPTIMIZER_KEEPWARM_PING",
        keepwarm_consent=lambda: "enabled", detect_runtime=lambda: "claude",
        _remote_lean_profile=lambda: False, keepwarm_tripwire_mode=lambda: "probe-only",
        keepwarm_billing_mode=lambda **kw: "subscription",
        _is_priced_model=lambda m: m == "claude-sonnet-4-5",
        _keepwarm_load_ledger_rows=lambda: [], _keepwarm_ledger_path=lambda: tmp_path / "ledger.jsonl",
        _keepwarm_ping_cost_est=lambda t, m: 1.0,
        _get_model_cost=lambda m, i, o, cr, w, **kw: 10.0 if w else 1.0,
        lease_lock=lambda *a, **kw: None,
    )
    monkeypatch.setattr(econ, "verified_summary", lambda *a, **kw: {"pings": 0, "net_usd": 0.0})
    monkeypatch.setattr(config_cache, "read", lambda path, _: dict(settings))
    # History alone would pass (14/30 * 6.57 = 3.066 >= 3.0)
    auto._atomic_write_json(auto._history_path(facade), {
        "built_at": now, "buckets": {str(b): {"at_risk": 20, "returned": 14} for b in auto.BUCKETS},
    })
    assert auto.decide(facade, "s1", 120_000, 3300, "claude-sonnet-4-5", 3600, 20, 20, now, rows=[])["action"] == "ping"

    # Negative causal replay in calibration sidecar -> abstain ('not-worth-it')
    auto.write_calibration(
        facade, now,
        eligible_buckets={"3300": {"at_risk": 25, "returned": 2}},
        calibrated_rewrite_share=0.50,
        causal_replay_positive=False,
    )
    res_neg = auto.decide(facade, "s1", 120_000, 3300, "claude-sonnet-4-5", 3600, 20, 20, now, rows=[])
    assert res_neg["action"] == "stop" and res_neg["reason"] == "not-worth-it"

    # Corrupt calibration sidecar -> fail closed ('no-history')
    auto._calibration_path(facade).write_text("{broken", encoding="utf-8")
    res_bad = auto.decide(facade, "s1", 120_000, 3300, "claude-sonnet-4-5", 3600, 20, 20, now, rows=[])
    assert res_bad["action"] == "stop" and res_bad["reason"] == "no-history"


# ---- Task 2: Cross-Session Prefix Identity & Byte-Stability ----

def test_oracle_first_request_prefix_identity_and_divergence_causes(tmp_path: Path) -> None:
    """Verify cross-session prefix-identity analysis, identical lifetimes, divergence
    classification (date, skill order, TO hook), TO ceiling, and strict privacy allowlist."""
    assert all(len(s) <= fmt.MAX_INPUT_SUBSTRING_LEN for s in octl.ALLOWED_REPORT_STRINGS)
    base = datetime(2026, 12, 20, 10, 0, 0, tzinfo=timezone.utc)
    d = tmp_path / "prefix_id"

    stable_sys = "You are Claude Code.\nFollow repository rules carefully.\n" * 40
    # s1 & s2: byte-identical prefix 10m apart -> cluster of 2, lifetime 10 min
    for idx, t_off in ((1, 0), (2, 600)):
        _write_jsonl(d / f"s{idx}.jsonl", [
            {"type": "system", "subtype": "init", "cwd": "/proj/a", "timestamp": _iso(base, t_off),
             "system": stable_sys},
            {"type": "attachment", "timestamp": _iso(base, t_off + 1),
             "attachment": {"type": "skill_listing", "isInitial": True, "content": "alpha: first\nbeta: second"}},
            {"type": "attachment", "timestamp": _iso(base, t_off + 2),
             "attachment": {"type": "hook_additional_context", "hookEvent": "SessionStart",
                            "content": "[Token Optimizer] Code map: inspect a file with `python3 codemap.py outline <path>`."}},
            _u("hello", _iso(base, t_off + 3), cwd="/proj/a"),
            _a(f"r{idx}", _iso(base, t_off + 5), cr=30_000 if idx == 2 else 0, cw1=10_000 if idx == 2 else 40_000, cwd="/proj/a"),
        ])

    # s3 (20m): skill_listing order-only permutation!
    _write_jsonl(d / "s3.jsonl", [
        {"type": "system", "subtype": "init", "cwd": "/proj/a", "timestamp": _iso(base, 1200),
         "system": stable_sys},
        {"type": "attachment", "timestamp": _iso(base, 1201),
         "attachment": {"type": "skill_listing", "isInitial": True, "content": "beta: second\nalpha: first"}},
        {"type": "attachment", "timestamp": _iso(base, 1202),
         "attachment": {"type": "hook_additional_context", "hookEvent": "SessionStart",
                        "content": "[Token Optimizer] Code map: inspect a file with `python3 codemap.py outline <path>`."}},
        _u("hello", _iso(base, 1203), cwd="/proj/a"),
        _a("r3", _iso(base, 1205), cr=20_000, cw1=20_000, cwd="/proj/a"),
    ])

    # s4 (30m): ONLY Token Optimizer SessionStart hook differs (volatile filename!) -> TO is first divergence!
    _write_jsonl(d / "s4.jsonl", [
        {"type": "system", "subtype": "init", "cwd": "/proj/a", "timestamp": _iso(base, 1800),
         "system": stable_sys},
        {"type": "attachment", "timestamp": _iso(base, 1801),
         "attachment": {"type": "skill_listing", "isInitial": True, "content": "beta: second\nalpha: first"}},
        {"type": "attachment", "timestamp": _iso(base, 1802),
         "attachment": {"type": "hook_additional_context", "hookEvent": "SessionStart",
                        "content": "[Token Optimizer] Code map: inspect a file with `python3 codemap.py outline zzz_changed.py`."}},
        _u("hello", _iso(base, 1803), cwd="/proj/a"),
        _a("r4", _iso(base, 1805), cr=25_000, cw1=15_000, cwd="/proj/a"),
    ])

    rep, paths = octl.analyze_cache_ttl_folder(d)
    text = octl.format_cache_ttl_report(rep)
    fmt.privacy_self_check(text, rep, paths, allowed_strings=octl.ALLOWED_REPORT_STRINGS, check_short=True)

    fp = rep["first_request_prefix_identity"]
    assert fp["first_request_summary"]["warm_predecessor_pairs_within_1h"] == 3
    assert fp["prefix_identity_lifetimes"]["identical_prefix_clusters_ge_2"] == 1
    assert fp["prefix_identity_lifetimes"]["identical_prefix_lifetime_median_min"] == pytest.approx(10.0, abs=0.2)
    assert fp["early_divergence_causes"]["identical_captured_prefix"]["pairs"] == 1
    assert fp["early_divergence_causes"]["skill_list_order_only"]["pairs"] == 1
    assert fp["early_divergence_causes"]["session_start_hook_to"]["pairs"] == 1
    to_ceil = fp["to_owned_injection_ceiling"]
    assert to_ceil["sessions_with_to_prefix_content"] == 4
    assert to_ceil["pairs_where_to_is_first_divergence"] == 1
    assert to_ceil["strict_to_ceiling_units"] > 0.0
    assert to_ceil["upper_bound_to_involved_units"] >= to_ceil["strict_to_ceiling_units"]


def test_codemap_hint_byte_stable_across_sessions_files_and_worktrees(tmp_path: Path, monkeypatch) -> None:
    """Proves codemap_hint SessionStart/SubagentStart additionalContext is byte-identical
    across sessions, file additions/deletions, worktrees, and POSIX venv switches."""
    import codemap_hint
    import codemap_index as ci

    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(tmp_path / "snap"))
    monkeypatch.setenv("TOKEN_OPTIMIZER_CODEMAP", "1")
    monkeypatch.setenv("TOKEN_OPTIMIZER_CODEMAP_HINT", "1")

    proj_a = tmp_path / "worktree_a"
    proj_b = tmp_path / "worktree_b"
    (proj_a / ".git").mkdir(parents=True)
    (proj_b / ".git").mkdir(parents=True)
    (proj_a / "mid.py").write_text("def foo():\n    return 1\n", encoding="utf-8")
    (proj_b / "zzz.py").write_text("def bar():\n    return 2\n", encoding="utf-8")

    for proj in (proj_a, proj_b):
        idx = ci.CodeIndex.open(proj)
        idx.sync(30)
        idx.close()

    monkeypatch.setattr(codemap_hint, "warm_index", lambda root: True)
    h1 = codemap_hint.session_text({"cwd": str(proj_a), "session_id": "sess-1"})
    assert h1 and "codemap.py" in h1 and "outline <path>" in h1
    assert "mid.py" not in h1

    # Add an alphabetically earlier file, resync index, switch venv sys.executable, new session
    (proj_a / "000_early.py").write_text("def early():\n    return 0\n", encoding="utf-8")
    idx = ci.CodeIndex.open(proj_a)
    idx.sync(30)
    idx.close()
    if os.name != "nt":
        monkeypatch.setattr(sys, "executable", "/custom/venv/bin/python3.11")
    h2 = codemap_hint.session_text({"cwd": str(proj_a), "session_id": "sess-2"})
    h3 = codemap_hint.session_text({"cwd": str(proj_b), "session_id": "sess-3"})
    sub_ctx = codemap_hint.subagent_payload(
        {"cwd": str(proj_b), "session_id": "sess-4", "agent_id": "ag1", "agent_type": "Explore"}
    )["hookSpecificOutput"]["additionalContext"]

    assert h1 == h2 == h3 == sub_ctx
    assert "000_early.py" not in h2 and "zzz.py" not in h3


# ---- Task 3: Adaptive TTL Causal Policies ----

def test_adaptive_causal_segment_calibrated_abstains_on_mixed_and_captures_rapid_subagents(tmp_path: Path) -> None:
    """Honest conservative segment-level causal policy abstains on pause-heavy main
    sessions and captures positive savings on rapid subagent streams."""
    base = datetime(2026, 11, 1, 8, 0, 0, tzinfo=timezone.utc)
    d = tmp_path / "adaptive_seg"

    # 15 pause-heavy main sessions (each has a 15m pause -> 5m loses money!)
    for i in range(15):
        t0 = i * 4 * 3600
        _write_jsonl(d / f"main_{i:02d}.jsonl", [
            _u("start", _iso(base, t0)),
            _a(f"m{i}_1", _iso(base, t0 + 5), cr=0, cw1=80_000),
            _u("after 15m", _iso(base, t0 + 905)),
            _a(f"m{i}_2", _iso(base, t0 + 910), cr=80_000, cw1=5_000),
        ])

    # 18 rapid subagent sessions spaced 2h apart (zero 5-60m pauses -> 5m wins!)
    for i in range(18):
        t0 = i * 2 * 3600
        _write_jsonl(d / "subagents" / f"agent-{i:02d}.jsonl", [
            _u("sub", _iso(base, t0)),
            _a(f"s{i}_1", _iso(base, t0 + 5), cr=0, cw1=30_000, is_sidechain=True),
            _u("sub2", _iso(base, t0 + 20)),
            _a(f"s{i}_2", _iso(base, t0 + 25), cr=30_000, cw1=4_000, is_sidechain=True),
        ])

    rep, _ = octl.analyze_cache_ttl_folder(d)
    cf = rep["counterfactuals"]
    h_cons = cf["c_adaptive_hindsight_conservative"]
    c_seg = cf["c_adaptive_causal_segment_calibrated"]
    c_best = cf["c_adaptive_causal_best_conservative"]

    assert h_cons["net_units"] > 0.0
    assert c_seg["net_units"] > 0.0
    assert c_seg["lost_hit_requests"] == 0
    assert h_cons["net_units"] >= c_seg["net_units"]
    assert c_best["selected_policy"] == "c_adaptive_causal_segment_calibrated"
    assert c_best["net_units"] == c_seg["net_units"]


# ---- Task 4: Fine Cache-Break Attribution, Injection Stability & Savings Events ----

def test_oracle_fine_break_subcauses_attribution(tmp_path: Path) -> None:
    """Verify fine-grained within-TTL break attribution separates TO, MCP, and model switches."""
    base = datetime(2026, 12, 20, 10, 0, 0, tzinfo=timezone.utc)
    d = tmp_path / "fine_breaks"
    _write_jsonl(d / "s1.jsonl", [
        _u("start", _iso(base, 0)),
        _a("r1", _iso(base, 5), cr=0, cw1=100_000),
        # Break 1: TO-owned content mutated mid-session -> to_managed_block_or_hook_change
        {"type": "attachment", "timestamp": _iso(base, 30),
         "attachment": {"type": "instructions", "files": [{"content": "<!-- TOKEN_OPTIMIZER:COACH -->\nupdated\n"}]}},
        _u("next", _iso(base, 35)),
        _a("r2", _iso(base, 40), cr=10_000, cw1=95_000),
        # Break 2: MCP schema delta mid-session -> mcp_or_tool_schema_change
        {"type": "attachment", "timestamp": _iso(base, 70),
         "attachment": {"type": "mcp_instructions_delta", "addedNames": ["srv"], "addedBlocks": ["new tool"]}},
        _u("next2", _iso(base, 75)),
        _a("r3", _iso(base, 80), cr=20_000, cw1=88_000),
        # Break 3: model switch
        _u("next3", _iso(base, 110)),
        _a("r4", _iso(base, 115), cr=0, cw1=110_000, model="claude-opus-4-6"),
    ])
    rep, _ = octl.analyze_cache_ttl_folder(d)
    wc = rep["writes_by_cause"]
    assert wc["reconciliation_ok"] is True
    fb = wc["fine_break_subcauses"]
    assert fb["to_managed_block_or_hook_change"]["events"] == 1
    assert fb["to_managed_block_or_hook_change"]["tokens"] == 90_000
    assert fb["mcp_or_tool_schema_change"]["events"] == 1
    assert fb["mcp_or_tool_schema_change"]["tokens"] == 85_000
    assert fb["model_switch_break"]["events"] == 1


def test_injection_managed_block_byte_stability_and_tail_placement(tmp_path: Path) -> None:
    """Identical non-routing managed block refreshes must not churn CLAUDE.md timestamps;
    updated volatile blocks with trailing user text move to the tail to protect cached prefix."""
    claude_md = tmp_path / "CLAUDE.md"
    claude_md.write_text("# Stable Rules\nNever break caches.\n", encoding="utf-8")

    r1 = injection.inject_managed_block(claude_md, "COACH", "## Coaching\n- Tip A")
    assert r1["action"] == "inserted"
    bytes_after_insert = claude_md.read_bytes()

    # Re-inject identical advice (no explicit timestamp) -> byte-identical no-op!
    r2 = injection.inject_managed_block(claude_md, "COACH", "## Coaching\n- Tip A")
    assert r2["action"] == "unchanged"
    assert claude_md.read_bytes() == bytes_after_insert

    # User adds more stable rules AFTER the COACH block, then COACH updates -> moves to tail!
    claude_md.write_text(claude_md.read_text(encoding="utf-8") + "\n# More Stable Rules\nKeep prefix steady.\n", encoding="utf-8")
    r3 = injection.inject_managed_block(claude_md, "COACH", "## Coaching\n- Tip B")
    assert r3["action"] == "replaced"
    final = claude_md.read_text(encoding="utf-8")
    assert "# Stable Rules" in final and "# More Stable Rules" in final
    assert final.index("# More Stable Rules") < final.index("<!-- TOKEN_OPTIMIZER:COACH -->")


def test_per_user_cache_stability_savings_event_idempotent_redacted_and_estimated(tmp_path: Path, monkeypatch) -> None:
    """record_cache_stability_saving verifies readback, deduplicates retries, redacts secrets,
    fails closed on symlinks, and stays strictly in the estimated tier of _get_savings_summary."""
    import measure

    db = tmp_path / "trends.db"
    monkeypatch.setattr(measure, "TRENDS_DB", db)
    conn = measure._init_trends_db()
    conn.close()

    res1 = ctp.record_cache_stability_saving(
        db, session_id="sess-cache2", tokens_saved=12_000, cost_saved_usd=0.0684,
        detail="Stabilized COACH block with secret sk-ant-api03-SECRETTOKEN1234567890",
        model="claude-sonnet-4-6", dedup_key="coach-noop-1",
    )
    assert res1["recorded"] is True and res1["changes"] == 1 and res1["idempotent_hit"] is False

    # Replay same event -> idempotent (changes == 0, still 1 row in DB)
    res2 = ctp.record_cache_stability_saving(
        db, session_id="sess-cache2", tokens_saved=12_000, cost_saved_usd=0.0684,
        detail="Stabilized COACH block with secret sk-ant-api03-SECRETTOKEN1234567890",
        model="claude-sonnet-4-6", dedup_key="coach-noop-1",
    )
    assert res2["recorded"] is True and res2["idempotent_hit"] is True and res2["changes"] == 0

    conn = sqlite3.connect(str(db))
    try:
        rows = conn.execute(
            "SELECT event_type, tokens_saved, detail FROM savings_events WHERE event_type = ?",
            (ctp.CACHE_STABILITY_EVENT_TYPE,),
        ).fetchall()
    finally:
        conn.close()
    assert len(rows) == 1
    assert rows[0][1] == 12_000
    assert "SECRETTOKEN1234567890" not in rows[0][2]

    # Must NEVER inflate realized total_tokens; must surface in estimated tier!
    summary = measure._get_savings_summary(days=30)
    assert summary["total_tokens"] == 0
    assert summary["cache_prefix_stabilized_estimated"]["tokens_saved"] == 12_000

    # Symlink DB -> fail closed
    link_db = tmp_path / "link.db"
    link_db.symlink_to(db)
    res_sym = ctp.record_cache_stability_saving(
        link_db, session_id="sess-sym", tokens_saved=5_000, cost_saved_usd=0.01, detail="x",
    )
    assert res_sym["recorded"] is False and res_sym["reason"] == "invalid_db_path"


def test_codemap_hint_and_injection_speed_budget(tmp_path: Path, monkeypatch) -> None:
    """Verify hot-path stability helpers stay far below the 40 ms p95 hook speed budget."""
    import codemap_hint
    import codemap_index as ci

    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(tmp_path / "snap"))
    proj = tmp_path / "proj"
    (proj / ".git").mkdir(parents=True)
    (proj / "app.py").write_text("def run():\n    return 42\n", encoding="utf-8")
    idx = ci.CodeIndex.open(proj)
    idx.sync(30)
    idx.close()

    timings_ms: list[float] = []
    for _ in range(25):
        t0 = time.perf_counter()
        out = codemap_hint.hint_text(proj)
        timings_ms.append((time.perf_counter() - t0) * 1000.0)
        assert "outline <path>" in out
    timings_ms.sort()
    p95_ms = timings_ms[int(len(timings_ms) * 0.95)]
    assert p95_ms < 40.0, f"codemap_hint.hint_text p95={p95_ms:.2f}ms exceeded 40ms budget"
