"""Synthetic fixture tests for scripts/oracle_cache_ttl.py.

Strictly synthetic fixtures only. Never reads real transcripts or /private/tmp.
"""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import pytest

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from scripts import oracle_cache_ttl as octl
from scripts import oracle_workload_format as fmt


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def _u(text: str, ts: str, *, cwd: str = "/proj/alpha") -> dict:
    return {"type": "user", "cwd": cwd, "timestamp": ts, "message": {"role": "user", "content": text}}


def _tr(tool_id: str, text: str, ts: str, *, cwd: str = "/proj/alpha") -> dict:
    return {
        "type": "user", "cwd": cwd, "timestamp": ts,
        "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tool_id, "content": text}]},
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
    is_sidechain: bool = False,
    agent_id: str | None = None,
    tool_id: str | None = None,
) -> dict:
    usage: dict = {"input_tokens": fresh, "cache_read_input_tokens": cr, "output_tokens": out}
    if cw1 or cw5:
        usage["cache_creation_input_tokens"] = cw1 + cw5
        usage["cache_creation"] = {"ephemeral_5m_input_tokens": cw5, "ephemeral_1h_input_tokens": cw1}
    content: list[dict] = [{"type": "text", "text": "ok"}]
    if tool_id:
        content.append({"type": "tool_use", "id": tool_id, "name": "Read", "input": {"file_path": "/proj/alpha/a.py"}})
    row: dict = {
        "type": "assistant", "cwd": cwd, "timestamp": ts, "requestId": req_id,
        "message": {"id": req_id, "model": model, "content": content, "usage": usage},
    }
    if is_sidechain:
        row["isSidechain"] = True
    if agent_id:
        row["agentId"] = agent_id
    return row


def _compact(ts: str, *, cwd: str = "/proj/alpha") -> dict:
    return {
        "type": "system", "subtype": "compact_boundary", "cwd": cwd, "timestamp": ts,
        "compactMetadata": {"preTokens": 120_000, "postTokens": 25_000},
    }


def test_exact_break_even_and_all_5m_counterfactual(tmp_path: Path) -> None:
    """Verify exact 0.75 * write_1h - 1.15 * lost_5_60m_reads arithmetic."""
    # Case 1: rapid session (<5m gaps only) -> all-5m saves full 0.75 * total_cw1
    rapid_dir = tmp_path / "rapid"
    _write_jsonl(rapid_dir / "s1.jsonl", [
        _u("start", "2026-12-20T10:00:00Z"),
        _a("r1", "2026-12-20T10:00:05Z", fresh=100, cr=0, cw1=100_000, out=100),
        _u("next", "2026-12-20T10:01:00Z"),
        _a("r2", "2026-12-20T10:01:05Z", fresh=100, cr=100_000, cw1=10_000, out=100),
        _u("next2", "2026-12-20T10:02:00Z"),
        _a("r3", "2026-12-20T10:02:05Z", fresh=100, cr=110_000, cw1=10_000, out=100),
    ])
    rep, _ = octl.analyze_cache_ttl_folder(rapid_dir)
    # Total cw1 = 120,000 -> max 5m saving = 0.75 * 120,000 = 90,000.0 units, zero lost hits.
    cf = rep["counterfactuals"]["a_all_5m_session_gap"]
    assert cf["gross_saving_units"] == 90_000.0
    assert cf["lost_hit_or_extra_cost_units"] == 0.0
    assert cf["net_units"] == 90_000.0
    assert cf["lost_hit_requests"] == 0
    assert rep["writes_by_cause"]["reconciliation_ok"] is True

    # Case 2: 15-minute gap where 1h kept 100,000 tokens warm -> 5m loses 1.15 * 100,000 = 115,000
    # vs gross 0.75 * 110,000 = 82,500 -> net = -32,500 (1h clearly wins!)
    paused_dir = tmp_path / "paused"
    _write_jsonl(paused_dir / "s2.jsonl", [
        _u("start", "2026-12-20T10:00:00Z"),
        _a("r1", "2026-12-20T10:00:05Z", fresh=100, cr=0, cw1=100_000, out=100),
        _u("after pause", "2026-12-20T10:15:00Z"),
        _a("r2", "2026-12-20T10:15:05Z", fresh=100, cr=100_000, cw1=10_000, out=100),
    ])
    rep2, _ = octl.analyze_cache_ttl_folder(paused_dir)
    cf2 = rep2["counterfactuals"]["a_all_5m_session_gap"]
    assert cf2["gross_saving_units"] == 82_500.0
    assert cf2["lost_hit_or_extra_cost_units"] == 115_000.0
    assert cf2["net_units"] == -32_500.0
    assert cf2["lost_hit_requests"] == 1
    assert cf2["lost_hit_tokens"] == 100_000
    assert rep2["gap_distribution"]["per_session"]["all_explicit_ttl"]["5m_to_60m"]["requests"] == 1


