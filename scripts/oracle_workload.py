#!/usr/bin/env python3
"""Measure the workload savings oracle from privacy-safe aggregates of exported transcripts.

Reuses scripts/bench_replay.py for JSONL discovery, Claude/Codex block parsing,
result rendering, and calibrated token estimation. Emits aggregates only
(numbers, command-family names, file extensions, safe model labels) and runs
a privacy self-check before printing.
"""

from __future__ import annotations

import argparse
from collections import Counter
import json
import math
from pathlib import Path
import statistics
import sys
from typing import Any, Optional

_SCRIPTS_DIR = Path(__file__).resolve().parent

try:
    from scripts import bench_replay as _replay
    from scripts import oracle_workload_billing as _billing
    from scripts import oracle_workload_format as _fmt
    from scripts import oracle_workload_parse as _parse
    from scripts import oracle_workload_session as _sess
except ImportError:
    if str(_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPTS_DIR))
    import bench_replay as _replay
    import oracle_workload_billing as _billing
    import oracle_workload_format as _fmt
    import oracle_workload_parse as _parse
    import oracle_workload_session as _sess

# Re-exported for direct callers and tests
extract_bash_family = _parse.extract_bash_family
encode_adjacent_runs = _parse.encode_adjacent_runs
decode_adjacent_runs = _parse.decode_adjacent_runs
PrivacyCheckError = _fmt.PrivacyCheckError
privacy_self_check = _fmt.privacy_self_check
format_report = _fmt.format_report
MAX_INPUT_SUBSTRING_LEN = _fmt.MAX_INPUT_SUBSTRING_LEN
_apply_edit_invalidation = _sess.apply_edit_invalidation

LARGE_READ_CHARS = _sess.LARGE_READ_CHARS
NARROW_WINDOW_CALLS = _sess.NARROW_WINDOW_CALLS
MIN_FULL_READ_LINES = _sess.MIN_FULL_READ_LINES
SMALL_EDIT_MAX_FRACTION = _sess.SMALL_EDIT_MAX_FRACTION
POST_COMPACT_WINDOW_CALLS = _sess.POST_COMPACT_WINDOW_CALLS
TARGET_SAVINGS_PCT = 25.0

SIZE_BUCKETS = (
    ("0_to_1k_chars", 0, 1000),
    ("1k_to_4k_chars", 1000, 4000),
    ("4k_to_16k_chars", 4000, 16000),
    ("16k_to_64k_chars", 16000, 64000),
    ("64k_plus_chars", 64000, None),
)


def _pct(part: float, whole: float) -> float:
    return round((part * 100.0 / whole), 2) if whole > 0 else 0.0


def _bucket_name(chars: int) -> str:
    for name, lo, hi in SIZE_BUCKETS:
        if chars >= lo and (hi is None or chars < hi):
            return name
    return SIZE_BUCKETS[-1][0]


