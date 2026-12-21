#!/usr/bin/env python3
"""Next-3%+ Savings Hunt Oracle (aggregates only, strict allowlist privacy check).

Reads a folder of main-session JSONL transcripts plus an optional --subagents
folder and measures, in exact reference units (fresh + 0.1*cr + 1.25*w5m +
2.0*w1h + 5.0*out) and % of reference bill:
  1. Break the legacy UNKNOWN 42% carry bucket into named parts (assistant_text,
     user_text, hook_injected_and_reminders, attachments, images,
     compaction_summaries, serialized_envelopes, other).
  2. Token Optimizer's OWN context footprint: every hook-injected block priced
     by arrival + carry, identical repeats within epoch, and never-acted-on
     injections by kind.
  3. Large tool results (> 2,000 tokens) carried long after last use: turns
     carried, exact identifier/substring reuse, never-referenced recoverable
     archive-and-pointer ceiling, and post-last-use stale tail carry.
  4. Subagent cache economics (--subagents): 5m vs 1h writes, cross-spawn
     prefix reuse, and prompt-ordering prefix sharing.
  5. History after task boundaries (cwd repo switch, long idle > 60m, disjoint
     topic switch) droppable via a clean restart with a checkpoint.
  6. Unified zero-quality-loss lever ranking and Oracle Ceiling headroom.

Compatible with Python 3.9 and isolated stdlib-only invocation:
  python3 -I -S -B scripts/oracle_savings_hunt.py <main_dir> [--subagents <dir>] [--json]
"""

from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import statistics
import sys
from typing import Any, Optional, Sequence

_SCRIPTS_DIR = Path(__file__).resolve().parent

try:
    from scripts import bench_replay as _replay
    from scripts import oracle_savings_hunt_parts as _parts
    from scripts import oracle_savings_hunt_sub as _sub
    from scripts import oracle_workload_billing as _billing
    from scripts import oracle_workload_format as _fmt
    from scripts import oracle_workload_session as _sess
except ImportError:
    if str(_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPTS_DIR))
    import bench_replay as _replay
    import oracle_savings_hunt_parts as _parts
    import oracle_savings_hunt_sub as _sub
    import oracle_workload_billing as _billing
    import oracle_workload_format as _fmt
    import oracle_workload_session as _sess

SCHEMA_VERSION = 1

LEVER_IDS: tuple[str, ...] = (
    "task_boundary_clean_restart",
    "large_tool_result_archive_pointer",
    "large_tool_result_stale_tail_eviction",
    "subagent_ttl_5m",
    "subagent_prompt_prefix_reorder",
    "to_hook_injection_dedup",
    "to_unacted_nudge_suppression",
)

