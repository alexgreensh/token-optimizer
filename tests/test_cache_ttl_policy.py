"""Tests and known-bad controls for skills/token-optimizer/scripts/cache_ttl_policy.py
and Signal 6 of detectors/cache_instability.py.

Strictly synthetic fixtures only. Never reads real transcripts or /private/tmp.
"""
from __future__ import annotations

import hashlib
import importlib
import json
from pathlib import Path
import sys
import time

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
HOOKS = REPO / "hooks"
for p in (SCRIPTS, HOOKS):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import cache_ttl_policy as ctp


def _turn(
    *,
    cr: int = 0,
    cw1: int = 0,
    cw5: int = 0,
    inp: int = 100,
    gap: float | None = 30.0,
    model: str = "claude-sonnet-4-6",
    after_compaction: bool = False,
) -> dict:
    d = {
        "cache_read": cr,
        "cache_creation": cw1 + cw5,
        "cache_creation_1h": cw1,
        "cache_creation_5m": cw5,
        "input_tokens": inp,
        "model": model,
    }
    if gap is not None:
        d["gap_since_prev_seconds"] = gap
    if after_compaction:
        d["after_compaction"] = True
    return d


def _many_sessions(
    n_sessions: int,
    turns_per_session: int,
    *,
    cw1: int = 0,
    cw5: int = 0,
    cr: int = 100_000,
    gap: float = 30.0,
    pause_every: int = 0,
    pause_gap: float = 900.0,
    is_subagent: bool = False,
) -> list[dict]:
    out = []
    for _ in range(n_sessions):
        turns = [_turn(cr=0, cw1=cw1 or (100_000 if cw5 == 0 else 0), cw5=cw5, gap=None)]
        for i in range(1, turns_per_session):
            g = pause_gap if (pause_every and i % pause_every == 0) else gap
            turns.append(_turn(cr=cr, cw1=cw1, cw5=cw5, gap=g))
        out.append({"runtime": "claude", "is_subagent": is_subagent, "turns": turns})
    return out


# ---- Precedence & Fail-Closed Controls -----------------------------------

def test_precedence_force_5m_outranks_all_envs_and_settings(tmp_path: Path) -> None:
    """FORCE_PROMPT_CACHING_5M must outrank bucket env vars, ENABLE_1H, and settings.json."""
    user_s = tmp_path / "settings.json"
    user_s.write_text(json.dumps({"promptCacheTtl": "1h", "subagentPromptCacheTtl": "1h"}), encoding="utf-8")
    ext_s = tmp_path / "managed.json"
    ext_s.write_text(json.dumps({"promptCacheTtl": "1h", "subagentPromptCacheTtl": "1h"}), encoding="utf-8")
    env = {
        "FORCE_PROMPT_CACHING_5M": "1",
        "CLAUDE_CODE_PROMPT_CACHE_TTL": "1h",
        "CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL": "1h",
        "ENABLE_PROMPT_CACHING_1H": "1",
    }
    ctrl = ctp.resolve_ttl_controls(env=env, user_settings_path=user_s, external_settings_paths=[ext_s])
    assert ctrl["force_5m_active"] is True
    assert ctrl["main_ttl"] == "5m"
    assert ctrl["main_source"] == "env:FORCE_PROMPT_CACHING_5M"
    assert ctrl["subagent_ttl"] == "5m"
    assert ctrl["subagent_source"] == "env:FORCE_PROMPT_CACHING_5M"
    assert ctrl["subagent_env_or_external_locked"] is True


def test_corrupt_or_symlink_settings_fails_closed(tmp_path: Path) -> None:
    """Known-bad control: corrupt JSON or symlinked settings.json must abstain, never advise."""
    bad = tmp_path / "bad.json"
    bad.write_text("{corrupt", encoding="utf-8")
    ctrl = ctp.resolve_ttl_controls(env={}, user_settings_path=bad)
    assert ctrl["settings_state"] == "unknown"

    real = tmp_path / "real.json"
    real.write_text(json.dumps({"subagentPromptCacheTtl": "5m"}), encoding="utf-8")
    link = tmp_path / "link.json"
    link.symlink_to(real)
    ctrl_link = ctp.resolve_ttl_controls(env={}, user_settings_path=link)
    assert ctrl_link["settings_state"] == "unknown"

    res = ctp.evaluate_cache_ttl_policy(
        _many_sessions(6, 40, cw1=5_000, cr=100_000),
        controls=ctrl,
        subagent_state={"claude_version": "2.1.250"},
    )
    assert res["levers"]["main_session_ttl"]["action"] == "abstain"
    assert res["levers"]["subagent_ttl"]["action"] == "abstain"


