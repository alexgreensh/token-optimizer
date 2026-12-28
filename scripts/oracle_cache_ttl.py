#!/usr/bin/env python3
"""Real-session prompt-cache TTL & cache-break economics oracle (aggregates only).

Reuses scripts/bench_replay.py, scripts/oracle_workload_session.py,
scripts/oracle_workload_billing.py, scripts/oracle_workload_format.py,
scripts/oracle_cache_ttl_policies.py, and scripts/oracle_cache_prefix.py.
Runs strictly in-memory with zero intermediate files, zero settings writes,
zero network calls, and zero cache artifacts. Compatible with Python 3.9 and
isolated stdlib-only invocation (`python3 -I -S -B`).
"""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import sys
from typing import Any, Optional, Sequence

_SCRIPTS_DIR = Path(__file__).resolve().parent

try:
    from scripts import bench_replay as _replay
    from scripts import oracle_cache_prefix as _prefix
    from scripts import oracle_cache_ttl_causal as _causal
    from scripts import oracle_cache_ttl_policies as _policies
    from scripts import oracle_workload_billing as _billing
    from scripts import oracle_workload_format as _fmt
    from scripts import oracle_workload_session as _sess
except ImportError:
    if str(_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPTS_DIR))
    import bench_replay as _replay
    import oracle_cache_prefix as _prefix
    import oracle_cache_ttl_causal as _causal
    import oracle_cache_ttl_policies as _policies
    import oracle_workload_billing as _billing
    import oracle_workload_format as _fmt
    import oracle_workload_session as _sess

TTL_5M_SECONDS = _policies.TTL_5M_SECONDS
TTL_1H_SECONDS = _policies.TTL_1H_SECONDS
MIN_CACHE_BREAK_TOKENS = 1024
MIN_CACHE_BREAK_DROP_FRACTION = 0.10

# Reference pricing: U = fresh + 0.1*cr + 1.25*w5m + 2.0*w1h + 5.0*out
MULT_READ = _policies.MULT_READ
MULT_WRITE_5M = _policies.MULT_WRITE_5M
MULT_WRITE_1H = _policies.MULT_WRITE_1H
MULT_OUTPUT = _policies.MULT_OUTPUT
WRITE_PREMIUM_1H_VS_5M = _policies.WRITE_PREMIUM_1H_VS_5M
REWRITE_SAVING_5M_VS_READ = _policies.REWRITE_SAVING_5M_VS_READ
REWRITE_SAVING_1H_VS_READ = _policies.REWRITE_SAVING_1H_VS_READ
BREAK_EVEN_RATIO = WRITE_PREMIUM_1H_VS_5M / REWRITE_SAVING_5M_VS_READ

KEEPWARM_MIN_CONTEXT = _policies.KEEPWARM_MIN_CONTEXT
KEEPWARM_REWRITE_SHARE = _policies.KEEPWARM_REWRITE_SHARE
KEEPWARM_MARGIN = _policies.KEEPWARM_MARGIN
KEEPWARM_PING_OFFSETS = _policies.KEEPWARM_PING_OFFSETS
KEEPWARM_PING_FRESH = _policies.KEEPWARM_PING_FRESH
KEEPWARM_PING_OUTPUT_EST = _policies.KEEPWARM_PING_OUTPUT_EST

ORACLE_V2_EXPECTED = {
    "sessions": 12, "sessions_claude": 9, "sessions_codex": 3,
    "requests_with_usage": 3211, "cache_read": 993_288_646,
    "cache_write_1h": 11_134_861, "cache_write_5m": 0,
    "full_compactions": 5, "reference_units_total": 136_669_641.60,
}

GAP_BUCKETS = ("lt_5m", "5m_to_60m", "gt_60m", "first_request", "unknown_gap")
WRITE_CAUSES = (
    "first_request", "gap_expiry", "prefix_change_cache_break",
    "compaction", "incremental_append", "unknown_cause",
)
BREAK_SUBCAUSES = (
    "same_model_prefix_meta_change", "same_model_unexplained_break", "model_switch_break",
)

# Strict static allowlist for every dict key and string value in the emitted report.
ALLOWED_REPORT_STRINGS: frozenset[str] = frozenset({
    "schema_version", "aggregates_only", "selection", "headroom", "gap_distribution", "writes_by_cause",
    "counterfactuals", "privacy_self_check", "validated_oracle_v2", "sessions", "sessions_by_runtime",
    "main_sessions", "subagent_sessions", "requests_with_usage", "explicit_ttl_requests",
    "subagent_requests", "cache_read_tokens", "cache_write_1h_tokens", "cache_write_5m_tokens",
    "cache_write_total_tokens", "full_compactions", "partial_evictions", "reference_units_total",
    "cache_read_units", "cache_read_pct_of_bill", "cache_write_units", "cache_write_pct_of_bill",
    "claude", "codex", "unknown", "passed", "max_5m_downgrade_units", "max_5m_downgrade_pct_of_bill",
    "break_even_avoided_ratio", "break_even_avoided_tokens", "observed_5m_to_60m_read_tokens",
    "observed_avoided_ratio", "physical_write_to_read_units", "physical_write_to_read_pct_of_bill",
    "per_session", "per_prefix", "all_explicit_ttl", "main_only", "subagent_only", "codex_only",
    "distinct_prefixes", "cross_session_shared_hits_5m_to_60m", "cross_session_shared_tokens_5m_to_60m",
    "cross_session_shared_hits_gt_60m", "cross_session_shared_tokens_gt_60m", "lt_5m", "5m_to_60m",
    "gt_60m", "first_request", "unknown_gap", "requests", "pct_of_requests",
    "cache_read_tokens_in_bucket", "cache_write_1h_tokens_in_bucket", "cache_write_5m_tokens_in_bucket",
    "gap_expiry", "prefix_change_cache_break", "compaction", "incremental_append", "unknown_cause",
    "break_subcauses", "same_model_prefix_meta_change", "same_model_unexplained_break",
    "model_switch_break", "events", "tokens", "write_1h_tokens", "write_5m_tokens", "units",
    "pct_of_cache_writes", "pct_of_bill", "reconciliation_ok", "total_write_tokens", "total_write_units",
    "a_all_5m_session_gap", "a_all_5m_prefix_gap", "b_main_1h_subagent_5m", "b_main_1h_subagent_1h",
    "c_adaptive_hindsight_suffix", "c_adaptive_hindsight_conservative", "c_adaptive_causal_turn_boundary",
    "c_adaptive_causal_ev_suffix", "c_adaptive_causal_segment_calibrated",
    "c_adaptive_causal_best_conservative", "selected_policy", "abstain_keep_1h",
    "d_avoidable_breaks_same_model", "d_avoidable_breaks_all",
    "e_keepwarm_hindsight_60m_to_120m", "e_keepwarm_hindsight_1ping", "e_keepwarm_causal_approved",
    "f_base_keepwarm_hindsight", "f_base_keepwarm_causal",
    "f_base_keepwarm_stab_hindsight", "f_base_keepwarm_stab_causal",
    "hindsight_capture_pct", "abstained_cold_start", "abstained_not_worth_it",
    "abstained_tripwire", "abstained_cap",
    "baseline_units", "counterfactual_units", "gross_saving_units", "lost_hit_or_extra_cost_units",
    "net_units", "lost_hit_requests", "lost_hit_tokens", "unknown_gap_requests",
    "unknown_gap_cache_read_tokens", "unknown_gap_worst_case_net_units",
    "unknown_gap_worst_case_pct_of_bill", "downgraded_write_1h_tokens", "upgraded_write_5m_tokens",
    "promoted_prefix_tokens", "one_h_chosen_requests", "five_m_chosen_requests",
    "removed_break_events", "removed_break_tokens", "pings", "avoided_cold_rebuilds", "ping_cost_units",
}) | _prefix.ALLOWED_PREFIX_REPORT_STRINGS | _causal.ALLOWED_CAUSAL_COHORT_STRINGS