ALLOWED_REPORT_STRINGS: frozenset[str] = frozenset(
    {
        "schema_version", "aggregates_only", "estimator", "estimate_tokens_3.3_ascii_1.0_cjk",
        "corpus", "main_sessions", "subagent_sessions", "sessions_by_runtime",
        "main_requests_with_usage", "subagent_requests_with_usage",
        "main_reference_bill_units", "subagent_reference_bill_units",
        "combined_reference_bill_units", "main_cache_read_tokens",
        "main_cache_read_units", "main_cache_read_pct_of_bill",
        "full_compactions", "partial_evictions", "claude", "codex", "unknown",
        "section_1_unknown_decomposition", "components", "raw_carried_tokens",
        "reconciled_tokens", "carry_units", "pct_of_cache_read", "pct_of_bill",
        "hook_reminder_subparts", "attachment_subparts", "unknown_reduction_summary",
        "legacy_five_attributed_tokens", "legacy_unknown_tokens", "legacy_unknown_pct_of_cache_read",
        "legacy_unknown_pct_of_bill", "newly_named_tokens", "newly_named_pct_of_cache_read",
        "newly_named_pct_of_bill", "remaining_other_tokens", "remaining_other_pct_of_cache_read",
        "remaining_other_pct_of_bill", "other_first_req_unlogged_prefix_tok",
        "other_within_epoch_residual_tokens", "opaque_reasoning_telemetry",
        "opaque_blocks", "opaque_bytes", "invented_tokens", "image_blocks_total",
        "section_2_to_own_footprint", "ui_only_system_messages",
        "token_optimizer_own", "other_hooks_and_reminders",
        "injections", "arrival_tokens", "carry_tokens", "arrival_units",
        "carry_units", "total_units", "unique_injections", "repeat_injections",
        "repeat_arrival_tokens", "repeat_carry_tokens", "repeat_total_units",
        "repeat_pct_of_bill", "acted_on_count", "never_acted_on_count",
        "never_acted_on_rate_pct", "never_acted_on_units", "never_acted_on_pct_of_bill",
        "by_kind",
        "section_3_large_tool_results", "min_tokens_threshold", "pointer_overhead_tokens",
        "large_results_total", "calls", "never_referenced_calls", "median_turns_carried", "mean_turns_carried",
        "max_turns_carried", "never_referenced", "gross_carry_units",
        "net_archive_pointer_ceiling_units", "net_pct_of_bill",
        "referenced_stale_tail", "median_turns_after_last_use", "mean_turns_after_last_use",
        "stale_tail_carry_units", "stale_tail_pct_of_bill",
        "by_tool", "by_size_band", "by_carry_band", "existing_tool_archive_coverage",
        "mcp_tools", "grep_glob", "bash_patterns", "read_large_noncode", "other_large_results",
        "replaced_with_expand_pointer", "partial_lossless_shrink_and_optin_policy",
        "replaced_over_40kb_noncode", "silent_durability_archive_only",
        "section_4_subagent_economics", "subagent_requests", "subagent_bill_units",
        "pct_of_combined_bill", "tokens", "fresh_input", "cache_read",
        "cache_write_5m", "cache_write_1h", "output", "ttl_5m_vs_1h",
        "write_1h_tokens", "write_5m_tokens", "write_1h_units", "write_5m_units",
        "session_gap_all_5m_gross_units", "session_gap_all_5m_lost_hit_units",
        "session_gap_all_5m_net_units", "session_gap_all_5m_pct_of_combined_bill",
        "session_gap_all_5m_pct_of_subagent_bill", "prefix_gap_all_5m_gross_units",
        "prefix_gap_all_5m_lost_hit_units", "prefix_gap_all_5m_net_units",
        "prefix_gap_all_5m_pct_of_combined_bill", "prefix_gap_all_5m_pct_of_subagent_bill",
        "lossless_subagents_count", "subagents_with_5m_to_60m_gap",
        "cross_spawn_prefix_reuse", "distinct_clusters", "spawns_starting_warm",
        "spawns_starting_cold", "warm_start_rate_pct",
        "cold_spawns_within_5m_of_sibling", "cold_spawns_within_1h_of_sibling",
        "cold_spawn_first_write_tokens_within_1h", "cold_spawn_prefix_miss_units_within_1h",
        "cold_spawn_miss_pct_combined_bill", "cold_spawn_miss_pct_subagent_bill",
        "prompt_ordering_prefix_sharing", "clusters_with_multiple_spawns",
        "clusters_with_variable_before_static", "already_shared_leading_prefix_tokens",
        "reorderable_shared_tokens_per_spawn", "reorderable_shared_blocks_count",
        "reorder_savable_units", "reorder_pct_of_combined_bill", "reorder_pct_of_subagent_bill",
        "section_5_task_boundaries", "checkpoint_tokens_assumed", "min_context_tokens",
        "all_detected_boundaries", "zero_loss_clean_boundaries", "boundaries_with_backref",
        "droppable_tokens_total", "median_later_turns", "avoided_carry_units",
        "avoided_cold_rewrite_units", "checkpoint_cost_units", "all_boundaries_net_units",
        "all_boundaries_pct_of_bill", "zero_loss_net_units", "zero_loss_pct_of_bill",
        "by_boundary_type", "by_context_threshold", "boundaries", "zero_loss_boundaries",
        "backref_boundaries", "net_units",
        "lever_ranking", "rank", "lever_id", "section", "gross_units",
        "net_zero_loss_units", "has_existing_product_hook", "zero_loss_proof",
        "section_2", "section_3", "section_4", "section_5",
        "post_idle_or_switch_checkpoint", "archive_expand_pointer_never_ref",
        "host_context_management_post_use", "ttl_5m_no_lost_hits",
        "static_before_variable_prefix_reorder", "exact_epoch_dedup",
        "never_acted_nudge_suppression",
        "oracle_ceiling", "target_3pct_units", "hook_addressable_ceiling_units",
        "hook_addressable_ceiling_pct_of_bill", "total_theoretical_ceiling_units",
        "total_theoretical_ceiling_pct_of_bill", "top_existing_hook_lever",
        "meets_3pct_target", "privacy_self_check", "passed",
    }
    | set(_parts.ALL_COMPONENT_BUCKETS)
    | set(_parts.HOOK_REMINDER_SUBPARTS)
    | set(_parts.ATTACHMENT_SUBPARTS)
    | set(_parts.TO_INJECTION_KINDS)
    | set(_parts.CLOSED_TOOL_NAMES)
    | {b[0] for b in _parts.LARGE_SIZE_BANDS}
    | {b[0] for b in _parts.CARRY_DURATION_BANDS}
    | set(_sub.BOUNDARY_TYPES)
    | {t[0] for t in _sub.CONTEXT_THRESHOLDS}
    | set(LEVER_IDS)
)


def _parse_folder_sessions(
    main_dir: Path,
    subagents_dir: Optional[Path] = None,
) -> tuple[list[_sub.ParsedHuntSession], list[_sub.ParsedHuntSession], list[Path]]:
    main_paths = list(_replay.exports(main_dir))
    sub_paths = list(_replay.exports(subagents_dir)) if subagents_dir is not None else []
    if not main_paths and not sub_paths:
        raise ValueError("no_transcripts")

    seen_resolved: set[Path] = set()
    tagged_paths: list[tuple[Path, bool]] = []
    for p in main_paths:
        rp = p.resolve()
        if rp not in seen_resolved:
            seen_resolved.add(rp)
            tagged_paths.append((p, False))
    for p in sub_paths:
        rp = p.resolve()
        if rp not in seen_resolved:
            seen_resolved.add(rp)
            tagged_paths.append((p, True))

    main_sessions: list[_sub.ParsedHuntSession] = []
    subagent_sessions: list[_sub.ParsedHuntSession] = []
    all_paths: list[Path] = []

    for sidx, (path, forced_sub) in enumerate(tagged_paths):
        all_paths.append(path)
        obs = _parts.HuntSessionObserver(path)
        sess = _sess.parse_session(path, observer=obs)
        if not sess.calls and sess.counts["api_requests"] == 0:
            continue
        snaps = [obs.snapshots[r.req_index] for r in sess.requests if r.req_index in obs.snapshots]
        usage_snaps = [s for s in snaps if s.has_usage]
        _sub.evaluate_session_injections_and_large_results(obs, usage_snaps)
        ref_u = sum(_sub._req_ref_units(s) for s in usage_snaps)
        is_sub = bool(forced_sub or obs.is_subagent)
        ps = _sub.ParsedHuntSession(
            session_idx=sidx,
            is_subagent=is_sub,
            runtime=sess.runtime or "unknown",
            obs=obs,
            usage_snaps=usage_snaps,
            ref_units=ref_u,
            full_compactions=sess.counts["full_compactions"],
            partial_evictions=sess.counts["partial_evictions"],
        )
        if is_sub:
            subagent_sessions.append(ps)
        else:
            main_sessions.append(ps)

    if not main_sessions and not subagent_sessions:
        raise ValueError("no_nonempty_sessions")
    return main_sessions, subagent_sessions, all_paths