def test_never_auto_mutates_settings_files(tmp_path: Path) -> None:
    """Policy evaluation is strictly read-only: settings.json bytes & digest never change."""
    settings = tmp_path / "settings.json"
    raw = json.dumps({"unrelated": True, "subagentPromptCacheTtl": "1h"}, indent=2)
    settings.write_text(raw, encoding="utf-8")
    before_hash = hashlib.sha256(settings.read_bytes()).hexdigest()

    ctrl = ctp.resolve_ttl_controls(env={}, user_settings_path=settings)
    sessions = _many_sessions(6, 40, cw1=5_000, cr=0, gap=20.0, is_subagent=True)
    res = ctp.evaluate_cache_ttl_policy(
        sessions,
        controls=ctrl,
        subagent_state={"claude_version": "2.1.250", "marker_state": "set", "post_enable_days": 20},
    )
    assert res["read_only"] is True
    assert res["mutated_files"] == []
    assert res["levers"]["subagent_ttl"]["action"] == "advise_disable"
    assert "subagent_1h_negative_payoff" in res["tripwires_active"]
    assert hashlib.sha256(settings.read_bytes()).hexdigest() == before_hash


# ---- Known-Bad Controls: Unrounded Math, Unknown Gaps, Compaction, Thin Samples ---

def test_known_bad_rounding_breakeven_rejected() -> None:
    """Known-bad control: unrounded net = -1 unit (or below 1.15x margin) must NEVER advise enable."""
    # Construct 200 subagent requests where 5m writes = 100,000 -> premium = 75,000.0
    # Avoided 5-60m rewrites = 65,217 -> saved = 65,217 * 1.15 = 74,999.55 -> net = -0.45 (< 0)!
    turns = [_turn(cr=0, cw5=34_783, gap=None)]
    turns.append(_turn(cr=0, cw5=65_217, gap=900.0))
    # Add 198 warm read-only subagent requests so sample == 200
    for _ in range(198):
        turns.append(_turn(cr=10_000, cw5=0, gap=10.0))
    ctrl = ctp.resolve_ttl_controls(env={}, billing_mode="subscription")
    res = ctp.evaluate_cache_ttl_policy(
        [{"runtime": "claude", "is_subagent": True, "turns": turns}],
        controls=ctrl,
        subagent_state={"claude_version": "2.1.250"},
    )
    sub = res["levers"]["subagent_ttl"]
    assert sub["requests"] == 200
    assert sub["net_1h_units"] < 0
    assert sub["action"] == "keep_5m"


def test_known_bad_subagent_gates_version_sticky_thin_and_force_5m() -> None:
    """Known-bad controls: version < 2.1.243, sticky decline, thin sample (<200), FORCE_5M all block advice."""
    # Profitable 210-request subagent workload (every turn has 15m pause avoiding 100k rewrite)
    profitable = _many_sessions(1, 210, cw5=50_000, cr=0, gap=900.0, is_subagent=True)
    # Fix first turn size so prev_cached >= 50k
    profitable[0]["turns"][0] = _turn(cr=0, cw5=50_000, gap=None)
    ctrl_ok = ctp.resolve_ttl_controls(env={})

    # Control passes when all gates are satisfied:
    res_ok = ctp.evaluate_cache_ttl_policy(profitable, controls=ctrl_ok, subagent_state={"claude_version": "2.1.243"})
    assert res_ok["levers"]["subagent_ttl"]["action"] == "advise_enable"

    # Version 2.1.242 (below floor) -> abstain
    res_old = ctp.evaluate_cache_ttl_policy(profitable, controls=ctrl_ok, subagent_state={"claude_version": "2.1.242"})
    assert res_old["levers"]["subagent_ttl"]["action"] == "abstain"

    # Unknown version -> abstain
    res_unk = ctp.evaluate_cache_ttl_policy(profitable, controls=ctrl_ok, subagent_state={})
    assert res_unk["levers"]["subagent_ttl"]["action"] == "abstain"

    # Sticky marker -> abstain
    res_sticky = ctp.evaluate_cache_ttl_policy(
        profitable, controls=ctrl_ok, subagent_state={"claude_version": "2.1.250", "marker_state": "user-declined"}
    )
    assert res_sticky["levers"]["subagent_ttl"]["action"] == "abstain"

    # FORCE_PROMPT_CACHING_5M=1 -> abstain
    ctrl_f5m = ctp.resolve_ttl_controls(env={"FORCE_PROMPT_CACHING_5M": "1"})
    res_f5m = ctp.evaluate_cache_ttl_policy(profitable, controls=ctrl_f5m, subagent_state={"claude_version": "2.1.250"})
    assert res_f5m["levers"]["subagent_ttl"]["action"] == "abstain"

    # Thin sample (199 requests) -> not_enough_data
    thin = _many_sessions(1, 199, cw5=50_000, cr=0, gap=900.0, is_subagent=True)
    res_thin = ctp.evaluate_cache_ttl_policy(thin, controls=ctrl_ok, subagent_state={"claude_version": "2.1.250"})
    assert res_thin["levers"]["subagent_ttl"]["action"] == "not_enough_data"


