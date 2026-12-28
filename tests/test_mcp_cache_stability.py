"""Synthetic tests for MCP 4-class divergence split, identical-prefix rewrite forensics,
causal base-prefix keep-warm pricing, per-user MCP stability analyzer, apply-safe
`stabilize_mcp`, measured vs estimated savings events, and dashboard rendering.

Strictly synthetic fixtures only. Never reads real transcripts or /private/tmp.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
for p in (REPO, SCRIPTS):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from scripts import oracle_cache_mcp as ocm
from scripts import oracle_cache_ttl as octl
from scripts import oracle_workload_format as fmt
import mcp_cache_stability as mcs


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
    cw1: int = 40_000,
    cw5: int = 0,
    out: int = 100,
    model: str = "claude-sonnet-4-6",
    cwd: str = "/proj/alpha",
    branch: str = "main",
    version: str = "2.1.250",
    extra: dict | None = None,
    tool_calls: list[str] | None = None,
) -> dict:
    usage: dict = {"input_tokens": fresh, "cache_read_input_tokens": cr, "output_tokens": out}
    if cw1 or cw5:
        usage["cache_creation_input_tokens"] = cw1 + cw5
        usage["cache_creation"] = {"ephemeral_5m_input_tokens": cw5, "ephemeral_1h_input_tokens": cw1}
    content: list[dict] = [{"type": "text", "text": "ok"}]
    for idx, tc in enumerate(tool_calls or ()):
        content.append({"type": "tool_use", "id": f"tu_{req_id}_{idx}", "name": tc, "input": {}})
    row: dict = {
        "type": "assistant", "cwd": cwd, "gitBranch": branch, "version": version,
        "timestamp": ts, "requestId": req_id,
        "message": {"id": req_id, "model": model, "content": content, "usage": usage},
    }
    if extra:
        row.update(extra)
    return row


def _mcp_tools_att(ts: str, lines: list[str]) -> dict:
    return {
        "type": "attachment", "timestamp": ts,
        "attachment": {"type": "deferred_tools_delta", "addedLines": lines, "removedNames": []},
    }


def _mcp_instr_att(ts: str, names: list[str], blocks: list[str]) -> dict:
    return {
        "type": "attachment", "timestamp": ts,
        "attachment": {"type": "mcp_instructions_delta", "addedNames": names, "addedBlocks": blocks, "removedNames": []},
    }


# ---- 1. Oracle MCP 4-Class Split + Privacy Allowlist ----

def test_oracle_mcp_four_class_split_reconciles_and_keeps_privacy(tmp_path: Path) -> None:
    """Fixture reaches ALL 4 disjoint MCP divergence classes (anti-vacuous check),
    reconciles 100% of pairs/tokens/units, tracks late connects, and leaks zero canaries."""
    assert all(len(s) <= fmt.MAX_INPUT_SUBSTRING_LEN for s in octl.ALLOWED_REPORT_STRINGS)
    base = datetime(2026, 12, 20, 9, 0, 0, tzinfo=timezone.utc)
    d = tmp_path / "mcp_4way"

    # Canary server/tool names that MUST NEVER appear in oracle output!
    srv_a, srv_b, srv_c = "canaryalpha", "canarybravo", "canaryflapper"
    t_a = f"mcp__{srv_a}__search - Static search tool"
    t_b = f"mcp__{srv_b}__fetch - Static fetch tool"
    t_c = f"mcp__{srv_c}__ping - Flapping ping tool"

    # s1 (t=0): baseline [a, b]
    _write_jsonl(d / "s1.jsonl", [
        _mcp_tools_att(_iso(base, 0), [t_a, t_b]),
        _mcp_instr_att(_iso(base, 1), [srv_a, srv_b], ["Instr A v1", "Instr B v1"]),
        _u("go", _iso(base, 2)),
        _a("r1", _iso(base, 5), cw1=40_000),
    ])
    # s2 (t=10m): SAME servers/tools/instructions, DIFFERENT ORDER -> mcp_same_servers_reordered
    _write_jsonl(d / "s2.jsonl", [
        _mcp_tools_att(_iso(base, 600), [t_b, t_a]),
        _mcp_instr_att(_iso(base, 601), [srv_b, srv_a], ["Instr B v1", "Instr A v1"]),
        _u("go", _iso(base, 602)),
        _a("r2", _iso(base, 605), cw1=41_000),
    ])
    # s3 (t=20m): DIFFERENT SERVER SET (srv_c added on same cwd, late connect on s4!)
    _write_jsonl(d / "s3.jsonl", [
        _mcp_tools_att(_iso(base, 1200), [t_b, t_a, t_c]),
        _mcp_instr_att(_iso(base, 1201), [srv_b, srv_a], ["Instr B v1", "Instr A v1"]),
        _u("go", _iso(base, 1202)),
        _a("r3", _iso(base, 1205), cw1=42_000),
    ])
    # s4 (t=30m): srv_c missing at req 0 (different set!) and connects LATE after req 0!
    _write_jsonl(d / "s4.jsonl", [
        _mcp_tools_att(_iso(base, 1800), [t_b, t_a]),
        _mcp_instr_att(_iso(base, 1801), [srv_b, srv_a], ["Instr B v1", "Instr A v1"]),
        _u("go", _iso(base, 1802)),
        _a("r4_1", _iso(base, 1805), cw1=40_500),
        _mcp_tools_att(_iso(base, 1820), [t_c]),
        _u("more", _iso(base, 1825)),
        _a("r4_2", _iso(base, 1830), cr=5_000, cw1=38_000),
    ])
    # s5 (t=40m): SAME server set [a, b], DIFFERENT TOOL DESCRIPTION -> mcp_tool_list_or_desc_drift
    _write_jsonl(d / "s5.jsonl", [
        _mcp_tools_att(_iso(base, 2400), [t_b, f"mcp__{srv_a}__search - Dynamic desc count=99"]),
        _mcp_instr_att(_iso(base, 2401), [srv_b, srv_a], ["Instr B v1", "Instr A v1"]),
        _u("go", _iso(base, 2402)),
        _a("r5", _iso(base, 2405), cw1=41_500),
    ])
    # s6 (t=50m): SAME server set & tools, DIFFERENT INSTRUCTIONS TEXT -> mcp_instructions_text_drift
    _write_jsonl(d / "s6.jsonl", [
        _mcp_tools_att(_iso(base, 3000), [t_b, f"mcp__{srv_a}__search - Dynamic desc count=99"]),
        _mcp_instr_att(_iso(base, 3001), [srv_b, srv_a], ["Instr B v1", "Instr A v2 timestamp=123"]),
        _u("go", _iso(base, 3002)),
        _a("r6", _iso(base, 3005), cw1=43_000),
    ])

    rep, paths = octl.analyze_cache_ttl_folder(d)
    rendered = octl.format_cache_ttl_report(rep)
    fmt.privacy_self_check(
        rendered, rep, paths,
        allowed_strings=octl.ALLOWED_REPORT_STRINGS,
        check_short=True,
        extra_canaries=[srv_a, srv_b, srv_c],
    )

    mb = rep["first_request_prefix_identity"]["mcp_divergence_breakdown"]
    assert mb["reconciliation_ok"] is True
    assert mb["total_mcp_pairs"] == 5
    # Anti-vacuous: EVERY one of the 4 classes was reached!
    assert mb["mcp_same_servers_reordered"]["pairs"] == 1
    assert mb["mcp_different_server_set"]["pairs"] == 2
    assert mb["mcp_different_server_set"]["same_cwd_pairs"] == 2
    assert mb["mcp_different_server_set"]["late_connect_involved_pairs"] == 1
    assert mb["sessions_with_late_mcp_connect"] == 1
    assert mb["mcp_tool_list_or_desc_drift"]["pairs"] == 1
    assert mb["mcp_instructions_text_drift"]["pairs"] == 1
    assert sum(mb[c]["write_units"] for c in ocm.MCP_DIVERGENCE_CLASSES) == pytest.approx(mb["total_mcp_write_units"])

    # Verify cold + warm partition == first_requests_with_write
    fp = rep["first_request_prefix_identity"]
    assert fp["first_request_summary"]["warm_predecessor_pairs_within_1h"] == 5
    assert fp["cold_first_requests_summary"]["cold_first_requests_no_warm_pred"] == 1
    assert fp["first_request_summary"]["first_requests_with_write"] == 6


# ---- 2. Oracle Identical-Prefix Rewrite Forensics (All 6 Subcauses) ----

def test_oracle_identical_prefix_rewrites_all_subcauses(tmp_path: Path) -> None:
    """Fixture reaches TTL expiry/mismatch, model variant, beta headers, tool_choice,
    uncaptured cwd/branch, and provider eviction subcauses."""
    base = datetime(2026, 12, 20, 10, 0, 0, tzinfo=timezone.utc)
    d = tmp_path / "ident_rewrites"
    tools = ["mcp__stable__run - Stable tool"]

    # s1: 5m TTL write at t=0
    _write_jsonl(d / "s1.jsonl", [
        _mcp_tools_att(_iso(base, 0), tools),
        _u("hi", _iso(base, 1)),
        _a("r1", _iso(base, 5), cw1=0, cw5=30_000),
    ])
    # s2 (t=10m > 5m!): prev was 5m -> ttl_mismatch_or_5m_expiry
    _write_jsonl(d / "s2.jsonl", [
        _mcp_tools_att(_iso(base, 600), tools),
        _u("hi", _iso(base, 601)),
        _a("r2", _iso(base, 605), cw1=30_000, extra={"thinking": {"type": "enabled", "budget_tokens": 2000}}),
    ])
    # s3 (t=20m): different thinking config -> model_or_variant_diff
    _write_jsonl(d / "s3.jsonl", [
        _mcp_tools_att(_iso(base, 1200), tools),
        _u("hi", _iso(base, 1201)),
        _a("r3", _iso(base, 1205), cw1=30_000, extra={"thinking": {"type": "disabled"}, "betas": ["prompt-caching-v1"]}),
    ])
    # s4 (t=30m): different beta headers -> beta_headers_diff
    _write_jsonl(d / "s4.jsonl", [
        _mcp_tools_att(_iso(base, 1800), tools),
        _u("hi", _iso(base, 1801)),
        _a("r4", _iso(base, 1805), cw1=30_000, extra={"thinking": {"type": "disabled"}, "betas": ["prompt-caching-v2"], "tool_choice": {"type": "auto"}}),
    ])
    # s5 (t=40m): different tool_choice -> tool_choice_diff
    _write_jsonl(d / "s5.jsonl", [
        _mcp_tools_att(_iso(base, 2400), tools),
        _u("hi", _iso(base, 2401)),
        _a("r5", _iso(base, 2405), cw1=30_000, extra={"thinking": {"type": "disabled"}, "betas": ["prompt-caching-v2"], "tool_choice": {"type": "any"}}),
    ])
    # s6 (t=50m): uncaptured system prompt, different cwd -> uncaptured_cwd_or_branch_diff
    _write_jsonl(d / "s6.jsonl", [
        _mcp_tools_att(_iso(base, 3000), tools),
        _u("hi", _iso(base, 3001), cwd="/proj/beta"),
        _a("r6", _iso(base, 3005), cwd="/proj/beta", cw1=30_000, extra={"thinking": {"type": "disabled"}, "betas": ["prompt-caching-v2"], "tool_choice": {"type": "any"}}),
    ])
    # s7 (t=55m): identical metadata & cwd & tools -> uncaptured_prefix_or_provider_eviction
    _write_jsonl(d / "s7.jsonl", [
        _mcp_tools_att(_iso(base, 3300), tools),
        _u("hi", _iso(base, 3301), cwd="/proj/beta"),
        _a("r7", _iso(base, 3305), cwd="/proj/beta", cw1=30_000, extra={"thinking": {"type": "disabled"}, "betas": ["prompt-caching-v2"], "tool_choice": {"type": "any"}}),
    ])

    rep, paths = octl.analyze_cache_ttl_folder(d)
    rendered = octl.format_cache_ttl_report(rep)
    fmt.privacy_self_check(rendered, rep, paths, allowed_strings=octl.ALLOWED_REPORT_STRINGS, check_short=True)

    ir = rep["first_request_prefix_identity"]["identical_prefix_rewrites"]
    assert ir["reconciliation_ok"] is True
    assert ir["total_identical_pairs"] == 6
    for sc in ocm.IDENTICAL_REWRITE_SUBCAUSES:
        assert ir[sc]["pairs"] == 1, f"Expected subcause {sc} to be reached"


# ---- 3. Oracle Base-Prefix Keep-Warm (Cold First Requests) ----

def test_oracle_base_prefix_keepwarm_abstains_when_unstable_and_wins_when_stable_bursty(tmp_path: Path) -> None:
    """Causal base-prefix keep-warm never goes net negative on sparse or unstable-prefix
    workloads, and captures positive savings on bursty stable-prefix workloads while
    strictly satisfying hindsight >= causal."""
    base = datetime(2026, 11, 1, 8, 0, 0, tzinfo=timezone.utc)

    # Case A: 35 bursty sessions spaced 75m apart (4500s -> 1-ping reachable!) with STABLE prefix
    d_stable = tmp_path / "burst_stable"
    for i in range(35):
        t0 = i * 4500
        _write_jsonl(d_stable / f"s{i:03d}.jsonl", [
            _mcp_tools_att(_iso(base, t0), ["mcp__core__read - Stable"]),
            _u("work", _iso(base, t0 + 1)),
            _a(f"rs{i}", _iso(base, t0 + 5), cw1=42_000),
        ])
    rep_s, paths_s = octl.analyze_cache_ttl_folder(d_stable)
    fmt.privacy_self_check(octl.format_cache_ttl_report(rep_s), rep_s, paths_s, allowed_strings=octl.ALLOWED_REPORT_STRINGS, check_short=True)
    cf_s = rep_s["counterfactuals"]
    h_s = cf_s["f_base_keepwarm_hindsight"]
    c_s = cf_s["f_base_keepwarm_causal"]
    assert h_s["avoided_cold_rebuilds"] == 34
    assert h_s["net_units"] > 0.0
    assert c_s["pings"] > 0 and c_s["net_units"] > 0.0
    assert h_s["net_units"] >= c_s["net_units"]
    assert rep_s["first_request_prefix_identity"]["cold_first_requests_summary"]["cold_gap_60m_to_115m"] == 34

    # Case B: Same 35 bursty sessions, but MCP server flaps every session -> as-is MUST abstain (0.0),
    # while stabilized counterfactual proves the exact value unlocked by stabilizing MCP!
    d_flap = tmp_path / "burst_flap"
    for i in range(35):
        t0 = i * 4500
        srv = f"flapper_{i}"
        _write_jsonl(d_flap / f"s{i:03d}.jsonl", [
            _mcp_tools_att(_iso(base, t0), [f"mcp__{srv}__go - Volatile"]),
            _u("work", _iso(base, t0 + 1)),
            _a(f"rf{i}", _iso(base, t0 + 5), cw1=42_000),
        ])
    rep_f, _ = octl.analyze_cache_ttl_folder(d_flap)
    cf_f = rep_f["counterfactuals"]
    assert cf_f["f_base_keepwarm_causal"]["pings"] == 0
    assert cf_f["f_base_keepwarm_causal"]["net_units"] == 0.0
    assert cf_f["f_base_keepwarm_stab_causal"]["net_units"] > 0.0
    assert cf_f["f_base_keepwarm_stab_hindsight"]["net_units"] >= cf_f["f_base_keepwarm_stab_causal"]["net_units"]

    # Case C: Sparse sessions (only 1 of 30 returns within 2h, rest > 6h) -> MUST abstain (net == 0.0)!
    d_sparse = tmp_path / "sparse"
    t_cur = 0
    for i in range(30):
        t_cur += 4500 if i == 15 else 25_000
        _write_jsonl(d_sparse / f"s{i:03d}.jsonl", [
            _mcp_tools_att(_iso(base, t_cur), ["mcp__core__read - Stable"]),
            _u("work", _iso(base, t_cur + 1)),
            _a(f"rp{i}", _iso(base, t_cur + 5), cw1=42_000),
        ])
    rep_p, _ = octl.analyze_cache_ttl_folder(d_sparse)
    assert rep_p["counterfactuals"]["f_base_keepwarm_causal"]["pings"] == 0
    assert rep_p["counterfactuals"]["f_base_keepwarm_causal"]["net_units"] == 0.0
    assert rep_p["counterfactuals"]["f_base_keepwarm_stab_causal"]["pings"] == 0
    assert rep_p["counterfactuals"]["f_base_keepwarm_stab_causal"]["net_units"] == 0.0


# ---- 4. Per-User Analyzer, State Machines, Parity, Crash Consistency ----

def test_per_user_analyzer_states_cache_parity_and_fail_closed(tmp_path: Path) -> None:
    """Reaches all server states & base-keepwarm states, proves cached == uncached parity,
    monotonic generation, and fail-closed recovery on corrupt or symlinked state."""
    base = datetime(2026, 12, 20, 9, 0, 0, tzinfo=timezone.utc)
    files = []
    # Build sessions triggering FLAPPING_SET (flapper), LATE_CONNECT (latey), TOOL_DRIFT (drifter),
    # INSTRUCTIONS_DRIFT (talker), REORDERED_ONLY/STABLE (rock).
    specs = [
        ("s1.jsonl", 0, ["mcp__rock__ok - ok", "mcp__drifter__t - v1", "mcp__talker__t - ok"], ["talker"], ["I1"], None, ["mcp__rock__ok"]),
        ("s2.jsonl", 600, ["mcp__rock__ok - ok", "mcp__drifter__t - v1", "mcp__talker__t - ok", "mcp__flapper__x - x"], ["talker"], ["I1"], None, []),
        ("s3.jsonl", 1200, ["mcp__rock__ok - ok", "mcp__drifter__t - v1", "mcp__talker__t - ok"], ["talker"], ["I1"], "mcp__latey__z - late", []),
        ("s4.jsonl", 1800, ["mcp__rock__ok - ok", "mcp__drifter__t - v2", "mcp__talker__t - ok"], ["talker"], ["I1"], None, []),
        ("s5.jsonl", 2400, ["mcp__rock__ok - ok", "mcp__drifter__t - v2", "mcp__talker__t - ok"], ["talker"], ["I2"], None, []),
        ("s6.jsonl", 3000, ["mcp__talker__t - ok", "mcp__drifter__t - v2", "mcp__rock__ok - ok"], ["talker"], ["I2"], None, []),
    ]
    for fname, off, tools, inames, iblks, late_tool, calls in specs:
        rows = [
            _mcp_tools_att(_iso(base, off), tools),
            _mcp_instr_att(_iso(base, off + 1), inames, iblks),
            _u("hi", _iso(base, off + 2)),
            _a(f"r_{fname}_1", _iso(base, off + 5), cw1=40_000, tool_calls=calls),
        ]
        if late_tool:
            rows.extend([
                _mcp_tools_att(_iso(base, off + 15), [late_tool]),
                _u("next", _iso(base, off + 20)),
                _a(f"r_{fname}_2", _iso(base, off + 25), cr=4_000, cw1=38_000),
            ])
        p = tmp_path / fname
        _write_jsonl(p, rows)
        files.append(p)

    # Canonical uncached vs cached parity
    state_path = tmp_path / "state" / mcs.STATE_FILENAME
    uncached = mcs.analyze_user_sessions(files, state_path=None)
    cached_1 = mcs.analyze_user_sessions(files, state_path=state_path)
    cached_2 = mcs.analyze_user_sessions(files, state_path=state_path)
    assert uncached == cached_1 == cached_2

    st_data = json.loads(state_path.read_text(encoding="utf-8"))
    assert st_data["state"] == "READY" and st_data["generation"] == 2

    # Verify per-server states reached (anti-vacuous)
    by_srv = {s["server"]: s for s in cached_2["servers"]}
    assert by_srv["flapper"]["state"] == "FLAPPING_SET" and by_srv["flapper"]["controllable"] is True
    assert by_srv["latey"]["state"] == "LATE_CONNECT" and by_srv["latey"]["controllable"] is True
    assert by_srv["drifter"]["state"] == "TOOL_DRIFT"
    assert by_srv["talker"]["state"] == "INSTRUCTIONS_DRIFT"
    assert by_srv["rock"]["state"] == "REORDERED_ONLY" and by_srv["rock"]["called_in_window"] is True

    # Corrupt state file -> fail-closed fallback to canonical scan with exact parity
    state_path.write_text("{corrupt", encoding="utf-8")
    recovered = mcs.analyze_user_sessions(files, state_path=state_path)
    assert recovered == uncached

    # Symlink state path -> refused, never followed/overwritten
    victim = tmp_path / "victim.json"
    victim.write_text('{"keep": true}', encoding="utf-8")
    sym_state = tmp_path / "sym_state.json"
    sym_state.symlink_to(victim)
    res_sym = mcs.analyze_user_sessions(files, state_path=sym_state)
    assert res_sym == uncached
    assert json.loads(victim.read_text(encoding="utf-8")) == {"keep": True}

    # Base-prefix keep-warm explicit state machine reaches ALL named states
    assert mcs.evaluate_base_prefix_keepwarm([], enabled=False)["state"] == "OFF"
    assert mcs.evaluate_base_prefix_keepwarm([], enabled=True, tripped=True)["state"] == "TRIPPED"
    assert mcs.evaluate_base_prefix_keepwarm([], enabled=True)["state"] == "COLD_START"
    # Build 25 closed bursts returning at 75m (4500s) -> stable -> ELIGIBLE_PING; unstable -> PREFIX_UNSTABLE; sparse -> CALIBRATED_ABSTAIN
    stable_snaps = [
        {"session_id": f"b{i}", "model": "claude-sonnet-4-6", "is_subagent": False,
         "first_ts": float(i * 4500), "last_ts": float(i * 4500 + 10),
         "first_cr": 0, "first_cw": 42_000, "last_ttl_s": 3600.0,
         "tool_order_digest": "same", "instr_order_digest": "same", "other_slots_digest": "same"}
        for i in range(26)
    ]
    assert mcs.evaluate_base_prefix_keepwarm(stable_snaps, now=26 * 4500 + 10_000)["state"] == "ELIGIBLE_PING"
    unstable_snaps = [dict(s, tool_order_digest=f"diff_{i}") for i, s in enumerate(stable_snaps)]
    assert mcs.evaluate_base_prefix_keepwarm(unstable_snaps, now=26 * 4500 + 10_000)["state"] == "PREFIX_UNSTABLE"
    sparse_snaps = [
        dict(s, first_ts=float(i * 25_000 + (0 if i != 10 else -20_500)), last_ts=float(i * 25_000 + (10 if i != 10 else -20_490)))
        for i, s in enumerate(stable_snaps)
    ]
    assert mcs.evaluate_base_prefix_keepwarm(sparse_snaps, now=26 * 25_000 + 10_000)["state"] == "CALIBRATED_ABSTAIN"


# ---- 5. End-to-End apply-safe `stabilize_mcp`, Measured vs Estimated Booking, Dashboard ----

def test_apply_safe_stabilize_mcp_undo_and_measured_vs_estimated_savings(tmp_path: Path, monkeypatch, capsys) -> None:
    """Proves full lifecycle: plan `stabilize_mcp`, approve/apply with backup/receipt,
    book measured post-apply warm cache reuse, undo cleanly, verify estimated vs measured
    savings separation and dashboard/CLI lines."""
    import measure
    from _measure import apply_safe

    claude_dir = tmp_path / ".claude"
    snap_dir = tmp_path / "snap"
    proj_dir = tmp_path / "proj"
    claude_dir.mkdir()
    snap_dir.mkdir()
    proj_dir.mkdir()

    settings_path = claude_dir / "settings.json"
    orig_settings = {
        "mcpServers": {
            "flapper": {"command": "npx", "args": ["flapper-mcp"]},
            "usedflapper": {"command": "npx", "args": ["used-flapper-mcp"]},
            "steady": {"command": "npx", "args": ["steady-mcp"]},
        },
        "unrelated": True,
    }
    orig_bytes = (json.dumps(orig_settings, indent=2) + "\n").encode("utf-8")
    settings_path.write_bytes(orig_bytes)
    # Age settings > 30d to verify clean coexistence with existing apply-safe gates.
    old_t = (datetime.now() - timedelta(days=40)).timestamp()
    os.utime(settings_path, (old_t, old_t))

    db_path = snap_dir / "trends.db"
    monkeypatch.setattr(measure, "CLAUDE_DIR", claude_dir)
    monkeypatch.setattr(measure, "SETTINGS_PATH", settings_path)
    monkeypatch.setattr(measure, "SNAPSHOT_DIR", snap_dir)
    monkeypatch.setattr(measure, "TRENDS_DB", db_path)
    monkeypatch.setattr(measure, "detect_runtime", lambda: "claude")
    monkeypatch.setattr(measure, "_is_foreign_runtime", lambda: False)
    monkeypatch.chdir(proj_dir)

    baseline_day = (datetime.now() - timedelta(days=31)).date().isoformat()
    today_day = datetime.now().date().isoformat()
    conn = measure._init_trends_db()
    conn.execute(
        "INSERT INTO session_log (session_uuid, date, last_activity_day, daily_metrics_json) VALUES (?, ?, ?, ?)",
        ("sess-seed", baseline_day, today_day,
         json.dumps({baseline_day: {"skills": {}, "tool_calls": {}},
                     today_day: {"skills": {}, "tool_calls": {"mcp__usedflapper__go": 3, "mcp__steady__ok": 5}}})),
    )
    conn.commit()
    conn.close()

    # Pre-apply transcripts: `flapper` and `usedflapper` both flap across 3 warm pairs.
    t_dir = tmp_path / "transcripts"
    base = datetime.now(timezone.utc) - timedelta(hours=3)
    pre_files = []
    for i, inc_flap in enumerate((True, False, True, False)):
        tools = ["mcp__steady__ok - steady"]
        if inc_flap:
            tools.extend(["mcp__flapper__x - x", "mcp__usedflapper__go - go"])
        p = t_dir / f"pre_{i}.jsonl"
        _write_jsonl(p, [
            _mcp_tools_att(_iso(base, i * 600), tools),
            _u("work", _iso(base, i * 600 + 1)),
            _a(f"pre_{i}", _iso(base, i * 600 + 5), cw1=40_000,
               tool_calls=["mcp__usedflapper__go"] if inc_flap else []),
        ])
        pre_files.append(p)

    monkeypatch.setattr(measure, "_find_all_jsonl_files", lambda days=30: [(p, 0, 0) for p in pre_files])
    monkeypatch.setattr(measure, "_find_subagent_jsonl_files", lambda p: [])
    monkeypatch.setattr(measure, "_parse_session_jsonl", lambda p: {
        "skills_used": {}, "tool_calls": {"mcp__usedflapper__go": 2, "mcp__steady__ok": 3},
        "daily_metrics": {datetime.now().date().isoformat(): {"skills": {}, "tool_calls": {"mcp__usedflapper__go": 2}}},
    })

    plan = apply_safe.build_plan(measure)
    ids = [i["id"] for i in plan["items"]]
    assert "stabilize_mcp:flapper" in ids
    # Actively used flapping server MUST NOT be auto-proposed for disabling (zero quality loss!)
    assert "stabilize_mcp:usedflapper" not in ids

    sel = [i for i in plan["items"] if i["id"] == "stabilize_mcp:flapper"]
    tok = apply_safe.plan_token(sel)
    res = apply_safe.apply(measure, plan, ["stabilize_mcp:flapper"], tok)
    assert res["ok"] is True
    saved = json.loads(settings_path.read_text(encoding="utf-8"))
    assert "flapper" not in saved["mcpServers"]
    assert "flapper" in saved["_disabledMcpServers"]
    assert saved["unrelated"] is True

    # Post-apply warm pair where `flapper` is stably absent AND API reports 38,000 cache_read!
    post_base = datetime.now(timezone.utc) + timedelta(seconds=60)
    post1 = t_dir / "post_1.jsonl"
    post2 = t_dir / "post_2.jsonl"
    _write_jsonl(post1, [
        _mcp_tools_att(_iso(post_base, 0), ["mcp__steady__ok - steady"]),
        _u("go", _iso(post_base, 1)),
        _a("post1", _iso(post_base, 5), cr=0, cw1=39_000),
    ])
    _write_jsonl(post2, [
        _mcp_tools_att(_iso(post_base, 600), ["mcp__steady__ok - steady"]),
        _u("go", _iso(post_base, 601)),
        _a("post2", _iso(post_base, 605), cr=38_000, cw1=1_000),
    ])
    all_files = pre_files + [post1, post2]
    receipts = apply_safe._receipts(measure)

    b1 = mcs.book_post_apply_savings(measure, all_files, receipts, db_path=db_path)
    assert b1["booked"] == 1 and b1["tokens"] == 38_000 and b1["usd"] > 0.0
    # Replay must be strictly idempotent!
    b2 = mcs.book_post_apply_savings(measure, all_files, receipts, db_path=db_path)
    assert b2["booked"] == 0 and b2["idempotent_hits"] == 1

    # Also record one estimated cache_prefix_stabilized event with a secret to prove redaction + tier separation.
    est = mcs.record_mcp_cache_saving(
        db_path, session_id="post_est", tokens_saved=15_000, cost_saved_usd=0.0855,
        tier="estimated", detail="Avoided rewrite sk-ant-api03-SUPERSECRET999999",
        model="claude-sonnet-4-6", dedup_key="est-1",
    )
    assert est["recorded"] is True and est["changes"] == 1
    with sqlite3.connect(str(db_path)) as c:
        det = c.execute("SELECT detail FROM savings_events WHERE event_type = 'cache_prefix_stabilized'").fetchone()[0]
    assert "SUPERSECRET999999" not in det

    # Verify savings summary keeps measured vs estimated strictly separated
    summary = measure._get_savings_summary(days=30)
    assert summary["by_category"]["mcp_cache_reuse_measured"]["tokens_saved"] == 38_000
    assert summary["total_tokens"] == 38_000  # Estimated 15,000 NOT summed into measured total!
    assert summary["cache_prefix_stabilized_estimated"]["tokens_saved"] == 15_000
    comps = measure._action_savings_components(summary, {"available": False})
    assert comps["estimates_usd"]["cache_prefix_stabilized_estimated"] == pytest.approx(0.0855)

    # Verify CLI print_savings_lines renders both measured and estimated lines cleanly
    mcs.print_savings_lines(summary, {"cache_prefix_stabilized_estimated": 9}, " so far", lambda c: f"{c / 100:.2f}")
    out_txt = capsys.readouterr().out
    assert "[measured]" in out_txt and "[estimated]" in out_txt

    # Undo restores exact original settings bytes!
    undo_res = apply_safe.undo(measure, res["receipt"]["receipt_id"])
    assert undo_res["ok"] is True
    assert settings_path.read_bytes() == orig_bytes

    # After undo, a brand-new post-undo warm pair must NOT book measured savings!
    post3 = t_dir / "post_3.jsonl"
    _write_jsonl(post3, [
        _mcp_tools_att(_iso(post_base, 1200), ["mcp__steady__ok - steady"]),
        _u("go", _iso(post_base, 1201)),
        _a("post3", _iso(post_base, 1205), cr=38_000, cw1=1_000),
    ])
    b_after_undo = mcs.book_post_apply_savings(measure, all_files + [post3], apply_safe._receipts(measure), db_path=db_path)
    assert b_after_undo["booked"] == 0 and b_after_undo["tokens"] == 0

    # Verify CLI dispatch `measure.py mcp-stability --json` via poc_commands!
    from _measure import poc_commands
    assert poc_commands.run(measure, ["mcp-stability", "--json"]) == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out["sessions_analyzed"] == len(pre_files)
    assert any(s["server"] == "flapper" and s["state"] == "FLAPPING_SET" for s in cli_out["servers"])


def test_dashboard_story_renders_cache_prefix_stabilized_without_double_count() -> None:
    """Verify savings_story.js renders cache_prefix_stabilized_estimated cleanly and
    subtracts it from Other estimates so estimated rows reconcile exactly."""
    import test_savings_story_render as tr

    s = tr.full()
    s["cache_prefix_stabilized_estimated"] = {"events": 1, "tokens_saved": 12_000, "cost_saved_usd": 3.50}
    s["action_savings"]["estimates_usd"]["cache_prefix_stabilized_estimated"] = 3.50
    s["action_savings"]["estimated_usd"] = float(s["action_savings"].get("estimated_usd") or 0.0) + 3.50
    if "total_usd" in s["action_savings"]:
        s["action_savings"]["total_usd"] = float(s["action_savings"]["total_usd"]) + 3.50
    if "net_total_usd" in s["action_savings"]:
        s["action_savings"]["net_total_usd"] = float(s["action_savings"]["net_total_usd"]) + 3.50
    html = tr.story({"savings": s})
    assert "Cache prefix stabilized" in html
    assert "$3.50" in html
    tab_html = tr.render_savings(s)
    assert "Cache prefix stabilized" in tab_html
    s_legacy = dict(s)
    s_legacy.pop("session_effect", None)
    legacy_html = tr.render_savings(s_legacy)
    assert "cache prefix stabilized" in legacy_html


def test_oracle_cli_runs_isolated_python39(tmp_path: Path) -> None:
    """Verify scripts/oracle_cache_ttl.py executes cleanly under isolated Python 3.9 stdlib."""
    py = "/usr/bin/python3" if Path("/usr/bin/python3").is_file() else sys.executable
    base = datetime(2026, 12, 20, 10, 0, 0, tzinfo=timezone.utc)
    d = tmp_path / "iso"
    _write_jsonl(d / "s1.jsonl", [
        _mcp_tools_att(_iso(base, 0), ["mcp__a__t - d1"]),
        _u("hi", _iso(base, 1)),
        _a("r1", _iso(base, 5), cw1=35_000),
    ])
    _write_jsonl(d / "s2.jsonl", [
        _mcp_tools_att(_iso(base, 600), ["mcp__a__t - d1", "mcp__b__t - d2"]),
        _u("hi", _iso(base, 601)),
        _a("r2", _iso(base, 605), cw1=36_000),
    ])
    proc = subprocess.run(
        [py, "-I", "-S", "-B", str(REPO / "scripts" / "oracle_cache_ttl.py"), str(d), "--aggregates-only", "--json"],
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["privacy_self_check"] == "passed"
    assert data["first_request_prefix_identity"]["mcp_divergence_breakdown"]["mcp_different_server_set"]["pairs"] == 1