def test_write_cause_reconciliation_and_avoidable_breaks(tmp_path: Path) -> None:
    """Verify 100% write-cause reconciliation across first, compaction, gap_expiry, break, and append."""
    d = tmp_path / "causes"
    _write_jsonl(d / "sess.jsonl", [
        # 1. first_request: 100,000
        _u("go", "2026-12-20T10:00:00Z"),
        _a("r1", "2026-12-20T10:00:05Z", fresh=100, cr=0, cw1=100_000, out=100),
        # 2. normal incremental append within 5m: cr=100,000, cw1=5,000 -> incremental_append=5,000
        _u("cont", "2026-12-20T10:01:00Z"),
        _a("r2", "2026-12-20T10:01:05Z", fresh=100, cr=100_000, cw1=5_000, out=100),
        # 3. within-TTL same-model cache break (gap=60s <= 3600s, prev_cached=105,000, cr drops to 20,000):
        #    dropped=85,000, cw1=90,000 -> rebuilt=85,000 (break), append=5,000 (incremental_append)
        _u("break", "2026-12-20T10:02:00Z"),
        _a("r3", "2026-12-20T10:02:05Z", fresh=100, cr=20_000, cw1=90_000, out=100),
        # 4. within-TTL model switch break (prev_cached=110,000, cr=0, cw1=112,000):
        #    rebuilt=110,000 (model_switch_break), append=2,000 (incremental_append)
        _u("switch", "2026-12-20T10:03:00Z"),
        _a("r4", "2026-12-20T10:03:05Z", fresh=100, cr=0, cw1=112_000, out=100, model="claude-opus-4-6"),
        # 5. compaction rebuild: cw1=30,000 -> compaction=30,000
        _compact("2026-12-20T10:04:00Z"),
        _u("post compact", "2026-12-20T10:04:05Z"),
        _a("r5", "2026-12-20T10:04:10Z", fresh=100, cr=0, cw1=30_000, out=100, model="claude-opus-4-6"),
        # 6. >60m gap expiry (gap=75m=4500s, prev_cached=30,000, cr=0, cw1=35,000):
        #    rebuilt=30,000 (gap_expiry), append=5,000 (incremental_append)
        _u("after 75m", "2026-12-20T11:19:05Z"),
        _a("r6", "2026-12-20T11:19:10Z", fresh=100, cr=0, cw1=35_000, out=100, model="claude-opus-4-6"),
    ])
    rep, _ = octl.analyze_cache_ttl_folder(d)
    wc = rep["writes_by_cause"]
    assert wc["reconciliation_ok"] is True
    assert wc["total_write_tokens"] == 372_000
    assert wc["first_request"]["tokens"] == 100_000
    assert wc["compaction"]["tokens"] == 30_000
    assert wc["gap_expiry"]["tokens"] == 30_000
    assert wc["prefix_change_cache_break"]["tokens"] == 195_000
    assert wc["incremental_append"]["tokens"] == 17_000
    assert wc["break_subcauses"]["same_model_unexplained_break"]["tokens"] == 85_000
    assert wc["break_subcauses"]["model_switch_break"]["tokens"] == 110_000

    # Policy (d): same-model avoidable breaks save 85,000 * (2.0 - 0.1) = 161,500 units
    cf_same = rep["counterfactuals"]["d_avoidable_breaks_same_model"]
    assert cf_same["removed_break_events"] == 1
    assert cf_same["removed_break_tokens"] == 85_000
    assert cf_same["net_units"] == 161_500.0

    # Including model switch: (85,000 + 110,000) * 1.9 = 370,500 units
    cf_all = rep["counterfactuals"]["d_avoidable_breaks_all"]
    assert cf_all["removed_break_events"] == 2
    assert cf_all["net_units"] == 370_500.0


