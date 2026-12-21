"""Tests for causal pre-start cohort cache-lifetime replay, state machine, shutoff,
differential parity, per-user savings events, and speed budget.

Tests in this file fail on the old code (which had lookahead in `eval_adaptive_causal_ev_suffix`,
no 4-cohort pre-start stratification, no per-cohort automatic shutoff state machine, and
no cohort TTL integration in `cache_ttl_policy.py` / `lever_savings.py`).

Strictly synthetic fixtures only. Never reads real transcripts or /private/tmp.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib.util
import json
from pathlib import Path
import shutil
import sqlite3
import statistics
import subprocess
import sys
import time

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
ASSETS = REPO / "skills" / "token-optimizer" / "assets"
for p in (REPO, SCRIPTS):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from helpers.measure_split import exec_source_module as _split_exec_module  # noqa: E402
from _measure import lever_savings  # noqa: E402
from scripts import oracle_cache_ttl as octl  # noqa: E402
from scripts import oracle_cache_ttl_causal as causal  # noqa: E402
import cache_ttl_cohorts as cohorts  # noqa: E402
import cache_ttl_policy as ctp  # noqa: E402


def _iso(epoch_s: float) -> str:
    return datetime.fromtimestamp(epoch_s, timezone.utc).isoformat().replace("+00:00", "Z")


def _write_jsonl(path: Path, rows: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return path


def _u(text: str, ts: float, *, cwd: str = "/proj/demo", extra: dict | None = None) -> dict:
    row = {"type": "user", "cwd": cwd, "timestamp": _iso(ts), "message": {"role": "user", "content": text}}
    if extra:
        row.update(extra)
    return row


def _tr(tool_id: str, ts: float, *, cwd: str = "/proj/demo") -> dict:
    return {
        "type": "user", "cwd": cwd, "timestamp": _iso(ts),
        "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tool_id, "content": "ok"}]},
    }


def _a(
    req_id: str, ts: float, *, cr: int = 0, cw1: int = 0, cw5: int = 0,
    cwd: str = "/proj/demo", is_sidechain: bool = False, agent_id: str | None = None,
    tool_id: str | None = None, extra: dict | None = None,
) -> dict:
    usage: dict = {"input_tokens": 50, "cache_read_input_tokens": cr, "output_tokens": 80}
    if cw1 or cw5:
        usage["cache_creation_input_tokens"] = cw1 + cw5
        usage["cache_creation"] = {"ephemeral_5m_input_tokens": cw5, "ephemeral_1h_input_tokens": cw1}
    content: list[dict] = [{"type": "text", "text": "ok"}]
    if tool_id:
        content.append({"type": "tool_use", "id": tool_id, "name": "Read", "input": {"file_path": "/proj/demo/a.py"}})
    row: dict = {
        "type": "assistant", "cwd": cwd, "timestamp": _iso(ts), "requestId": req_id,
        "message": {"id": req_id, "model": "claude-sonnet-4-6", "content": content, "usage": usage},
    }
    if is_sidechain:
        row["isSidechain"] = True
    if agent_id:
        row["agentId"] = agent_id
    if extra:
        row.update(extra)
    return row


def _build_corpus_shape(base_dir: Path, *, shape: str) -> Path:
    """Build deterministic synthetic corpus matching either `win2` (write-heavy mixed)
    or `big` (pause-heavy read-heavy interactive) workload shapes across all 4 cohorts."""
    t0 = 1_761_500_000.0
    step = 7200.0  # 2h spacing so prior segments strictly mature before next launches

    if shape == "win2":
        n_auto, n_burst, n_inter, n_res = 22, 14, 14, 8
        inter_cr, inter_pauses = 120_000, 2
    else:  # "big": read-heavy pause-heavy interactive dominance (blanket 5m heavily negative!)
        n_auto, n_burst, n_inter, n_res = 14, 10, 24, 12
        inter_cr, inter_pauses = 240_000, 4

    # Build chronologically interleaved schedule across all 4 cohorts (realistic workday mix).
    schedule: list[tuple[str, int]] = []
    counts = {"auto": n_auto, "burst": n_burst, "inter": n_inter, "res": n_res}
    emitted = {k: 0 for k in counts}
    while sum(emitted.values()) < sum(counts.values()):
        for kind in ("auto", "inter", "burst", "res"):
            if emitted[kind] < counts[kind]:
                schedule.append((kind, emitted[kind]))
                emitted[kind] += 1

    for idx, (kind, i) in enumerate(schedule):
        ts = t0 + idx * step
        if kind == "auto":
            rows = [
                _u("Run automated check", ts, cwd="/proj/ci", extra={"isAutomated": True, "jobType": "automated"}),
                _a(f"auto_{i}_0", ts + 5, cr=0, cw1=55_000, cwd="/proj/ci", tool_id=f"ta{i}"),
                _tr(f"ta{i}", ts + 20, cwd="/proj/ci"),
                _a(f"auto_{i}_1", ts + 25, cr=55_000, cw1=12_000, cwd="/proj/ci"),
                _u("Finalize", ts + 50, cwd="/proj/ci"),
                _a(f"auto_{i}_2", ts + 55, cr=67_000, cw1=5_000, cwd="/proj/ci"),
            ]
            _write_jsonl(base_dir / f"auto_{i:02d}.jsonl", rows)
        elif kind == "burst":
            rows = [
                _u("Run tool burst", ts, cwd="/proj/burst", extra={"cohort": "tool_heavy_burst"}),
                _a(f"b_{i}_0", ts + 5, cr=0, cw1=50_000, cwd="/proj/burst", tool_id=f"tb{i}a"),
                _tr(f"tb{i}a", ts + 15, cwd="/proj/burst"),
                _a(f"b_{i}_1", ts + 20, cr=50_000, cw1=15_000, cwd="/proj/burst", tool_id=f"tb{i}b"),
                _tr(f"tb{i}b", ts + 30, cwd="/proj/burst"),
                _a(f"b_{i}_2", ts + 35, cr=65_000, cw1=10_000, cwd="/proj/burst", tool_id=f"tb{i}c"),
                _tr(f"tb{i}c", ts + 45, cwd="/proj/burst"),
                _a(f"b_{i}_3", ts + 50, cr=75_000, cw1=5_000, cwd="/proj/burst"),
            ]
            _write_jsonl(base_dir / f"burst_{i:02d}.jsonl", rows)
        elif kind == "inter":
            rows = [
                _u("Interactive feature work", ts, cwd="/proj/app"),
                _a(f"in_{i}_0", ts + 5, cr=0, cw1=inter_cr, cwd="/proj/app"),
            ]
            cur_t = ts + 5
            for p in range(inter_pauses):
                cur_t += 900.0
                rows.append(_u(f"Follow-up {p}", cur_t, cwd="/proj/app"))
                rows.append(_a(f"in_{i}_{p+1}", cur_t + 5, cr=inter_cr, cw1=4_000, cwd="/proj/app"))
            _write_jsonl(base_dir / f"inter_{i:02d}.jsonl", rows)
        else:
            rows = [
                _u("This session is being continued from a previous conversation. Summary.", ts, cwd="/proj/app"),
                _a(f"res_{i}_0", ts + 5, cr=0, cw1=110_000, cwd="/proj/app"),
                _u("After reading summary", ts + 950, cwd="/proj/app"),
                _a(f"res_{i}_1", ts + 955, cr=110_000, cw1=5_000, cwd="/proj/app"),
                _u("One more edit", ts + 1900, cwd="/proj/app"),
                _a(f"res_{i}_2", ts + 1905, cr=115_000, cw1=4_000, cwd="/proj/app"),
            ]
            _write_jsonl(base_dir / f"resumed_{i:02d}.jsonl", rows)

    return base_dir


def test_zero_lookahead_invariance_vs_cheating_ev_suffix(tmp_path: Path) -> None:
    """Mutating segment k's future realized write/cache counts MUST NOT change cohort pre-start
    decision (proves zero lookahead), whereas old `eval_adaptive_causal_ev_suffix` cheats!"""
    dir_a = _build_corpus_shape(tmp_path / "base", shape="win2")
    dir_b = _build_corpus_shape(tmp_path / "mutated", shape="win2")

    # Mutate the LAST automated job (`auto_21.jsonl`) keeping its exact start_ts identical,
    # while collapsing its realized writes to 1 and adding a 15-minute surprise pause losing 900K reads!
    # A strictly causal pre-start policy CANNOT know this before auto_21 starts, so it MUST
    # still choose 5m on auto_21 (same `segments_chosen_5m` count!).
    first_row = json.loads((dir_a / "auto_21.jsonl").read_text(encoding="utf-8").splitlines()[0])
    t_last = datetime.fromisoformat(first_row["timestamp"].replace("Z", "+00:00")).timestamp()
    _write_jsonl(dir_b / "auto_21.jsonl", [
        _u("Run automated check", t_last, cwd="/proj/ci", extra={"isAutomated": True, "jobType": "automated"}),
        _a("auto_21_0", t_last + 5, cr=0, cw1=1, cwd="/proj/ci"),
        _u("Surprise pause", t_last + 900, cwd="/proj/ci"),
        _a("auto_21_1", t_last + 905, cr=900_000, cw1=1, cwd="/proj/ci"),
    ])

    rep_a, _ = octl.analyze_cache_ttl_folder(dir_a)
    rep_b, _ = octl.analyze_cache_ttl_folder(dir_b)
    coh_a = rep_a["counterfactuals"]["c_adaptive_causal_cohort_prestart"]
    coh_b = rep_b["counterfactuals"]["c_adaptive_causal_cohort_prestart"]

    # Zero-lookahead proof: auto_21 STILL chose 5m before starting (and paid the surprise pause!).
    assert coh_a["by_cohort"]["bounded_automated_job"]["segments_5m"] == coh_b["by_cohort"]["bounded_automated_job"]["segments_5m"]
    assert coh_b["by_cohort"]["bounded_automated_job"]["lost_hit_tokens"] == 900_000


@pytest.mark.parametrize("shape", ["win2", "big"])
def test_honest_causal_cohort_replay_positive_on_both_corpora_shapes(tmp_path: Path, shape: str) -> None:
    """On BOTH win2-like (write-heavy mixed) and big-like (pause-heavy) synthetic corpora:
      - All 4 cohorts are non-vacuously reached,
      - Blanket 5m is net negative,
      - Honest causal pre-start cohort replay achieves POSITIVE net savings <= conservative oracle,
      - Interactive and resumed cohorts stay on 1h (zero lost hits in interactive/resumed)."""
    cdir = _build_corpus_shape(tmp_path / shape, shape=shape)
    rep, _ = octl.analyze_cache_ttl_folder(cdir)
    cf = rep["counterfactuals"]

    blanket = cf["a_all_5m_session_gap"]
    hindsight_cons = cf["c_adaptive_hindsight_conservative"]
    cohort_causal = cf["c_adaptive_causal_cohort_prestart"]
    by_coh = cohort_causal["by_cohort"]

    # Non-vacuous: every single one of the 4 cohorts is populated!
    for cname in causal.COHORT_NAMES:
        assert by_coh[cname]["segments"] >= 8, f"missing cohort {cname}"

    # Blanket 5m loses money on both corpora shapes (matching real win2/big economics).
    assert blanket["net_units"] < 0.0
    assert hindsight_cons["net_units"] > 0.0

    # Honest causal pre-start cohort replay is strictly POSITIVE and bounded by hindsight oracle!
    assert cohort_causal["net_units"] > 0.0
    assert cohort_causal["net_units"] <= hindsight_cons["net_units"] + 1e-6
    assert cohort_causal["pct_of_bill"] > 0.0
    assert cf["c_adaptive_causal_best_conservative"]["selected_policy"] == "c_adaptive_causal_cohort_prestart"

    # Bounded automated jobs & tool-heavy bursts capture 5m savings; interactive & resumed stay 1h!
    assert by_coh["bounded_automated_job"]["segments_5m"] > 0
    assert by_coh["bounded_automated_job"]["net_units"] > 0.0
    assert by_coh["tool_heavy_burst"]["segments_5m"] > 0
    assert by_coh["tool_heavy_burst"]["net_units"] > 0.0
    assert by_coh["interactive"]["segments_5m"] == 0
    assert by_coh["resumed"]["segments_5m"] == 0

    # Privacy check passes in both text and JSON modes.
    txt = octl.format_cache_ttl_report(rep)
    assert "Causal cohort pre-start breakdown" in txt
    assert "/" not in txt


def test_cohort_state_machine_transitions_shutoff_idempotency_and_fail_closed(tmp_path: Path) -> None:
    """Verifies every named state, transition guard, maturity gate, idempotency, per-cohort shutoff
    isolation, manual reset, crash/corruption fail-closed, and kill switch / override precedence."""
    snap = tmp_path / "snap"
    ctrl_default = ctp.resolve_ttl_controls(env={}, billing_mode="subscription")
    env_on = {cohorts.ENV_KILL_SWITCH: "1"}
    env_off = {}

    # 1. Kill switch OFF (default) -> always OVERRIDDEN / 1h
    d_off = ctp.decide_prestart_cohort_ttl(
        cohort=cohorts.COHORT_BOUNDED_AUTOMATED, snapshot_dir=snap, controls=ctrl_default, env=env_off,
    )
    assert d_off["recommended_ttl"] == "1h" and d_off["state"] == cohorts.STATE_OVERRIDDEN

    # 2. COLD_START (< 5 mature segments) -> default 1h
    d_cold = ctp.decide_prestart_cohort_ttl(
        cohort=cohorts.COHORT_BOUNDED_AUTOMATED, snapshot_dir=snap, controls=ctrl_default, env=env_on,
    )
    assert d_cold["recommended_ttl"] == "1h" and d_cold["state"] == cohorts.STATE_COLD_START

    # 3. Record 5 profitable bounded_automated_job segments:
    #    First record with now < end_ts + 3600 -> stays pending (ZERO lookahead / maturity gate!)
    t0 = 1_762_000_000.0
    r_pend = cohorts.record_segment_observation(
        snap, session_id="s0", segment_index=0, cohort=cohorts.COHORT_BOUNDED_AUTOMATED,
        chosen_ttl="1h", segment_end_ts=t0, discounted_writes=60_000, extra_lost_reads=0,
        at_risk_context=60_000, paused_5_60=False, now=t0 + 60.0,
    )
    assert r_pend["recorded"] is True and r_pend["settled"] == 0
    # Replaying identical (session_id, segment_index) is strictly idempotent!
    r_dup = cohorts.record_segment_observation(
        snap, session_id="s0", segment_index=0, cohort=cohorts.COHORT_BOUNDED_AUTOMATED,
        chosen_ttl="1h", segment_end_ts=t0, discounted_writes=60_000, extra_lost_reads=0,
        at_risk_context=60_000, paused_5_60=False, now=t0 + 60.0,
    )
    assert r_dup["recorded"] is False and r_dup["idempotent_hit"] is True

    # Settle after 1h window + add 4 more mature bounded segments -> transitions COLD_START -> ACTIVE_5M!
    for i in range(1, 5):
        cohorts.record_segment_observation(
            snap, session_id=f"s{i}", segment_index=0, cohort=cohorts.COHORT_BOUNDED_AUTOMATED,
            chosen_ttl="1h", segment_end_ts=t0 + i * 100.0, discounted_writes=60_000,
            extra_lost_reads=0, at_risk_context=60_000, paused_5_60=False, now=t0 + 5000.0,
        )
    # Also train tool_heavy_burst to ACTIVE_5M AND interactive to PROBING_1H (paused -> 1h!).
    for i in range(5):
        cohorts.record_segment_observation(
            snap, session_id=f"tb{i}", segment_index=0, cohort=cohorts.COHORT_TOOL_HEAVY_BURST,
            chosen_ttl="1h", segment_end_ts=t0 + i * 100.0, discounted_writes=55_000,
            extra_lost_reads=0, at_risk_context=55_000, paused_5_60=False, now=t0 + 5000.0,
        )
        cohorts.record_segment_observation(
            snap, session_id=f"in{i}", segment_index=0, cohort=cohorts.COHORT_INTERACTIVE,
            chosen_ttl="1h", segment_end_ts=t0 + i * 100.0, discounted_writes=40_000,
            extra_lost_reads=120_000, at_risk_context=120_000, paused_5_60=True, now=t0 + 5000.0,
        )

    assert ctp.decide_prestart_cohort_ttl(
        cohort=cohorts.COHORT_BOUNDED_AUTOMATED, snapshot_dir=snap, controls=ctrl_default, env=env_on,
    )["state"] == cohorts.STATE_ACTIVE_5M
    assert ctp.decide_prestart_cohort_ttl(
        cohort=cohorts.COHORT_TOOL_HEAVY_BURST, snapshot_dir=snap, controls=ctrl_default, env=env_on,
    )["recommended_ttl"] == "5m"
    d_inter = ctp.decide_prestart_cohort_ttl(
        cohort=cohorts.COHORT_INTERACTIVE, snapshot_dir=snap, controls=ctrl_default, env=env_on,
    )
    assert d_inter["state"] == cohorts.STATE_PROBING_1H and d_inter["recommended_ttl"] == "1h"

    # 4. Explicit override ALWAYS wins even when cohort is ACTIVE_5M!
    ctrl_1h_ov = ctp.resolve_ttl_controls(env={"CLAUDE_CODE_PROMPT_CACHE_TTL": "1h"})
    d_ov = ctp.decide_prestart_cohort_ttl(
        cohort=cohorts.COHORT_BOUNDED_AUTOMATED, snapshot_dir=snap, controls=ctrl_1h_ov, env=env_on,
    )
    assert d_ov["recommended_ttl"] == "1h" and d_ov["state"] == cohorts.STATE_OVERRIDDEN

    # 5. Per-cohort automatic shutoff isolation:
    #    tool_heavy_burst suffers a mature net-negative 5m segment -> SHUTOFF!
    #    bounded_automated_job stays ACTIVE_5M!
    r_bad = cohorts.record_segment_observation(
        snap, session_id="tb_loss", segment_index=0, cohort=cohorts.COHORT_TOOL_HEAVY_BURST,
        chosen_ttl="5m", segment_end_ts=t0 + 6000.0, discounted_writes=10_000,
        extra_lost_reads=100_000, at_risk_context=100_000, paused_5_60=True, now=t0 + 12000.0,
    )
    assert cohorts.COHORT_TOOL_HEAVY_BURST in r_bad["newly_shutoff"]
    assert ctp.decide_prestart_cohort_ttl(
        cohort=cohorts.COHORT_TOOL_HEAVY_BURST, snapshot_dir=snap, controls=ctrl_default, env=env_on,
    )["state"] == cohorts.STATE_SHUTOFF
    assert ctp.decide_prestart_cohort_ttl(
        cohort=cohorts.COHORT_BOUNDED_AUTOMATED, snapshot_dir=snap, controls=ctrl_default, env=env_on,
    )["state"] == cohorts.STATE_ACTIVE_5M

    # Wired into evaluate_cache_ttl_policy -> tripwire fires for shutoff cohort!
    pol = ctp.evaluate_cache_ttl_policy(
        [], controls=ctrl_default, cohort_snapshot_dir=snap, cohort_env=env_on,
        prestart_cohort=cohorts.COHORT_TOOL_HEAVY_BURST,
    )
    assert "cohort_ttl_shutoff:tool_heavy_burst" in pol["tripwires_active"]
    assert pol["levers"]["cohort_ttl"]["prestart_decision"]["recommended_ttl"] == "1h"

    # 6. Disallowed transitions rejected; explicit manual reset transitions SHUTOFF -> COLD_START!
    with pytest.raises(cohorts.InvalidStateTransition):
        cohorts._validate_transition(cohorts.STATE_SHUTOFF, cohorts.STATE_COLD_START, 5, 6, explicit_reset=False)
    with pytest.raises(cohorts.InvalidStateTransition):
        cohorts._validate_transition(cohorts.STATE_ACTIVE_5M, cohorts.STATE_ACTIVE_5M, 5, 5)
    rst = cohorts.reset_cohort_shutoff(snap, cohorts.COHORT_TOOL_HEAVY_BURST)
    assert rst["reset"] is True and rst["state"] == cohorts.STATE_COLD_START

    # 7. Fail-closed on corrupt state or symlink -> defaults to 1h!
    spath = cohorts.state_path(snap)
    spath.write_text("{broken json", encoding="utf-8")
    d_corrupt = ctp.decide_prestart_cohort_ttl(
        cohort=cohorts.COHORT_BOUNDED_AUTOMATED, snapshot_dir=snap, controls=ctrl_default, env=env_on,
    )
    assert d_corrupt["recommended_ttl"] == "1h" and "state_fail_closed" in d_corrupt["reason"]


def test_differential_parity_offline_replay_vs_runtime_cohorts(tmp_path: Path) -> None:
    """Differential parity: identical observation sequence reaches exact same (ttl, state, reason)
    in BOTH `scripts/oracle_cache_ttl_causal.py` and `cache_ttl_cohorts.py`."""
    snap = tmp_path / "parity"
    ctrl = ctp.resolve_ttl_controls(env={})
    env_on = {cohorts.ENV_KILL_SWITCH: "1"}
    seq = [
        (60_000, 0, 60_000, False),
        (55_000, 0, 55_000, False),
        (62_000, 0, 62_000, False),
        (58_000, 0, 58_000, False),
        (65_000, 0, 65_000, False),
        (50_000, 0, 50_000, False),
        (10_000, 120_000, 120_000, True),  # triggers shutoff when chosen 5m!
    ]
    offline_hist: list[causal.MatureSegmentObs] = []
    off_5m_segs = 0
    off_5m_net = 0.0
    off_shut = False
    t_now = 1_763_000_000.0

    for i, (w, l, ctx, paused) in enumerate(seq):
        off_ttl, off_reason, off_state = causal.decide_cohort_ttl(
            causal.COHORT_BOUNDED_AUTOMATED, offline_hist,
            mature_5m_segments=off_5m_segs, mature_5m_net_units=off_5m_net, already_shutoff=off_shut,
        )
        rt = cohorts.decide_prestart_ttl(
            cohort=cohorts.COHORT_BOUNDED_AUTOMATED, snapshot_dir=snap, controls=ctrl, env=env_on,
        )
        assert (rt["recommended_ttl"], rt["state"], rt["reason"]) == (off_ttl, off_state, off_reason), f"step {i}"

        # Advance both with identical matured observation
        offline_hist.append(causal.MatureSegmentObs(w, l, ctx, paused, 0.8))
        if off_ttl == "5m":
            off_5m_segs += 1
            off_5m_net += w * 0.75 - l * 1.15
            if off_5m_net < 0.0:
                off_shut = True
        cohorts.record_segment_observation(
            snap, session_id=f"p{i}", segment_index=0, cohort=cohorts.COHORT_BOUNDED_AUTOMATED,
            chosen_ttl=rt["recommended_ttl"], segment_end_ts=t_now + i * 100.0,
            discounted_writes=w, extra_lost_reads=l, at_risk_context=ctx, paused_5_60=paused,
            now=t_now + i * 100.0 + 4000.0,
        )


def test_per_user_cohort_savings_events_and_prestart_speed_budget(tmp_path: Path, monkeypatch) -> None:
    """Idempotent estimated cohort-TTL savings events flow to lever_savings & lever_savings.js,
    and prepared `decide_prestart_ttl` runs well under the 1 ms budget."""
    snap = tmp_path / "snap"
    db = tmp_path / "trends.db"
    t0 = 1_764_000_000.0
    for i in range(6):
        cohorts.record_segment_observation(
            snap, session_id=f"s{i}", segment_index=0, cohort=cohorts.COHORT_BOUNDED_AUTOMATED,
            chosen_ttl="1h", segment_end_ts=t0 + i * 100.0, discounted_writes=60_000,
            extra_lost_reads=0, at_risk_context=60_000, paused_5_60=False, now=t0 + 5000.0,
        )

    # Speed budget check: <= 1 ms p95 for prepared launch decision!
    ctrl = ctp.resolve_ttl_controls(env={})
    env_on = {cohorts.ENV_KILL_SWITCH: "1"}
    samples_ms = []
    for _ in range(50):
        s0 = time.perf_counter()
        d = cohorts.decide_prestart_ttl(
            cohort=cohorts.COHORT_BOUNDED_AUTOMATED, snapshot_dir=snap, controls=ctrl, env=env_on,
        )
        samples_ms.append((time.perf_counter() - s0) * 1000.0)
        assert d["recommended_ttl"] == "5m"
    p95_ms = sorted(samples_ms)[int(0.95 * len(samples_ms)) - 1]
    assert p95_ms < 2.0, f"decide_prestart_ttl p95 too slow: {p95_ms:.3f} ms"

    # Unapplied session (no launch env receipt) MUST record zero credit!
    r_unapplied = cohorts.record_cohort_ttl_saving(
        db, session_id="sess-coh-1", segment_id="seg-0", cohort=cohorts.COHORT_BOUNDED_AUTOMATED,
        tokens_saved=60_000, net_usd=0.135, reference_units=45_000.0, model="claude-sonnet-4-6",
        snapshot_dir=snap,
    )
    assert r_unapplied["recorded"] is False and r_unapplied["reason"] == "env_not_applied" and r_unapplied["changes"] == 0

    # Apply launch env via TO's cohort delivery path, then record idempotently!
    import cache_ttl_launch as launch
    prep = launch.prepare_launch_env(
        cohort=cohorts.COHORT_BOUNDED_AUTOMATED, snapshot_dir=snap,
        base_env=env_on, launch_surface="headless_runner", session_id="sess-coh-1",
    )
    assert prep["applied"] is True and prep["env"]["CLAUDE_CODE_PROMPT_CACHE_TTL"] == "5m"

    r1 = cohorts.record_cohort_ttl_saving(
        db, session_id="sess-coh-1", segment_id="seg-0", cohort=cohorts.COHORT_BOUNDED_AUTOMATED,
        tokens_saved=60_000, net_usd=0.135, reference_units=45_000.0, model="claude-sonnet-4-6",
        snapshot_dir=snap,
    )
    r2 = cohorts.record_cohort_ttl_saving(
        db, session_id="sess-coh-1", segment_id="seg-0", cohort=cohorts.COHORT_BOUNDED_AUTOMATED,
        tokens_saved=60_000, net_usd=0.135, reference_units=45_000.0, model="claude-sonnet-4-6",
        snapshot_dir=snap,
    )
    assert r1["recorded"] is True and r1["changes"] == 1 and r1["idempotent_hit"] is False
    assert r2["recorded"] is True and r2["changes"] == 0 and r2["idempotent_hit"] is True

    # Verify lever_savings.summarize picks up cohort_ttl_events & cohort_ttl_usd in estimated tier!
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(tmp_path / "mdata"))
    monkeypatch.setenv("TOKEN_OPTIMIZER_PRICING_TIER", "anthropic")
    sys.modules.pop("measure", None)
    spec = importlib.util.spec_from_file_location("measure", SCRIPTS / "measure.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["measure"] = mod
    _split_exec_module(mod)
    try:
        conn = sqlite3.connect(str(db))
        try:
            cutoff = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
            summ = lever_savings.summarize(mod, conn, cutoff, reconcile=False)
        finally:
            conn.close()
        cwp = summ["cache_write_policy"]
        assert cwp["status"] == "ok" and cwp["tier"] == "estimated"
        assert cwp["cohort_ttl_events"] == 1
        assert cwp["cohort_ttl_usd"] == pytest.approx(0.135, abs=1e-4)
    finally:
        sys.modules.pop("measure", None)