def _build_section_1(
    main_sessions: Sequence[_sub.ParsedHuntSession],
    main_bill_units: float,
) -> tuple[dict[str, Any], int]:
    """Section 1: Decompose carried cache_read & break the UNKNOWN 42% into named parts."""
    raw_totals: Counter = Counter()
    rec_totals: Counter = Counter()
    hook_sub_rec: Counter = Counter()
    att_sub_rec: Counter = Counter()
    total_cr = 0
    legacy_five_total = 0
    other_first_unlogged = 0
    other_within_epoch = 0
    opaque_blocks = 0
    opaque_bytes = 0
    image_blocks = 0

    for ps in main_sessions:
        opaque_blocks += ps.obs.opaque_blocks_total
        opaque_bytes += ps.obs.opaque_bytes_total
        image_blocks += ps.obs.image_blocks_total

        cur_epoch: Optional[int] = None
        epoch_inherited = 0
        seen_first_req = False
        for snap in ps.usage_snaps:
            cr = snap.cache_read
            if cr <= 0:
                continue
            total_cr += cr
            direct = snap.direct_buckets
            direct_sum = sum(direct.values())
            is_new_epoch = cur_epoch is None or snap.epoch_full != cur_epoch
            if is_new_epoch:
                cur_epoch = snap.epoch_full
                epoch_inherited = max(0, cr - direct_sum)

            with_inh = dict(direct)
            with_inh["inherited_history"] = epoch_inherited
            est_tot = direct_sum + epoch_inherited
            for k, v in with_inh.items():
                raw_totals[k] += v

            if cr < est_tot:
                alloc = _billing._allocate_proportional(with_inh, cr)
                scale = cr / float(est_tot) if est_tot > 0 else 0.0
                for k, v in alloc.items():
                    rec_totals[k] += v
                for hk, hv in snap.hook_subparts.items():
                    hook_sub_rec[hk] += int(round(hv * scale))
                for ak, av in snap.attachment_subparts.items():
                    att_sub_rec[ak] += int(round(av * scale))
            else:
                rem = cr - est_tot
                for k, v in with_inh.items():
                    rec_totals[k] += v
                rec_totals["other"] += rem
                if not seen_first_req:
                    other_first_unlogged += rem
                else:
                    other_within_epoch += rem
                for hk, hv in snap.hook_subparts.items():
                    hook_sub_rec[hk] += hv
                for ak, av in snap.attachment_subparts.items():
                    att_sub_rec[ak] += av

            # Compare against legacy 5-component subset (tool_results, tool_calls, schemas, thinking, inherited).
            leg_sum = sum(rec_totals[k] for k in ())  # computed per request below
            leg_req = (
                (alloc if cr < est_tot else with_inh).get("tool_results", 0)
                + (alloc if cr < est_tot else with_inh).get("tool_calls", 0)
                + (alloc if cr < est_tot else with_inh).get("schemas", 0)
                + (alloc if cr < est_tot else with_inh).get("thinking", 0)
                + (alloc if cr < est_tot else with_inh).get("inherited_history", 0)
            )
            legacy_five_total += leg_req
            seen_first_req = True

    components: dict[str, Any] = {}
    for k in _parts.ALL_COMPONENT_BUCKETS:
        rtok = int(rec_totals[k])
        cu = rtok * _parts.MULT_READ
        components[k] = {
            "raw_carried_tokens": 0 if k == "other" else int(raw_totals[k]),
            "reconciled_tokens": rtok,
            "carry_units": round(cu, 2),
            "pct_of_cache_read": _parts.pct(rtok, total_cr),
            "pct_of_bill": _parts.pct(cu, main_bill_units),
        }

    hook_sub_out = {}
    for hk in _parts.HOOK_REMINDER_SUBPARTS:
        tok = int(hook_sub_rec[hk])
        cu = tok * _parts.MULT_READ
        hook_sub_out[hk] = {
            "reconciled_tokens": tok,
            "carry_units": round(cu, 2),
            "pct_of_cache_read": _parts.pct(tok, total_cr),
            "pct_of_bill": _parts.pct(cu, main_bill_units),
        }

    att_sub_out = {}
    for ak in _parts.ATTACHMENT_SUBPARTS:
        tok = int(att_sub_rec[ak])
        cu = tok * _parts.MULT_READ
        att_sub_out[ak] = {
            "reconciled_tokens": tok,
            "carry_units": round(cu, 2),
            "pct_of_cache_read": _parts.pct(tok, total_cr),
            "pct_of_bill": _parts.pct(cu, main_bill_units),
        }

    legacy_unk = max(0, total_cr - legacy_five_total)
    rem_other = int(rec_totals["other"])
    newly_named = max(0, legacy_unk - rem_other)

    section_1 = {
        "components": components,
        "hook_reminder_subparts": hook_sub_out,
        "attachment_subparts": att_sub_out,
        "unknown_reduction_summary": {
            "legacy_five_attributed_tokens": legacy_five_total,
            "legacy_unknown_tokens": legacy_unk,
            "legacy_unknown_pct_of_cache_read": _parts.pct(legacy_unk, total_cr),
            "legacy_unknown_pct_of_bill": _parts.pct(legacy_unk * _parts.MULT_READ, main_bill_units),
            "newly_named_tokens": newly_named,
            "newly_named_pct_of_cache_read": _parts.pct(newly_named, total_cr),
            "newly_named_pct_of_bill": _parts.pct(newly_named * _parts.MULT_READ, main_bill_units),
            "remaining_other_tokens": rem_other,
            "remaining_other_pct_of_cache_read": _parts.pct(rem_other, total_cr),
            "remaining_other_pct_of_bill": _parts.pct(rem_other * _parts.MULT_READ, main_bill_units),
            "other_first_req_unlogged_prefix_tok": other_first_unlogged,
            "other_within_epoch_residual_tokens": other_within_epoch,
        },
        "opaque_reasoning_telemetry": {
            "opaque_blocks": opaque_blocks,
            "opaque_bytes": opaque_bytes,
            "invented_tokens": 0,
        },
        "image_blocks_total": image_blocks,
    }
    return section_1, total_cr


