#!/usr/bin/env python3
"""Subagent cache economics (Section 4) and task-boundary history analysis (Section 5)
for scripts/oracle_savings_hunt.py.

Pure aggregate computation; never emits transcript text, file paths, repo names,
or prompt strings. Compatible with Python 3.9 and `python3 -I -S -B`.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import math
from pathlib import Path
import re
import statistics
import sys
from typing import Any, Optional, Sequence

_SCRIPTS_DIR = Path(__file__).resolve().parent

try:
    from scripts import bench_replay as _replay
    from scripts import oracle_savings_hunt_parts as _parts
except ImportError:
    if str(_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPTS_DIR))
    import bench_replay as _replay
    import oracle_savings_hunt_parts as _parts

TTL_5M_S = 300.0
TTL_1H_S = 3600.0
MULT_FRESH = _parts.MULT_FRESH
MULT_READ = _parts.MULT_READ
MULT_WRITE_5M = _parts.MULT_WRITE_5M
MULT_WRITE_1H = _parts.MULT_WRITE_1H
MULT_OUTPUT = _parts.MULT_OUTPUT
WRITE_PREMIUM_1H_VS_5M = MULT_WRITE_1H - MULT_WRITE_5M   # 0.75
REWRITE_SAVING_5M_VS_READ = MULT_WRITE_5M - MULT_READ    # 1.15

# Prompt-ordering analysis constants.
MIN_SHARED_BLOCK_CHARS = 60
MIN_SHARED_BLOCK_TOKENS = 15

# Task-boundary constants.
TASK_BOUNDARY_MIN_CONTEXT = 20_000
CHECKPOINT_TOKENS = 1500
TOPIC_WINDOW_TURNS = 5
TOPIC_MAX_JACCARD = 0.05
TOPIC_MIN_SIDE_ITEMS = 2

BOUNDARY_TYPES: tuple[str, ...] = (
    "cwd_repo_switch",
    "long_idle_gt_60m",
    "topic_switch_disjoint_files",
)

CONTEXT_THRESHOLDS: tuple[tuple[str, int], ...] = (
    ("ge_60k", 60_000),
    ("ge_100k", 100_000),
    ("ge_200k", 200_000),
    ("ge_300k", 300_000),
)

_PARAGRAPH_SPLIT_RE = re.compile(r"\n\s*\n+")


@dataclass
class ParsedHuntSession:
    session_idx: int
    is_subagent: bool
    runtime: str
    obs: _parts.HuntSessionObserver
    usage_snaps: list[_parts.HuntRequestSnapshot]
    ref_units: float
    full_compactions: int
    partial_evictions: int


def _req_ref_units(s: _parts.HuntRequestSnapshot) -> float:
    return (
        s.fresh_input * MULT_FRESH
        + s.cache_read * MULT_READ
        + s.cache_write_5m * MULT_WRITE_5M
        + s.cache_write_1h * MULT_WRITE_1H
        + s.output * MULT_OUTPUT
    )


def req_arrival_mult(snap: _parts.HuntRequestSnapshot) -> float:
    cw = snap.cache_write_5m + snap.cache_write_1h
    if cw > 0:
        return (snap.cache_write_1h * MULT_WRITE_1H + snap.cache_write_5m * MULT_WRITE_5M) / float(cw)
    return MULT_FRESH


def req_carry_mult(snap: _parts.HuntRequestSnapshot) -> float:
    """Per-token carry multiplier on a later request: 0.1 on cache hit, write_mult on cold rebuild."""
    cw = snap.cache_write_5m + snap.cache_write_1h
    if snap.cache_read == 0 and cw > 0:
        return (snap.cache_write_1h * MULT_WRITE_1H + snap.cache_write_5m * MULT_WRITE_5M) / float(cw)
    return MULT_READ


def evaluate_session_injections_and_large_results(
    obs: _parts.HuntSessionObserver,
    usage_snaps: list[_parts.HuntRequestSnapshot],
) -> None:
    """Resolve carry multipliers, follow-through, and reuse for Sections 2 and 3."""
    if not usage_snaps:
        return
    req_pos = {s.req_index: idx for idx, s in enumerate(usage_snaps)}

    def _first_pos_at_or_after(req_idx: int) -> Optional[int]:
        if req_idx in req_pos:
            return req_pos[req_idx]
        for idx, s in enumerate(usage_snaps):
            if s.req_index >= req_idx:
                return idx
        return None

    traces = [obs.turn_traces.get(s.req_index) for s in usage_snaps]

    for inj in obs.injections:
        start_pos = _first_pos_at_or_after(inj.req_index_before)
        if start_pos is None:
            continue
        epoch = usage_snaps[start_pos].epoch_full
        future_indices = [
            i for i in range(start_pos, len(usage_snaps))
            if usage_snaps[i].epoch_full == epoch
        ]
        if not future_indices:
            continue
        if inj.kind == "quality_or_compact_nudge":
            for i in future_indices[:20]:
                tr = traces[i]
                if tr and (tr.has_compact_after or tr.has_clear_cmd):
                    inj.acted_on = True
                    break
            if not inj.acted_on and future_indices[-1] + 1 < len(usage_snaps):
                if usage_snaps[future_indices[-1] + 1].epoch_full > epoch and len(future_indices) <= 20:
                    inj.acted_on = True
        elif inj.kind == "archive_pointer":
            if inj.expand_key:
                inj.acted_on = any(
                    traces[i] is not None and inj.expand_key in traces[i].expand_keys
                    for i in future_indices
                )
        elif inj.kind == "thrash_nudge":
            cmds: list[str] = []
            for i in future_indices[:4]:
                if traces[i]:
                    cmds.extend(traces[i].bash_commands)
            if len(cmds) <= 1 or len(set(cmds)) == len(cmds):
                inj.acted_on = True
        elif inj.kind == "verbosity_nudge":
            prior_outs = [usage_snaps[j].output for j in range(max(0, start_pos - 3), start_pos) if usage_snaps[j].output > 0]
            next_outs = [usage_snaps[j].output for j in future_indices[:3] if usage_snaps[j].output > 0]
            if prior_outs and next_outs and (sum(next_outs) / len(next_outs)) <= 0.80 * (sum(prior_outs) / len(prior_outs)):
                inj.acted_on = True
        elif inj.kind == "read_cache_nudge":
            if inj.hint_paths:
                inj.acted_on = not any(
                    traces[i] is not None and bool(traces[i].read_paths & inj.hint_paths)
                    for i in future_indices[:3]
                )
            else:
                inj.acted_on = True
        else:
            for i in future_indices[:8]:
                tr = traces[i]
                if not tr:
                    continue
                if inj.hint_paths and (tr.file_path_hashes & inj.hint_paths):
                    inj.acted_on = True
                    break
                if inj.hint_idents and tr.searchable_text and any(ident in tr.searchable_text for ident in inj.hint_idents):
                    inj.acted_on = True
                    break

    for lr in obs.large_results:
        arr_pos = _first_pos_at_or_after(lr.arrival_req_idx)
        if arr_pos is None:
            continue
        arr_snap = usage_snaps[arr_pos]
        lr.arrival_mult = req_arrival_mult(arr_snap)
        epoch = arr_snap.epoch_full
        later_positions = [
            i for i in range(arr_pos + 1, len(usage_snaps))
            if usage_snaps[i].epoch_full == epoch
        ]
        lr.turns_carried = len(later_positions)
        lr.carry_mults = [req_carry_mult(usage_snaps[i]) for i in later_positions]

        for offset, pos in enumerate([arr_pos] + later_positions):
            tr = traces[pos]
            if not tr or not tr.searchable_text:
                continue
            txt = tr.searchable_text
            if any(ident in txt for ident in lr.idents) or any(chunk in txt for chunk in lr.chunks):
                if lr.first_ref_offset is None:
                    lr.first_ref_offset = offset
                lr.last_ref_offset = offset


def _write_mult(s: _parts.HuntRequestSnapshot) -> float:
    cw = s.cache_write_5m + s.cache_write_1h
    if cw <= 0:
        return MULT_WRITE_1H
    return (s.cache_write_1h * MULT_WRITE_1H + s.cache_write_5m * MULT_WRITE_5M) / float(cw)


def _common_leading_prefix_len(texts: Sequence[str]) -> int:
    if len(texts) < 2:
        return 0
    shortest = min(texts, key=len)
    for i, ch in enumerate(shortest):
        if any(t[i] != ch for t in texts):
            return i
    return len(shortest)


def _split_prompt_blocks(text: str) -> list[tuple[int, str, str, int]]:
    """Return list of (start_offset, hash, norm_text, tokens) for blocks >= MIN_SHARED_BLOCK_CHARS."""
    if not text:
        return []
    blocks: list[tuple[int, str, str, int]] = []
    pos = 0
    for part in _PARAGRAPH_SPLIT_RE.split(text):
        idx = text.find(part, pos)
        if idx < 0:
            idx = pos
        pos = idx + len(part)
        norm = " ".join(part.split())
        if len(norm) < MIN_SHARED_BLOCK_CHARS:
            continue
        tok = _replay.estimate_billed(norm)
        if tok < MIN_SHARED_BLOCK_TOKENS:
            continue
        blocks.append((idx, _parts.sha16(norm), norm, tok))
    return blocks


def analyze_subagent_economics(
    subagent_sessions: Sequence[ParsedHuntSession],
    combined_bill_units: float,
) -> dict[str, Any]:
    """Section 4: 5m vs 1h writes, cross-spawn prefix reuse, prompt-ordering savings."""
    if not subagent_sessions:
        return {
            "subagent_sessions": 0,
            "subagent_requests": 0,
            "subagent_bill_units": 0.0,
            "pct_of_combined_bill": 0.0,
            "tokens": {
                "fresh_input": 0,
                "cache_read": 0,
                "cache_write_5m": 0,
                "cache_write_1h": 0,
                "output": 0,
            },
            "ttl_5m_vs_1h": {
                "write_1h_tokens": 0,
                "write_5m_tokens": 0,
                "write_1h_units": 0.0,
                "write_5m_units": 0.0,
                "session_gap_all_5m_gross_units": 0.0,
                "session_gap_all_5m_lost_hit_units": 0.0,
                "session_gap_all_5m_net_units": 0.0,
                "session_gap_all_5m_pct_of_combined_bill": 0.0,
                "session_gap_all_5m_pct_of_subagent_bill": 0.0,
                "prefix_gap_all_5m_gross_units": 0.0,
                "prefix_gap_all_5m_lost_hit_units": 0.0,
                "prefix_gap_all_5m_net_units": 0.0,
                "prefix_gap_all_5m_pct_of_combined_bill": 0.0,
                "prefix_gap_all_5m_pct_of_subagent_bill": 0.0,
                "lossless_subagents_count": 0,
                "subagents_with_5m_to_60m_gap": 0,
            },
            "cross_spawn_prefix_reuse": {
                "distinct_clusters": 0,
                "spawns_starting_warm": 0,
                "spawns_starting_cold": 0,
                "warm_start_rate_pct": 0.0,
                "cold_spawns_within_5m_of_sibling": 0,
                "cold_spawns_within_1h_of_sibling": 0,
                "cold_spawn_first_write_tokens_within_1h": 0,
                "cold_spawn_prefix_miss_units_within_1h": 0.0,
                "cold_spawn_miss_pct_combined_bill": 0.0,
                "cold_spawn_miss_pct_subagent_bill": 0.0,
            },
            "prompt_ordering_prefix_sharing": {
                "clusters_with_multiple_spawns": 0,
                "clusters_with_variable_before_static": 0,
                "already_shared_leading_prefix_tokens": 0,
                "reorderable_shared_tokens_per_spawn": 0,
                "reorderable_shared_blocks_count": 0,
                "reorder_savable_units": 0.0,
                "reorder_pct_of_combined_bill": 0.0,
                "reorder_pct_of_subagent_bill": 0.0,
            },
        }

    sub_reqs = 0
    sub_bill = 0.0
    tok_fresh = tok_cr = tok_w5 = tok_w1 = tok_out = 0

    # Session-gap 5m counterfactual.
    sess_gross_5m = 0.0
    sess_lost_5m = 0.0
    lossless_subs = 0
    subs_with_mid_gap = 0

    # Prefix-stream clustering for prefix-gap 5m counterfactual + cross-spawn reuse.
    # Key: (runtime, cwd_root_hash, model_hash)
    clusters: dict[tuple[str, str, str], list[ParsedHuntSession]] = {}
    prefix_events: dict[tuple[str, str, str], list[tuple[Optional[float], int, _parts.HuntRequestSnapshot]]] = {}

    for ps in subagent_sessions:
        snaps = ps.usage_snaps
        if not snaps:
            continue
        sub_reqs += len(snaps)
        sub_bill += ps.ref_units
        prev_ts: Optional[float] = None
        had_mid_gap = False
        sub_w1 = 0
        sub_lost_tok = 0
        for s in snaps:
            tok_fresh += s.fresh_input
            tok_cr += s.cache_read
            tok_w5 += s.cache_write_5m
            tok_w1 += s.cache_write_1h
            tok_out += s.output
            sub_w1 += s.cache_write_1h
            if prev_ts is not None and s.timestamp_s is not None:
                gap = max(0.0, s.timestamp_s - prev_ts)
                if TTL_5M_S < gap <= TTL_1H_S and s.cache_read > 0:
                    had_mid_gap = True
                    sub_lost_tok += s.cache_read
            if s.timestamp_s is not None:
                prev_ts = s.timestamp_s

            ckey = (s.runtime, s.cwd_root_hash, s.model_hash)
            prefix_events.setdefault(ckey, []).append((s.timestamp_s, ps.session_idx, s))

        sess_gross_5m += sub_w1 * WRITE_PREMIUM_1H_VS_5M
        sess_lost_5m += sub_lost_tok * REWRITE_SAVING_5M_VS_READ
        if had_mid_gap:
            subs_with_mid_gap += 1
        elif sub_w1 > 0:
            lossless_subs += 1

        first = snaps[0]
        ckey0 = (first.runtime, first.cwd_root_hash, first.model_hash)
        clusters.setdefault(ckey0, []).append(ps)

    # Prefix-gap 5m counterfactual across all subagent requests in each cluster.
    pfx_gross_5m = tok_w1 * WRITE_PREMIUM_1H_VS_5M
    pfx_lost_5m = 0.0
    for evs in prefix_events.values():
        evs.sort(key=lambda item: (0 if item[0] is not None else 1, item[0] or 0.0, item[1], item[2].req_index))
        prev_ts = None
        for ts, _sidx, snap in evs:
            if prev_ts is not None and ts is not None:
                gap = max(0.0, ts - prev_ts)
                if TTL_5M_S < gap <= TTL_1H_S and snap.cache_read > 0:
                    pfx_lost_5m += snap.cache_read * REWRITE_SAVING_5M_VS_READ
            if ts is not None:
                prev_ts = ts

    # Cross-spawn prefix reuse & prompt-ordering analysis.
    spawns_warm = 0
    spawns_cold = 0
    cold_within_5m = 0
    cold_within_1h = 0
    cold_first_write_tok_1h = 0
    cold_miss_units_1h = 0.0

    multi_clusters = 0
    var_before_static_clusters = 0
    already_shared_prefix_tok = 0
    reorderable_block_tok_sum = 0
    reorderable_blocks_count = 0
    reorder_savable_units = 0.0

    for ckey, members in clusters.items():
        members.sort(key=lambda ps: (
            0 if ps.usage_snaps[0].timestamp_s is not None else 1,
            ps.usage_snaps[0].timestamp_s or 0.0,
            ps.session_idx,
        ))
        prev_spawn_ts: Optional[float] = None
        for ps in members:
            first = ps.usage_snaps[0]
            ts0 = first.timestamp_s
            first_cw = first.cache_write_5m + first.cache_write_1h
            if first.cache_read > 0:
                spawns_warm += 1
            elif first_cw > 0:
                spawns_cold += 1
                if prev_spawn_ts is not None and ts0 is not None:
                    gap = max(0.0, ts0 - prev_spawn_ts)
                    if gap <= TTL_5M_S:
                        cold_within_5m += 1
                    if gap <= TTL_1H_S:
                        cold_within_1h += 1
                        cold_first_write_tok_1h += first_cw
                        wm = _write_mult(first)
                        cold_miss_units_1h += first_cw * max(0.0, wm - MULT_READ)
            if ts0 is not None:
                prev_spawn_ts = ts0

        if len(members) < 2:
            continue
        multi_clusters += 1

        # Analyze first-turn prompts + prefix pieces across sibling spawns in this cluster.
        prompts = [ps.obs.first_user_prompt for ps in members if ps.obs.first_user_prompt]
        if len(prompts) < 2:
            continue
        lead_len = _common_leading_prefix_len(prompts)
        if lead_len > 0:
            already_shared_prefix_tok += _replay.estimate_billed(prompts[0][:lead_len])

        # Find blocks appearing AFTER lead_len that are identical across >= 2 sibling spawns.
        block_spawns: dict[str, list[tuple[int, ParsedHuntSession, int]]] = {}
        for ps in members:
            p = ps.obs.first_user_prompt
            if not p:
                continue
            seen_in_spawn: set[str] = set()
            for off, bh, _norm, tok in _split_prompt_blocks(p):
                if off < lead_len:
                    continue
                if bh in seen_in_spawn:
                    continue
                seen_in_spawn.add(bh)
                block_spawns.setdefault(bh, []).append((off, ps, tok))

        cluster_had_reorder = False
        for bh, occs in block_spawns.items():
            if len(occs) < 2:
                continue
            # Only count subsequent spawns within the 1h cache TTL of the earlier spawn (or unknown ts).
            occs.sort(key=lambda item: (
                0 if item[1].usage_snaps[0].timestamp_s is not None else 1,
                item[1].usage_snaps[0].timestamp_s or 0.0,
                item[1].session_idx,
            ))
            tok = occs[0][2]
            prev_t = occs[0][1].usage_snaps[0].timestamp_s
            eligible_followers = 0
            block_units = 0.0
            for _off, ps, _t in occs[1:]:
                first = ps.usage_snaps[0]
                t = first.timestamp_s
                if prev_t is None or t is None or max(0.0, t - prev_t) <= TTL_1H_S:
                    eligible_followers += 1
                    wm = _write_mult(first)
                    block_units += tok * max(0.0, wm - MULT_READ)
                if t is not None:
                    prev_t = t
            if eligible_followers > 0:
                cluster_had_reorder = True
                reorderable_blocks_count += 1
                reorderable_block_tok_sum += tok
                reorder_savable_units += block_units
        if cluster_had_reorder:
            var_before_static_clusters += 1

    sess_net_5m = sess_gross_5m - sess_lost_5m
    pfx_net_5m = pfx_gross_5m - pfx_lost_5m
    total_spawns = spawns_warm + spawns_cold

    return {
        "subagent_sessions": len(subagent_sessions),
        "subagent_requests": sub_reqs,
        "subagent_bill_units": round(sub_bill, 2),
        "pct_of_combined_bill": _parts.pct(sub_bill, combined_bill_units),
        "tokens": {
            "fresh_input": tok_fresh,
            "cache_read": tok_cr,
            "cache_write_5m": tok_w5,
            "cache_write_1h": tok_w1,
            "output": tok_out,
        },
        "ttl_5m_vs_1h": {
            "write_1h_tokens": tok_w1,
            "write_5m_tokens": tok_w5,
            "write_1h_units": round(tok_w1 * MULT_WRITE_1H, 2),
            "write_5m_units": round(tok_w5 * MULT_WRITE_5M, 2),
            "session_gap_all_5m_gross_units": round(sess_gross_5m, 2),
            "session_gap_all_5m_lost_hit_units": round(sess_lost_5m, 2),
            "session_gap_all_5m_net_units": round(sess_net_5m, 2),
            "session_gap_all_5m_pct_of_combined_bill": _parts.pct(sess_net_5m, combined_bill_units),
            "session_gap_all_5m_pct_of_subagent_bill": _parts.pct(sess_net_5m, sub_bill),
            "prefix_gap_all_5m_gross_units": round(pfx_gross_5m, 2),
            "prefix_gap_all_5m_lost_hit_units": round(pfx_lost_5m, 2),
            "prefix_gap_all_5m_net_units": round(pfx_net_5m, 2),
            "prefix_gap_all_5m_pct_of_combined_bill": _parts.pct(pfx_net_5m, combined_bill_units),
            "prefix_gap_all_5m_pct_of_subagent_bill": _parts.pct(pfx_net_5m, sub_bill),
            "lossless_subagents_count": lossless_subs,
            "subagents_with_5m_to_60m_gap": subs_with_mid_gap,
        },
        "cross_spawn_prefix_reuse": {
            "distinct_clusters": len(clusters),
            "spawns_starting_warm": spawns_warm,
            "spawns_starting_cold": spawns_cold,
            "warm_start_rate_pct": _parts.pct(spawns_warm, total_spawns),
            "cold_spawns_within_5m_of_sibling": cold_within_5m,
            "cold_spawns_within_1h_of_sibling": cold_within_1h,
            "cold_spawn_first_write_tokens_within_1h": cold_first_write_tok_1h,
            "cold_spawn_prefix_miss_units_within_1h": round(cold_miss_units_1h, 2),
            "cold_spawn_miss_pct_combined_bill": _parts.pct(cold_miss_units_1h, combined_bill_units),
            "cold_spawn_miss_pct_subagent_bill": _parts.pct(cold_miss_units_1h, sub_bill),
        },
        "prompt_ordering_prefix_sharing": {
            "clusters_with_multiple_spawns": multi_clusters,
            "clusters_with_variable_before_static": var_before_static_clusters,
            "already_shared_leading_prefix_tokens": already_shared_prefix_tok,
            "reorderable_shared_tokens_per_spawn": reorderable_block_tok_sum,
            "reorderable_shared_blocks_count": reorderable_blocks_count,
            "reorder_savable_units": round(reorder_savable_units, 2),
            "reorder_pct_of_combined_bill": _parts.pct(reorder_savable_units, combined_bill_units),
            "reorder_pct_of_subagent_bill": _parts.pct(reorder_savable_units, sub_bill),
        },
    }


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 1.0
    inter = len(a & b)
    union = len(a | b)
    return (inter / float(union)) if union > 0 else 1.0


def analyze_task_boundaries(
    main_sessions: Sequence[ParsedHuntSession],
    reference_bill_units: float,
) -> dict[str, Any]:
    """Section 5: History carried across task boundaries without compaction."""
    by_type: dict[str, dict[str, Any]] = {
        bt: {
            "boundaries": 0,
            "zero_loss_boundaries": 0,
            "backref_boundaries": 0,
            "droppable_tokens_total": 0,
            "avoided_carry_units": 0.0,
            "avoided_cold_rewrite_units": 0.0,
            "checkpoint_cost_units": 0.0,
            "net_units": 0.0,
            "zero_loss_net_units": 0.0,
            "pct_of_bill": 0.0,
            "zero_loss_pct_of_bill": 0.0,
        }
        for bt in BOUNDARY_TYPES
    }
    by_threshold: dict[str, dict[str, Any]] = {
        name: {
            "boundaries": 0,
            "zero_loss_boundaries": 0,
            "net_units": 0.0,
            "zero_loss_net_units": 0.0,
            "pct_of_bill": 0.0,
            "zero_loss_pct_of_bill": 0.0,
        }
        for name, _ in CONTEXT_THRESHOLDS
    }

    all_boundaries = 0
    zero_loss_boundaries = 0
    backref_boundaries = 0
    total_droppable = 0
    total_carry_saved = 0.0
    total_rewrite_saved = 0.0
    total_ckpt_cost = 0.0
    total_net = 0.0
    zero_loss_net = 0.0
    later_turns_list: list[int] = []

    unknown_root = _parts.sha16("unknown_root")

    for ps in main_sessions:
        snaps = ps.usage_snaps
        if len(snaps) < 2:
            continue
        traces = [ps.obs.turn_traces.get(s.req_index) for s in snaps]

        # Track most recent boundary index per epoch so we never double-count the same
        # carried pre-boundary history across overlapping boundaries in the same epoch!
        last_boundary_end_pos = -1

        for idx in range(1, len(snaps)):
            if idx <= last_boundary_end_pos:
                continue
            prev = snaps[idx - 1]
            cur = snaps[idx]
            # Skip if a compaction already reset history between prev and cur.
            if cur.epoch_full != prev.epoch_full:
                continue
            pre_ctx = prev.full_input
            if pre_ctx < TASK_BOUNDARY_MIN_CONTEXT:
                continue

            # Detect boundary type (disjoint priority: cwd_repo_switch > long_idle_gt_60m > topic_switch).
            btype: Optional[str] = None
            gap_s: Optional[float] = None
            if prev.timestamp_s is not None and cur.timestamp_s is not None:
                gap_s = max(0.0, cur.timestamp_s - prev.timestamp_s)

            if (
                prev.cwd_root_hash != unknown_root
                and cur.cwd_root_hash != unknown_root
                and cur.cwd_root_hash != prev.cwd_root_hash
            ):
                btype = "cwd_repo_switch"
            elif gap_s is not None and gap_s > TTL_1H_S:
                btype = "long_idle_gt_60m"
            elif cur.is_fresh_user_turn and idx >= 2:
                # Topic switch: disjoint files & identifiers between prior window and next window.
                pre_start = max(0, idx - TOPIC_WINDOW_TURNS)
                post_end = min(len(snaps), idx + TOPIC_WINDOW_TURNS)
                pre_set: set[str] = set()
                post_set: set[str] = set()
                for j in range(pre_start, idx):
                    if snaps[j].epoch_full != cur.epoch_full:
                        continue
                    tr = traces[j]
                    if tr:
                        pre_set.update(tr.file_path_hashes)
                        pre_set.update(tr.topic_ident_hashes)
                for j in range(idx, post_end):
                    if snaps[j].epoch_full != cur.epoch_full:
                        break
                    tr = traces[j]
                    if tr:
                        post_set.update(tr.file_path_hashes)
                        post_set.update(tr.topic_ident_hashes)
                if (
                    len(pre_set) >= TOPIC_MIN_SIDE_ITEMS
                    and len(post_set) >= TOPIC_MIN_SIDE_ITEMS
                    and _jaccard(pre_set, post_set) <= TOPIC_MAX_JACCARD
                ):
                    btype = "topic_switch_disjoint_files"

            if btype is None:
                continue

            # Determine remaining turns in the same compaction epoch starting at idx.
            epoch_end = idx
            while epoch_end < len(snaps) and snaps[epoch_end].epoch_full == cur.epoch_full:
                epoch_end += 1
            later_turns = epoch_end - idx
            if later_turns <= 0:
                continue

            # Estimate persistent prefix tokens (bounded cleanly so droppable <= pre_ctx - CHECKPOINT_TOKENS).
            prefix_est = max(0, min(cur.prefix_tokens, pre_ctx // 2))
            droppable = max(0, pre_ctx - prefix_est - CHECKPOINT_TOKENS)
            if droppable <= 0:
                continue

            # Check post-boundary back-reference to pre-boundary file paths.
            pre_paths: set[str] = set()
            for j in range(0, idx):
                if snaps[j].epoch_full == cur.epoch_full and traces[j]:
                    pre_paths.update(traces[j].file_path_hashes)
            post_paths: set[str] = set()
            for j in range(idx, epoch_end):
                if traces[j]:
                    post_paths.update(traces[j].file_path_hashes)
            has_backref = bool(pre_paths and post_paths and (pre_paths & post_paths))
            # For long_idle_gt_60m, a checkpoint preserves working-file state cleanly even if the user
            # resumes the same project; still track backref transparently, and require zero backref
            # for topic_switch and cwd_repo_switch!
            is_zero_loss = (not has_backref) if btype != "long_idle_gt_60m" else (not has_backref)

            # Price avoided cache-read carry + avoided cold rewrite minus checkpoint write.
            wm = _write_mult(cur)
            is_cold_rewrite = (btype == "long_idle_gt_60m") or (cur.cache_read == 0 and (cur.cache_write_5m + cur.cache_write_1h) > 0)
            avoided_rewrite = droppable * max(0.0, wm - MULT_READ) if is_cold_rewrite else 0.0
            # On the boundary turn itself, if cold rewrite avoided, carry saved applies to remaining turns.
            carry_turns = (later_turns - 1) if is_cold_rewrite else later_turns
            avoided_carry = droppable * MULT_READ * max(0, carry_turns)
            # Also account for any subsequent cold rebuilds within the same epoch after idx.
            for j in range(idx + 1, epoch_end):
                sj = snaps[j]
                if sj.cache_read == 0 and (sj.cache_write_5m + sj.cache_write_1h) > 0:
                    avoided_rewrite += droppable * max(0.0, _write_mult(sj) - MULT_READ)
            ckpt_cost = CHECKPOINT_TOKENS * wm + CHECKPOINT_TOKENS * MULT_READ * max(0, later_turns - 1)
            net = max(0.0, avoided_carry + avoided_rewrite - ckpt_cost)
            if net <= 0.0:
                continue

            all_boundaries += 1
            total_droppable += droppable
            total_carry_saved += avoided_carry
            total_rewrite_saved += avoided_rewrite
            total_ckpt_cost += ckpt_cost
            total_net += net
            later_turns_list.append(later_turns)

            bt_row = by_type[btype]
            bt_row["boundaries"] += 1
            bt_row["droppable_tokens_total"] += droppable
            bt_row["avoided_carry_units"] += avoided_carry
            bt_row["avoided_cold_rewrite_units"] += avoided_rewrite
            bt_row["checkpoint_cost_units"] += ckpt_cost
            bt_row["net_units"] += net

            if is_zero_loss:
                zero_loss_boundaries += 1
                zero_loss_net += net
                bt_row["zero_loss_boundaries"] += 1
                bt_row["zero_loss_net_units"] += net
            else:
                backref_boundaries += 1
                bt_row["backref_boundaries"] += 1

            for tname, thresh in CONTEXT_THRESHOLDS:
                if pre_ctx >= thresh:
                    trow = by_threshold[tname]
                    trow["boundaries"] += 1
                    trow["net_units"] += net
                    if is_zero_loss:
                        trow["zero_loss_boundaries"] += 1
                        trow["zero_loss_net_units"] += net

            # Advance past this epoch slice so we do not double-credit the same carried tokens.
            last_boundary_end_pos = epoch_end - 1

    for bt_row in by_type.values():
        bt_row["avoided_carry_units"] = round(bt_row["avoided_carry_units"], 2)
        bt_row["avoided_cold_rewrite_units"] = round(bt_row["avoided_cold_rewrite_units"], 2)
        bt_row["checkpoint_cost_units"] = round(bt_row["checkpoint_cost_units"], 2)
        bt_row["net_units"] = round(bt_row["net_units"], 2)
        bt_row["zero_loss_net_units"] = round(bt_row["zero_loss_net_units"], 2)
        bt_row["pct_of_bill"] = _parts.pct(bt_row["net_units"], reference_bill_units)
        bt_row["zero_loss_pct_of_bill"] = _parts.pct(bt_row["zero_loss_net_units"], reference_bill_units)

    for trow in by_threshold.values():
        trow["net_units"] = round(trow["net_units"], 2)
        trow["zero_loss_net_units"] = round(trow["zero_loss_net_units"], 2)
        trow["pct_of_bill"] = _parts.pct(trow["net_units"], reference_bill_units)
        trow["zero_loss_pct_of_bill"] = _parts.pct(trow["zero_loss_net_units"], reference_bill_units)

    return {
        "checkpoint_tokens_assumed": CHECKPOINT_TOKENS,
        "min_context_tokens": TASK_BOUNDARY_MIN_CONTEXT,
        "all_detected_boundaries": all_boundaries,
        "zero_loss_clean_boundaries": zero_loss_boundaries,
        "boundaries_with_backref": backref_boundaries,
        "droppable_tokens_total": total_droppable,
        "median_later_turns": round(statistics.median(later_turns_list), 2) if later_turns_list else 0.0,
        "avoided_carry_units": round(total_carry_saved, 2),
        "avoided_cold_rewrite_units": round(total_rewrite_saved, 2),
        "checkpoint_cost_units": round(total_ckpt_cost, 2),
        "all_boundaries_net_units": round(total_net, 2),
        "all_boundaries_pct_of_bill": _parts.pct(total_net, reference_bill_units),
        "zero_loss_net_units": round(zero_loss_net, 2),
        "zero_loss_pct_of_bill": _parts.pct(zero_loss_net, reference_bill_units),
        "by_boundary_type": by_type,
        "by_context_threshold": by_threshold,
    }