def test_subagent_and_cross_session_prefix_gaps(tmp_path: Path) -> None:
    """Verify Policy (b) and per-prefix cross-session shared hit tracking."""
    d = tmp_path / "sub_and_prefix"
    # Main session on 1h
    _write_jsonl(d / "main.jsonl", [
        _u("main start", "2026-12-20T10:00:00Z"),
        _a("m1", "2026-12-20T10:00:05Z", fresh=100, cr=0, cw1=80_000, out=100),
        _u("main after 20m", "2026-12-20T10:20:00Z"),
        _a("m2", "2026-12-20T10:20:05Z", fresh=100, cr=80_000, cw1=5_000, out=100),
    ])
    # Two rapid subagent spawns sharing prefix, 20m apart (cross-spawn shared hit!)
    _write_jsonl(d / "subagents" / "agent-a1.jsonl", [
        _u("sub 1", "2026-12-20T10:05:00Z"),
        _a("sa1", "2026-12-20T10:05:05Z", fresh=100, cr=0, cw1=20_000, out=100, is_sidechain=True, agent_id="a1"),
        _u("sub 1b", "2026-12-20T10:05:30Z"),
        _a("sa2", "2026-12-20T10:05:35Z", fresh=100, cr=20_000, cw1=2_000, out=100, is_sidechain=True, agent_id="a1"),
    ])
    _write_jsonl(d / "subagents" / "agent-a2.jsonl", [
        _u("sub 2", "2026-12-20T10:25:00Z"),
        # Cross-spawn 19m25s after agent-a1: reads 15,000 shared prefix on 1h!
        _a("sb1", "2026-12-20T10:25:00Z", fresh=100, cr=15_000, cw1=10_000, out=100, is_sidechain=True, agent_id="a2"),
    ])
    rep, _ = octl.analyze_cache_ttl_folder(d)
    assert rep["selection"]["main_sessions"] == 1
    assert rep["selection"]["subagent_sessions"] == 2
    assert rep["selection"]["subagent_requests"] == 3
    assert rep["gap_distribution"]["per_prefix"]["cross_session_shared_hits_5m_to_60m"] == 1
    assert rep["gap_distribution"]["per_prefix"]["cross_session_shared_tokens_5m_to_60m"] == 15_000

    # Policy (b) main 1h + subagent 5m:
    # Subagent cw1 downgraded = 20,000 + 2,000 + 10,000 = 32,000 -> gross = 24,000
    # Cross-spawn 5-60m lost hit on sb1 = 15,000 -> cost = 15,000 * 1.15 = 17,250
    # Net = 24,000 - 17,250 = +6,750 (main untouched!)
    cf_b = rep["counterfactuals"]["b_main_1h_subagent_5m"]
    assert cf_b["downgraded_write_1h_tokens"] == 32_000
    assert cf_b["lost_hit_tokens"] == 15_000
    assert cf_b["net_units"] == 6_750.0