def _empty_inj_group() -> dict[str, Any]:
    return {
        "injections": 0,
        "arrival_tokens": 0,
        "carry_tokens": 0,
        "arrival_units": 0.0,
        "carry_units": 0.0,
        "total_units": 0.0,
        "pct_of_bill": 0.0,
        "unique_injections": 0,
        "repeat_injections": 0,
        "repeat_arrival_tokens": 0,
        "repeat_carry_tokens": 0,
        "repeat_total_units": 0.0,
        "repeat_pct_of_bill": 0.0,
        "acted_on_count": 0,
        "never_acted_on_count": 0,
        "never_acted_on_rate_pct": 0.0,
        "never_acted_on_units": 0.0,
        "never_acted_on_pct_of_bill": 0.0,
    }


def _finalize_inj_group(g: dict[str, Any], bill_units: float) -> dict[str, Any]:
    g["arrival_units"] = round(g["arrival_units"], 2)
    g["carry_units"] = round(g["carry_units"], 2)
    g["total_units"] = round(g["total_units"], 2)
    g["pct_of_bill"] = _parts.pct(g["total_units"], bill_units)
    g["repeat_total_units"] = round(g["repeat_total_units"], 2)
    g["repeat_pct_of_bill"] = _parts.pct(g["repeat_total_units"], bill_units)
    g["never_acted_on_rate_pct"] = _parts.pct(g["never_acted_on_count"], g["injections"])
    g["never_acted_on_units"] = round(g["never_acted_on_units"], 2)
    g["never_acted_on_pct_of_bill"] = _parts.pct(g["never_acted_on_units"], bill_units)
    return g


def _build_section_2(
    main_sessions: Sequence[_sub.ParsedHuntSession],
    main_bill_units: float,
) -> dict[str, Any]:
    """Section 2: Token Optimizer's OWN footprint in context."""
    to_group = _empty_inj_group()
    other_group = _empty_inj_group()
    by_kind = {k: _empty_inj_group() for k in _parts.TO_INJECTION_KINDS}
    ui_only = 0

    for ps in main_sessions:
        ui_only += ps.obs.ui_only_system_messages
        snaps = ps.usage_snaps
        if not snaps:
            continue
        for inj in ps.obs.injections:
            # Find first usage snapshot at or after injection arrival.
            arr_pos: Optional[int] = None
            for i, s in enumerate(snaps):
                if s.req_index >= inj.req_index_before:
                    arr_pos = i
                    break
            if arr_pos is None:
                continue
            arr_snap = snaps[arr_pos]
            arr_mult = _sub.req_arrival_mult(arr_snap)
            later = [
                snaps[i] for i in range(arr_pos + 1, len(snaps))
                if snaps[i].epoch_full == arr_snap.epoch_full
            ]
            tok = inj.tokens
            carry_tok = tok * len(later)
            arr_u = tok * arr_mult
            carry_u = sum(tok * _sub.req_carry_mult(s) for s in later)
            tot_u = arr_u + carry_u

            targets = [to_group, by_kind[inj.kind]] if inj.is_to_own else [other_group]
            for g in targets:
                g["injections"] += 1
                g["arrival_tokens"] += tok
                g["carry_tokens"] += carry_tok
                g["arrival_units"] += arr_u
                g["carry_units"] += carry_u
                g["total_units"] += tot_u
                if inj.is_repeat_in_epoch:
                    g["repeat_injections"] += 1
                    g["repeat_arrival_tokens"] += tok
                    g["repeat_carry_tokens"] += carry_tok
                    g["repeat_total_units"] += tot_u
                else:
                    g["unique_injections"] += 1
                if inj.acted_on:
                    g["acted_on_count"] += 1
                else:
                    g["never_acted_on_count"] += 1
                    g["never_acted_on_units"] += tot_u

    _finalize_inj_group(to_group, main_bill_units)
    _finalize_inj_group(other_group, main_bill_units)
    for g in by_kind.values():
        _finalize_inj_group(g, main_bill_units)

    return {
        "ui_only_system_messages": ui_only,
        "token_optimizer_own": to_group,
        "other_hooks_and_reminders": other_group,
        "by_kind": by_kind,
    }


