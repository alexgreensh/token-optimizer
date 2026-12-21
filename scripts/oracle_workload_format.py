"""Privacy self-check and human-readable report formatting for scripts/oracle_workload.py."""

from __future__ import annotations

from pathlib import Path
from typing import Any

MAX_INPUT_SUBSTRING_LEN = 40


class PrivacyCheckError(ValueError):
    """Raised when the privacy self-check detects potential input leakage."""


def _check_structure_strings(obj: Any) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if not isinstance(k, str) or len(k) > MAX_INPUT_SUBSTRING_LEN or "/" in k or "\\" in k:
                raise PrivacyCheckError("unsafe report key")
            _check_structure_strings(v)
    elif isinstance(obj, list):
        for item in obj:
            _check_structure_strings(item)
    elif isinstance(obj, str):
        if len(obj) > MAX_INPUT_SUBSTRING_LEN or "/" in obj or "\\" in obj:
            raise PrivacyCheckError("unsafe report value")


def _has_overlap_over_limit(output_text: str, haystack: str, block_map: dict[str, list[int]], limit: int) -> bool:
    need, out_len, hay_len = limit + 1, len(output_text), len(haystack)
    for needle, offsets in block_map.items():
        start = 0
        while True:
            pos = haystack.find(needle, start)
            if pos == -1:
                break
            for out_off in offsets:
                left = 0
                while left < out_off and pos - left - 1 >= 0 and output_text[out_off - left - 1] == haystack[pos - left - 1]:
                    left += 1
                    if left + len(needle) >= need:
                        return True
                right = len(needle)
                while out_off + right < out_len and pos + right < hay_len and output_text[out_off + right] == haystack[pos + right]:
                    right += 1
                    if left + right >= need:
                        return True
            start = pos + 1
    return False


def _check_allowlist(obj: Any, allowed_strings: frozenset[str], numeric_key_ok: bool = True) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if not isinstance(k, str):
                raise PrivacyCheckError("unsafe report key")
            if k not in allowed_strings and not (numeric_key_ok and k.isdigit()):
                raise PrivacyCheckError("non-allowlisted report key")
            _check_allowlist(v, allowed_strings, numeric_key_ok=numeric_key_ok)
    elif isinstance(obj, list):
        for item in obj:
            _check_allowlist(item, allowed_strings, numeric_key_ok=numeric_key_ok)
    elif isinstance(obj, str):
        if obj not in allowed_strings:
            raise PrivacyCheckError("non-allowlisted report string")


def check_short_canaries(output_text: str, input_paths: list[Path], extra_canaries: list[str] | None = None) -> None:
    """Catch short filename/stem/canary tokens that 40-char overlap checks alone cannot catch."""
    low = output_text.casefold()
    needles: set[str] = set()
    for p in input_paths:
        for cand in (p.name, p.stem):
            if len(cand) >= 4:
                needles.add(cand.casefold())
    for c in extra_canaries or ():
        if isinstance(c, str) and len(c) >= 4:
            needles.add(c.casefold())
    for needle in needles:
        if needle in low:
            raise PrivacyCheckError("short canary overlap in output")


def privacy_self_check(
    output_text: str,
    report: dict[str, Any],
    input_paths: list[Path],
    *,
    allowed_strings: frozenset[str] | None = None,
    check_short: bool = False,
    extra_canaries: list[str] | None = None,
) -> None:
    """Assert output has no path separators, no >40-char input overlap, and optional strict allowlist."""
    if "/" in output_text or "\\" in output_text:
        raise PrivacyCheckError("path separator in output")
    _check_structure_strings(report)
    if allowed_strings is not None:
        _check_allowlist(report, allowed_strings)
    if check_short or extra_canaries:
        check_short_canaries(output_text, input_paths, extra_canaries=extra_canaries)

    limit = MAX_INPUT_SUBSTRING_LEN
    block_size = limit // 2
    if len(output_text) <= limit:
        return
    block_map: dict[str, list[int]] = {}
    for off in range(0, len(output_text) - block_size + 1, block_size):
        block_map.setdefault(output_text[off:off + block_size], []).append(off)

    if _has_overlap_over_limit(output_text, "\n".join(str(p) for p in input_paths), block_map, limit):
        raise PrivacyCheckError("input path overlap in output")

    chunk_bytes, overlap = 1024 * 1024, limit * 2
    for path in input_paths:
        carry = ""
        with path.open(encoding="utf-8", errors="replace") as stream:
            while True:
                chunk = stream.read(chunk_bytes)
                if not chunk:
                    break
                window = carry + chunk
                if _has_overlap_over_limit(output_text, window, block_map, limit):
                    raise PrivacyCheckError("input content overlap in output")
                carry = window[-overlap:] if len(window) > overlap else window