def analyze_folder(folder: Path) -> tuple[dict[str, Any], list[Path]]:
    """Analyze every exported JSONL transcript under folder and return (report, paths)."""
    paths = list(_replay.exports(folder))
    if not paths:
        raise ValueError("no transcripts")

    agg: Counter = Counter()
    runtime_counts: Counter = Counter()
    by_tool_calls: Counter = Counter()
    by_tool_tokens: Counter = Counter()
    by_bash_calls: Counter = Counter()
    by_bash_tokens: Counter = Counter()
    by_ext_calls: Counter = Counter()
    by_ext_tokens: Counter = Counter()
    bucket_calls: Counter = Counter()
    bucket_tokens: Counter = Counter()
    fail_calls: Counter = Counter()
    fail_tokens: Counter = Counter()
    any_cache_read = False
    any_cache_write = False
    l5_recon_ok = True
    first_turn_contexts: list[int] = []
    prefix_per_session: list[int] = []
    rw_prefix_num = 0
    rw_prefix_den = 0
    all_sessions_reqs: list[list[_billing.RequestRecord]] = []

    pv_keys = (
        "lever_3_proven_reuse", "lever_5_reversible_grouping",
        "lever_2_read_planning", "lever_4_compaction_rereads",
        "proven_3_5_union", "combined_2_3_5_union", "combined_2_3_4_5_union",
    )
    pv_acc: dict[str, dict[str, float]] = {
        k: {"removed": 0, "hit_tok": 0, "arr_u": 0.0, "later_u": 0.0, "rebuilds": 0}
        for k in pv_keys
    }
    survival_hits_list: list[int] = []
    stopped_full = 0
    stopped_partial = 0
    exp_calls, exp_tokens, exp_units = 0, 0, 0.0

    for path in paths:
        sess = _sess.parse_session(path, edit_invalidator=_apply_edit_invalidation)
        agg["orphan_calls"] += sess.counts["orphan_calls"]
        agg["orphan_results"] += sess.counts["orphan_results"]
        if not sess.calls and sess.counts["api_requests"] == 0:
            agg["empty_files"] += 1
            continue

        agg["sessions"] += 1
        runtime_counts[sess.runtime or "unknown"] += 1
        all_sessions_reqs.append(sess.requests)
        fail_calls.update(sess.failure_calls)
        fail_tokens.update(sess.failure_tokens)

        for k in (
            "api_requests", "compactions", "full_compactions", "partial_evictions",
            "btype_full_compaction", "btype_microcompact",
            "btype_client_cut_tool_uses", "btype_context_edit_clear_tool_uses",
            "post_compact_rereads", "post_compact_reread_tokens",
            "rereads_after_full_compaction", "reread_tokens_after_full_compaction",
            "rereads_after_partial_eviction", "reread_tokens_after_partial_eviction",
            "post_compaction_total_calls",
            "l3_exact_calls", "l3_exact_tokens", "l3_partial_calls", "l3_partial_tokens",
            "l3_search_calls", "l3_search_tokens",
            "l3_same_batch_calls", "l3_same_batch_tokens",
            "l3_blk_edit_calls", "l3_blk_edit_tokens", "l3_blk_compact_calls", "l3_blk_compact_tokens",
            "l3_blk_both_calls", "l3_blk_both_tokens",
            "cand_read_calls", "cand_read_tokens", "mapped_read_calls", "mapped_read_tokens",
            "unmapped_read_calls", "unmapped_read_tokens",
            "search_numbered_calls", "search_numbered_lines",
            "later_injection_tokens",
        ):
            agg[k] += sess.counts[k]

        if sess.counts["full_compactions"] > 0:
            agg["sessions_with_compaction"] += 1
        if sess.counts["requests_with_usage"] > 0:
            agg["sessions_with_usage"] += 1
            agg["requests_with_usage"] += sess.counts["requests_with_usage"]
            agg["usage_input"] += sess.counts["usage_input"]
            agg["usage_fresh_input"] += sess.counts["usage_fresh_input"]
            agg["usage_output"] += sess.counts["usage_output"]
            if sess.has_cache_read_field:
                any_cache_read = True
                agg["usage_cache_read"] += sess.counts["usage_cache_read"]
            if sess.has_cache_write_field:
                any_cache_write = True
                agg["usage_cache_write"] += sess.counts["usage_cache_write"]
                agg["usage_cache_write_5m"] += sess.counts["usage_cache_write_5m"]
                agg["usage_cache_write_1h"] += sess.counts["usage_cache_write_1h"]
        if sess.first_turn_context_tokens is not None:
            first_turn_contexts.append(sess.first_turn_context_tokens)
        if sess.has_prefix_metadata:
            prefix_per_session.append(sess.counts["prefix_tokens"])
            for req in sess.requests:
                if req.prefix_tokens > 0:
                    rw_prefix_num += req.prefix_tokens
                    rw_prefix_den += 1

        l2_counts, l2_pool, l2_avoid, l2_spans = _sess.compute_lever_2(sess.calls)
        agg.update(l2_counts)
        agg["l2_comb_calls"] += len(l2_pool)
        agg["l2_comb_pool"] += sum(l2_pool.values())
        agg["l2_comb_avoid"] += sum(l2_avoid.values())

        for c in sess.calls:
            agg["total_calls"] += 1
            agg["total_tokens"] += c.tokens
            agg["total_chars"] += c.chars
            if c.error:
                agg["error_calls"] += 1
                agg["error_tokens"] += c.tokens
            by_tool_calls[c.safe_tool] += 1
            by_tool_tokens[c.safe_tool] += c.tokens
            if c.bash_family is not None:
                by_bash_calls[c.bash_family] += 1
                by_bash_tokens[c.bash_family] += c.tokens
            if c.reads:
                seen_exts: set[str] = set()
                for ri in c.reads:
                    if ri.ext not in seen_exts:
                        by_ext_calls[ri.ext] += 1
                        seen_exts.add(ri.ext)
                    if len(c.reads) == 1:
                        by_ext_tokens[ri.ext] += c.tokens
                    else:
                        by_ext_tokens[ri.ext] += _sess.span_saved_tokens(c.base_text, ri.line_spans, c.tokens)
            bname = _bucket_name(c.chars)
            bucket_calls[bname] += 1
            bucket_tokens[bname] += c.tokens
            if c.chars >= LARGE_READ_CHARS:
                agg["over_4k_all_calls"] += 1
                agg["over_4k_all_tokens"] += c.tokens
                if c.bash_family is not None:
                    agg["over_4k_bash_calls"] += 1
                    agg["over_4k_bash_tokens"] += c.tokens

            l5_save = 0
            if c.search_info and c.search_info.is_search:
                agg["l5_search_calls"] += 1
                agg["l5_search_tokens"] += c.tokens
                l5_recon_ok = l5_recon_ok and c.search_info.reconstruction_ok
                if c.search_info.has_repeated_prefix:
                    agg["l5_rep_calls"] += 1
                    agg["l5_rep_tokens"] += c.tokens
                    l5_save = c.search_info.reversible_savings_tokens
                    agg["l5_savings"] += l5_save

            l2_av = l2_avoid.get(c.index, 0)
            l3_re = c.l3_tokens
            l4_all_spans = [sp for ri in c.reads for sp in ri.line_spans] if c.is_l4_reread else []
            span_attr = _billing.compute_call_span_attribution(
                c.raw, c.tokens,
                base_text=c.base_text,
                l3_spans=c.l3_spans,
                l2_spans=l2_spans.get(c.index, []),
                l2_fallback_avoid=0 if l2_spans.get(c.index) else l2_av,
                l4_spans=l4_all_spans,
                is_l4_reread=c.is_l4_reread,
                search_info=c.search_info,
                l2_standalone=l2_av,
                l3_standalone=l3_re,
                l5_standalone=l5_save,
            )
            agg["su_l3_owned"] += span_attr.l3_owned
            agg["su_l5_owned"] += span_attr.l5_owned
            agg["su_l2_owned"] += span_attr.l2_owned
            agg["su_l4_owned"] += span_attr.l4_owned
            agg["su_proven_3_5"] += span_attr.proven_3_5
            agg["ceiling_2_3_5"] += span_attr.combined_2_3_5
            agg["ceiling_2_3_4_5"] += span_attr.combined_2_3_4_5
            agg["su_overlap_elim"] += span_attr.naive_overlap_eliminated

            if c.arrival_req_idx is not None and c.arrival_req_idx < len(sess.requests):
                if sess.requests[c.arrival_req_idx].epoch_any == c.epoch_any:
                    _, _, call_hits, _ = _billing.score_call_persistence(1, c.arrival_req_idx, c.epoch_any, sess.requests)
                    survival_hits_list.append(call_hits)
                    bkind = sess.epoch_boundary_kind.get(c.epoch_any)
                    if bkind == "full_compaction":
                        stopped_full += 1
                    elif bkind == "partial_eviction":
                        stopped_partial += 1

            if c.is_expand_debit and not c.error:
                exp_calls += 1
                exp_tokens += c.tokens
                ea, el, _, _ = _billing.score_call_persistence(c.tokens, c.arrival_req_idx, c.epoch_any, sess.requests)
                exp_units += ea + el

            for lv_name, tok_v in (
                ("lever_3_proven_reuse", l3_re),
                ("lever_5_reversible_grouping", l5_save),
                ("lever_2_read_planning", l2_av),
                ("lever_4_compaction_rereads", c.tokens if c.is_l4_reread else 0),
                ("proven_3_5_union", span_attr.proven_3_5),
                ("combined_2_3_5_union", span_attr.combined_2_3_5),
                ("combined_2_3_4_5_union", span_attr.combined_2_3_4_5),
            ):
                if tok_v <= 0:
                    continue
                arr_u, lat_u, hits, reb = _billing.score_call_persistence(tok_v, c.arrival_req_idx, c.epoch_any, sess.requests)
                slot = pv_acc[lv_name]
                slot["removed"] += tok_v
                slot["hit_tok"] += tok_v * hits
                slot["arr_u"] += arr_u
                slot["later_u"] += lat_u
                slot["rebuilds"] += reb

    if agg["sessions"] == 0:
        raise ValueError("no calls")

    billing_report = _billing.aggregate_billing(all_sessions_reqs)
    ctx_attr_report = _billing.aggregate_context_attribution(all_sessions_reqs)
    ref_bill_total = billing_report["reference_units"]["total"]

    pv_by_lever: dict[str, Any] = {}
    debit_targets = ("lever_3_proven_reuse", "proven_3_5_union", "combined_2_3_5_union", "combined_2_3_4_5_union")
    for lv_name in pv_keys:
        slot = pv_acc[lv_name]
        rem, hit_tok = int(slot["removed"]), int(slot["hit_tok"])
        gross = round(slot["arr_u"] + slot["later_u"], 2)
        deb = round(exp_units, 2) if (rem > 0 and lv_name in debit_targets) else 0.0
        net = round(gross - deb, 2)
        pv_by_lever[lv_name] = {
            "removed_tokens": rem,
            "later_cache_hit_tokens": hit_tok,
            "arrival_units": round(slot["arr_u"], 2),
            "later_hit_units": round(slot["later_u"], 2),
            "rebuild_hit_turns": int(slot["rebuilds"]),
            "gross_persistence_units": gross,
            "debit_units": deb,
            "net_persistence_units": net,
            "mean_survival_hits": round(hit_tok / rem, 2) if rem > 0 else 0.0,
            "pct_of_reference_bill": _pct(net, ref_bill_total),
        }

    tot_tok = agg["total_tokens"]
    bash_tok = by_tool_tokens.get("Bash", 0)
    l3_re_calls = agg["l3_exact_calls"] + agg["l3_partial_calls"]
    l3_re_tok = agg["l3_exact_tokens"] + agg["l3_partial_tokens"]
    l3_blk_calls = agg["l3_blk_edit_calls"] + agg["l3_blk_compact_calls"] + agg["l3_blk_both_calls"]
    l3_blk_tok = agg["l3_blk_edit_tokens"] + agg["l3_blk_compact_tokens"] + agg["l3_blk_both_tokens"]
    target_tokens = math.ceil(tot_tok * (TARGET_SAVINGS_PCT / 100.0))
    not_in = "not in transcript"

    report: dict[str, Any] = {
        "schema_version": 2,
        "denominator": "total_tool_result_tokens",
        "token_estimator": "estimate_tokens_3.3_ascii_1.0_cjk",
        "thresholds": {
            "large_read_chars": LARGE_READ_CHARS,
            "narrow_window_calls": NARROW_WINDOW_CALLS,
            "min_full_read_lines": MIN_FULL_READ_LINES,
            "small_edit_max_fraction": SMALL_EDIT_MAX_FRACTION,
            "post_compact_window_calls": POST_COMPACT_WINDOW_CALLS,
        },
        "corpus": {
            "sessions": agg["sessions"],
            "sessions_by_runtime": dict(sorted(runtime_counts.items())),
            "empty_files": agg["empty_files"],
            "skipped_unpaired": {"calls": agg["orphan_calls"], "results": agg["orphan_results"]},
        },
        "totals": {
            "total_calls": agg["total_calls"],
            "error_calls": agg["error_calls"],
            "total_tool_result_tokens": tot_tok,
            "total_tool_result_chars": agg["total_chars"],
            "error_tokens": agg["error_tokens"],
            "by_tool": {
                k: {"calls": by_tool_calls[k], "tokens": by_tool_tokens[k], "pct_of_total": _pct(by_tool_tokens[k], tot_tok)}
                for k, _ in sorted(by_tool_tokens.items(), key=lambda kv: (-kv[1], kv[0]))
            },
            "by_bash_family": {
                k: {
                    "calls": by_bash_calls[k], "tokens": by_bash_tokens[k],
                    "pct_of_bash": _pct(by_bash_tokens[k], bash_tok),
                    "pct_of_total": _pct(by_bash_tokens[k], tot_tok),
                }
                for k, _ in sorted(by_bash_tokens.items(), key=lambda kv: (-kv[1], kv[0]))
            },
            "by_read_extension": {
                k: {"calls": by_ext_calls[k], "tokens": by_ext_tokens[k], "pct_of_total": _pct(by_ext_tokens[k], tot_tok)}
                for k, _ in sorted(by_ext_tokens.items(), key=lambda kv: (-kv[1], kv[0]))
            },
            "size_buckets": {
                name: {"calls": bucket_calls[name], "tokens": bucket_tokens[name], "pct_of_total": _pct(bucket_tokens[name], tot_tok)}
                for name, _, _ in SIZE_BUCKETS
            },
            "over_4k_chars": {
                "all_calls": agg["over_4k_all_calls"],
                "all_tokens": agg["over_4k_all_tokens"],
                "all_pct_of_total": _pct(agg["over_4k_all_tokens"], tot_tok),
                "bash_calls": agg["over_4k_bash_calls"],
                "bash_tokens": agg["over_4k_bash_tokens"],
                "bash_pct_of_bash": _pct(agg["over_4k_bash_tokens"], bash_tok),
                "bash_pct_of_total": _pct(agg["over_4k_bash_tokens"], tot_tok),
            },
        },
        "read_mapping_coverage": {
            "candidate_read_calls": agg["cand_read_calls"],
            "candidate_read_tokens": agg["cand_read_tokens"],
            "mapped_read_calls": agg["mapped_read_calls"],
            "mapped_read_tokens": agg["mapped_read_tokens"],
            "mapped_calls_pct": _pct(agg["mapped_read_calls"], agg["cand_read_calls"]),
            "mapped_tokens_pct": _pct(agg["mapped_read_tokens"], agg["cand_read_tokens"]),
            "unmapped_read_calls": agg["unmapped_read_calls"],
            "unmapped_read_tokens": agg["unmapped_read_tokens"],
            "search_numbered_calls": agg["search_numbered_calls"],
            "search_numbered_lines": agg["search_numbered_lines"],
            "failure_reasons": {
                r: {"calls": fail_calls[r], "tokens": fail_tokens[r]}
                for r in sorted(fail_calls.keys())
            },
        },
        "billing": billing_report,
        "context_attribution": ctx_attr_report,
        "lever_1_lazy_context": {
            "separate_from_tool_denominator": True,
            "api_requests": agg["api_requests"],
            "requests_with_usage": agg["requests_with_usage"],
            "sessions_with_usage": agg["sessions_with_usage"],
            "sessions_with_prefix": len(prefix_per_session),
            "requests_with_prefix_metadata": rw_prefix_den,
            "system_tool_prefix_tokens": round(statistics.median(prefix_per_session)) if prefix_per_session else not_in,
            "system_tool_prefix_total": sum(prefix_per_session) if prefix_per_session else not_in,
            "request_weighted_prefix_mean": round(rw_prefix_num / rw_prefix_den, 2) if rw_prefix_den > 0 else not_in,
            "later_injection_tokens_total": agg["later_injection_tokens"],
            "first_turn_context_median": round(statistics.median(first_turn_contexts)) if first_turn_contexts else not_in,
            "input_tokens": agg["usage_input"] if agg["sessions_with_usage"] else not_in,
            "fresh_input_tokens": agg["usage_fresh_input"] if agg["sessions_with_usage"] else not_in,
            "cache_read_tokens": agg["usage_cache_read"] if any_cache_read else not_in,
            "cache_write_tokens": agg["usage_cache_write"] if any_cache_write else not_in,
            "cache_write_5m_tokens": agg["usage_cache_write_5m"] if any_cache_write else not_in,
            "cache_write_1h_tokens": agg["usage_cache_write_1h"] if any_cache_write else not_in,
            "output_tokens": agg["usage_output"] if agg["sessions_with_usage"] else not_in,
        },
        "lever_2_read_planning": {
            "is_heuristic_candidate_pool": True,
            "proven_avoidable_tokens": 0,
            "oversized_followed_narrow_calls": agg["l2_over_calls"],
            "oversized_followed_narrow_tokens": agg["l2_over_tokens"],
            "oversized_excess_tokens": agg["l2_over_excess"],
            "full_read_small_edit_calls": agg["l2_edit_calls"],
            "full_read_small_edit_tokens": agg["l2_edit_tokens"],
            "full_read_unreferenced_tokens": agg["l2_edit_unref"],
            "combined_pool_calls": agg["l2_comb_calls"],
            "combined_pool_tokens": agg["l2_comb_pool"],
            "combined_avoidable_tokens": agg["l2_comb_avoid"],
            "combined_pool_pct": _pct(agg["l2_comb_pool"], tot_tok),
            "combined_avoidable_pct": _pct(agg["l2_comb_avoid"], tot_tok),
        },
        "lever_3_proven_reuse": {
            "exact_repeat_calls": agg["l3_exact_calls"],
            "exact_repeat_tokens": agg["l3_exact_tokens"],
            "partial_overlap_calls": agg["l3_partial_calls"],
            "partial_overlap_tokens": agg["l3_partial_tokens"],
            "search_overlap_calls": agg["l3_search_calls"],
            "search_overlap_tokens": agg["l3_search_tokens"],
            "reusable_calls": l3_re_calls,
            "reusable_tokens": l3_re_tok,
            "reusable_pct": _pct(l3_re_tok, tot_tok),
            "same_batch_excluded_calls": agg["l3_same_batch_calls"],
            "same_batch_excluded_tokens": agg["l3_same_batch_tokens"],
            "not_reusable_after_edit_calls": agg["l3_blk_edit_calls"],
            "not_reusable_after_edit_tokens": agg["l3_blk_edit_tokens"],
            "not_reusable_after_compact_calls": agg["l3_blk_compact_calls"],
            "not_reusable_after_compact_tokens": agg["l3_blk_compact_tokens"],
            "not_reusable_after_both_calls": agg["l3_blk_both_calls"],
            "not_reusable_after_both_tokens": agg["l3_blk_both_tokens"],
            "not_reusable_total_calls": l3_blk_calls,
            "not_reusable_total_tokens": l3_blk_tok,
        },
        "lever_4_compaction_rereads": {
            "compaction_count": agg["full_compactions"],
            "full_compaction_count": agg["full_compactions"],
            "partial_eviction_count": agg["partial_evictions"],
            "total_boundary_count": agg["full_compactions"] + agg["partial_evictions"],
            "by_boundary_type": {
                "full_compaction": agg["btype_full_compaction"],
                "microcompact": agg["btype_microcompact"],
                "client_cut_tool_uses": agg["btype_client_cut_tool_uses"],
                "context_edit_clear_tool_uses": agg["btype_context_edit_clear_tool_uses"],
            },
            "sessions_with_compaction": agg["sessions_with_compaction"],
            "post_compaction_total_calls": agg["post_compaction_total_calls"],
            "rereads_within_10_calls": agg["post_compact_rereads"],
            "reread_tokens_within_10_calls": agg["post_compact_reread_tokens"],
            "reread_tokens_pct": _pct(agg["post_compact_reread_tokens"], tot_tok),
            "rereads_after_full_compaction": agg["rereads_after_full_compaction"],
            "reread_tokens_after_full_compaction": agg["reread_tokens_after_full_compaction"],
            "rereads_after_partial_eviction": agg["rereads_after_partial_eviction"],
            "reread_tokens_after_partial_eviction": agg["reread_tokens_after_partial_eviction"],
        },
        "lever_5_reversible_grouping": {
            "search_calls": agg["l5_search_calls"],
            "search_tokens": agg["l5_search_tokens"],
            "repeated_prefix_pool_calls": agg["l5_rep_calls"],
            "repeated_prefix_pool_tokens": agg["l5_rep_tokens"],
            "repeated_prefix_pool_pct": _pct(agg["l5_rep_tokens"], tot_tok),
            "adjacent_run_savings_tokens": agg["l5_savings"],
            "adjacent_run_savings_pct": _pct(agg["l5_savings"], tot_tok),
            "reconstruction_verified": l5_recon_ok,
        },
        "span_union_savings": {
            "owner_order": ["lever_3", "lever_5", "lever_2", "lever_4"],
            "lever_3_owned_tokens": agg["su_l3_owned"],
            "lever_5_owned_tokens": agg["su_l5_owned"],
            "lever_2_owned_tokens": agg["su_l2_owned"],
            "lever_4_owned_tokens": agg["su_l4_owned"],
            "proven_3_5_union_tokens": agg["su_proven_3_5"],
            "combined_2_3_5_union_tokens": agg["ceiling_2_3_5"],
            "combined_2_3_4_5_union_tokens": agg["ceiling_2_3_4_5"],
            "naive_overlap_eliminated_tokens": agg["su_overlap_elim"],
        },
        "persistence_value": {
            "survival_duration": {
                "calls_with_arrival": len(survival_hits_list),
                "mean_later_hits": round(sum(survival_hits_list) / len(survival_hits_list), 2) if survival_hits_list else 0.0,
                "median_later_hits": round(float(statistics.median(survival_hits_list)), 2) if survival_hits_list else 0.0,
                "max_later_hits": max(survival_hits_list) if survival_hits_list else 0,
                "stopped_by_full_compaction": stopped_full,
                "stopped_by_partial_eviction": stopped_partial,
            },
            "debits": {
                "expansion_calls": exp_calls,
                "expansion_tokens": exp_tokens,
                "expansion_units": round(exp_units, 2),
            },
            "by_lever": pv_by_lever,
        },
        "oracle_gate": {
            "target_pct": TARGET_SAVINGS_PCT,
            "target_tokens": target_tokens,
            "proven_3_5_ceiling_tokens": agg["su_proven_3_5"],
            "proven_3_5_ceiling_pct": _pct(agg["su_proven_3_5"], tot_tok),
            "direct_2_3_5_ceiling_tokens": agg["ceiling_2_3_5"],
            "direct_2_3_5_ceiling_pct": _pct(agg["ceiling_2_3_5"], tot_tok),
            "direct_2_3_4_5_ceiling_tokens": agg["ceiling_2_3_4_5"],
            "direct_2_3_4_5_ceiling_pct": _pct(agg["ceiling_2_3_4_5"], tot_tok),
            "supports_25pct_direct_2_3_5": tot_tok > 0 and agg["ceiling_2_3_5"] >= target_tokens,
            "supports_25pct_with_lever_4": tot_tok > 0 and agg["ceiling_2_3_4_5"] >= target_tokens,
        },
        "privacy_self_check": "passed",
    }
    return report, paths


def arguments(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Compute privacy-safe workload oracle aggregates from JSONL transcripts.")
    parser.add_argument("folder", type=Path, help="Directory of exported JSONL transcripts")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = arguments(argv)
    try:
        report, paths = analyze_folder(args.folder)
        rendered = json.dumps(report, indent=2, ensure_ascii=True) if args.as_json else format_report(report)
        privacy_self_check(rendered, report, paths)
    except (OSError, ValueError, AttributeError, TypeError, KeyError, PrivacyCheckError):
        import traceback
        tb = traceback.extract_tb(sys.exc_info()[2])
        frame = tb[-1] if tb else None
        loc = f"{frame.name}:{frame.lineno}" if frame else "unknown"
        print(json.dumps({"error": "oracle analysis failed", "kind": type(sys.exc_info()[1]).__name__, "at": loc}))
        return 2
    print(rendered)
    return 0


if __name__ == "__main__":
    sys.exit(main())