def _empty_large_bucket() -> dict[str, Any]:
    return {
        "calls": 0,
        "arrival_tokens": 0,
        "carry_tokens": 0,
        "carry_units": 0.0,
        "total_units": 0.0,
        "pct_of_bill": 0.0,
        "never_referenced_calls": 0,
        "net_archive_pointer_ceiling_units": 0.0,
        "stale_tail_carry_units": 0.0,
    }


def _build_section_3(
    main_sessions: Sequence[_sub.ParsedHuntSession],
    main_bill_units: float,
) -> dict[str, Any]:
    """Section 3: Large tool results (> 2k tokens) carried long after last use."""
    all_calls = 0
    all_arr_tok = 0
    all_carry_tok = 0
    all_carry_u = 0.0
    all_total_u = 0.0
    turns_list: list[int] = []

    nr_calls = 0
    nr_arr_tok = 0
    nr_carry_tok = 0
    nr_gross_carry_u = 0.0
    nr_net_ceiling_u = 0.0

    ref_calls = 0
    stale_after_list: list[int] = []
    stale_tail_u = 0.0

    by_tool: dict[str, dict[str, Any]] = {}
    by_size = {name: _empty_large_bucket() for name, _, _ in _parts.LARGE_SIZE_BANDS}
    by_carry = {name: _empty_large_bucket() for name, _, _ in _parts.CARRY_DURATION_BANDS}

    for ps in main_sessions:
        for lr in ps.obs.large_results:
            tok = lr.tokens
            turns = lr.turns_carried
            carry_tok = tok * turns
            arr_u = tok * lr.arrival_mult
            carry_u = sum(tok * m for m in lr.carry_mults)
            tot_u = arr_u + carry_u

            all_calls += 1
            all_arr_tok += tok
            all_carry_tok += carry_tok
            all_carry_u += carry_u
            all_total_u += tot_u
            turns_list.append(turns)

            is_never_ref = lr.last_ref_offset is None
            net_ptr_u = 0.0
            tail_u = 0.0

            if is_never_ref:
                nr_calls += 1
                nr_arr_tok += tok
                nr_carry_tok += carry_tok
                nr_gross_carry_u += carry_u
                savable_tok = max(0, tok - _parts.POINTER_OVERHEAD_TOKENS)
                net_ptr_u = savable_tok * (lr.arrival_mult + sum(lr.carry_mults))
                nr_net_ceiling_u += net_ptr_u
            else:
                ref_calls += 1
                # last_ref_offset is 0 for arrival turn, 1 for first carried turn, etc.
                # Turns strictly after last_ref_offset are stale tail turns.
                stale_start_idx = max(0, lr.last_ref_offset)
                stale_mults = lr.carry_mults[stale_start_idx:]
                stale_after_list.append(len(stale_mults))
                tail_u = sum(tok * m for m in stale_mults)
                stale_tail_u += tail_u

            tb = by_tool.setdefault(lr.tool, _empty_large_bucket())
            sb = by_size[_parts.size_band_for_tokens(tok)]
            cb = by_carry[_parts.carry_band_for_turns(turns)]
            for grp in (tb, sb, cb):
                grp["calls"] += 1
                grp["arrival_tokens"] += tok
                grp["carry_tokens"] += carry_tok
                grp["carry_units"] += carry_u
                grp["total_units"] += tot_u
                if is_never_ref:
                    grp["never_referenced_calls"] += 1
                    grp["net_archive_pointer_ceiling_units"] += net_ptr_u
                else:
                    grp["stale_tail_carry_units"] += tail_u

    for collection in (by_tool, by_size, by_carry):
        for grp in collection.values():
            grp["carry_units"] = round(grp["carry_units"], 2)
            grp["total_units"] = round(grp["total_units"], 2)
            grp["pct_of_bill"] = _parts.pct(grp["total_units"], main_bill_units)
            grp["net_archive_pointer_ceiling_units"] = round(grp["net_archive_pointer_ceiling_units"], 2)
            grp["stale_tail_carry_units"] = round(grp["stale_tail_carry_units"], 2)

    return {
        "min_tokens_threshold": _parts.LARGE_RESULT_MIN_TOKENS,
        "pointer_overhead_tokens": _parts.POINTER_OVERHEAD_TOKENS,
        "large_results_total": {
            "calls": all_calls,
            "arrival_tokens": all_arr_tok,
            "carry_tokens": all_carry_tok,
            "carry_units": round(all_carry_u, 2),
            "total_units": round(all_total_u, 2),
            "pct_of_bill": _parts.pct(all_total_u, main_bill_units),
            "median_turns_carried": round(statistics.median(turns_list), 2) if turns_list else 0.0,
            "mean_turns_carried": round(sum(turns_list) / len(turns_list), 2) if turns_list else 0.0,
            "max_turns_carried": max(turns_list) if turns_list else 0,
        },
        "never_referenced": {
            "calls": nr_calls,
            "arrival_tokens": nr_arr_tok,
            "carry_tokens": nr_carry_tok,
            "gross_carry_units": round(nr_gross_carry_u, 2),
            "net_archive_pointer_ceiling_units": round(nr_net_ceiling_u, 2),
            "net_pct_of_bill": _parts.pct(nr_net_ceiling_u, main_bill_units),
        },
        "referenced_stale_tail": {
            "calls": ref_calls,
            "median_turns_after_last_use": round(statistics.median(stale_after_list), 2) if stale_after_list else 0.0,
            "mean_turns_after_last_use": round(sum(stale_after_list) / len(stale_after_list), 2) if stale_after_list else 0.0,
            "stale_tail_carry_units": round(stale_tail_u, 2),
            "stale_tail_pct_of_bill": _parts.pct(stale_tail_u, main_bill_units),
        },
        "by_tool": {k: by_tool[k] for k in sorted(by_tool, key=lambda t: (-by_tool[t]["total_units"], t))},
        "by_size_band": by_size,
        "by_carry_band": by_carry,
        "existing_tool_archive_coverage": {
            "mcp_tools": "replaced_with_expand_pointer",
            "grep_glob": "replaced_with_expand_pointer",
            "bash_patterns": "partial_lossless_shrink_and_optin_policy",
            "read_large_noncode": "replaced_over_40kb_noncode",
            "other_large_results": "silent_durability_archive_only",
        },
    }