def format_report(report: dict[str, Any]) -> str:
    """Render human-readable summary with zero path separators."""
    c, t = report["corpus"], report["totals"]
    l1, l2 = report["lever_1_lazy_context"], report["lever_2_read_planning"]
    l3, l4 = report["lever_3_proven_reuse"], report["lever_4_compaction_rereads"]
    l5, g = report["lever_5_reversible_grouping"], report["oracle_gate"]
    cov = report["read_mapping_coverage"]
    bill = report["billing"]
    ca = report["context_attribution"]
    su = report["span_union_savings"]
    pv = report["persistence_value"]
    denom = t["total_tool_result_tokens"]
    o4 = t["over_4k_chars"]

    lines = [
        "Workload Oracle Summary (aggregates only)",
        f"Denominator: {report['denominator']} = {denom} tokens ({t['total_calls']} calls, {t['total_tool_result_chars']} chars)",
        f"Estimator: {report['token_estimator']}",
        f"Corpus: {c['sessions']} sessions ({c['sessions_by_runtime']}), empty={c['empty_files']}, unpaired={c['skipped_unpaired']}",
        "",
        "1. Tool Result Totals",
        "  By tool:",
        *[f"    {k:16} calls={r['calls']:6} tokens={r['tokens']:10} ({r['pct_of_total']:5.2f}%)" for k, r in t["by_tool"].items()],
        "  By Bash family:",
        *[
            f"    {k:16} calls={r['calls']:6} tokens={r['tokens']:10} (bash={r['pct_of_bash']:5.2f}%, total={r['pct_of_total']:5.2f}%)"
            for k, r in t["by_bash_family"].items()
        ],
    ]
    if t["by_read_extension"]:
        lines.append("  By read extension:")
        lines.extend(
            f"    {ext:16} calls={r['calls']:6} tokens={r['tokens']:10} ({r['pct_of_total']:5.2f}%)"
            for ext, r in t["by_read_extension"].items()
        )
    lines.extend([
        "  Size buckets:",
        *[f"    {b:16} calls={r['calls']:6} tokens={r['tokens']:10} ({r['pct_of_total']:5.2f}%)" for b, r in t["size_buckets"].items()],
        f"  Over 4k chars: all={o4['all_tokens']} tokens ({o4['all_pct_of_total']}%), "
        f"bash={o4['bash_tokens']} tokens (bash={o4['bash_pct_of_bash']}%, total={o4['bash_pct_of_total']}%)",
        f"  Read mapping coverage: mapped={cov['mapped_read_calls']} of {cov['candidate_read_calls']} calls "
        f"({cov['mapped_calls_pct']}%), tokens={cov['mapped_read_tokens']} of {cov['candidate_read_tokens']} ({cov['mapped_tokens_pct']}%)",
    ])
    if cov["failure_reasons"]:
        lines.append("  Read mapping failures:")
        lines.extend(
            f"    {reason:28} calls={r['calls']:6} tokens={r['tokens']:10}"
            for reason, r in cov["failure_reasons"].items()
        )

    dt = bill["disjoint_tokens"]
    ru = bill["reference_units"]
    mcp = bill["model_card_pricing"]
    lines.extend([
        "",
        "2. Disjoint Billing and Prefix Attribution",
        f"  API requests:          {l1['api_requests']} (with usage: {l1['requests_with_usage']})",
        f"  Fresh input tokens:    {dt['fresh_input']} (raw input: {l1['input_tokens']})",
        f"  Cache read tokens:     {dt['cache_read']}",
        f"  Cache write 5m vs 1h:  5m={dt['cache_write_5m']} (unsplit={dt['cache_write_unsplit_to_5m']}), 1h={dt['cache_write_1h']}",
        f"  Output tokens:         {dt['output']} (reasoning={dt['reasoning_output']})",
        f"  Reference units total: {ru['total']} (fresh={ru['fresh_input']}, cr={ru['cache_read']}, w5m={ru['cache_write_5m']}, w1h={ru['cache_write_1h']}, out={ru['output']})",
        f"  Model-card units:      {mcp['units_total']} (priced_reqs={mcp['priced_requests']}, unpriced_reqs={mcp['unpriced_requests']}, usd={mcp['cost_usd_total']})",
        f"  Prefix median:         {l1['system_tool_prefix_tokens']} (req-weighted mean: {l1['request_weighted_prefix_mean']}, later injections: {l1['later_injection_tokens_total']})",
        f"  First-turn ctx median: {l1['first_turn_context_median']}",
        "",
        "3. Request-Level Context Attribution (cached context)",
        f"  Requests with cache read: {ca['requests_with_cache_read']} (total={ca['total_cache_read_tokens']} tokens)",
        *[
            f"    {bucket:16} tokens={r['tokens']:10} mean={r['mean_per_request']:9.2f} ({r['pct']:5.2f}%)"
            for bucket, r in ca["attributed_cache_read"].items()
        ],
        "",
        "4. Lever 3 (Proven Reuse)",
        f"  Exact repeat:     calls={l3['exact_repeat_calls']} tokens={l3['exact_repeat_tokens']}",
        f"  Partial overlap:  calls={l3['partial_overlap_calls']} tokens={l3['partial_overlap_tokens']}",
        f"  Search overlap:   calls={l3['search_overlap_calls']} tokens={l3['search_overlap_tokens']}",
        f"  Reusable total:   calls={l3['reusable_calls']} tokens={l3['reusable_tokens']} ({l3['reusable_pct']}%)",
        f"  Same-batch excl:  calls={l3['same_batch_excluded_calls']} tokens={l3['same_batch_excluded_tokens']}",
        f"  Not reusable (edit):       calls={l3['not_reusable_after_edit_calls']} tokens={l3['not_reusable_after_edit_tokens']}",
        f"  Not reusable (compaction): calls={l3['not_reusable_after_compact_calls']} tokens={l3['not_reusable_after_compact_tokens']}",
        f"  Not reusable (both):       calls={l3['not_reusable_after_both_calls']} tokens={l3['not_reusable_after_both_tokens']}",
        "",
        "5. Lever 2 (Read Planning Candidate Pool, Heuristic)",
        f"  Oversized then narrower (next 3): calls={l2['oversized_followed_narrow_calls']} "
        f"pool={l2['oversized_followed_narrow_tokens']} excess={l2['oversized_excess_tokens']}",
        f"  Full read with small edit:        calls={l2['full_read_small_edit_calls']} "
        f"pool={l2['full_read_small_edit_tokens']} unref={l2['full_read_unreferenced_tokens']}",
        f"  Combined unique pool:             calls={l2['combined_pool_calls']} "
        f"pool={l2['combined_pool_tokens']} ({l2['combined_pool_pct']}%) "
        f"avoidable={l2['combined_avoidable_tokens']} ({l2['combined_avoidable_pct']}%)",
        "",
        "6. Lever 4 (Compaction and Eviction Boundaries)",
        f"  Full compactions:  {l4['full_compaction_count']} across {l4['sessions_with_compaction']} sessions",
        f"  Partial evictions: {l4['partial_eviction_count']} (types: {l4['by_boundary_type']})",
        f"  Re-reads within 10 calls:   calls={l4['rereads_within_10_calls']} tokens={l4['reread_tokens_within_10_calls']} ({l4['reread_tokens_pct']}%)",
        f"  Re-reads after full total:  calls={l4['rereads_after_full_compaction']} tokens={l4['reread_tokens_after_full_compaction']}",
        f"  Re-reads after eviction:    calls={l4['rereads_after_partial_eviction']} tokens={l4['reread_tokens_after_partial_eviction']}",
        "",
        "7. Lever 5 (Reversible Grouping Pool)",
        f"  Search outputs:          calls={l5['search_calls']} tokens={l5['search_tokens']}",
        f"  Repeated-prefix pool:    calls={l5['repeated_prefix_pool_calls']} "
        f"tokens={l5['repeated_prefix_pool_tokens']} ({l5['repeated_prefix_pool_pct']}%)",
        f"  Adjacent-run savings:    tokens={l5['adjacent_run_savings_tokens']} ({l5['adjacent_run_savings_pct']}%) "
        f"verified={l5['reconstruction_verified']}",
        "",
        "8. Span-Union Single-Owner Savings and Persistence Value",
        f"  Single-owner tokens: l3={su['lever_3_owned_tokens']}, l5={su['lever_5_owned_tokens']}, "
        f"l2={su['lever_2_owned_tokens']}, l4={su['lever_4_owned_tokens']} (overlap_removed={su['naive_overlap_eliminated_tokens']})",
        f"  Proven 3+5 union:    {su['proven_3_5_union_tokens']} tokens",
        f"  Debits (expand):     calls={pv['debits']['expansion_calls']} tokens={pv['debits']['expansion_tokens']} units={pv['debits']['expansion_units']}",
        *[
            f"    {name:28} rem={r['removed_tokens']:8} hit_tok={r['later_cache_hit_tokens']:10} "
            f"net_u={r['net_persistence_units']:10.2f} ({r['pct_of_reference_bill']:5.2f}%)"
            for name, r in pv["by_lever"].items()
        ],
        "",
        "Oracle Measurement Gate",
        f"  25% target:              {g['target_tokens']} tokens",
        f"  Proven 3+5 ceiling:      {g['proven_3_5_ceiling_tokens']} tokens ({g['proven_3_5_ceiling_pct']}%)",
        f"  Levers 2+3+5 ceiling:    {g['direct_2_3_5_ceiling_tokens']} tokens ({g['direct_2_3_5_ceiling_pct']}%) "
        f"supports_25pct={g['supports_25pct_direct_2_3_5']}",
        f"  Levers 2+3+4+5 ceiling:  {g['direct_2_3_4_5_ceiling_tokens']} tokens ({g['direct_2_3_4_5_ceiling_pct']}%) "
        f"supports_25pct={g['supports_25pct_with_lever_4']}",
        f"  Privacy self-check:      {report['privacy_self_check']}",
    ])
    return "\n".join(lines)