def test_adaptive_hindsight_vs_causal_and_keepwarm(tmp_path: Path) -> None:
    """Verify Policy (c) hindsight ceiling >= causal predictor, and Policy (e) keepwarm."""
    d = tmp_path / "adaptive"
    _write_jsonl(d / "flow.jsonl", [
        # Turn 1: user prompt -> tool call -> rapid tool_result (10s) -> final text -> 15m pause!
        _u("fix bug", "2026-12-20T10:00:00Z"),
        _a("r1", "2026-12-20T10:00:05Z", fresh=100, cr=0, cw1=120_000, out=100, tool_id="tu1"),
        _tr("tu1", "file body", "2026-12-20T10:00:10Z"),
        _a("r2", "2026-12-20T10:00:15Z", fresh=100, cr=120_000, cw1=4_000, out=100),
        # 15m human pause -> r3 hits 124,000!
        _u("looks good, now add test", "2026-12-20T10:15:15Z"),
        _a("r3", "2026-12-20T10:15:20Z", fresh=100, cr=124_000, cw1=3_000, out=100),
        # 75m long pause -> r4 suffers cold rebuild on 127,000!
        _u("back from lunch", "2026-12-20T11:30:20Z"),
        _a("r4", "2026-12-20T11:30:25Z", fresh=100, cr=0, cw1=128_000, out=100),
    ])
    rep, _ = octl.analyze_cache_ttl_folder(d)
    cf_opt = rep["counterfactuals"]["c_adaptive_hindsight_suffix"]
    cf_cons = rep["counterfactuals"]["c_adaptive_hindsight_conservative"]
    cf_causal = rep["counterfactuals"]["c_adaptive_causal_turn_boundary"]

    # Hindsight suffix bound sets 1h ONLY on r2 (cw=4k -> 3k premium avoids 124k*1.15=142.6k loss),
    # and downgrades r1 (120k), r3 (3k), r4 (128k) -> saves 0.75 * 251,000 = 188,250!
    assert cf_opt["one_h_chosen_requests"] == 1
    assert cf_opt["net_units"] == 188_250.0
    # Causal predictor sets r2 (tool_result after 10s) to 5m without knowing human will pause 15m,
    # so it HONESTLY pays the 124k * 1.15 lost-hit penalty! Hindsight strictly dominates causal.
    assert cf_causal["lost_hit_tokens"] == 124_000
    assert cf_opt["net_units"] >= cf_cons["net_units"]
    assert cf_opt["net_units"] > cf_causal["net_units"]

    # Keepwarm hindsight on the 75m pause (127k >= 100k): saves 127k * 1.9 = 241,300 minus ping cost
    cf_kw = rep["counterfactuals"]["e_keepwarm_hindsight_60m_to_120m"]
    assert cf_kw["pings"] == 1
    assert cf_kw["avoided_cold_rebuilds"] == 1
    assert cf_kw["net_units"] > 200_000.0


def test_privacy_self_check_and_short_canaries(tmp_path: Path) -> None:
    """Fail-closed privacy: zero paths, allowlisted keys/strings, and short canary rejection."""
    d = tmp_path / "priv"
    canary_stem = "secret_project_canary_99"
    _write_jsonl(d / f"{canary_stem}.jsonl", [
        _u("private prompt with /Users/alice/secret/token.txt", "2026-12-20T10:00:00Z", cwd="/Users/alice/secret"),
        _a("r1", "2026-12-20T10:00:05Z", fresh=100, cr=0, cw1=10_000, out=50, cwd="/Users/alice/secret"),
    ])
    rep, paths = octl.analyze_cache_ttl_folder(d)
    text = octl.format_cache_ttl_report(rep)
    js = json.dumps(rep, indent=2, sort_keys=True) + "\n"
    fmt.privacy_self_check(text, rep, paths, allowed_strings=octl.ALLOWED_REPORT_STRINGS, check_short=True)
    fmt.privacy_self_check(js, rep, paths, allowed_strings=octl.ALLOWED_REPORT_STRINGS, check_short=True)
    assert canary_stem not in text
    assert canary_stem not in js
    assert "/" not in text

    # Known-bad control: injecting a non-allowlisted string or short canary MUST fail privacy_self_check
    bad = dict(rep, leaked_field=canary_stem)
    with pytest.raises(fmt.PrivacyCheckError):
        fmt.privacy_self_check(json.dumps(bad), bad, paths, allowed_strings=octl.ALLOWED_REPORT_STRINGS, check_short=True)