def test_known_bad_missing_timestamps_block_main_downgrade_advice() -> None:
    """Known-bad control: missing timestamps must NOT be treated as <5m rapid gaps."""
    sessions = []
    for _ in range(5):
        turns = [_turn(cr=0, cw1=100_000, gap=None)]
        # 45 turns with missing gap & 100k reads -> worst case would lose 45*100k*1.15 >> 0.75*writes
        for _ in range(45):
            turns.append(_turn(cr=100_000, cw1=2_000, gap=None))
        sessions.append({"runtime": "claude", "is_subagent": False, "turns": turns})
    ctrl = ctp.resolve_ttl_controls(env={})
    res = ctp.evaluate_cache_ttl_policy(sessions, controls=ctrl)
    assert res["levers"]["main_session_ttl"]["action"] == "abstain"
    assert res["levers"]["main_session_ttl"]["reason"] == "unknown_gap_timestamps"


def test_main_override_hurting_tripwire() -> None:
    """Manual FORCE_PROMPT_CACHING_5M on a paused workload must trip main_5m_override_hurting."""
    sessions = _many_sessions(5, 45, cw5=40_000, cr=0, gap=900.0, is_subagent=False)
    ctrl = ctp.resolve_ttl_controls(env={"FORCE_PROMPT_CACHING_5M": "1"})
    res = ctp.evaluate_cache_ttl_policy(sessions, controls=ctrl)
    assert res["levers"]["main_session_ttl"]["action"] == "warn_override_hurting"
    assert "main_5m_override_hurting" in res["tripwires_active"]


def test_keepwarm_gate_and_tripwires() -> None:
    """Keepwarm requires 1h TTL, >=100K >60m rebuilds, 3x return margin, and healthy tripwires."""
    # 3 sessions with >60m cold rebuilds on 150K context
    sessions = []
    for _ in range(3):
        sessions.append({
            "runtime": "claude", "is_subagent": False,
            "turns": [
                _turn(cr=0, cw1=150_000, gap=None),
                _turn(cr=0, cw1=152_000, gap=4500.0),  # 75m cold rebuild
            ],
        })
    ctrl_1h = ctp.resolve_ttl_controls(env={})
    res_ok = ctp.evaluate_cache_ttl_policy(
        sessions, controls=ctrl_1h, keepwarm_state={"enabled": False, "daily_limit_usd": 3.0, "return_prob_1h": 0.6}
    )
    assert res_ok["levers"]["keepwarm"]["action"] == "advise_enable"

    # Known-bad control 1: FORCE_PROMPT_CACHING_5M stops keepwarm
    ctrl_5m = ctp.resolve_ttl_controls(env={"FORCE_PROMPT_CACHING_5M": "1"})
    res_5m = ctp.evaluate_cache_ttl_policy(
        sessions, controls=ctrl_5m, keepwarm_state={"enabled": False, "daily_limit_usd": 3.0, "return_prob_1h": 0.6}
    )
    assert res_5m["levers"]["keepwarm"]["action"] == "stop"

    # Known-bad control 2: 7d negative net trips keepwarm_7d_negative_net
    res_neg = ctp.evaluate_cache_ttl_policy(
        sessions, controls=ctrl_1h,
        keepwarm_state={"enabled": True, "daily_limit_usd": 3.0, "return_prob_1h": 0.6, "pings_7d": 5, "net_usd_7d": -0.50},
    )
    assert res_neg["levers"]["keepwarm"]["action"] == "stop"
    assert "keepwarm_7d_negative_net" in res_neg["tripwires_active"]

    # Known-bad control 3: failed cache proof trips keepwarm_failed_cache_proof
    res_proof = ctp.evaluate_cache_ttl_policy(
        sessions, controls=ctrl_1h,
        keepwarm_state={"enabled": True, "daily_limit_usd": 3.0, "return_prob_1h": 0.6, "proof_failed_7d": 1},
    )
    assert res_proof["levers"]["keepwarm"]["action"] == "stop"
    assert "keepwarm_failed_cache_proof" in res_proof["tripwires_active"]