class SelectionValidationError(ValueError):
    """Raised when --expect-oracle-v2 selection invariants do not match."""


def _parse_ts_seconds(raw: Any) -> Optional[float]:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _hash_key(*parts: str) -> str:
    h = hashlib.sha256()
    for part in parts:
        h.update(part.encode("utf-8", errors="replace") + b"\x00")
    return h.hexdigest()[:24]


def _gap_bucket(gap_s: Optional[float], is_first: bool) -> str:
    if is_first:
        return "first_request"
    if gap_s is None or not math.isfinite(gap_s) or gap_s < 0:
        return "unknown_gap"
    return "lt_5m" if gap_s <= TTL_5M_SECONDS else ("5m_to_60m" if gap_s <= TTL_1H_SECONDS else "gt_60m")


def _req_write_units(req: ObservedCacheRequest) -> float:
    return req.cache_write_5m * MULT_WRITE_5M + req.cache_write_1h * MULT_WRITE_1H


def _write_mult_for_req(req: ObservedCacheRequest) -> float:
    total = req.cache_write_total
    return ((req.cache_write_1h * MULT_WRITE_1H + req.cache_write_5m * MULT_WRITE_5M) / float(total)) if total > 0 else MULT_WRITE_1H


@dataclass
class ObservedCacheRequest:
    session_idx: int
    req_index: int
    timestamp_s: Optional[float]
    runtime: str
    is_subagent: bool
    model_hash: str
    prefix_key: str
    prefix_tokens: int
    epoch_full: int
    epoch_any: int
    after_full_compaction: bool
    after_partial_eviction: bool
    prev_was_tool_result: bool
    emits_tool_use: bool
    has_usage: bool
    fresh_input: int
    cache_read: int
    cache_write_5m: int
    cache_write_1h: int
    output: int
    change_flags: frozenset[str] = field(default_factory=frozenset)

    @property
    def cache_write_total(self) -> int:
        return self.cache_write_5m + self.cache_write_1h

    @property
    def cached_after(self) -> int:
        return self.cache_read + self.cache_write_total


@dataclass
class ObservedCacheSession:
    session_idx: int
    runtime: str
    is_subagent: bool
    requests: list[ObservedCacheRequest] = field(default_factory=list)
    full_compactions: int = 0
    partial_evictions: int = 0
    first_prefix_profile: Optional[_prefix.FirstRequestPrefixProfile] = None
    is_automated_job: bool = False
    is_resumed_session: bool = False
    is_tool_burst_hint: bool = False
    project_key: str = ""
    explicit_ttl_override: Optional[str] = None


class CacheTtlObserver:
    """In-memory single-pass observer attached to oracle_workload_session.parse_session."""

    def __init__(self, session_idx: int, path: Path) -> None:
        self.session_idx = session_idx
        self.path_is_subagent = path.parent.name == "subagents" or path.stem.startswith("agent-")
        self.session_is_subagent = self.path_is_subagent
        self.session_is_automated = self.path_is_subagent
        self.session_is_resumed = False
        self.session_is_tool_burst = False
        self.explicit_ttl_override: Optional[str] = None
        self.snapshots: dict[int, ObservedCacheRequest] = {}
        self._last_ts: Optional[float] = None
        self._cwd_hash = _hash_key("unknown_cwd")
        self._last_user_was_tool_result = False
        self._after_partial_pending = False
        self.prefix_tracker = _prefix.PrefixBreakTracker()

    def _parse_ts_or_last(self, row: dict[str, Any]) -> Optional[float]:
        for src in (row, row.get("payload") if isinstance(row.get("payload"), dict) else None):
            if not src:
                continue
            for key in ("timestamp", "ts", "created_at"):
                ts = _parse_ts_seconds(src.get(key))
                if ts is not None:
                    self._last_ts = ts
                    return ts
        return None

    def _row_is_subagent(self, row: dict[str, Any]) -> bool:
        return bool(self.path_is_subagent or row.get("isSidechain") is True
                    or row.get("is_sidechain") is True or row.get("agentId"))

    def on_row(self, row: dict[str, Any], raw_line: str, line_no: int, session_cwd: str) -> None:
        self._parse_ts_or_last(row)
        if session_cwd:
            self._cwd_hash = _hash_key("cwd", session_cwd)
        if self._row_is_subagent(row):
            self.session_is_subagent = True
        # Capture strictly pre-request-0 launch observables (zero lookahead!).
        if not self.snapshots:
            jtype = str(row.get("jobType") or row.get("source") or row.get("sessionMode") or "").strip().lower()
            cohort_hint = str(row.get("cohort") or "").strip().lower()
            if (row.get("isAutomated") is True or row.get("noninteractive") is True
                    or jtype in ("cron", "automated", "batch", "ci", "scheduled", "headless", "subagent")
                    or cohort_hint == _causal.COHORT_BOUNDED_AUTOMATED):
                self.session_is_automated = True
            if row.get("isResumed") is True or jtype == "resume" or cohort_hint == _causal.COHORT_RESUMED:
                self.session_is_resumed = True
            if cohort_hint == _causal.COHORT_TOOL_HEAVY_BURST:
                self.session_is_tool_burst = True
            ov = str(row.get("explicitPromptCacheTtl") or "").strip().lower()
            if ov in ("5m", "1h"):
                self.explicit_ttl_override = ov
        if row.get("type") == "user" and isinstance(row.get("message"), dict):
            content = row["message"].get("content")
            if not self.snapshots and isinstance(content, str):
                if content.lstrip().lower().startswith("this session is being continued from a previous conversation"):
                    self.session_is_resumed = True
            if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
                self._last_user_was_tool_result = True
            elif row.get("isCompactSummary") is not True and row.get("isMeta") is not True:
                self._last_user_was_tool_result = False
        self.prefix_tracker.on_row(row, session_cwd)

    def on_boundary(self, btype: str, epoch_full: int, epoch_any: int) -> None:
        if btype != "full_compaction":
            self._after_partial_pending = True

    def _snapshot(self, rec: _billing.RequestRecord, row: dict[str, Any]) -> ObservedCacheRequest:
        ts = self._parse_ts_or_last(row)
        ts = self._last_ts if ts is None else ts
        is_sub = self.session_is_subagent or self._row_is_subagent(row)
        model_hash = _hash_key("model", rec.raw_model or rec.safe_model or "unknown")
        prefix_key = _hash_key(rec.runtime, self._cwd_hash, model_hash, "subagent" if is_sub else "main")
        msg = row.get("message") if isinstance(row.get("message"), dict) else {}
        acontent = msg.get("content")
        emits_tool = isinstance(acontent, list) and any(isinstance(b, dict) and b.get("type") == "tool_use" for b in acontent)
        prev = self.snapshots.get(rec.req_index)
        after_partial = self._after_partial_pending or (prev.after_partial_eviction if prev else False)
        if prev is None:
            self._after_partial_pending = False
            self.prefix_tracker.on_request(rec.req_index)
        flags = self.prefix_tracker.req_change_flags.get(rec.req_index, frozenset())
        return ObservedCacheRequest(
            self.session_idx, rec.req_index, ts if ts is not None else (prev.timestamp_s if prev else None),
            rec.runtime, is_sub, model_hash, prefix_key, rec.prefix_tokens, rec.epoch_full, rec.epoch_any,
            rec.after_full_compaction, after_partial,
            prev.prev_was_tool_result if prev else self._last_user_was_tool_result,
            emits_tool or (prev.emits_tool_use if prev else False), rec.has_usage,
            rec.fresh_input, rec.cache_read, rec.cache_write_5m, rec.cache_write_1h, rec.output, flags,
        )

    def on_request_created(self, rec: _billing.RequestRecord, row: dict[str, Any], pending: dict[str, Any]) -> None:
        self.snapshots[rec.req_index] = self._snapshot(rec, row)

    def on_request_updated(self, rec: _billing.RequestRecord, row: dict[str, Any], pending: dict[str, Any]) -> None:
        self.snapshots[rec.req_index] = self._snapshot(rec, row)