def test_cli_isolated_stdlib_and_oracle_v2_mismatch(tmp_path: Path) -> None:
    """Verify isolated `python3 -I -S -B` CLI execution and --expect-oracle-v2 exit code 3."""
    d = tmp_path / "cli"
    _write_jsonl(d / "s1.jsonl", [
        _u("hi", "2026-12-20T10:00:00Z"),
        _a("r1", "2026-12-20T10:00:05Z", fresh=100, cr=0, cw1=50_000, out=100),
    ])
    script = str(REPO / "scripts" / "oracle_cache_ttl.py")

    res_json = subprocess.run(
        [sys.executable, "-I", "-S", "-B", script, str(d), "--aggregates-only", "--json"],
        capture_output=True, text=True, timeout=30,
    )
    assert res_json.returncode == 0, res_json.stderr
    parsed = json.loads(res_json.stdout)
    assert parsed["privacy_self_check"] == "passed"
    assert parsed["writes_by_cause"]["reconciliation_ok"] is True

    res_txt = subprocess.run(
        [sys.executable, "-I", "-S", "-B", script, str(d), "--aggregates-only"],
        capture_output=True, text=True, timeout=30,
    )
    assert res_txt.returncode == 0, res_txt.stderr
    assert "Cache TTL & Write Economics Oracle" in res_txt.stdout
    assert "/" not in res_txt.stdout

    # --expect-oracle-v2 MUST fail closed with exit 3 on a 1-session synthetic corpus
    res_bad = subprocess.run(
        [sys.executable, "-I", "-S", "-B", script, str(d), "--expect-oracle-v2", "--aggregates-only"],
        capture_output=True, text=True, timeout=30,
    )
    assert res_bad.returncode == 3
    assert "oracle_v2_selection_mismatch" in res_bad.stderr


def test_missing_timestamps_fail_closed_and_unknown_sensitivity(tmp_path: Path) -> None:
    """Missing timestamps must land in unknown_gap/unknown_cause and publish worst-case net."""
    d = tmp_path / "missing_ts"
    r1 = _a("r1", "2026-12-20T10:00:05Z", fresh=100, cr=0, cw1=50_000, out=100)
    r2 = _a("r2", "2026-12-20T10:01:05Z", fresh=100, cr=50_000, cw1=10_000, out=100)
    del r1["timestamp"]
    del r2["timestamp"]
    _write_jsonl(d / "nots.jsonl", [r1, r2])
    rep, _ = octl.analyze_cache_ttl_folder(d)
    assert rep["gap_distribution"]["per_session"]["all_explicit_ttl"]["unknown_gap"]["requests"] == 1
    assert rep["writes_by_cause"]["unknown_cause"]["tokens"] == 10_000
    assert rep["writes_by_cause"]["reconciliation_ok"] is True
    cf = rep["counterfactuals"]["a_all_5m_session_gap"]
    assert cf["unknown_gap_requests"] == 1
    assert cf["unknown_gap_cache_read_tokens"] == 50_000
    # Gross = 0.75 * 60,000 = 45,000; worst-case assumes unknown 50k read lost -> 45,000 - 57,500 = -12,500
    assert cf["unknown_gap_worst_case_net_units"] == -12_500.0


def test_codex_enters_bill_denominator_with_zero_explicit_ttl_delta(tmp_path: Path) -> None:
    """Codex automatic-discount turns enter total bill denominator without explicit-TTL write deltas."""
    d = tmp_path / "mixed"
    _write_jsonl(d / "claude.jsonl", [
        _u("hi", "2026-12-20T10:00:00Z"),
        _a("r1", "2026-12-20T10:00:05Z", fresh=100, cr=0, cw1=20_000, out=100),
    ])
    _write_jsonl(d / "codex.jsonl", [
        {
            "type": "event_msg", "timestamp": "2026-12-20T10:00:00Z",
            "payload": {
                "type": "token_count", "model": "gpt-5.4",
                "info": {
                    "last_token_usage": {"input_tokens": 100_000, "cached_input_tokens": 80_000, "output_tokens": 1000},
                    "total_token_usage": {"input_tokens": 100_000, "cached_input_tokens": 80_000, "output_tokens": 1000},
                },
            },
        },
    ])
    rep, _ = octl.analyze_cache_ttl_folder(d)
    assert rep["selection"]["sessions_by_runtime"] == {"claude": 1, "codex": 1}
    assert rep["selection"]["explicit_ttl_requests"] == 1
    assert rep["selection"]["requests_with_usage"] == 2
    # Claude ref = 100 + 20000*2 + 100*5 = 40600
    # Codex ref = 20000*1 + 80000*0.1 + 1000*5 = 33000; total = 73600
    assert rep["selection"]["reference_units_total"] == 73_600.0
    assert rep["counterfactuals"]["a_all_5m_session_gap"]["net_units"] == 15_000.0
    assert rep["gap_distribution"]["per_session"]["codex_only"]["first_request"]["requests"] == 1