def test_runtime_cache_breaks_distinguish_compaction_expiry_and_model_switch() -> None:
    """Known-bad controls: compactions, >1h expiries, and model switches must NOT fire cache-break tripwire."""
    turns = [
        _turn(cr=0, cw1=180_000, gap=None, model="claude-sonnet-4-6"),
        # 1. Compaction (context collapses 180k -> 35k, NO explicit flag) -> MUST NOT trigger break!
        _turn(cr=0, cw1=35_000, gap=20.0, model="claude-sonnet-4-6"),
        # 2. Warm rebuild up to 160k
        _turn(cr=35_000, cw1=125_000, gap=20.0, model="claude-sonnet-4-6"),
        # 3. >1h gap expiry (gap=4000s > 3600s) -> MUST NOT trigger within-TTL break!
        _turn(cr=0, cw1=162_000, gap=4000.0, model="claude-sonnet-4-6"),
        # 4. Within-TTL model switch -> tracked as model_switch_events, NOT same-model break!
        _turn(cr=0, cw1=164_000, gap=20.0, model="claude-opus-4-6"),
    ]
    res_clean = ctp.detect_runtime_cache_breaks(turns)
    assert res_clean["break_events"] == 0
    assert res_clean["model_switch_events"] == 1
    assert res_clean["tripwire_tripped"] is False

    # Now append TWO genuine within-TTL same-model prefix breaks (context stays >= 164k, cache_read collapses)
    turns_broken = list(turns) + [
        _turn(cr=20_000, cw1=146_000, gap=25.0, model="claude-opus-4-6"),
        _turn(cr=15_000, cw1=153_000, gap=30.0, model="claude-opus-4-6"),
    ]
    res_broken = ctp.detect_runtime_cache_breaks(turns_broken)
    assert res_broken["break_events"] == 2
    assert res_broken["rebuilt_tokens"] == 144_000 + 151_000
    assert res_broken["tripwire_tripped"] is True


def test_detector_signal6_integration_and_bit_for_bit_parity(monkeypatch, tmp_path: Path) -> None:
    """Signal 6 fires on runtime within-TTL breaks; Signals 1-5 stay bit-for-bit identical without turns."""
    import detectors.cache_instability as ci
    importlib.reload(ci)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("FORCE_PROMPT_CACHING_5M", raising=False)
    monkeypatch.chdir(tmp_path)

    # Without turns: exact Signal 1 output unchanged
    md = "# Rules\nUpdated: 2026-08-08\n" + ("- keep this rule stable\n" * 400)
    f_no_turns = ci.detect_cache_instability({"claude_md_content": md})
    f_clean_turns = ci.detect_cache_instability({
        "claude_md_content": md,
        "turns": [_turn(cr=0, cw1=100_000, gap=None), _turn(cr=100_000, cw1=2_000, gap=20.0)],
    })
    assert f_no_turns == f_clean_turns

    # With runtime within-TTL same-model break: Signal 6 fires additively
    f_broken = ci.detect_cache_instability({
        "turns": [
            _turn(cr=0, cw1=120_000, gap=None),
            _turn(cr=10_000, cw1=112_000, gap=30.0),
        ],
    })
    assert len(f_broken) == 1
    assert f_broken[0]["name"] == "cache_instability"
    assert f_broken[0]["savings_tokens"] == 110_000
    assert "within-TTL same-model cache break" in f_broken[0]["evidence"]


def test_hook_bytecode_readiness_isolation_and_mac_scale_latency() -> None:
    """Zero hook cold-compile impact: cache_ttl_policy is NOT in mandatory hook sources; fast at scale."""
    import module_runner as gate
    assert "cache_ttl_policy.py" not in gate._MEASURE_PACKAGE_SOURCES

    # Mac-shaped synthetic load: 50 sessions x 40 turns = 2,000 turns
    big_corpus = _many_sessions(50, 40, cw1=5_000, cr=120_000, gap=25.0, pause_every=10, pause_gap=900.0)
    ctrl = ctp.resolve_ttl_controls(env={})
    t0 = time.perf_counter()
    res = ctp.evaluate_cache_ttl_policy(big_corpus, controls=ctrl)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert res["levers"]["main_session_ttl"]["requests"] == 2000
    assert elapsed_ms < 250.0, f"Offline 2,000-turn evaluation took {elapsed_ms:.1f} ms"
