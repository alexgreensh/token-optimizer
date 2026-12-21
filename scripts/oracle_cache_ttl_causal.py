#!/usr/bin/env python3
"""Strictly causal pre-session / pre-segment cohort cache-lifetime replay evaluator.

Eliminates ALL lookahead from cache-TTL policy evaluation:
  - Decides 5-minute vs 1-hour cache lifetime strictly BEFORE each session or
    segment starts using ONLY pre-start observables and previously matured
    observations (`seg_end_ts + TTL_1H_SECONDS <= start_ts`).
  - NEVER reads current or future request write/cache/read counts when deciding.
  - Stratifies into 4 disjoint pre-start cohorts:
      1. `bounded_automated_job`
      2. `tool_heavy_burst`
      3. `resumed`
      4. `interactive`
  - Enforces the exact economic rule:
      0.75 * discounted_writes > 1.5 * 1.15 * extra_lost_reads
    with 95% one-sided LCB on per-segment margin-adjusted surplus, Wilson 95%
    UCB pause-risk bound, default 1h on doubt, explicit overrides always winning,
    and per-cohort automatic shutoff when mature realized 5m net savings go < 0.

Pure Python 3.9+ stdlib (`python3 -I -S -B` compatible).
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
import math
from typing import Any, Mapping, Optional, Sequence

TTL_5M_SECONDS = 300.0
TTL_1H_SECONDS = 3600.0
MULT_READ = 0.1
MULT_WRITE_5M = 1.25
MULT_WRITE_1H = 2.0
WRITE_PREMIUM_1H_VS_5M = MULT_WRITE_1H - MULT_WRITE_5M   # 0.75
REWRITE_SAVING_5M_VS_READ = MULT_WRITE_5M - MULT_READ    # 1.15
COHORT_EV_MARGIN = 1.5
MAX_PERMISSIBLE_LOST_RATIO = WRITE_PREMIUM_1H_VS_5M / (COHORT_EV_MARGIN * REWRITE_SAVING_5M_VS_READ)  # 0.434783
WILSON_Z_95 = 1.6448536269514722

COHORT_BOUNDED_AUTOMATED = "bounded_automated_job"
COHORT_INTERACTIVE = "interactive"
COHORT_RESUMED = "resumed"
COHORT_TOOL_HEAVY_BURST = "tool_heavy_burst"

COHORT_NAMES: tuple[str, ...] = (
    COHORT_BOUNDED_AUTOMATED,
    COHORT_INTERACTIVE,
    COHORT_RESUMED,
    COHORT_TOOL_HEAVY_BURST,
)

STATE_COLD_START = "COLD_START"
STATE_PROBING_1H = "PROBING_1H"
STATE_ACTIVE_5M = "ACTIVE_5M"
STATE_SHUTOFF = "SHUTOFF"
STATE_OVERRIDDEN = "OVERRIDDEN"

COHORT_MIN_MATURE_SEGMENTS = 5
TOOL_BURST_MIN_PREV_TURNS = 4
TOOL_BURST_PREV_TOOL_SHARE = 0.65
TOOL_BURST_PROJ_MIN_MATURE = 5
TOOL_BURST_PROJ_TOOL_SHARE = 0.70
TOOL_BURST_PROJ_MAX_PAUSE_RATE = 0.05

ALLOWED_CAUSAL_COHORT_STRINGS: frozenset[str] = frozenset({
    "c_adaptive_causal_cohort_prestart",
    "by_cohort",
    "segments_total",
    "segments_chosen_5m",
    "segments_chosen_1h",
    "segments_overridden",
    "cohorts_shutoff_count",
    "hindsight_conservative_capture_pct",
    "segments",
    "segments_5m",
    "segments_1h",
    "mature_segments",
    "final_state",
    "shutoff_triggered",
    "extra_cost_units",
    "reason",
    COHORT_BOUNDED_AUTOMATED,
    COHORT_INTERACTIVE,
    COHORT_RESUMED,
    COHORT_TOOL_HEAVY_BURST,
    STATE_COLD_START,
    STATE_PROBING_1H,
    STATE_ACTIVE_5M,
    STATE_SHUTOFF,
    STATE_OVERRIDDEN,
    "explicit_override",
    "kill_switch_off",
    "cohort_shutoff_negative_net",
    "cold_start_default_1h",
    "zero_writes_default_1h",
    "clears_1_5x_margin_and_bounds",
    "below_margin_or_uncertain_default_1h",
})


@dataclass(frozen=True)
class PreStartContext:
    """Strictly pre-start observables known BEFORE request 0 of a segment executes."""

    start_ts: float
    session_idx: int
    seg_idx: int
    is_subagent: bool
    is_automated_hint: bool
    is_resumed_segment: bool
    is_tool_burst_hint: bool
    post_compact_immediate: bool
    prev_epoch_turns: int
    prev_epoch_tool_share: float
    prev_epoch_5_60_pauses: int
    project_key: str
    explicit_ttl_override: Optional[str] = None


@dataclass(frozen=True)
class MatureSegmentObs:
    """One matured historical segment observation (`end_ts + 3600 <= now`)."""

    discounted_writes: int
    extra_lost_reads: int
    at_risk_context: int
    paused_5_60: bool
    tool_turn_share: float


def wilson_upper_bound(successes: int, trials: int, z: float = WILSON_Z_95) -> float:
    if trials <= 0 or successes < 0 or successes > trials:
        return 1.0
    p = successes / float(trials)
    z2 = z * z
    n = float(trials)
    denom = 1.0 + z2 / n
    center = p + z2 / (2.0 * n)
    radius = z * math.sqrt((p * (1.0 - p) / n) + (z2 / (4.0 * n * n)))
    return min(1.0, (center + radius) / denom)


def classify_prestart_cohort(
    ctx: PreStartContext,
    closed_project_obs: Sequence[MatureSegmentObs] = (),
) -> str:
    """Classify a session/segment into one of 4 disjoint cohorts strictly BEFORE start."""
    if ctx.is_subagent or ctx.is_automated_hint:
        return COHORT_BOUNDED_AUTOMATED
    if (
        ctx.post_compact_immediate
        and ctx.prev_epoch_turns >= TOOL_BURST_MIN_PREV_TURNS
        and ctx.prev_epoch_tool_share >= TOOL_BURST_PREV_TOOL_SHARE
        and ctx.prev_epoch_5_60_pauses == 0
    ):
        return COHORT_TOOL_HEAVY_BURST
    if ctx.is_resumed_segment:
        return COHORT_RESUMED
    if ctx.is_tool_burst_hint:
        return COHORT_TOOL_HEAVY_BURST
    if len(closed_project_obs) >= TOOL_BURST_PROJ_MIN_MATURE:
        mean_tool = sum(o.tool_turn_share for o in closed_project_obs) / float(len(closed_project_obs))
        pause_rate = sum(1 for o in closed_project_obs if o.paused_5_60) / float(len(closed_project_obs))
        if mean_tool >= TOOL_BURST_PROJ_TOOL_SHARE and pause_rate <= TOOL_BURST_PROJ_MAX_PAUSE_RATE:
            return COHORT_TOOL_HEAVY_BURST
    return COHORT_INTERACTIVE


def decide_cohort_ttl(
    cohort: str,
    mature_obs: Sequence[MatureSegmentObs],
    *,
    mature_5m_segments: int = 0,
    mature_5m_net_units: float = 0.0,
    already_shutoff: bool = False,
    explicit_override: Optional[str] = None,
    kill_switch_enabled: bool = True,
    min_mature_segments: int = COHORT_MIN_MATURE_SEGMENTS,
    margin: float = COHORT_EV_MARGIN,
) -> tuple[str, str, str]:
    """Pure pre-start decision predicate shared by offline replay and runtime policy.

    Returns `(chosen_ttl, reason, cohort_state)` where `chosen_ttl in ("5m", "1h")`.
    Zero lookahead: depends ONLY on cohort, matured history, and explicit controls.
    """
    if explicit_override in ("5m", "1h"):
        return explicit_override, "explicit_override", STATE_OVERRIDDEN
    if not kill_switch_enabled:
        return "1h", "kill_switch_off", STATE_OVERRIDDEN
    if already_shutoff or (mature_5m_segments >= 1 and mature_5m_net_units < 0.0):
        return "1h", "cohort_shutoff_negative_net", STATE_SHUTOFF

    n = len(mature_obs)
    if n < max(1, int(min_mature_segments)):
        return "1h", "cold_start_default_1h", STATE_COLD_START

    total_w = sum(max(0, o.discounted_writes) for o in mature_obs)
    total_l = sum(max(0, o.extra_lost_reads) for o in mature_obs)
    if total_w <= 0:
        return "1h", "zero_writes_default_1h", STATE_PROBING_1H

    gross_u = total_w * WRITE_PREMIUM_1H_VS_5M
    loss_u = total_l * REWRITE_SAVING_5M_VS_READ
    if not (gross_u > margin * loss_u):
        return "1h", "below_margin_or_uncertain_default_1h", STATE_PROBING_1H

    # One-sided 95% LCB on per-segment margin-adjusted surplus S_i = 0.75*W_i - margin*1.15*L_i.
    surpluses = [
        o.discounted_writes * WRITE_PREMIUM_1H_VS_5M - margin * o.extra_lost_reads * REWRITE_SAVING_5M_VS_READ
        for o in mature_obs
    ]
    mean_s = sum(surpluses) / float(n)
    var_s = sum((x - mean_s) ** 2 for x in surpluses) / float(max(1, n - 1))
    lcb_s = mean_s - WILSON_Z_95 * math.sqrt(var_s / float(n))
    if lcb_s <= 0.0:
        return "1h", "below_margin_or_uncertain_default_1h", STATE_PROBING_1H

    # Wilson 95% UCB pause-risk guard: refuses to gamble when cached context is huge vs writes.
    paused_cnt = sum(1 for o in mature_obs if o.paused_5_60)
    p_ucb = wilson_upper_bound(paused_cnt, n)
    mean_w = total_w / float(n)
    mean_at_risk = sum(max(0, o.at_risk_context) for o in mature_obs) / float(n)
    if not (mean_w * WRITE_PREMIUM_1H_VS_5M > margin * p_ucb * mean_at_risk * REWRITE_SAVING_5M_VS_READ):
        return "1h", "below_margin_or_uncertain_default_1h", STATE_PROBING_1H

    return "5m", "clears_1_5x_margin_and_bounds", STATE_ACTIVE_5M


def _split_segments(
    usage_reqs: Sequence[Any],
    sess_gap_map: Mapping[tuple[int, int], tuple[Optional[float], bool]],
) -> list[list[Any]]:
    segments: list[list[Any]] = []
    cur: list[Any] = []
    for req in usage_reqs:
        gap_s, _ = sess_gap_map[(req.session_idx, req.req_index)]
        if cur and (req.after_full_compaction or (gap_s is not None and gap_s > TTL_1H_SECONDS)):
            segments.append(cur)
            cur = []
        cur.append(req)
    if cur:
        segments.append(cur)
    return segments


def _segment_realized_outcome(
    seg: Sequence[Any],
    sess_gap_map: Mapping[tuple[int, int], tuple[Optional[float], bool]],
) -> dict[str, Any]:
    """Compute realized segment metrics AFTER the pre-start TTL decision is locked."""
    cw1 = sum(int(r.cache_write_1h) for r in seg)
    cw5 = sum(int(r.cache_write_5m) for r in seg)
    lost_5_60_reqs = 0
    lost_5_60_tok = 0
    unk_reqs = 0
    unk_tok = 0
    tool_turns = 0
    max_at_risk = 0

    for idx, req in enumerate(seg):
        if idx > 0 and getattr(req, "prev_was_tool_result", False):
            tool_turns += 1
        # At-risk context for a potential 5-60m pause after this request.
        cached_after = int(getattr(req, "cached_after", req.cache_read + req.cache_write_1h + req.cache_write_5m))
        if idx + 1 < len(seg) and cached_after > max_at_risk:
            max_at_risk = cached_after
        if idx == 0:
            continue
        gap_s, _ = sess_gap_map[(req.session_idx, req.req_index)]
        if req.cache_read > 0 and not req.after_full_compaction:
            if gap_s is None:
                unk_reqs += 1
                unk_tok += int(req.cache_read)
            elif TTL_5M_SECONDS < gap_s <= TTL_1H_SECONDS:
                lost_5_60_reqs += 1
                lost_5_60_tok += int(req.cache_read)

    follow_turns = max(1, len(seg) - 1)
    tool_share = (tool_turns / float(follow_turns)) if len(seg) > 1 else 0.0
    # Conservative fail-closed: unknown-gap reads count as at-risk lost reads in mature history.
    conservative_lost = lost_5_60_tok + unk_tok
    return {
        "cw1": cw1,
        "cw5": cw5,
        "discounted_writes": cw1 + cw5,
        "lost_5_60_reqs": lost_5_60_reqs,
        "lost_5_60_tok": lost_5_60_tok,
        "unk_reqs": unk_reqs,
        "unk_tok": unk_tok,
        "conservative_lost": conservative_lost,
        "at_risk_context": max_at_risk,
        "paused_5_60": (lost_5_60_reqs > 0 or unk_reqs > 0),
        "tool_turn_share": tool_share,
    }


def eval_adaptive_causal_cohort_prestart(
    sessions: Sequence[Any],
    sess_gap_map: Mapping[tuple[int, int], tuple[Optional[float], bool]],
    ref_total: float,
    total_cw_units: float,
    *,
    hindsight_conservative_net: float = 0.0,
    explicit_override: Optional[str] = None,
    kill_switch_enabled: bool = True,
    min_mature_segments: int = COHORT_MIN_MATURE_SEGMENTS,
    margin: float = COHORT_EV_MARGIN,
) -> dict[str, Any]:
    """Replay causal pre-start cohort TTL policy with zero lookahead & per-cohort shutoff.

    Chronological order by `start_ts`. At each segment start:
      1. Settle ONLY segments whose maturity window closed (`end_ts + 3600 <= start_ts`).
      2. Classify the new segment into 1 of 4 cohorts using ONLY `PreStartContext`
         and closed project history.
      3. Decide `5m` vs `1h` using ONLY `decide_cohort_ttl(...)` on matured history.
      4. Lock the decision, THEN evaluate realized counterfactual writes & lost hits,
         and enqueue the segment into `pending` to mature at `end_ts + 3600`.
    """
    # Step 1: Build (PreStartContext, segment_requests, close_ts) tuples.
    # Notice: PreStartContext NEVER touches any request inside `seg`!
    scheduled: list[tuple[PreStartContext, list[Any], float]] = []
    for sess in sessions:
        if sess.runtime != "claude":
            continue
        usage_reqs = [r for r in sess.requests if r.has_usage]
        if not usage_reqs:
            continue
        segs = _split_segments(usage_reqs, sess_gap_map)
        prev_turns = 0
        prev_tool_share = 0.0
        prev_pauses = 0
        prev_end_ts: Optional[float] = None

        sess_automated = bool(getattr(sess, "is_automated_job", False))
        sess_resumed = bool(getattr(sess, "is_resumed_session", False))
        sess_tool_burst = bool(getattr(sess, "is_tool_burst_hint", False))
        sess_override = getattr(sess, "explicit_ttl_override", None)
        proj_key = str(getattr(sess, "project_key", "") or f"sess_{sess.session_idx}")

        for seg_idx, seg in enumerate(segs):
            raw_start = seg[0].timestamp_s
            raw_end = seg[-1].timestamp_s
            start_ts = float(raw_start) if raw_start is not None else float(sess.session_idx * 1_000_000 + seg_idx * 10_000)
            end_ts = float(raw_end) if raw_end is not None else start_ts
            gap_from_prev = (start_ts - prev_end_ts) if (prev_end_ts is not None and start_ts >= prev_end_ts) else None
            post_compact_imm = bool(
                seg_idx > 0
                and seg[0].after_full_compaction
                and (gap_from_prev is None or gap_from_prev <= TTL_5M_SECONDS)
            )
            eff_override = explicit_override if explicit_override in ("5m", "1h") else (
                sess_override if sess_override in ("5m", "1h") else None
            )
            ctx = PreStartContext(
                start_ts=start_ts,
                session_idx=sess.session_idx,
                seg_idx=seg_idx,
                is_subagent=bool(sess.is_subagent),
                is_automated_hint=sess_automated,
                is_resumed_segment=(seg_idx > 0) or sess_resumed,
                is_tool_burst_hint=sess_tool_burst,
                post_compact_immediate=post_compact_imm,
                prev_epoch_turns=prev_turns,
                prev_epoch_tool_share=prev_tool_share,
                prev_epoch_5_60_pauses=prev_pauses,
                project_key=proj_key,
                explicit_ttl_override=eff_override,
            )
            scheduled.append((ctx, seg, end_ts + TTL_1H_SECONDS))

            # Advance strictly-past previous-epoch stats for the NEXT segment of this session.
            prev_out = _segment_realized_outcome(seg, sess_gap_map)
            prev_turns = len(seg)
            prev_tool_share = float(prev_out["tool_turn_share"])
            prev_pauses = int(prev_out["lost_5_60_reqs"])
            prev_end_ts = end_ts

    scheduled.sort(key=lambda item: (item[0].start_ts, item[0].session_idx, item[0].seg_idx))

    # Per-cohort causal state
    mature_by_cohort: dict[str, list[MatureSegmentObs]] = defaultdict(list)
    mature_by_project: dict[str, list[MatureSegmentObs]] = defaultdict(list)
    realized_5m_segs: dict[str, int] = defaultdict(int)
    realized_5m_net: dict[str, float] = defaultdict(float)
    shutoff_flags: dict[str, bool] = {c: False for c in COHORT_NAMES}
    last_state: dict[str, str] = {c: STATE_COLD_START for c in COHORT_NAMES}
    # Pending: (close_ts, cohort, project_key, MatureSegmentObs, chose_5m, realized_net_u)
    pending: list[tuple[float, str, str, MatureSegmentObs, bool, float]] = []

    cohort_stats: dict[str, dict[str, Any]] = {
        c: {
            "segments": 0, "segments_5m": 0, "segments_1h": 0, "mature_segments": 0,
            "final_state": STATE_COLD_START, "shutoff_triggered": False,
            "downgraded_write_1h_tokens": 0, "lost_hit_tokens": 0,
            "gross_saving_units": 0.0, "extra_cost_units": 0.0, "net_units": 0.0, "pct_of_bill": 0.0,
        }
        for c in COHORT_NAMES
    }

    gross = extra_cost = 0.0
    downgraded_cw1 = lost_reqs = lost_tok = chosen_1h = chosen_5m = 0
    unk_reqs_tot = unk_tok_tot = 0
    segs_5m = segs_1h = segs_overridden = 0

    for ctx, seg, close_ts in scheduled:
        # 1. Settle strictly matured observations (close_ts <= start_ts).
        still_open = []
        for p_close, p_coh, p_proj, p_obs, p_was_5m, p_net in pending:
            if p_close <= ctx.start_ts:
                mature_by_cohort[p_coh].append(p_obs)
                mature_by_project[p_proj].append(p_obs)
                if p_was_5m:
                    realized_5m_segs[p_coh] += 1
                    realized_5m_net[p_coh] += p_net
                    if realized_5m_net[p_coh] < 0.0:
                        shutoff_flags[p_coh] = True
                        last_state[p_coh] = STATE_SHUTOFF
            else:
                still_open.append((p_close, p_coh, p_proj, p_obs, p_was_5m, p_net))
        pending = still_open

        # 2. Pre-start cohort classification (zero lookahead).
        cohort = classify_prestart_cohort(ctx, mature_by_project[ctx.project_key])

        # 3. Pre-start TTL decision (zero lookahead).
        ttl, _reason, st = decide_cohort_ttl(
            cohort,
            mature_by_cohort[cohort],
            mature_5m_segments=realized_5m_segs[cohort],
            mature_5m_net_units=realized_5m_net[cohort],
            already_shutoff=shutoff_flags[cohort],
            explicit_override=ctx.explicit_ttl_override,
            kill_switch_enabled=kill_switch_enabled,
            min_mature_segments=min_mature_segments,
            margin=margin,
        )
        if st == STATE_SHUTOFF:
            shutoff_flags[cohort] = True
        if st != STATE_OVERRIDDEN:
            last_state[cohort] = st
        else:
            segs_overridden += 1

        # 4. Decision is now LOCKED. Score realized outcome of `seg` under `ttl`.
        out = _segment_realized_outcome(seg, sess_gap_map)
        cs = cohort_stats[cohort]
        cs["segments"] += 1

        seg_g = 0.0
        seg_l = 0.0
        if ttl == "5m":
            segs_5m += 1
            chosen_5m += len(seg)
            cs["segments_5m"] += 1
            seg_g = out["cw1"] * WRITE_PREMIUM_1H_VS_5M
            seg_l = out["lost_5_60_tok"] * REWRITE_SAVING_5M_VS_READ
            downgraded_cw1 += out["cw1"]
            lost_reqs += out["lost_5_60_reqs"]
            lost_tok += out["lost_5_60_tok"]
            unk_reqs_tot += out["unk_reqs"]
            unk_tok_tot += out["unk_tok"]
            gross += seg_g
            extra_cost += seg_l
            cs["downgraded_write_1h_tokens"] += out["cw1"]
            cs["lost_hit_tokens"] += out["lost_5_60_tok"]
            cs["gross_saving_units"] += seg_g
            cs["extra_cost_units"] += seg_l
        else:
            segs_1h += 1
            chosen_1h += len(seg)
            cs["segments_1h"] += 1
            seg_l = out["cw5"] * WRITE_PREMIUM_1H_VS_5M
            extra_cost += seg_l
            cs["extra_cost_units"] += seg_l

        obs = MatureSegmentObs(
            discounted_writes=out["discounted_writes"],
            extra_lost_reads=out["conservative_lost"],
            at_risk_context=out["at_risk_context"],
            paused_5_60=out["paused_5_60"],
            tool_turn_share=out["tool_turn_share"],
        )
        pending.append((close_ts, cohort, ctx.project_key, obs, ttl == "5m", seg_g - seg_l))

    # Settle remaining pending observations for final reporting metadata only (never retroactively alters decisions).
    for _p_close, p_coh, _p_proj, p_obs, p_was_5m, p_net in pending:
        mature_by_cohort[p_coh].append(p_obs)
        if p_was_5m:
            realized_5m_segs[p_coh] += 1
            realized_5m_net[p_coh] += p_net
            if realized_5m_net[p_coh] < 0.0:
                shutoff_flags[p_coh] = True
                last_state[p_coh] = STATE_SHUTOFF

    for c in COHORT_NAMES:
        cs = cohort_stats[c]
        cs["mature_segments"] = len(mature_by_cohort[c])
        cs["final_state"] = STATE_SHUTOFF if shutoff_flags[c] else last_state[c]
        cs["shutoff_triggered"] = bool(shutoff_flags[c])
        c_net = cs["gross_saving_units"] - cs["extra_cost_units"]
        cs["gross_saving_units"] = round(cs["gross_saving_units"], 2)
        cs["extra_cost_units"] = round(cs["extra_cost_units"], 2)
        cs["net_units"] = round(c_net, 2)
        cs["pct_of_bill"] = round(c_net * 100.0 / ref_total, 4) if ref_total > 0 else 0.0

    net = gross - extra_cost
    capture_pct = (
        round(net * 100.0 / hindsight_conservative_net, 2)
        if hindsight_conservative_net > 0.0 else 0.0
    )
    return {
        "baseline_units": round(ref_total, 2),
        "counterfactual_units": round(ref_total - net, 2),
        "gross_saving_units": round(gross, 2),
        "lost_hit_or_extra_cost_units": round(extra_cost, 2),
        "net_units": round(net, 2),
        "pct_of_bill": round(net * 100.0 / ref_total, 4) if ref_total > 0 else 0.0,
        "pct_of_cache_writes": round(net * 100.0 / total_cw_units, 4) if total_cw_units > 0 else 0.0,
        "downgraded_write_1h_tokens": downgraded_cw1,
        "lost_hit_requests": lost_reqs,
        "lost_hit_tokens": lost_tok,
        "unknown_gap_requests": unk_reqs_tot,
        "unknown_gap_cache_read_tokens": unk_tok_tot,
        "one_h_chosen_requests": chosen_1h,
        "five_m_chosen_requests": chosen_5m,
        "segments_total": segs_5m + segs_1h,
        "segments_chosen_5m": segs_5m,
        "segments_chosen_1h": segs_1h,
        "segments_overridden": segs_overridden,
        "cohorts_shutoff_count": sum(1 for v in shutoff_flags.values() if v),
        "hindsight_conservative_capture_pct": capture_pct,
        "by_cohort": cohort_stats,
    }
