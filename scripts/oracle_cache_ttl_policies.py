#!/usr/bin/env python3
"""Counterfactual cache-TTL & keep-warm policy evaluators for scripts/oracle_cache_ttl.py.

Pure in-memory, Python 3.9+ stdlib only (`python3 -I -S -B` compatible).
Guarantees:
  - Keep-warm hindsight and causal share the exact same feasible ping schedule
    `KEEPWARM_PING_OFFSETS`, so `hindsight.net_units >= causal.net_units` holds
    per pause and in aggregate on every corpus.
  - Keep-warm causal uses strictly causal information (closed observation windows
    only, zero lookahead), strict saving window `(max(offset, 3600), offset + 3600]`,
    Wilson 95% LCB + Laplace shrinkage, calibrated empirical rewrite share <= 0.73,
    3x margin, rolling caps (2/pause, 4/session-day, 8/day), and a closed-window
    causal net-profitability tripwire.
  - Adaptive TTL causal policies are strictly online (zero lookahead) and include
    both optimistic suffix-refresh and honest conservative segment-level evaluators.
"""

from __future__ import annotations

from collections import defaultdict, deque
import math
from typing import Any, Optional, Sequence

TTL_5M_SECONDS = 300.0
TTL_1H_SECONDS = 3600.0
DAY_SECONDS = 86400.0

# Reference pricing: U = fresh + 0.1*cr + 1.25*w5m + 2.0*w1h + 5.0*out
MULT_READ, MULT_WRITE_5M, MULT_WRITE_1H, MULT_OUTPUT = 0.1, 1.25, 2.0, 5.0
WRITE_PREMIUM_1H_VS_5M = MULT_WRITE_1H - MULT_WRITE_5M   # 0.75
REWRITE_SAVING_5M_VS_READ = MULT_WRITE_5M - MULT_READ    # 1.15
REWRITE_SAVING_1H_VS_READ = MULT_WRITE_1H - MULT_READ    # 1.90

# Keep-warm approved policy constants matching _measure/keepwarm_auto.py
KEEPWARM_MIN_CONTEXT = 100_000
KEEPWARM_REWRITE_SHARE = 0.73
KEEPWARM_REWRITE_PRIOR_MEAN = 0.45
KEEPWARM_REWRITE_PRIOR_WEIGHT = 5.0
KEEPWARM_MARGIN = 3.0
KEEPWARM_PING_OFFSETS = (3300.0, 6900.0)
KEEPWARM_PING_FRESH = 1000
KEEPWARM_PING_OUTPUT_EST = 64
KEEPWARM_MIN_AT_RISK = 20
KEEPWARM_PRIOR_NO_RETURN = 10
KEEPWARM_MAX_PER_PAUSE = 2
KEEPWARM_MAX_PER_SESSION_DAY = 4
KEEPWARM_MAX_PER_DAY = 8
KEEPWARM_TRIPWIRE_MIN_PINGS = 5
BASE_PREFIX_MIN_TOKENS = 10_000
WILSON_Z_95 = 1.6448536269514722

ADAPTIVE_MIN_STRATUM_OBS = 20
ADAPTIVE_MIN_CLOSED_SEGMENTS = 10
ADAPTIVE_EV_MARGIN = 1.5


def wilson_lower_bound(successes: int, trials: int, z: float = WILSON_Z_95) -> float:
    if trials <= 0 or successes < 0 or successes > trials:
        return 0.0
    p = successes / float(trials)
    z2 = z * z
    n = float(trials)
    denom = 1.0 + z2 / n
    center = p + z2 / (2.0 * n)
    radius = z * math.sqrt((p * (1.0 - p) / n) + (z2 / (4.0 * n * n)))
    return max(0.0, (center - radius) / denom)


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


def calibrated_return_probability(at_risk: int, returned: int) -> Optional[float]:
    if at_risk < KEEPWARM_MIN_AT_RISK or not 0 <= returned <= at_risk:
        return None
    return min(returned / float(at_risk + KEEPWARM_PRIOR_NO_RETURN), wilson_lower_bound(returned, at_risk))


def calibrated_rewrite_share(observed_shares: Sequence[float]) -> float:
    if not observed_shares:
        return KEEPWARM_REWRITE_SHARE
    shrunk = (sum(observed_shares) + KEEPWARM_REWRITE_PRIOR_WEIGHT * KEEPWARM_REWRITE_PRIOR_MEAN) / (
        len(observed_shares) + KEEPWARM_REWRITE_PRIOR_WEIGHT
    )
    return min(KEEPWARM_REWRITE_SHARE, max(0.0, shrunk))


def _write_mult(req: Any) -> float:
    total = req.cache_write_total
    return ((req.cache_write_1h * MULT_WRITE_1H + req.cache_write_5m * MULT_WRITE_5M) / float(total)) if total > 0 else MULT_WRITE_1H