def _build_lever_ranking(
    s2: dict[str, Any],
    s3: dict[str, Any],
    s4: dict[str, Any],
    s5: dict[str, Any],
    combined_bill_units: float,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    raw_levers = [
        {
            "lever_id": "task_boundary_clean_restart",
            "section": "section_5",
            "gross_units": round(s5["avoided_carry_units"] + s5["avoided_cold_rewrite_units"], 2),
            "net_zero_loss_units": round(s5["zero_loss_net_units"], 2),
            "has_existing_product_hook": True,
            "zero_loss_proof": "post_idle_or_switch_checkpoint",
        },
        {
            "lever_id": "large_tool_result_archive_pointer",
            "section": "section_3",
            "gross_units": round(s3["never_referenced"]["gross_carry_units"], 2),
            "net_zero_loss_units": round(s3["never_referenced"]["net_archive_pointer_ceiling_units"], 2),
            "has_existing_product_hook": True,
            "zero_loss_proof": "archive_expand_pointer_never_ref",
        },
        {
            "lever_id": "large_tool_result_stale_tail_eviction",
            "section": "section_3",
            "gross_units": round(s3["referenced_stale_tail"]["stale_tail_carry_units"], 2),
            "net_zero_loss_units": round(s3["referenced_stale_tail"]["stale_tail_carry_units"], 2),
            "has_existing_product_hook": False,
            "zero_loss_proof": "host_context_management_post_use",
        },
        {
            "lever_id": "subagent_ttl_5m",
            "section": "section_4",
            "gross_units": round(s4["ttl_5m_vs_1h"]["session_gap_all_5m_gross_units"], 2),
            "net_zero_loss_units": round(max(0.0, s4["ttl_5m_vs_1h"]["session_gap_all_5m_net_units"]), 2),
            "has_existing_product_hook": True,
            "zero_loss_proof": "ttl_5m_no_lost_hits",
        },
        {
            "lever_id": "subagent_prompt_prefix_reorder",
            "section": "section_4",
            "gross_units": round(s4["prompt_ordering_prefix_sharing"]["reorder_savable_units"], 2),
            "net_zero_loss_units": round(s4["prompt_ordering_prefix_sharing"]["reorder_savable_units"], 2),
            "has_existing_product_hook": False,
            "zero_loss_proof": "static_before_variable_prefix_reorder",
        },
        {
            "lever_id": "to_hook_injection_dedup",
            "section": "section_2",
            "gross_units": round(s2["token_optimizer_own"]["repeat_total_units"], 2),
            "net_zero_loss_units": round(s2["token_optimizer_own"]["repeat_total_units"], 2),
            "has_existing_product_hook": True,
            "zero_loss_proof": "exact_epoch_dedup",
        },
        {
            "lever_id": "to_unacted_nudge_suppression",
            "section": "section_2",
            "gross_units": round(s2["token_optimizer_own"]["never_acted_on_units"], 2),
            "net_zero_loss_units": round(s2["token_optimizer_own"]["never_acted_on_units"], 2),
            "has_existing_product_hook": True,
            "zero_loss_proof": "never_acted_nudge_suppression",
        },
    ]
    raw_levers.sort(key=lambda r: (-r["net_zero_loss_units"], r["lever_id"]))
    ranked: list[dict[str, Any]] = []
    for idx, row in enumerate(raw_levers, 1):
        item = dict(row)
        item["rank"] = idx
        item["pct_of_bill"] = _parts.pct(item["net_zero_loss_units"], combined_bill_units)
        ranked.append(item)

    hook_ceiling = sum(r["net_zero_loss_units"] for r in ranked if r["has_existing_product_hook"])
    total_ceiling = sum(r["net_zero_loss_units"] for r in ranked)
    top_hook = next((r["lever_id"] for r in ranked if r["has_existing_product_hook"]), "task_boundary_clean_restart")
    target_3pct = round(combined_bill_units * 0.03, 2)
    ceiling = {
        "target_3pct_units": target_3pct,
        "hook_addressable_ceiling_units": round(hook_ceiling, 2),
        "hook_addressable_ceiling_pct_of_bill": _parts.pct(hook_ceiling, combined_bill_units),
        "total_theoretical_ceiling_units": round(total_ceiling, 2),
        "total_theoretical_ceiling_pct_of_bill": _parts.pct(total_ceiling, combined_bill_units),
        "top_existing_hook_lever": top_hook,
        "meets_3pct_target": hook_ceiling >= target_3pct and target_3pct > 0,
    }
    return ranked, ceiling


def analyze_savings_hunt(
    main_dir: Path,
    subagents_dir: Optional[Path] = None,
) -> tuple[dict[str, Any], list[Path]]:
    main_sessions, sub_sessions, all_paths = _parse_folder_sessions(main_dir, subagents_dir)

    rt_counts: Counter = Counter()
    for ps in list(main_sessions) + list(sub_sessions):
        rt_counts[ps.runtime] += 1

    main_bill = sum(ps.ref_units for ps in main_sessions)
    sub_bill = sum(ps.ref_units for ps in sub_sessions)
    combined_bill = main_bill + sub_bill

    s1, main_cr = _build_section_1(main_sessions, main_bill)
    s2 = _build_section_2(main_sessions, main_bill)
    s3 = _build_section_3(main_sessions, main_bill)
    s4 = _sub.analyze_subagent_economics(sub_sessions, combined_bill)
    s5 = _sub.analyze_task_boundaries(main_sessions, main_bill)
    ranked, ceiling = _build_lever_ranking(s2, s3, s4, s5, combined_bill)

    report: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "aggregates_only": True,
        "estimator": "estimate_tokens_3.3_ascii_1.0_cjk",
        "corpus": {
            "main_sessions": len(main_sessions),
            "subagent_sessions": len(sub_sessions),
            "sessions_by_runtime": {k: rt_counts[k] for k in sorted(rt_counts)},
            "main_requests_with_usage": sum(len(ps.usage_snaps) for ps in main_sessions),
            "subagent_requests_with_usage": sum(len(ps.usage_snaps) for ps in sub_sessions),
            "main_reference_bill_units": round(main_bill, 2),
            "subagent_reference_bill_units": round(sub_bill, 2),
            "combined_reference_bill_units": round(combined_bill, 2),
            "main_cache_read_tokens": main_cr,
            "main_cache_read_units": round(main_cr * _parts.MULT_READ, 2),
            "main_cache_read_pct_of_bill": _parts.pct(main_cr * _parts.MULT_READ, main_bill),
            "full_compactions": sum(ps.full_compactions for ps in main_sessions),
            "partial_evictions": sum(ps.partial_evictions for ps in main_sessions),
        },
        "section_1_unknown_decomposition": s1,
        "section_2_to_own_footprint": s2,
        "section_3_large_tool_results": s3,
        "section_4_subagent_economics": s4,
        "section_5_task_boundaries": s5,
        "lever_ranking": ranked,
        "oracle_ceiling": ceiling,
        "privacy_self_check": "passed",
    }
    return report, all_paths