def _prefix_streams(sessions: Sequence[ObservedCacheSession]) -> dict[str, list[ObservedCacheRequest]]:
    by_prefix: dict[str, list[ObservedCacheRequest]] = {}
    for sess in sessions:
        if sess.runtime != "claude":
            continue
        for req in sess.requests:
            if req.has_usage:
                by_prefix.setdefault(req.prefix_key, []).append(req)
    for reqs in by_prefix.values():
        reqs.sort(key=lambda r: (
            0 if r.timestamp_s is not None else 1,
            r.timestamp_s if r.timestamp_s is not None else 0.0,
            r.session_idx, r.req_index,
        ))
    return by_prefix


def _empty_bucket_map() -> dict[str, dict[str, Any]]:
    return {
        b: {"requests": 0, "pct_of_requests": 0.0, "cache_read_tokens_in_bucket": 0,
            "cache_write_1h_tokens_in_bucket": 0, "cache_write_5m_tokens_in_bucket": 0}
        for b in GAP_BUCKETS
    }


def _finalize_buckets(buckets: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    total = sum(v["requests"] for v in buckets.values())
    for v in buckets.values():
        v["pct_of_requests"] = round(v["requests"] * 100.0 / total, 4) if total else 0.0
    return buckets


def _add_bucket(buckets: dict[str, dict[str, Any]], bucket: str, req: ObservedCacheRequest) -> None:
    row = buckets[bucket]
    row["requests"] += 1
    row["cache_read_tokens_in_bucket"] += req.cache_read
    row["cache_write_1h_tokens_in_bucket"] += req.cache_write_1h
    row["cache_write_5m_tokens_in_bucket"] += req.cache_write_5m


def _compute_prefix_gaps(
    streams: dict[str, list[ObservedCacheRequest]],
) -> tuple[dict[tuple[int, int], tuple[Optional[float], bool, bool]], dict[tuple[int, int], tuple[bool, int]], dict[str, Any]]:
    prefix_gap_map: dict[tuple[int, int], tuple[Optional[float], bool, bool]] = {}
    prefix_prev_state: dict[tuple[int, int], tuple[bool, int]] = {}
    all_b, main_b, sub_b = _empty_bucket_map(), _empty_bucket_map(), _empty_bucket_map()
    cross_5_60_hits = cross_5_60_tok = cross_gt_60_hits = cross_gt_60_tok = 0

    for ordered in streams.values():
        prev_req: Optional[ObservedCacheRequest] = None
        p_1h, p_cached = False, 0
        for idx, req in enumerate(ordered):
            is_first = idx == 0
            gap_s: Optional[float] = None
            other_sess = False
            if prev_req is not None:
                other_sess = prev_req.session_idx != req.session_idx
                if req.timestamp_s is not None and prev_req.timestamp_s is not None:
                    gap_s = max(0.0, req.timestamp_s - prev_req.timestamp_s)
            key = (req.session_idx, req.req_index)
            prefix_gap_map[key] = (gap_s, is_first, other_sess)
            prefix_prev_state[key] = (p_1h, p_cached)
            b = _gap_bucket(gap_s, is_first)
            _add_bucket(all_b, b, req)
            _add_bucket(sub_b if req.is_subagent else main_b, b, req)
            if other_sess and req.cache_read > 0 and gap_s is not None:
                if TTL_5M_SECONDS < gap_s <= TTL_1H_SECONDS:
                    cross_5_60_hits += 1
                    cross_5_60_tok += req.cache_read
                elif gap_s > TTL_1H_SECONDS:
                    cross_gt_60_hits += 1
                    cross_gt_60_tok += req.cache_read
            if req.cache_write_1h > 0:
                p_1h = True
            elif req.cache_write_5m > 0:
                p_1h = False
            if req.cached_after > 0:
                p_cached = req.cached_after
            if req.timestamp_s is not None:
                prev_req = req

    return prefix_gap_map, prefix_prev_state, {
        "distinct_prefixes": len(streams),
        "all_explicit_ttl": _finalize_buckets(all_b),
        "main_only": _finalize_buckets(main_b),
        "subagent_only": _finalize_buckets(sub_b),
        "cross_session_shared_hits_5m_to_60m": cross_5_60_hits,
        "cross_session_shared_tokens_5m_to_60m": cross_5_60_tok,
        "cross_session_shared_hits_gt_60m": cross_gt_60_hits,
        "cross_session_shared_tokens_gt_60m": cross_gt_60_tok,
    }


def _compute_session_gaps(
    sessions: Sequence[ObservedCacheSession],
) -> tuple[dict[tuple[int, int], tuple[Optional[float], bool]], dict[str, Any]]:
    sess_gap_map: dict[tuple[int, int], tuple[Optional[float], bool]] = {}
    all_b, main_b, sub_b, codex_b = _empty_bucket_map(), _empty_bucket_map(), _empty_bucket_map(), _empty_bucket_map()

    for sess in sessions:
        usage_reqs = [r for r in sess.requests if r.has_usage]
        prev_ts: Optional[float] = None
        for idx, req in enumerate(usage_reqs):
            is_first = idx == 0
            gap_s = max(0.0, req.timestamp_s - prev_ts) if (not is_first and req.timestamp_s is not None and prev_ts is not None) else None
            sess_gap_map[(req.session_idx, req.req_index)] = (gap_s, is_first)
            b = _gap_bucket(gap_s, is_first)
            if req.runtime == "claude":
                _add_bucket(all_b, b, req)
                _add_bucket(sub_b if req.is_subagent else main_b, b, req)
            elif req.runtime == "codex":
                _add_bucket(codex_b, b, req)
            if req.timestamp_s is not None:
                prev_ts = req.timestamp_s

    return sess_gap_map, {
        "all_explicit_ttl": _finalize_buckets(all_b), "main_only": _finalize_buckets(main_b),
        "subagent_only": _finalize_buckets(sub_b), "codex_only": _finalize_buckets(codex_b),
    }


@dataclass
class _BreakEvent:
    session_idx: int
    req_index: int
    rebuilt_tokens: int
    write_mult: float
    subcause: str
    fine_subcause: str


def _classify_writes(
    sessions: Sequence[ObservedCacheSession],
    sess_gap_map: dict[tuple[int, int], tuple[Optional[float], bool]],
    ref_total: float,
) -> tuple[dict[str, Any], list[_BreakEvent]]:
    """Decompose every cache-write token into disjoint causes summing to 100% of writes."""
    causes = {c: {"events": 0, "tokens": 0, "write_1h_tokens": 0, "write_5m_tokens": 0, "units": 0.0} for c in WRITE_CAUSES}
    subcauses = {sc: {"events": 0, "tokens": 0, "units": 0.0} for sc in BREAK_SUBCAUSES}
    fine_subcauses = {sc: {"events": 0, "tokens": 0, "units": 0.0} for sc in _prefix.FINE_BREAK_SUBCAUSES}
    break_events: list[_BreakEvent] = []
    total_cw_tokens, total_cw_units = 0, 0.0

    def _credit(cause: str, tok: int, cw1_share: float, count_event: bool = True) -> None:
        if tok <= 0:
            return
        w1 = int(round(tok * cw1_share))
        w5 = tok - w1
        row = causes[cause]
        if count_event:
            row["events"] += 1
        row["tokens"] += tok
        row["write_1h_tokens"] += w1
        row["write_5m_tokens"] += w5
        row["units"] += w1 * MULT_WRITE_1H + w5 * MULT_WRITE_5M

    for sess in sessions:
        if sess.runtime != "claude":
            continue
        prev_req: Optional[ObservedCacheRequest] = None
        prev_ttl_s = TTL_1H_SECONDS
        for req in (r for r in sess.requests if r.has_usage):
            cw = req.cache_write_total
            if cw > 0:
                total_cw_tokens += cw
                total_cw_units += _req_write_units(req)
                cw1_share = req.cache_write_1h / float(cw)
                gap_s, is_first = sess_gap_map[(req.session_idx, req.req_index)]

                if is_first or prev_req is None:
                    _credit("first_request", cw, cw1_share)
                elif req.after_full_compaction or req.after_partial_eviction or req.epoch_any > prev_req.epoch_any:
                    _credit("compaction", cw, cw1_share)
                elif gap_s is None:
                    _credit("unknown_cause", cw, cw1_share)
                else:
                    prev_cached = prev_req.cached_after
                    dropped = max(0, prev_cached - req.cache_read)
                    rebuilt = min(cw, dropped)
                    if gap_s > prev_ttl_s:
                        if rebuilt > 0:
                            _credit("gap_expiry", rebuilt, cw1_share, count_event=True)
                            _credit("incremental_append", cw - rebuilt, cw1_share, count_event=False)
                        else:
                            _credit("incremental_append", cw, cw1_share, count_event=True)
                    elif (
                        prev_cached >= MIN_CACHE_BREAK_TOKENS
                        and dropped >= MIN_CACHE_BREAK_TOKENS
                        and rebuilt >= MIN_CACHE_BREAK_TOKENS
                        and (rebuilt / float(prev_cached)) >= MIN_CACHE_BREAK_DROP_FRACTION
                    ):
                        sc = ("model_switch_break" if req.model_hash != prev_req.model_hash
                              else "same_model_prefix_meta_change" if req.prefix_tokens != prev_req.prefix_tokens
                              else "same_model_unexplained_break")
                        fsc = _prefix.classify_break_subcause(req, prev_req, req.change_flags)
                        _credit("prefix_change_cache_break", rebuilt, cw1_share, count_event=True)
                        w1 = int(round(rebuilt * cw1_share))
                        b_u = w1 * MULT_WRITE_1H + (rebuilt - w1) * MULT_WRITE_5M
                        subcauses[sc]["events"] += 1
                        subcauses[sc]["tokens"] += rebuilt
                        subcauses[sc]["units"] += b_u
                        fine_subcauses[fsc]["events"] += 1
                        fine_subcauses[fsc]["tokens"] += rebuilt
                        fine_subcauses[fsc]["units"] += b_u
                        break_events.append(_BreakEvent(req.session_idx, req.req_index, rebuilt, _write_mult_for_req(req), sc, fsc))
                        _credit("incremental_append", cw - rebuilt, cw1_share, count_event=False)
                    else:
                        _credit("incremental_append", cw, cw1_share, count_event=True)

            if req.cache_write_1h > req.cache_write_5m:
                prev_ttl_s = TTL_1H_SECONDS
            elif req.cache_write_5m > req.cache_write_1h:
                prev_ttl_s = TTL_5M_SECONDS
            prev_req = req

    sum_tok = sum(v["tokens"] for v in causes.values())
    sum_units = sum(v["units"] for v in causes.values())
    reconciled = (sum_tok == total_cw_tokens) and (abs(sum_units - total_cw_units) < 1e-6)
    for bucket in (*causes.values(), *subcauses.values(), *fine_subcauses.values()):
        bucket["pct_of_cache_writes"] = round(bucket["tokens"] * 100.0 / total_cw_tokens, 4) if total_cw_tokens else 0.0
        bucket["pct_of_bill"] = round(bucket["units"] * 100.0 / ref_total, 4) if ref_total else 0.0
        bucket["units"] = round(bucket["units"], 2)

    report = {
        "reconciliation_ok": reconciled, "total_write_tokens": total_cw_tokens,
        "total_write_units": round(total_cw_units, 2),
        "break_subcauses": subcauses, "fine_break_subcauses": fine_subcauses,
    }
    report.update(causes)
    return report, break_events


def _eval_all_5m(
    streams: Sequence[Sequence[ObservedCacheRequest]],
    gap_map: dict[tuple[int, int], tuple[Optional[float], bool]],
    ref_total: float,
    total_cw_units: float,
) -> dict[str, Any]:
    """Exact counterfactual for downgrading all 1h writes to 5m TTL, with full lost-hit cost."""
    gross = lost_cost = 0.0
    downgraded_cw1 = lost_reqs = lost_tok = unk_reqs = unk_cr_tok = 0

    for ordered in streams:
        prev_was_1h = False
        for req in ordered:
            gap_s, is_first = gap_map[(req.session_idx, req.req_index)]
            if req.cache_write_1h > 0:
                downgraded_cw1 += req.cache_write_1h
                gross += req.cache_write_1h * WRITE_PREMIUM_1H_VS_5M
            if not is_first and req.cache_read > 0 and prev_was_1h and not req.after_full_compaction:
                if gap_s is None:
                    unk_reqs += 1
                    unk_cr_tok += req.cache_read
                elif TTL_5M_SECONDS < gap_s <= TTL_1H_SECONDS:
                    lost_reqs += 1
                    lost_tok += req.cache_read
                    lost_cost += req.cache_read * REWRITE_SAVING_5M_VS_READ
            if req.cache_write_1h > 0:
                prev_was_1h = True
            elif req.cache_write_5m > 0:
                prev_was_1h = False

    worst_net = (gross - lost_cost) - unk_cr_tok * REWRITE_SAVING_5M_VS_READ
    return _policies.cf_summary(ref_total, gross, lost_cost, total_cw_units, {
        "downgraded_write_1h_tokens": downgraded_cw1, "lost_hit_requests": lost_reqs,
        "lost_hit_tokens": lost_tok, "unknown_gap_requests": unk_reqs,
        "unknown_gap_cache_read_tokens": unk_cr_tok,
        "unknown_gap_worst_case_net_units": round(worst_net, 2),
        "unknown_gap_worst_case_pct_of_bill": round(worst_net * 100.0 / ref_total, 4) if ref_total > 0 else 0.0,
    })


def _eval_main_1h_subagent_target(
    sessions: Sequence[ObservedCacheSession],
    sess_gap_map: dict[tuple[int, int], tuple[Optional[float], bool]],
    prefix_gap_map: dict[tuple[int, int], tuple[Optional[float], bool, bool]],
    prefix_prev_state: dict[tuple[int, int], tuple[bool, int]],
    ref_total: float,
    total_cw_units: float,
    *,
    subagent_ttl: str,
) -> dict[str, Any]:
    """Policy (b): main sessions at 1h, subagents at 5m (or 1h companion)."""
    gross = extra_cost = 0.0
    downgraded_cw1 = upgraded_cw5 = lost_reqs = lost_tok = unk_reqs = unk_cr_tok = 0

    for sess in sessions:
        if sess.runtime != "claude":
            continue
        prev_req: Optional[ObservedCacheRequest] = None
        prev_obs_1h = False
        for req in (r for r in sess.requests if r.has_usage):
            key = (req.session_idx, req.req_index)
            s_gap, is_first = sess_gap_map[key]
            p_gap, p_first, _ = prefix_gap_map.get(key, (None, True, False))
            p_prev_1h, p_prev_cached = prefix_prev_state.get(key, (False, 0))
            use_cross = is_first and req.is_subagent and not p_first
            eff_gap = p_gap if use_cross else s_gap
            eff_prev_1h = p_prev_1h if use_cross else prev_obs_1h
            eff_prev_cached = p_prev_cached if use_cross else (prev_req.cached_after if prev_req else 0)
            want_1h = (not req.is_subagent) or (subagent_ttl == "1h")

            if want_1h:
                if req.cache_write_5m > 0:
                    upgraded_cw5 += req.cache_write_5m
                    extra_cost += req.cache_write_5m * WRITE_PREMIUM_1H_VS_5M
                    if (eff_gap is not None and TTL_5M_SECONDS < eff_gap <= TTL_1H_SECONDS
                            and not req.after_full_compaction and eff_prev_cached > 0):
                        gross += min(req.cache_write_5m, eff_prev_cached) * REWRITE_SAVING_5M_VS_READ
            else:
                if req.cache_write_1h > 0:
                    downgraded_cw1 += req.cache_write_1h
                    gross += req.cache_write_1h * WRITE_PREMIUM_1H_VS_5M
                if (not is_first or use_cross) and req.cache_read > 0 and eff_prev_1h and not req.after_full_compaction:
                    if eff_gap is None:
                        unk_reqs += 1
                        unk_cr_tok += req.cache_read
                    elif TTL_5M_SECONDS < eff_gap <= TTL_1H_SECONDS:
                        lost_reqs += 1
                        lost_tok += req.cache_read
                        extra_cost += req.cache_read * REWRITE_SAVING_5M_VS_READ

            if req.cache_write_1h > 0:
                prev_obs_1h = True
            elif req.cache_write_5m > 0:
                prev_obs_1h = False
            prev_req = req

    return _policies.cf_summary(ref_total, gross, extra_cost, total_cw_units, {
        "downgraded_write_1h_tokens": downgraded_cw1, "upgraded_write_5m_tokens": upgraded_cw5,
        "lost_hit_requests": lost_reqs, "lost_hit_tokens": lost_tok,
        "unknown_gap_requests": unk_reqs, "unknown_gap_cache_read_tokens": unk_cr_tok,
    })


def _eval_avoidable_breaks(
    break_events: Sequence[_BreakEvent], ref_total: float, total_cw_units: float, *, include_model_switches: bool,
) -> dict[str, Any]:
    kept = [ev for ev in break_events if include_model_switches or ev.subcause != "model_switch_break"]
    tok = sum(ev.rebuilt_tokens for ev in kept)
    gross = sum(ev.rebuilt_tokens * (ev.write_mult - MULT_READ) for ev in kept)
    return _policies.cf_summary(ref_total, gross, 0.0, total_cw_units, {
        "removed_break_events": len(kept), "removed_break_tokens": tok,
    })


def analyze_cache_ttl_folder(
    folder: Path, *, expect_oracle_v2: bool = False,
) -> tuple[dict[str, Any], list[Path]]:
    """Parse exported sessions in-memory, validate selection, and compute cache-TTL economics."""
    paths = list(_replay.exports(folder))
    if not paths:
        raise ValueError("no_transcripts")

    observed_sessions: list[ObservedCacheSession] = []
    runtime_counts: Counter = Counter()
    all_raw_reqs: list[list[_billing.RequestRecord]] = []
    total_full_compactions = total_partial_evictions = 0
    first_profiles: list[_prefix.FirstRequestPrefixProfile] = []

    for s_idx, path in enumerate(paths):
        obs = CacheTtlObserver(s_idx, path)
        sess = _sess.parse_session(path, observer=obs)
        if not sess.calls and sess.counts["api_requests"] == 0:
            continue
        rt = sess.runtime or "unknown"
        runtime_counts[rt] += 1
        all_raw_reqs.append(sess.requests)
        fc, pe = sess.counts["full_compactions"], sess.counts["partial_evictions"]
        total_full_compactions += fc
        total_partial_evictions += pe
        ordered = [obs.snapshots[r.req_index] for r in sess.requests if r.req_index in obs.snapshots]
        profile = None
        if rt == "claude":
            usage_reqs = [r for r in ordered if r.has_usage]
            if usage_reqs:
                last_ts = next((r.timestamp_s for r in reversed(usage_reqs) if r.timestamp_s is not None), None)
                last_ttl = 0.0
                for r in reversed(usage_reqs):
                    if r.cache_write_1h > r.cache_write_5m:
                        last_ttl = TTL_1H_SECONDS
                        break
                    if r.cache_write_5m > r.cache_write_1h:
                        last_ttl = TTL_5M_SECONDS
                        break
                profile = obs.prefix_tracker.build_profile(s_idx, usage_reqs[0], last_ts, last_ttl_s=last_ttl)
                first_profiles.append(profile)
        observed_sessions.append(ObservedCacheSession(
            s_idx, rt, obs.session_is_subagent, ordered, fc, pe, profile,
            is_automated_job=obs.session_is_automated,
            is_resumed_session=obs.session_is_resumed,
            is_tool_burst_hint=obs.session_is_tool_burst,
            project_key=obs._cwd_hash,
            explicit_ttl_override=obs.explicit_ttl_override,
        ))

    if not observed_sessions:
        raise ValueError("no_nonempty_sessions")

    billing = _billing.aggregate_billing(all_raw_reqs)
    dt, ru = billing["disjoint_tokens"], billing["reference_units"]
    reqs_with_usage = sum(1 for reqs in all_raw_reqs for r in reqs if r.has_usage)

    if expect_oracle_v2:
        actual_v2 = (
            len(observed_sessions), runtime_counts.get("claude", 0), runtime_counts.get("codex", 0),
            reqs_with_usage, dt["cache_read"], dt["cache_write_1h"], dt["cache_write_5m"],
            total_full_compactions, round(float(ru["total"]), 2),
        )
        expected_v2 = (
            ORACLE_V2_EXPECTED["sessions"], ORACLE_V2_EXPECTED["sessions_claude"], ORACLE_V2_EXPECTED["sessions_codex"],
            ORACLE_V2_EXPECTED["requests_with_usage"], ORACLE_V2_EXPECTED["cache_read"], ORACLE_V2_EXPECTED["cache_write_1h"],
            ORACLE_V2_EXPECTED["cache_write_5m"], ORACLE_V2_EXPECTED["full_compactions"], ORACLE_V2_EXPECTED["reference_units_total"],
        )
        if actual_v2 != expected_v2:
            raise SelectionValidationError("oracle_v2_selection_mismatch")

    ref_total = float(ru["total"])
    cw1_tok, cw5_tok = int(dt["cache_write_1h"]), int(dt["cache_write_5m"])
    cw_tot_tok = cw1_tok + cw5_tok
    cw_units = float(ru["cache_write_1h"]) + float(ru["cache_write_5m"])
    cr_units = float(ru["cache_read"])

    sess_gap_map, sess_gap_rep = _compute_session_gaps(observed_sessions)
    p_streams = _prefix_streams(observed_sessions)
    prefix_gap_map, prefix_prev_state, prefix_gap_rep = _compute_prefix_gaps(p_streams)
    writes_by_cause, break_events = _classify_writes(observed_sessions, sess_gap_map, ref_total)
    first_prefix_rep = _prefix.analyze_first_request_prefix_identity(first_profiles, ref_total)

    claude_session_streams = [[r for r in s.requests if r.has_usage] for s in observed_sessions if s.runtime == "claude"]
    prefix_gap_pairs = {k: (v[0], v[1]) for k, v in prefix_gap_map.items()}

    explicit_reqs = sum(len(st) for st in claude_session_streams)
    sub_reqs = sum(1 for st in claude_session_streams for r in st if r.is_subagent)
    sub_sessions = sum(1 for s in observed_sessions if s.is_subagent)
    max_5m_u = cw1_tok * WRITE_PREMIUM_1H_VS_5M
    obs_5_60_cr = sess_gap_rep["all_explicit_ttl"]["5m_to_60m"]["cache_read_tokens_in_bucket"]
    phys_w_to_r = cw1_tok * REWRITE_SAVING_1H_VS_READ + cw5_tok * REWRITE_SAVING_5M_VS_READ

    kw_hindsight = _policies.eval_keepwarm_hindsight(observed_sessions, sess_gap_map, ref_total, cw_units)
    kw_hindsight_1p = _policies.eval_keepwarm_hindsight(
        observed_sessions, sess_gap_map, ref_total, cw_units, offsets=(KEEPWARM_PING_OFFSETS[0],),
    )
    kw_causal = _policies.eval_keepwarm_causal_calibrated(
        observed_sessions, sess_gap_map, ref_total, cw_units,
        hindsight_net_units=float(kw_hindsight["net_units"]),
    )
    base_kw_h = _policies.eval_base_prefix_keepwarm_hindsight(
        first_profiles, ref_total, cw_units, assume_stabilized=False,
    )
    base_kw_c = _policies.eval_base_prefix_keepwarm_causal(
        first_profiles, ref_total, cw_units, assume_stabilized=False,
        hindsight_net_units=float(base_kw_h["net_units"]),
    )
    base_kw_sh = _policies.eval_base_prefix_keepwarm_hindsight(
        first_profiles, ref_total, cw_units, assume_stabilized=True,
    )
    base_kw_sc = _policies.eval_base_prefix_keepwarm_causal(
        first_profiles, ref_total, cw_units, assume_stabilized=True,
        hindsight_net_units=float(base_kw_sh["net_units"]),
    )
    adaptive_hindsight_cons = _policies.eval_adaptive_hindsight(
        observed_sessions, sess_gap_map, ref_total, cw_units, conservative_promotion=True,
    )
    adaptive_seg_causal = _policies.eval_adaptive_causal_segment_calibrated(
        observed_sessions, sess_gap_map, ref_total, cw_units,
    )
    adaptive_cohort_causal = _causal.eval_adaptive_causal_cohort_prestart(
        observed_sessions, sess_gap_map, ref_total, cw_units,
        hindsight_conservative_net=float(adaptive_hindsight_cons["net_units"]),
    )
    if float(adaptive_seg_causal["net_units"]) > 0.0:
        adaptive_best = dict(adaptive_seg_causal, selected_policy="c_adaptive_causal_segment_calibrated")
    elif float(adaptive_cohort_causal["net_units"]) > 0.0:
        adaptive_best = dict(adaptive_cohort_causal, selected_policy="c_adaptive_causal_cohort_prestart")
    else:
        adaptive_best = _policies.cf_summary(ref_total, 0.0, 0.0, cw_units, {"selected_policy": "abstain_keep_1h"})

    report: dict[str, Any] = {
        "schema_version": 2, "aggregates_only": True,
        "selection": {
            "validated_oracle_v2": bool(expect_oracle_v2), "sessions": len(observed_sessions),
            "sessions_by_runtime": {k: runtime_counts[k] for k in sorted(runtime_counts)},
            "main_sessions": len(observed_sessions) - sub_sessions, "subagent_sessions": sub_sessions,
            "requests_with_usage": reqs_with_usage, "explicit_ttl_requests": explicit_reqs, "subagent_requests": sub_reqs,
            "cache_read_tokens": int(dt["cache_read"]), "cache_write_1h_tokens": cw1_tok,
            "cache_write_5m_tokens": cw5_tok, "cache_write_total_tokens": cw_tot_tok,
            "full_compactions": total_full_compactions, "partial_evictions": total_partial_evictions,
            "reference_units_total": round(ref_total, 2), "cache_read_units": round(cr_units, 2),
            "cache_read_pct_of_bill": round(cr_units * 100.0 / ref_total, 4) if ref_total else 0.0,
            "cache_write_units": round(cw_units, 2),
            "cache_write_pct_of_bill": round(cw_units * 100.0 / ref_total, 4) if ref_total else 0.0,
        },
        "headroom": {
            "physical_write_to_read_units": round(phys_w_to_r, 2),
            "physical_write_to_read_pct_of_bill": round(phys_w_to_r * 100.0 / ref_total, 4) if ref_total else 0.0,
            "max_5m_downgrade_units": round(max_5m_u, 2),
            "max_5m_downgrade_pct_of_bill": round(max_5m_u * 100.0 / ref_total, 4) if ref_total else 0.0,
            "break_even_avoided_ratio": round(BREAK_EVEN_RATIO, 6),
            "break_even_avoided_tokens": round(cw1_tok * BREAK_EVEN_RATIO, 2),
            "observed_5m_to_60m_read_tokens": obs_5_60_cr,
            "observed_avoided_ratio": round(obs_5_60_cr / float(cw1_tok), 6) if cw1_tok > 0 else 0.0,
        },
        "gap_distribution": {"per_session": sess_gap_rep, "per_prefix": prefix_gap_rep},
        "writes_by_cause": writes_by_cause,
        "first_request_prefix_identity": first_prefix_rep,
        "counterfactuals": {
            "a_all_5m_session_gap": _eval_all_5m(claude_session_streams, sess_gap_map, ref_total, cw_units),
            "a_all_5m_prefix_gap": _eval_all_5m(list(p_streams.values()), prefix_gap_pairs, ref_total, cw_units),
            "b_main_1h_subagent_5m": _eval_main_1h_subagent_target(observed_sessions, sess_gap_map, prefix_gap_map, prefix_prev_state, ref_total, cw_units, subagent_ttl="5m"),
            "b_main_1h_subagent_1h": _eval_main_1h_subagent_target(observed_sessions, sess_gap_map, prefix_gap_map, prefix_prev_state, ref_total, cw_units, subagent_ttl="1h"),
            "c_adaptive_hindsight_suffix": _policies.eval_adaptive_hindsight(observed_sessions, sess_gap_map, ref_total, cw_units, conservative_promotion=False),
            "c_adaptive_hindsight_conservative": adaptive_hindsight_cons,
            "c_adaptive_causal_turn_boundary": _policies.eval_adaptive_causal_turn_boundary(observed_sessions, sess_gap_map, ref_total, cw_units),
            "c_adaptive_causal_ev_suffix": _policies.eval_adaptive_causal_ev_suffix(observed_sessions, sess_gap_map, ref_total, cw_units),
            "c_adaptive_causal_segment_calibrated": adaptive_seg_causal,
            "c_adaptive_causal_cohort_prestart": adaptive_cohort_causal,
            "c_adaptive_causal_best_conservative": adaptive_best,
            "d_avoidable_breaks_same_model": _eval_avoidable_breaks(break_events, ref_total, cw_units, include_model_switches=False),
            "d_avoidable_breaks_all": _eval_avoidable_breaks(break_events, ref_total, cw_units, include_model_switches=True),
            "e_keepwarm_hindsight_60m_to_120m": kw_hindsight,
            "e_keepwarm_hindsight_1ping": kw_hindsight_1p,
            "e_keepwarm_causal_approved": kw_causal,
            "f_base_keepwarm_hindsight": base_kw_h,
            "f_base_keepwarm_causal": base_kw_c,
            "f_base_keepwarm_stab_hindsight": base_kw_sh,
            "f_base_keepwarm_stab_causal": base_kw_sc,
        },
        "privacy_self_check": "passed",
    }
    return report, paths


def _format_buckets(lines: list[str], title: str, data: dict[str, Any]) -> None:
    lines.append(title)
    for b in GAP_BUCKETS:
        r = data[b]
        lines.append(f"    {b:14} reqs={r['requests']:5} ({r['pct_of_requests']:6.2f}%) cr={r['cache_read_tokens_in_bucket']:10} w1h={r['cache_write_1h_tokens_in_bucket']:9} w5m={r['cache_write_5m_tokens_in_bucket']:9}")


def format_cache_ttl_report(report: dict[str, Any]) -> str:
    """Format aggregates-only human-readable output with zero path separators."""
    sel, hr, gd = report["selection"], report["headroom"], report["gap_distribution"]
    wc, cf = report["writes_by_cause"], report["counterfactuals"]
    fp = report["first_request_prefix_identity"]
    fs, fl, ft = fp["first_request_summary"], fp["prefix_identity_lifetimes"], fp["to_owned_injection_ceiling"]
    lines = [
        "Cache TTL & Write Economics Oracle (aggregates only)",
        f"Selection: sessions={sel['sessions']} ({sel['sessions_by_runtime']}), main={sel['main_sessions']}, subagent={sel['subagent_sessions']}, reqs_with_usage={sel['requests_with_usage']}, explicit_ttl_reqs={sel['explicit_ttl_requests']}, subagent_reqs={sel['subagent_requests']}",
        f"Bill: ref_units={sel['reference_units_total']:.2f}, cache_reads={sel['cache_read_units']:.2f} ({sel['cache_read_pct_of_bill']:.2f}%), cache_writes={sel['cache_write_units']:.2f} ({sel['cache_write_pct_of_bill']:.2f}%), w1h={sel['cache_write_1h_tokens']}, w5m={sel['cache_write_5m_tokens']}",
        f"Headroom: max_5m_downgrade={hr['max_5m_downgrade_units']:.2f} ({hr['max_5m_downgrade_pct_of_bill']:.4f}%), break_even_tokens={hr['break_even_avoided_tokens']:.0f} ({hr['break_even_avoided_ratio'] * 100:.2f}%), observed_5_60m_reads={hr['observed_5m_to_60m_read_tokens']} ({hr['observed_avoided_ratio'] * 100:.2f}%)",
        "", "1. Gap Distribution (explicit-TTL requests)",
    ]
    _format_buckets(lines, "  Per-session:", gd["per_session"]["all_explicit_ttl"])
    _format_buckets(lines, f"  Per-prefix (distinct_prefixes={gd['per_prefix']['distinct_prefixes']}):", gd["per_prefix"]["all_explicit_ttl"])
    lines.extend(["", f"2. Cache Writes by Cause (reconciliation_ok={wc['reconciliation_ok']}, total_tokens={wc['total_write_tokens']}, total_units={wc['total_write_units']:.2f})"])
    for c in WRITE_CAUSES:
        r = wc[c]
        lines.append(f"    {c:26} events={r['events']:5} tokens={r['tokens']:10} units={r['units']:11.2f} (writes={r['pct_of_cache_writes']:6.2f}%, bill={r['pct_of_bill']:6.2f}%)")
    lines.append("  Cache-break subcauses (fine):")
    for sc in _prefix.FINE_BREAK_SUBCAUSES:
        r = wc["fine_break_subcauses"][sc]
        if r["events"] > 0 or sc in BREAK_SUBCAUSES:
            lines.append(f"    {sc:34} events={r['events']:5} tokens={r['tokens']:10} units={r['units']:11.2f} (bill={r['pct_of_bill']:6.2f}%)")
    lines.extend([
        "", "3. First-Request Cross-Session Prefix Identity",
        f"  First writes: {fs['first_requests_with_write']} of {fs['total_claude_first_requests']} (median={fs['first_request_write_tokens_median']}, mean={fs['first_request_write_tokens_mean']}, bill={fs['first_request_write_pct_of_bill']:.4f}%)",
        f"  Warm predecessors (<1h, same model): pairs={fs['warm_predecessor_pairs_within_1h']} (same_cwd={fs['warm_predecessor_same_cwd_within_1h']}, cross_cwd={fs['warm_predecessor_cross_cwd_within_1h']}, zero_cr={fs['warm_predecessor_zero_cache_read']}, partial_cr={fs['warm_predecessor_partial_cache_read']}, cr_share={fs['warm_predecessor_cache_read_share_pct']:.2f}%)",
        f"  Prefix lifetimes: captured={fl['sessions_with_captured_prefix_text']}, distinct_full={fl['distinct_full_prefix_hashes']}, clusters_ge_2={fl['identical_prefix_clusters_ge_2']}, lifetime_med_min={fl['identical_prefix_lifetime_median_min']:.2f}, lcp_med_tok={fl['lcp_before_divergence_median_tokens']}",
        f"  TO-owned ceiling: sessions_with_to={ft['sessions_with_to_prefix_content']}, to_first_div={ft['pairs_where_to_is_first_divergence']}, strict_ceiling={ft['strict_to_ceiling_units']:.2f} ({ft['strict_to_ceiling_pct_of_bill']:.4f}%), upper_bound={ft['upper_bound_to_involved_units']:.2f} ({ft['upper_bound_to_involved_pct_of_bill']:.4f}%)",
    ])
    lines.append("  Early divergence causes (warm pairs):")
    for dc in _prefix.DIVERGENCE_CAUSES:
        r = fp["early_divergence_causes"][dc]
        if r["pairs"] > 0:
            lines.append(f"    {dc:32} pairs={r['pairs']:4} ({r['pct_of_warm_pairs']:6.2f}%) tokens={r['write_tokens']:10} units={r['write_units']:11.2f} (bill={r['pct_of_bill']:6.2f}%)")
    mb = fp["mcp_divergence_breakdown"]
    lines.append(f"  MCP divergence 4-class split (reconciliation_ok={mb['reconciliation_ok']}, total_pairs={mb['total_mcp_pairs']}, units={mb['total_mcp_write_units']:.2f}, bill={mb['total_mcp_pct_of_bill']:.4f}%, late_connect_sessions={mb['sessions_with_late_mcp_connect']}):")
    for mc in _prefix._mcp.MCP_DIVERGENCE_CLASSES:
        r = mb[mc]
        extra = f" [same_cwd={r['same_cwd_pairs']}, cross_cwd={r['cross_cwd_pairs']}, late={r['late_connect_involved_pairs']}]" if mc == "mcp_different_server_set" else ""
        lines.append(f"    {mc:32} pairs={r['pairs']:4} ({r['pct_of_mcp_pairs']:6.2f}%) tokens={r['write_tokens']:10} units={r['write_units']:11.2f} (bill={r['pct_of_bill']:6.2f}%){extra}")
    ir = fp["identical_prefix_rewrites"]
    if ir["total_identical_pairs"] > 0:
        lines.append(f"  Identical captured prefix rewrites (reconciliation_ok={ir['reconciliation_ok']}, pairs={ir['total_identical_pairs']}, units={ir['total_write_units']:.2f}):")
        for isc in _prefix._mcp.IDENTICAL_REWRITE_SUBCAUSES:
            r = ir[isc]
            if r["pairs"] > 0:
                lines.append(f"    {isc:38} pairs={r['pairs']:4} ({r['pct_of_identical_pairs']:6.2f}%) units={r['write_units']:11.2f} (bill={r['pct_of_bill']:6.2f}%)")
    cs = fp["cold_first_requests_summary"]
    lines.append(
        f"  Cold first requests (no warm pred <=1h): count={cs['cold_first_requests_no_warm_pred']}, "
        f"tokens={cs['cold_first_request_write_tokens']}, units={cs['cold_first_request_write_units']:.2f} ({cs['cold_first_request_write_pct_of_bill']:.4f}%), "
        f"gaps[60-115m={cs['cold_gap_60m_to_115m']}, 115-175m={cs['cold_gap_115m_to_175m']}, gt175m_or_first={cs['cold_gap_gt_175m_or_first']}]"
    )
    lines.extend(["", "4. Counterfactual Policies (net units saved vs baseline; positive = cheaper)"])
    for key, label in (
        ("a_all_5m_session_gap", "(a) All-5m (session gap)"),
        ("a_all_5m_prefix_gap", "(a) All-5m (prefix gap)"),
        ("b_main_1h_subagent_5m", "(b) Main 1h + Subagent 5m"),
        ("b_main_1h_subagent_1h", "(b-alt) Main 1h + Subagent 1h"),
        ("c_adaptive_hindsight_suffix", "(c) Adaptive hindsight (suffix bound)"),
        ("c_adaptive_hindsight_conservative", "(c) Adaptive hindsight (conservative)"),
        ("c_adaptive_causal_turn_boundary", "(c) Adaptive causal (turn boundary)"),
        ("c_adaptive_causal_ev_suffix", "(c) Adaptive causal (EV suffix)"),
        ("c_adaptive_causal_segment_calibrated", "(c) Adaptive causal (segment calibrated)"),
        ("c_adaptive_causal_cohort_prestart", "(c) Adaptive causal (cohort pre-start)"),
        ("c_adaptive_causal_best_conservative", "(c) Adaptive causal (best conservative)"),
        ("d_avoidable_breaks_same_model", "(d) Avoidable breaks (same model)"),
        ("d_avoidable_breaks_all", "(d) Avoidable breaks (incl model switch)"),
        ("e_keepwarm_hindsight_60m_to_120m", "(e) Keepwarm hindsight (full schedule)"),
        ("e_keepwarm_hindsight_1ping", "(e) Keepwarm hindsight (1-ping only)"),
        ("e_keepwarm_causal_approved", "(e) Keepwarm causal (calibrated)"),
        ("f_base_keepwarm_hindsight", "(f) Base-prefix keepwarm hindsight (as-is)"),
        ("f_base_keepwarm_causal", "(f) Base-prefix keepwarm causal (as-is)"),
        ("f_base_keepwarm_stab_hindsight", "(f) Base-prefix keepwarm hindsight (stab)"),
        ("f_base_keepwarm_stab_causal", "(f) Base-prefix keepwarm causal (stab)"),
    ):
        r = cf[key]
        lines.append(f"  {label:42} gross={r['gross_saving_units']:11.2f} cost={r['lost_hit_or_extra_cost_units']:11.2f} net={r['net_units']:11.2f} ({r['pct_of_bill']:7.4f}% of bill)")
    coh_rep = cf.get("c_adaptive_causal_cohort_prestart", {}).get("by_cohort") or {}
    if coh_rep:
        lines.append("  Causal cohort pre-start breakdown (zero lookahead, 1.5x margin, auto-shutoff):")
        for cname in _causal.COHORT_NAMES:
            cr = coh_rep[cname]
            lines.append(
                f"    {cname:24} segs={cr['segments']:4} (5m={cr['segments_5m']:3}, 1h={cr['segments_1h']:3}) "
                f"state={cr['final_state']:10} shutoff={str(cr['shutoff_triggered']):5} "
                f"net={cr['net_units']:11.2f} ({cr['pct_of_bill']:7.4f}% of bill)"
            )
    lines.append(f"Privacy self-check: {report['privacy_self_check']}")
    return "\n".join(lines) + "\n"


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Privacy-safe aggregate cache-TTL & cache-break oracle.")
    parser.add_argument("folder", type=Path, help="Approved exported transcript directory.")
    parser.add_argument("--expect-oracle-v2", action="store_true")
    parser.add_argument("--aggregates-only", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        report, paths = analyze_cache_ttl_folder(args.folder, expect_oracle_v2=args.expect_oracle_v2)
        rendered = (json.dumps(report, indent=2, sort_keys=True) + "\n") if args.json else format_cache_ttl_report(report)
        _fmt.privacy_self_check(rendered, report, paths, allowed_strings=ALLOWED_REPORT_STRINGS, check_short=True)
    except SelectionValidationError:
        sys.stderr.write("cache-ttl-oracle: oracle_v2_selection_mismatch\n")
        return 3
    except _fmt.PrivacyCheckError:
        sys.stderr.write("cache-ttl-oracle: privacy_self_check_failed\n")
        return 4
    except Exception:
        sys.stderr.write("cache-ttl-oracle: evaluation_failed\n")
        return 2
    sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