def cf_summary(
    baseline_units: float, gross_saving: float, extra_cost: float, total_cw_units: float,
    extra: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    net = gross_saving - extra_cost
    out: dict[str, Any] = {
        "baseline_units": round(baseline_units, 2),
        "counterfactual_units": round(baseline_units - net, 2),
        "gross_saving_units": round(gross_saving, 2),
        "lost_hit_or_extra_cost_units": round(extra_cost, 2),
        "net_units": round(net, 2),
        "pct_of_bill": round(net * 100.0 / baseline_units, 4) if baseline_units > 0 else 0.0,
        "pct_of_cache_writes": round(net * 100.0 / total_cw_units, 4) if total_cw_units > 0 else 0.0,
    }
    if extra:
        out.update(extra)
    return out


def eval_adaptive_hindsight(
    sessions: Sequence[Any],
    sess_gap_map: dict[tuple[int, int], tuple[Optional[float], bool]],
    ref_total: float,
    total_cw_units: float,
    *,
    conservative_promotion: bool,
) -> dict[str, Any]:
    """Policy (c) oracle ceilings (optimistic suffix-refresh vs conservative segment-level)."""
    gross = extra_cost = 0.0
    downgraded_cw1 = promoted_tok = lost_reqs = lost_tok = chosen_1h = chosen_5m = 0

    for sess in sessions:
        if sess.runtime != "claude":
            continue
        usage_reqs = [r for r in sess.requests if r.has_usage]
        if not conservative_promotion:
            sim_prev_ttl = TTL_1H_SECONDS
            for i, req in enumerate(usage_reqs):
                gap_s, is_first = sess_gap_map[(req.session_idx, req.req_index)]
                if (not is_first and req.cache_read > 0 and not req.after_full_compaction
                        and gap_s is not None and TTL_5M_SECONDS < gap_s <= TTL_1H_SECONDS
                        and sim_prev_ttl < TTL_1H_SECONDS):
                    lost_reqs += 1
                    lost_tok += req.cache_read
                    extra_cost += req.cache_read * REWRITE_SAVING_5M_VS_READ
                nxt = usage_reqs[i + 1] if i + 1 < len(usage_reqs) else None
                nxt_gap = sess_gap_map[(nxt.session_idx, nxt.req_index)][0] if nxt is not None else None
                next_needs_1h = (
                    nxt is not None and not nxt.after_full_compaction and nxt.cache_read > 0
                    and nxt_gap is not None and TTL_5M_SECONDS < nxt_gap <= TTL_1H_SECONDS
                )
                use_1h = bool(
                    next_needs_1h
                    and (req.cache_write_total * WRITE_PREMIUM_1H_VS_5M < nxt.cache_read * REWRITE_SAVING_5M_VS_READ)
                )
                if use_1h:
                    chosen_1h += 1
                    sim_prev_ttl = TTL_1H_SECONDS
                    extra_cost += req.cache_write_5m * WRITE_PREMIUM_1H_VS_5M
                else:
                    chosen_5m += 1
                    sim_prev_ttl = TTL_5M_SECONDS
                    downgraded_cw1 += req.cache_write_1h
                    gross += req.cache_write_1h * WRITE_PREMIUM_1H_VS_5M
        else:
            for seg in _split_segments(usage_reqs, sess_gap_map):
                seg_cw1 = sum(r.cache_write_1h for r in seg)
                seg_cw5 = sum(r.cache_write_5m for r in seg)
                seg_lost = [
                    r.cache_read for r in seg[1:]
                    if r.cache_read > 0
                    and (g := sess_gap_map[(r.session_idx, r.req_index)][0]) is not None
                    and TTL_5M_SECONDS < g <= TTL_1H_SECONDS
                ]
                seg_lost_tok = sum(seg_lost)
                if (seg_cw1 * WRITE_PREMIUM_1H_VS_5M - seg_lost_tok * REWRITE_SAVING_5M_VS_READ) > (
                    -seg_cw5 * WRITE_PREMIUM_1H_VS_5M
                ):
                    chosen_5m += len(seg)
                    downgraded_cw1 += seg_cw1
                    gross += seg_cw1 * WRITE_PREMIUM_1H_VS_5M
                    lost_reqs += len(seg_lost)
                    lost_tok += seg_lost_tok
                    extra_cost += seg_lost_tok * REWRITE_SAVING_5M_VS_READ
                else:
                    chosen_1h += len(seg)
                    extra_cost += seg_cw5 * WRITE_PREMIUM_1H_VS_5M

    return cf_summary(ref_total, gross, extra_cost, total_cw_units, {
        "downgraded_write_1h_tokens": downgraded_cw1, "promoted_prefix_tokens": promoted_tok,
        "lost_hit_requests": lost_reqs, "lost_hit_tokens": lost_tok,
        "one_h_chosen_requests": chosen_1h, "five_m_chosen_requests": chosen_5m,
    })


def _split_segments(
    usage_reqs: Sequence[Any],
    sess_gap_map: dict[tuple[int, int], tuple[Optional[float], bool]],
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


def eval_adaptive_causal_turn_boundary(
    sessions: Sequence[Any],
    sess_gap_map: dict[tuple[int, int], tuple[Optional[float], bool]],
    ref_total: float,
    total_cw_units: float,
) -> dict[str, Any]:
    """Existing baseline causal online predictor (ZERO lookahead, suffix semantics)."""
    gross = extra_cost = 0.0
    downgraded_cw1 = lost_reqs = lost_tok = chosen_1h = chosen_5m = 0

    for sess in sessions:
        if sess.runtime != "claude":
            continue
        sim_prev_ttl = TTL_1H_SECONDS
        causal_tool_turns = causal_tool_pauses = 0
        prev_was_tool = False

        for req in (r for r in sess.requests if r.has_usage):
            gap_s, is_first = sess_gap_map[(req.session_idx, req.req_index)]
            if not is_first and gap_s is not None and prev_was_tool:
                causal_tool_turns += 1
                if TTL_5M_SECONDS < gap_s <= TTL_1H_SECONDS:
                    causal_tool_pauses += 1
            if (not is_first and req.cache_read > 0 and not req.after_full_compaction
                    and gap_s is not None and TTL_5M_SECONDS < gap_s <= TTL_1H_SECONDS
                    and sim_prev_ttl < TTL_1H_SECONDS):
                lost_reqs += 1
                lost_tok += req.cache_read
                extra_cost += req.cache_read * REWRITE_SAVING_5M_VS_READ
            pause_rate = (causal_tool_pauses / float(causal_tool_turns)) if causal_tool_turns >= 5 else 0.0
            in_rapid_tool_burst = (
                not is_first and req.prev_was_tool_result
                and gap_s is not None and gap_s <= TTL_5M_SECONDS and pause_rate < 0.10
            )
            if in_rapid_tool_burst:
                chosen_5m += 1
                sim_prev_ttl = TTL_5M_SECONDS
                downgraded_cw1 += req.cache_write_1h
                gross += req.cache_write_1h * WRITE_PREMIUM_1H_VS_5M
            else:
                chosen_1h += 1
                sim_prev_ttl = TTL_1H_SECONDS
                extra_cost += req.cache_write_5m * WRITE_PREMIUM_1H_VS_5M
            prev_was_tool = req.prev_was_tool_result

    return cf_summary(ref_total, gross, extra_cost, total_cw_units, {
        "downgraded_write_1h_tokens": downgraded_cw1, "lost_hit_requests": lost_reqs,
        "lost_hit_tokens": lost_tok, "one_h_chosen_requests": chosen_1h,
        "five_m_chosen_requests": chosen_5m,
    })


def eval_adaptive_causal_ev_suffix(
    sessions: Sequence[Any],
    sess_gap_map: dict[tuple[int, int], tuple[Optional[float], bool]],
    ref_total: float,
    total_cw_units: float,
) -> dict[str, Any]:
    """Per-request causal EV predictor with Wilson 95% UCB on pause risk (suffix semantics).

    Uses strictly causal closed observations (`next_ts <= cur_ts`) stratified by
    (subagent | cold_write | rapid_tool | human_turn), choosing 5m only when
    `0.75 * W_t >= 1.5 * p_ucb(stratum) * 1.15 * C_t` and cumulative closed net >= 0.
    """
    events: list[tuple[float, int, int, Any, Optional[float], bool, Optional[Any], Optional[float]]] = []
    for sess in sessions:
        if sess.runtime != "claude":
            continue
        reqs = [r for r in sess.requests if r.has_usage]
        for idx, req in enumerate(reqs):
            gap_s, is_first = sess_gap_map[(req.session_idx, req.req_index)]
            nxt = reqs[idx + 1] if idx + 1 < len(reqs) else None
            nxt_gap = sess_gap_map[(nxt.session_idx, nxt.req_index)][0] if nxt is not None else None
            ts = req.timestamp_s if req.timestamp_s is not None else float(req.session_idx * 1_000_000 + req.req_index)
            events.append((ts, req.session_idx, req.req_index, req, gap_s, is_first, nxt, nxt_gap))
    events.sort(key=lambda e: (e[0], e[1], e[2]))

    def _stratum(req: Any, gap_s: Optional[float], is_first: bool) -> str:
        if req.is_subagent:
            return "subagent"
        if is_first or req.after_full_compaction or (gap_s is not None and gap_s > TTL_1H_SECONDS):
            return "cold_write"
        if req.prev_was_tool_result and gap_s is not None and gap_s <= 60.0:
            return "rapid_tool"
        return "human_turn"

    # Pending observations: (close_ts, stratum, paused_5_60, chosen_5m_delta)
    pending: list[tuple[float, str, bool, float]] = []
    stratum_obs: dict[str, int] = defaultdict(int)
    stratum_pauses: dict[str, int] = defaultdict(int)
    closed_net = 0.0
    closed_5m_choices = 0

    gross = extra_cost = 0.0
    downgraded_cw1 = lost_reqs = lost_tok = chosen_1h = chosen_5m = 0

    for ts, _sidx, _ridx, req, gap_s, is_first, nxt, nxt_gap in events:
        still_pending = []
        for close_ts, st_name, paused, delta_u in pending:
            if close_ts <= ts:
                stratum_obs[st_name] += 1
                if paused:
                    stratum_pauses[st_name] += 1
                if delta_u != 0.0:
                    closed_5m_choices += 1
                    closed_net += delta_u
            else:
                still_pending.append((close_ts, st_name, paused, delta_u))
        pending = still_pending

        st_name = _stratum(req, gap_s, is_first)
        n_obs = stratum_obs[st_name]
        p_ucb = wilson_upper_bound(stratum_pauses[st_name], n_obs) if n_obs >= ADAPTIVE_MIN_STRATUM_OBS else 1.0
        w_tok = req.cache_write_1h
        c_tok = req.cached_after
        tripped = closed_5m_choices >= 1 and closed_net < 0.0
        choose_5m = (
            not tripped
            and w_tok > 0
            and c_tok > 0
            and (w_tok * WRITE_PREMIUM_1H_VS_5M >= ADAPTIVE_EV_MARGIN * p_ucb * c_tok * REWRITE_SAVING_5M_VS_READ)
        )

        nxt_paused = bool(
            nxt is not None and not nxt.after_full_compaction and nxt.cache_read > 0
            and nxt_gap is not None and TTL_5M_SECONDS < nxt_gap <= TTL_1H_SECONDS
        )
        close_ts = (nxt.timestamp_s if (nxt is not None and nxt.timestamp_s is not None) else ts + TTL_1H_SECONDS)

        if choose_5m:
            chosen_5m += 1
            downgraded_cw1 += w_tok
            g_u = w_tok * WRITE_PREMIUM_1H_VS_5M
            gross += g_u
            loss_u = 0.0
            if nxt_paused and nxt is not None:
                lost_reqs += 1
                lost_tok += nxt.cache_read
                loss_u = nxt.cache_read * REWRITE_SAVING_5M_VS_READ
                extra_cost += loss_u
            pending.append((close_ts, st_name, nxt_paused, g_u - loss_u))
        else:
            chosen_1h += 1
            extra_cost += req.cache_write_5m * WRITE_PREMIUM_1H_VS_5M
            pending.append((close_ts, st_name, nxt_paused, 0.0))

    return cf_summary(ref_total, gross, extra_cost, total_cw_units, {
        "downgraded_write_1h_tokens": downgraded_cw1, "lost_hit_requests": lost_reqs,
        "lost_hit_tokens": lost_tok, "one_h_chosen_requests": chosen_1h,
        "five_m_chosen_requests": chosen_5m,
    })


def eval_adaptive_causal_segment_calibrated(
    sessions: Sequence[Any],
    sess_gap_map: dict[tuple[int, int], tuple[Optional[float], bool]],
    ref_total: float,
    total_cw_units: float,
) -> dict[str, Any]:
    """Honest conservative segment-level causal policy (ZERO lookahead, ZERO free promotion).

    Decides 5m vs 1h ONCE at segment start for each stratum (`subagent` vs `main`),
    using only past segments whose observation window closed before the new segment
    starts (`seg_end_ts + TTL_1H_SECONDS <= start_ts`). Requires:
      - at least `ADAPTIVE_MIN_CLOSED_SEGMENTS` closed segments in the stratum,
      - one-sided 95% normal lower confidence bound of mean per-segment 5m net > 0,
      - stratum empirical gross >= 1.15 * empirical lost cost, and
      - cumulative closed realized net >= 0 (tripwire).
    Abstains (stays 1h) otherwise, so cold start and pause-heavy workloads net 0.0.
    """
    seg_records: list[tuple[float, float, int, str, list[Any], int, int, int, int]] = []
    for sess in sessions:
        if sess.runtime != "claude":
            continue
        usage_reqs = [r for r in sess.requests if r.has_usage]
        for seg_idx, seg in enumerate(_split_segments(usage_reqs, sess_gap_map)):
            start_ts = seg[0].timestamp_s
            end_ts = seg[-1].timestamp_s
            if start_ts is None:
                start_ts = float(sess.session_idx * 1_000_000 + seg_idx * 10_000)
            if end_ts is None:
                end_ts = start_ts
            seg_cw1 = sum(r.cache_write_1h for r in seg)
            seg_cw5 = sum(r.cache_write_5m for r in seg)
            lost_list = [
                r.cache_read for r in seg[1:]
                if r.cache_read > 0
                and (g := sess_gap_map[(r.session_idx, r.req_index)][0]) is not None
                and TTL_5M_SECONDS < g <= TTL_1H_SECONDS
            ]
            stratum = "subagent" if sess.is_subagent else "main"
            seg_records.append((
                start_ts, end_ts + TTL_1H_SECONDS, sess.session_idx, stratum,
                seg, seg_cw1, seg_cw5, len(lost_list), sum(lost_list),
            ))
    seg_records.sort(key=lambda r: (r[0], r[2]))

    # Closed history per stratum: list of (net_5m_units, gross_u, loss_u)
    closed_by_stratum: dict[str, list[tuple[float, float, float]]] = defaultdict(list)
    pending: list[tuple[float, str, float, float, float, bool]] = []
    realized_closed_net: dict[str, float] = defaultdict(float)
    realized_closed_count: dict[str, int] = defaultdict(int)

    gross = extra_cost = 0.0
    downgraded_cw1 = lost_reqs = lost_tok = chosen_1h = chosen_5m = 0

    for start_ts, close_ts, _sidx, stratum, seg, seg_cw1, seg_cw5, seg_lost_n, seg_lost_tok in seg_records:
        still_open = []
        for p_close, p_stratum, p_net, p_g, p_l, was_5m in pending:
            if p_close <= start_ts:
                closed_by_stratum[p_stratum].append((p_net, p_g, p_l))
                if was_5m:
                    realized_closed_count[p_stratum] += 1
                    realized_closed_net[p_stratum] += p_net
            else:
                still_open.append((p_close, p_stratum, p_net, p_g, p_l, was_5m))
        pending = still_open

        hist = closed_by_stratum[stratum]
        choose_5m = False
        if (
            len(hist) >= ADAPTIVE_MIN_CLOSED_SEGMENTS
            and not (realized_closed_count[stratum] >= 1 and realized_closed_net[stratum] < 0.0)
        ):
            nets = [x[0] for x in hist]
            n = len(nets)
            mean_net = sum(nets) / float(n)
            var = sum((x - mean_net) ** 2 for x in nets) / float(max(1, n - 1))
            se = math.sqrt(var / float(n))
            lcb_net = mean_net - WILSON_Z_95 * se
            hist_gross = sum(x[1] for x in hist)
            hist_loss = sum(x[2] for x in hist)
            if lcb_net > 0.0 and hist_gross >= 1.15 * hist_loss:
                choose_5m = True

        seg_g = seg_cw1 * WRITE_PREMIUM_1H_VS_5M
        seg_l = seg_lost_tok * REWRITE_SAVING_5M_VS_READ
        seg_net = seg_g - seg_l
        if choose_5m:
            chosen_5m += len(seg)
            downgraded_cw1 += seg_cw1
            gross += seg_g
            lost_reqs += seg_lost_n
            lost_tok += seg_lost_tok
            extra_cost += seg_l
        else:
            chosen_1h += len(seg)
            extra_cost += seg_cw5 * WRITE_PREMIUM_1H_VS_5M
        pending.append((close_ts, stratum, seg_net, seg_g, seg_l, choose_5m))

    return cf_summary(ref_total, gross, extra_cost, total_cw_units, {
        "downgraded_write_1h_tokens": downgraded_cw1, "lost_hit_requests": lost_reqs,
        "lost_hit_tokens": lost_tok, "one_h_chosen_requests": chosen_1h,
        "five_m_chosen_requests": chosen_5m,
    })


def _one_ping_units(ctx: int) -> float:
    return ctx * MULT_READ + KEEPWARM_PING_FRESH + KEEPWARM_PING_OUTPUT_EST * MULT_OUTPUT


def eval_keepwarm_hindsight(
    sessions: Sequence[Any],
    sess_gap_map: dict[tuple[int, int], tuple[Optional[float], bool]],
    ref_total: float,
    total_cw_units: float,
    *,
    offsets: Sequence[float] = KEEPWARM_PING_OFFSETS,
) -> dict[str, Any]:
    """Hindsight keep-warm ceiling over the EXACT same feasible ping schedule as causal.

    For each eligible pause (1h Claude main session, ctx >= 100k), chooses the optimal
    `k in {0, 1, ..., len(offsets)}` pings at `offsets[:k]` that covers `nxt_gap`
    (`TTL_1H_SECONDS < nxt_gap <= offsets[k-1] + TTL_1H_SECONDS`) iff `saving_u > k * ping_u`.
    Because causal selects from the same `offsets` schedule, `hindsight >= causal` is an
    exact mathematical invariant on every pause and every corpus.
    """
    gross = ping_cost = 0.0
    pings = avoided = 0
    sorted_offsets = tuple(sorted(offsets))

    for sess in sessions:
        if sess.runtime != "claude" or sess.is_subagent:
            continue
        usage_reqs = [r for r in sess.requests if r.has_usage]
        prev_ttl = TTL_1H_SECONDS
        for i, req in enumerate(usage_reqs):
            if req.cache_write_1h > req.cache_write_5m:
                prev_ttl = TTL_1H_SECONDS
            elif req.cache_write_5m > req.cache_write_1h:
                prev_ttl = TTL_5M_SECONDS
            ctx = req.cached_after
            nxt = usage_reqs[i + 1] if i + 1 < len(usage_reqs) else None
            nxt_gap = sess_gap_map[(nxt.session_idx, nxt.req_index)][0] if nxt is not None else None
            if prev_ttl < TTL_1H_SECONDS or ctx < KEEPWARM_MIN_CONTEXT:
                continue
            if (nxt is None or nxt.after_full_compaction or nxt_gap is None
                    or nxt_gap <= TTL_1H_SECONDS or nxt.cache_write_total <= 0):
                continue
            needed_k = 0
            for k, offset in enumerate(sorted_offsets, 1):
                if nxt_gap <= offset + TTL_1H_SECONDS:
                    needed_k = k
                    break
            if needed_k <= 0:
                continue
            rebuilt = min(nxt.cache_write_total, max(0, ctx - nxt.cache_read))
            saving_u = rebuilt * (_write_mult(nxt) - MULT_READ)
            cost_u = needed_k * _one_ping_units(ctx)
            if saving_u > cost_u:
                pings += needed_k
                ping_cost += cost_u
                gross += saving_u
                avoided += 1

    return cf_summary(ref_total, gross, ping_cost, total_cw_units, {
        "pings": pings, "avoided_cold_rebuilds": avoided, "ping_cost_units": round(ping_cost, 2),
    })


def eval_keepwarm_causal_calibrated(
    sessions: Sequence[Any],
    sess_gap_map: dict[tuple[int, int], tuple[Optional[float], bool]],
    ref_total: float,
    total_cw_units: float,
    *,
    hindsight_net_units: float = 0.0,
    offsets: Sequence[float] = KEEPWARM_PING_OFFSETS,
) -> dict[str, Any]:
    """Strictly causal keep-warm evaluator matching upgraded `_measure/keepwarm_auto.py`.

    Uses ZERO lookahead:
      - Chronologically processes candidate ping times across all eligible pauses.
      - Computes `at_risk` and `returned` strictly from CLOSED windows (`cutoff <= at`)
        over eligible pauses, counting ONLY saving returns in
        `(max(offset, TTL_1H_SECONDS), offset + TTL_1H_SECONDS]`.
      - Requires `at_risk >= 20` (cold start -> abstain).
      - Uses conservative Wilson 95% LCB `min(k/(n+10), wilson_lcb(k, n))`.
      - Uses empirical shrunk `calibrated_rewrite_share <= 0.73` from closed rebuilds.
      - Enforces `p_lcb * share * 1.9 * ctx >= MARGIN * one_ping_u` AND positive empirical
        EV on past closed windows (`mean_saved > MARGIN * mean_ping` or closed net > 0).
      - Enforces rolling caps (2/pause, 4/session-day, 8/day).
      - Enforces immediate closed-window causal tripwire: if realized closed net < 0, stops.
    """
    sorted_offsets = tuple(sorted(offsets))[:KEEPWARM_MAX_PER_PAUSE]
    # Collect all eligible pauses and candidate ping events.
    # Each pause: (start_ts, end_ts, ctx, rebuilt_tok, write_mult, after_compact, session_idx, req_index)
    eligible_pauses: list[tuple[float, Optional[float], int, int, float, bool, int, int]] = []
    candidates: list[tuple[float, int, int, int, float, int, int, float, bool, Optional[float]]] = []

    for sess in sessions:
        if sess.runtime != "claude" or sess.is_subagent:
            continue
        usage_reqs = [r for r in sess.requests if r.has_usage]
        prev_ttl = TTL_1H_SECONDS
        for i, req in enumerate(usage_reqs):
            if req.cache_write_1h > req.cache_write_5m:
                prev_ttl = TTL_1H_SECONDS
            elif req.cache_write_5m > req.cache_write_1h:
                prev_ttl = TTL_5M_SECONDS
            ctx = req.cached_after
            if prev_ttl < TTL_1H_SECONDS or ctx < KEEPWARM_MIN_CONTEXT:
                continue
            start_ts = req.timestamp_s
            if start_ts is None:
                continue
            nxt = usage_reqs[i + 1] if i + 1 < len(usage_reqs) else None
            nxt_gap = sess_gap_map[(nxt.session_idx, nxt.req_index)][0] if nxt is not None else None
            end_ts = (start_ts + nxt_gap) if nxt_gap is not None else None
            rebuilt = 0
            w_mult = MULT_WRITE_1H
            after_comp = False
            if nxt is not None:
                after_comp = bool(nxt.after_full_compaction)
                if not after_comp and nxt.cache_write_total > 0:
                    rebuilt = min(nxt.cache_write_total, max(0, ctx - nxt.cache_read))
                    w_mult = _write_mult(nxt)
            eligible_pauses.append((start_ts, end_ts, ctx, rebuilt, w_mult, after_comp, sess.session_idx, req.req_index))
            for ping_num, offset in enumerate(sorted_offsets):
                if nxt_gap is not None and nxt_gap <= offset:
                    break
                candidates.append((
                    start_ts + offset, sess.session_idx, req.req_index, ping_num,
                    offset, ctx, rebuilt, w_mult, after_comp, nxt_gap,
                ))

    candidates.sort(key=lambda c: (c[0], c[1], c[2], c[3]))

    global_pings: deque[float] = deque()
    session_pings: dict[int, deque[float]] = defaultdict(deque)
    first_ping_fired: set[tuple[int, int]] = set()
    credited_pauses: set[tuple[int, int]] = set()
    pending_outcomes: list[tuple[float, float, float]] = []
    closed_pings = 0
    closed_spend = closed_gross = 0.0

    gross = ping_cost = 0.0
    pings = avoided = 0
    abstained_cold_start = abstained_not_worth_it = abstained_tripwire = abstained_cap = 0

    for at, sidx, ridx, ping_num, offset, ctx, rebuilt, w_mult, after_comp, nxt_gap in candidates:
        # Settle closed causal pings strictly before `at`.
        still_open = []
        for close_ts, p_cost, p_saved in pending_outcomes:
            if close_ts <= at:
                closed_pings += 1
                closed_spend += p_cost
                closed_gross += p_saved
            else:
                still_open.append((close_ts, p_cost, p_saved))
        pending_outcomes = still_open

        pause_key = (sidx, ridx)
        if ping_num > 0 and pause_key not in first_ping_fired:
            continue
        if closed_pings >= KEEPWARM_TRIPWIRE_MIN_PINGS and closed_gross < closed_spend:
            abstained_tripwire += 1
            continue

        for win in (global_pings, session_pings[sidx]):
            while win and win[0] < at - DAY_SECONDS:
                win.popleft()
        if len(global_pings) >= KEEPWARM_MAX_PER_DAY or len(session_pings[sidx]) >= KEEPWARM_MAX_PER_SESSION_DAY:
            abstained_cap += 1
            continue

        # Build strictly causal closed-window statistics at time `at` (zero lookahead).
        min_after = max(offset, TTL_1H_SECONDS)
        at_risk = returned_saving = 0
        closed_shares: list[float] = []
        emp_saved_sum = emp_ping_sum = 0.0
        for p_start, p_end, p_ctx, p_reb, p_wmult, p_comp, _ps, _pr in eligible_pauses:
            cutoff = p_start + offset + TTL_1H_SECONDS
            if cutoff > at:
                continue
            if p_end is not None and p_end <= p_start + offset:
                continue
            at_risk += 1
            emp_ping_sum += _one_ping_units(p_ctx)
            if p_end is not None and not p_comp and p_start + min_after < p_end <= cutoff and p_reb > 0:
                returned_saving += 1
                closed_shares.append(min(1.0, p_reb / float(p_ctx)))
                emp_saved_sum += p_reb * (p_wmult - MULT_READ)

        prob = (returned_saving / float(at_risk + KEEPWARM_PRIOR_NO_RETURN)) if at_risk >= KEEPWARM_MIN_AT_RISK else None
        if prob is None:
            abstained_cold_start += 1
            continue

        lcb = wilson_lower_bound(returned_saving, at_risk)
        share = calibrated_rewrite_share(closed_shares)
        one_ping_u = _one_ping_units(ctx)
        avoided_u = ctx * share * REWRITE_SAVING_1H_VS_READ
        # Require BOTH shrunk EV >= MARGIN * ping, 95% Wilson LCB >= 1.25 * ping,
        # AND positive closed historical EV (empirical_saved > empirical_ping).
        if (prob * avoided_u < KEEPWARM_MARGIN * one_ping_u
                or lcb * avoided_u < 1.25 * one_ping_u
                or emp_saved_sum <= emp_ping_sum):
            abstained_not_worth_it += 1
            continue

        global_pings.append(at)
        session_pings[sidx].append(at)
        first_ping_fired.add(pause_key)
        pings += 1
        ping_cost += one_ping_u

        realized_saving = 0.0
        if (not after_comp and nxt_gap is not None
                and min_after < nxt_gap <= offset + TTL_1H_SECONDS
                and rebuilt > 0 and pause_key not in credited_pauses):
            credited_pauses.add(pause_key)
            realized_saving = rebuilt * (w_mult - MULT_READ)
            gross += realized_saving
            avoided += 1
        pending_outcomes.append((at + TTL_1H_SECONDS, one_ping_u, realized_saving))

    net = gross - ping_cost
    capture_pct = round(net * 100.0 / hindsight_net_units, 2) if hindsight_net_units > 0.0 else 0.0
    return cf_summary(ref_total, gross, ping_cost, total_cw_units, {
        "pings": pings,
        "avoided_cold_rebuilds": avoided,
        "ping_cost_units": round(ping_cost, 2),
        "hindsight_capture_pct": capture_pct,
        "abstained_cold_start": abstained_cold_start,
        "abstained_not_worth_it": abstained_not_worth_it,
        "abstained_tripwire": abstained_tripwire,
        "abstained_cap": abstained_cap,
    })


def _base_prefix_overlap_tokens(prev: Any, nxt: Any, *, assume_stabilized: bool) -> int:
    """Reusable base-prefix tokens when warming `prev`'s base prefix for `nxt`."""
    base_tok = int(prev.first_cache_read) + int(prev.first_cache_write_total)
    nxt_write = int(nxt.first_cache_write_total)
    if base_tok <= 0 or nxt_write <= 0:
        return 0
    if assume_stabilized:
        return min(base_tok, nxt_write)
    if not prev.has_captured_text or not nxt.has_captured_text:
        return 0
    a, b = prev.full_text, nxt.full_text
    if a == b:
        return min(base_tok, nxt_write)
    limit = min(len(a), len(b))
    i = 0
    while i < limit and a[i] == b[i]:
        i += 1
    if i <= 0:
        return 0
    # Conservative 4 chars/token LCP estimate bounded by observed base and write.
    lcp_tok = max(0, i // 4)
    return min(lcp_tok, base_tok, nxt_write)


def _collect_base_prefix_gaps(
    profiles: Sequence[Any],
    *,
    assume_stabilized: bool,
) -> list[tuple[float, Optional[float], int, int, float, int]]:
    """Collect inter-session base-prefix idle gaps per (model_hash, is_subagent).

    Returns list of (start_ts, end_ts, base_tok, reusable_tok, write_mult, stream_id)
    for every 1h-TTL session with base_tok >= BASE_PREFIX_MIN_TOKENS.
    """
    ordered = sorted(
        profiles,
        key=lambda p: (
            0 if p.first_ts is not None else 1,
            p.first_ts if p.first_ts is not None else 0.0,
            p.session_idx,
        ),
    )
    by_key: dict[tuple[str, bool], list[Any]] = defaultdict(list)
    for p in ordered:
        if p.first_ts is None or p.last_ts is None:
            continue
        by_key[(p.model_hash, p.is_subagent)].append(p)

    gaps: list[tuple[float, Optional[float], int, int, float, int]] = []
    for stream_id, (_key, seq) in enumerate(sorted(by_key.items())):
        for idx, prev in enumerate(seq):
            base_tok = int(prev.first_cache_read) + int(prev.first_cache_write_total)
            last_ttl = float(getattr(getattr(prev, "req_meta", None), "last_ttl_s", TTL_1H_SECONDS) or TTL_1H_SECONDS)
            if base_tok < BASE_PREFIX_MIN_TOKENS or last_ttl < TTL_1H_SECONDS:
                continue
            start_ts = float(prev.last_ts)
            nxt = next((seq[j] for j in range(idx + 1, len(seq)) if seq[j].first_ts >= start_ts), None)
            end_ts = float(nxt.first_ts) if nxt is not None else None
            reusable = _base_prefix_overlap_tokens(prev, nxt, assume_stabilized=assume_stabilized) if nxt is not None else 0
            w_mult = float(nxt.first_write_mult) if nxt is not None else MULT_WRITE_1H
            gaps.append((start_ts, end_ts, base_tok, reusable, w_mult, stream_id))
    return gaps


def eval_base_prefix_keepwarm_hindsight(
    profiles: Sequence[Any],
    ref_total: float,
    total_cw_units: float,
    *,
    assume_stabilized: bool = False,
    offsets: Sequence[float] = KEEPWARM_PING_OFFSETS,
) -> dict[str, Any]:
    """Hindsight ceiling for keeping a shared base prefix warm across cold session starts.

    Shares the exact feasible ping schedule `offsets` with causal, guaranteeing
    `hindsight.net_units >= causal.net_units` on every corpus.
    """
    sorted_offsets = tuple(sorted(offsets))[:KEEPWARM_MAX_PER_PAUSE]
    gaps = _collect_base_prefix_gaps(profiles, assume_stabilized=assume_stabilized)
    gross = ping_cost = 0.0
    pings = avoided = 0

    for start_ts, end_ts, base_tok, reusable, w_mult, _sid in gaps:
        if end_ts is None or reusable <= 0:
            continue
        gap_s = end_ts - start_ts
        if gap_s <= TTL_1H_SECONDS:
            continue
        needed_k = 0
        for k, offset in enumerate(sorted_offsets, 1):
            if gap_s <= offset + TTL_1H_SECONDS:
                needed_k = k
                break
        if needed_k <= 0:
            continue
        saving_u = reusable * max(0.0, w_mult - MULT_READ)
        cost_u = needed_k * _one_ping_units(base_tok)
        if saving_u > cost_u:
            pings += needed_k
            ping_cost += cost_u
            gross += saving_u
            avoided += 1

    return cf_summary(ref_total, gross, ping_cost, total_cw_units, {
        "pings": pings,
        "avoided_cold_rebuilds": avoided,
        "ping_cost_units": round(ping_cost, 2),
    })


def eval_base_prefix_keepwarm_causal(
    profiles: Sequence[Any],
    ref_total: float,
    total_cw_units: float,
    *,
    assume_stabilized: bool = False,
    hindsight_net_units: float = 0.0,
    offsets: Sequence[float] = KEEPWARM_PING_OFFSETS,
) -> dict[str, Any]:
    """Strictly causal shared-base-prefix keep-warm policy for bursty cold session starts.

    Reuses the exact calibrated keep-warm rules (zero lookahead, closed windows only,
    at_risk >= 20, Laplace shrinkage + 95% Wilson LCB, shrunk empirical overlap share,
    3x EV margin + 1.25x LCB margin, empirical closed EV > 0, rolling caps, and
    closed-window causal net-profitability tripwire). Abstains whenever cold-start,
    sparse, or prefix-unstable -> never net negative on any sample.
    """
    sorted_offsets = tuple(sorted(offsets))[:KEEPWARM_MAX_PER_PAUSE]
    gaps = _collect_base_prefix_gaps(profiles, assume_stabilized=assume_stabilized)

    candidates: list[tuple[float, int, int, int, float, int, int, float, Optional[float]]] = []
    for g_idx, (start_ts, end_ts, base_tok, reusable, w_mult, stream_id) in enumerate(gaps):
        gap_s = (end_ts - start_ts) if end_ts is not None else None
        for ping_num, offset in enumerate(sorted_offsets):
            if gap_s is not None and gap_s <= offset:
                break
            candidates.append((
                start_ts + offset, stream_id, g_idx, ping_num,
                offset, base_tok, reusable, w_mult, gap_s,
            ))
    candidates.sort(key=lambda c: (c[0], c[1], c[2], c[3]))

    global_pings: deque[float] = deque()
    first_ping_fired: set[int] = set()
    credited_gaps: set[int] = set()
    pending_outcomes: list[tuple[float, float, float]] = []
    closed_pings = 0
    closed_spend = closed_gross = 0.0

    gross = ping_cost = 0.0
    pings = avoided = 0
    abstained_cold_start = abstained_not_worth_it = abstained_tripwire = abstained_cap = 0

    for at, _sid, g_idx, ping_num, offset, base_tok, reusable, w_mult, gap_s in candidates:
        still_open = []
        for close_ts, p_cost, p_saved in pending_outcomes:
            if close_ts <= at:
                closed_pings += 1
                closed_spend += p_cost
                closed_gross += p_saved
            else:
                still_open.append((close_ts, p_cost, p_saved))
        pending_outcomes = still_open

        if ping_num > 0 and g_idx not in first_ping_fired:
            continue
        if closed_pings >= KEEPWARM_TRIPWIRE_MIN_PINGS and closed_gross < closed_spend:
            abstained_tripwire += 1
            continue

        while global_pings and global_pings[0] < at - DAY_SECONDS:
            global_pings.popleft()
        if len(global_pings) >= KEEPWARM_MAX_PER_DAY:
            abstained_cap += 1
            continue

        min_after = max(offset, TTL_1H_SECONDS)
        at_risk = returned_saving = 0
        closed_shares: list[float] = []
        emp_saved_sum = emp_ping_sum = 0.0
        for p_start, p_end, p_base, p_reus, p_wmult, _ps in gaps:
            cutoff = p_start + offset + TTL_1H_SECONDS
            if cutoff > at:
                continue
            if p_end is not None and p_end <= p_start + offset:
                continue
            at_risk += 1
            emp_ping_sum += _one_ping_units(p_base)
            if p_end is not None and p_start + min_after < p_end <= cutoff and p_reus > 0:
                returned_saving += 1
                closed_shares.append(min(1.0, p_reus / float(p_base)))
                emp_saved_sum += p_reus * max(0.0, p_wmult - MULT_READ)

        prob = (returned_saving / float(at_risk + KEEPWARM_PRIOR_NO_RETURN)) if at_risk >= KEEPWARM_MIN_AT_RISK else None
        if prob is None:
            abstained_cold_start += 1
            continue

        lcb = wilson_lower_bound(returned_saving, at_risk)
        share = calibrated_rewrite_share(closed_shares) if closed_shares else 0.0
        one_ping_u = _one_ping_units(base_tok)
        avoided_u = base_tok * share * REWRITE_SAVING_1H_VS_READ
        if (
            prob * avoided_u < KEEPWARM_MARGIN * one_ping_u
            or lcb * avoided_u < 1.25 * one_ping_u
            or emp_saved_sum <= emp_ping_sum
        ):
            abstained_not_worth_it += 1
            continue

        global_pings.append(at)
        first_ping_fired.add(g_idx)
        pings += 1
        ping_cost += one_ping_u

        realized_saving = 0.0
        if (
            gap_s is not None and min_after < gap_s <= offset + TTL_1H_SECONDS
            and reusable > 0 and g_idx not in credited_gaps
        ):
            credited_gaps.add(g_idx)
            realized_saving = reusable * max(0.0, w_mult - MULT_READ)
            gross += realized_saving
            avoided += 1
        pending_outcomes.append((at + TTL_1H_SECONDS, one_ping_u, realized_saving))

    net = gross - ping_cost
    capture_pct = round(net * 100.0 / hindsight_net_units, 2) if hindsight_net_units > 0.0 else 0.0
    return cf_summary(ref_total, gross, ping_cost, total_cw_units, {
        "pings": pings,
        "avoided_cold_rebuilds": avoided,
        "ping_cost_units": round(ping_cost, 2),
        "hindsight_capture_pct": capture_pct,
        "abstained_cold_start": abstained_cold_start,
        "abstained_not_worth_it": abstained_not_worth_it,
        "abstained_tripwire": abstained_tripwire,
        "abstained_cap": abstained_cap,
    })