def format_report(report: dict[str, Any]) -> str:
    """Render privacy-safe human-readable summary with zero path separators."""
    c = report["corpus"]
    s1 = report["section_1_unknown_decomposition"]
    s2 = report["section_2_to_own_footprint"]
    s3 = report["section_3_large_tool_results"]
    s4 = report["section_4_subagent_economics"]
    s5 = report["section_5_task_boundaries"]
    oc = report["oracle_ceiling"]
    ur = s1["unknown_reduction_summary"]
    to_own = s2["token_optimizer_own"]
    nr = s3["never_referenced"]
    st = s3["referenced_stale_tail"]
    t4 = s4["ttl_5m_vs_1h"]
    cs4 = s4["cross_spawn_prefix_reuse"]
    po4 = s4["prompt_ordering_prefix_sharing"]

    lines = [
        "Savings Hunt Oracle (aggregates only)",
        f"Corpus: main={c['main_sessions']}, subagents={c['subagent_sessions']}, "
        f"runtimes={c['sessions_by_runtime']}, main_reqs={c['main_requests_with_usage']}, "
        f"sub_reqs={c['subagent_requests_with_usage']}",
        f"Reference bill units: main={c['main_reference_bill_units']:.2f}, "
        f"subagent={c['subagent_reference_bill_units']:.2f}, "
        f"combined={c['combined_reference_bill_units']:.2f}",
        "",
        "1. UNKNOWN Decomposition (carried cache_read, reconciled)",
        f"  Legacy 5-bucket unknown: {ur['legacy_unknown_tokens']} tok "
        f"({ur['legacy_unknown_pct_of_cache_read']:.2f}% of cr, {ur['legacy_unknown_pct_of_bill']:.2f}% of bill)",
        f"  Newly named parts:       {ur['newly_named_tokens']} tok "
        f"({ur['newly_named_pct_of_cache_read']:.2f}% of cr, {ur['newly_named_pct_of_bill']:.2f}% of bill)",
        f"  Remaining other:         {ur['remaining_other_tokens']} tok "
        f"({ur['remaining_other_pct_of_cache_read']:.2f}% of cr, {ur['remaining_other_pct_of_bill']:.2f}% of bill)",
    ]
    for k in _parts.ALL_COMPONENT_BUCKETS:
        row = s1["components"][k]
        lines.append(
            f"    {k:28} tok={row['reconciled_tokens']:12} "
            f"units={row['carry_units']:12.2f} "
            f"cr={row['pct_of_cache_read']:5.2f}% bill={row['pct_of_bill']:5.2f}%"
        )
    lines.extend([
        "",
        "2. Token Optimizer Own Context Footprint",
        f"  TO injections={to_own['injections']} (unique={to_own['unique_injections']}, "
        f"repeats={to_own['repeat_injections']}), total_units={to_own['total_units']:.2f} "
        f"({to_own['pct_of_bill']:.2f}% of bill), ui_only_msgs={s2['ui_only_system_messages']}",
        f"  Repeat waste: units={to_own['repeat_total_units']:.2f} ({to_own['repeat_pct_of_bill']:.2f}% of bill)",
        f"  Never acted on: count={to_own['never_acted_on_count']} ({to_own['never_acted_on_rate_pct']:.2f}%), "
        f"units={to_own['never_acted_on_units']:.2f} ({to_own['never_acted_on_pct_of_bill']:.2f}% of bill)",
        "",
        "3. Large Tool Results (over 2k tokens)",
        f"  Total calls={s3['large_results_total']['calls']}, "
        f"median_turns={s3['large_results_total']['median_turns_carried']}, "
        f"total_units={s3['large_results_total']['total_units']:.2f} "
        f"({s3['large_results_total']['pct_of_bill']:.2f}% of bill)",
        f"  Never referenced: calls={nr['calls']}, "
        f"net_archive_pointer_ceiling={nr['net_archive_pointer_ceiling_units']:.2f} "
        f"({nr['net_pct_of_bill']:.2f}% of bill)",
        f"  Referenced stale tail: calls={st['calls']}, "
        f"median_turns_after_use={st['median_turns_after_last_use']}, "
        f"stale_units={st['stale_tail_carry_units']:.2f} ({st['stale_tail_pct_of_bill']:.2f}% of bill)",
        "",
        "4. Subagent Cache Economics",
        f"  Subagents={s4['subagent_sessions']}, reqs={s4['subagent_requests']}, "
        f"bill_units={s4['subagent_bill_units']:.2f} ({s4['pct_of_combined_bill']:.2f}% of combined)",
        f"  5m vs 1h: w1h={t4['write_1h_tokens']}, w5m={t4['write_5m_tokens']}, "
        f"sess_all_5m_net={t4['session_gap_all_5m_net_units']:.2f} "
        f"({t4['session_gap_all_5m_pct_of_combined_bill']:.2f}% combined)",
        f"  Cross-spawn reuse: warm={cs4['spawns_starting_warm']}, cold={cs4['spawns_starting_cold']}, "
        f"cold_within_1h={cs4['cold_spawns_within_1h_of_sibling']}, "
        f"miss_units={cs4['cold_spawn_prefix_miss_units_within_1h']:.2f}",
        f"  Prompt ordering: var_before_static_clusters={po4['clusters_with_variable_before_static']}, "
        f"reorder_units={po4['reorder_savable_units']:.2f} ({po4['reorder_pct_of_combined_bill']:.2f}% combined)",
        "",
        "5. History After Task Boundaries",
        f"  Boundaries={s5['all_detected_boundaries']} (zero_loss={s5['zero_loss_clean_boundaries']}, "
        f"backref={s5['boundaries_with_backref']}), "
        f"zero_loss_net={s5['zero_loss_net_units']:.2f} ({s5['zero_loss_pct_of_bill']:.2f}% of bill)",
        "",
        "6. Zero-Quality-Loss Lever Ranking",
    ])
    for row in report["lever_ranking"]:
        lines.append(
            f"  #{row['rank']} {row['lever_id']:38} net={row['net_zero_loss_units']:12.2f} "
            f"({row['pct_of_bill']:5.2f}% of bill) hook={row['has_existing_product_hook']}"
        )
    lines.extend([
        "",
        f"Oracle ceiling: hook_addressable={oc['hook_addressable_ceiling_units']:.2f} "
        f"({oc['hook_addressable_ceiling_pct_of_bill']:.2f}%), "
        f"total={oc['total_theoretical_ceiling_units']:.2f} "
        f"({oc['total_theoretical_ceiling_pct_of_bill']:.2f}%), "
        f"top_hook={oc['top_existing_hook_lever']}",
        f"Privacy self-check: {report['privacy_self_check']}",
    ])
    return "\n".join(lines) + "\n"


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Privacy-safe savings hunt oracle (aggregates only).")
    parser.add_argument("folder", type=Path, help="Approved exported main-session transcript directory.")
    parser.add_argument("--subagents", type=Path, default=None, help="Optional approved subagent transcript directory.")
    parser.add_argument("--aggregates-only", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    try:
        report, paths = analyze_savings_hunt(args.folder, subagents_dir=args.subagents)
        rendered = (json.dumps(report, indent=2, sort_keys=True) + "\n") if args.json else format_report(report)
        _fmt.privacy_self_check(
            rendered,
            report,
            paths,
            allowed_strings=ALLOWED_REPORT_STRINGS,
            check_short=True,
        )
    except _fmt.PrivacyCheckError:
        sys.stderr.write("oracle-savings-hunt: privacy_self_check_failed\n")
        return 4
    except Exception:
        sys.stderr.write("oracle-savings-hunt: evaluation_failed\n")
        return 2

    sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
