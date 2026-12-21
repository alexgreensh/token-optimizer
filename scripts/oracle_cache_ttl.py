#!/usr/bin/env python3
"""Real-session prompt-cache TTL & cache-break economics oracle (aggregates only).

Reuses scripts/bench_replay.py, scripts/oracle_workload_session.py,
scripts/oracle_workload_billing.py, and scripts/oracle_workload_format.py.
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
    from scripts import oracle_workload_billing as _billing
    from scripts import oracle_workload_format as _fmt
    from scripts import oracle_workload_session as _sess
except ImportError:
    if str(_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPTS_DIR))
    import bench_replay as _replay
    import oracle_workload_billing as _billing
    import oracle_workload_format as _fmt
    import oracle_workload_session as _sess

TTL_5M_SECONDS = 300.0
TTL_1H_SECONDS = 3600.0
MIN_CACHE_BREAK_TOKENS = 1024
MIN_CACHE_BREAK_DROP_FRACTION = 0.10

# Reference pricing: U = fresh + 0.1*cr + 1.25*w5m + 2.0*w1h + 5.0*out
MULT_READ, MULT_WRITE_5M, MULT_WRITE_1H, MULT_OUTPUT = 0.1, 1.25, 2.0, 5.0
WRITE_PREMIUM_1H_VS_5M = MULT_WRITE_1H - MULT_WRITE_5M   # 0.75
REWRITE_SAVING_5M_VS_READ = MULT_WRITE_5M - MULT_READ    # 1.15
REWRITE_SAVING_1H_VS_READ = MULT_WRITE_1H - MULT_READ    # 1.90
BREAK_EVEN_RATIO = WRITE_PREMIUM_1H_VS_5M / REWRITE_SAVING_5M_VS_READ  # 0.652174

# Keep-warm approved policy constants matching _measure/keepwarm_auto.py
KEEPWARM_MIN_CONTEXT = 100_000
KEEPWARM_REWRITE_SHARE = 0.73
KEEPWARM_MARGIN = 3.0
KEEPWARM_PING_OFFSETS = (3300.0, 6900.0)
KEEPWARM_PING_FRESH = 1000
KEEPWARM_PING_OUTPUT_EST = 64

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
    "schema_version", "aggregates_only", "selection", "headroom", "gap_distribution", "writes_by_cause", "counterfactuals", "privacy_self_check",
    "validated_oracle_v2", "sessions", "sessions_by_runtime", "main_sessions", "subagent_sessions", "requests_with_usage", "explicit_ttl_requests",
    "subagent_requests", "cache_read_tokens", "cache_write_1h_tokens", "cache_write_5m_tokens", "cache_write_total_tokens", "full_compactions",
    "partial_evictions", "reference_units_total", "cache_read_units", "cache_read_pct_of_bill", "cache_write_units", "cache_write_pct_of_bill",
    "claude", "codex", "unknown", "passed", "max_5m_downgrade_units", "max_5m_downgrade_pct_of_bill", "break_even_avoided_ratio",
    "break_even_avoided_tokens", "observed_5m_to_60m_read_tokens", "observed_avoided_ratio", "physical_write_to_read_units",
    "physical_write_to_read_pct_of_bill", "per_session", "per_prefix", "all_explicit_ttl", "main_only", "subagent_only", "codex_only",
    "distinct_prefixes", "cross_session_shared_hits_5m_to_60m", "cross_session_shared_tokens_5m_to_60m", "cross_session_shared_hits_gt_60m",
    "cross_session_shared_tokens_gt_60m", "lt_5m", "5m_to_60m", "gt_60m", "first_request", "unknown_gap", "requests", "pct_of_requests",
    "cache_read_tokens_in_bucket", "cache_write_1h_tokens_in_bucket", "cache_write_5m_tokens_in_bucket", "gap_expiry", "prefix_change_cache_break",
    "compaction", "incremental_append", "unknown_cause", "break_subcauses", "same_model_prefix_meta_change", "same_model_unexplained_break",
    "model_switch_break", "events", "tokens", "write_1h_tokens", "write_5m_tokens", "units", "pct_of_cache_writes", "pct_of_bill",
    "reconciliation_ok", "total_write_tokens", "total_write_units", "a_all_5m_session_gap", "a_all_5m_prefix_gap", "b_main_1h_subagent_5m",
    "b_main_1h_subagent_1h", "c_adaptive_hindsight_suffix", "c_adaptive_hindsight_conservative", "c_adaptive_causal_turn_boundary",
    "d_avoidable_breaks_same_model", "d_avoidable_breaks_all", "e_keepwarm_hindsight_60m_to_120m", "e_keepwarm_causal_approved",
    "baseline_units", "counterfactual_units", "gross_saving_units", "lost_hit_or_extra_cost_units", "net_units", "lost_hit_requests",
    "lost_hit_tokens", "unknown_gap_requests", "unknown_gap_cache_read_tokens", "unknown_gap_worst_case_net_units",
    "unknown_gap_worst_case_pct_of_bill", "downgraded_write_1h_tokens", "upgraded_write_5m_tokens", "promoted_prefix_tokens",
    "one_h_chosen_requests", "five_m_chosen_requests", "removed_break_events", "removed_break_tokens", "pings", "avoided_cold_rebuilds",
    "ping_cost_units",
})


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


class CacheTtlObserver:
    """In-memory single-pass observer attached to oracle_workload_session.parse_session."""

    def __init__(self, session_idx: int, path: Path) -> None:
        self.session_idx = session_idx
        self.path_is_subagent = path.parent.name == "subagents" or path.stem.startswith("agent-")
        self.session_is_subagent = self.path_is_subagent
        self.snapshots: dict[int, ObservedCacheRequest] = {}
        self._last_ts: Optional[float] = None
        self._cwd_hash = _hash_key("unknown_cwd")
        self._last_user_was_tool_result = False
        self._after_partial_pending = False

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
        if row.get("type") == "user" and isinstance(row.get("message"), dict):
            content = row["message"].get("content")
            if isinstance(content, list) and any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
                self._last_user_was_tool_result = True
            elif row.get("isCompactSummary") is not True and row.get("isMeta") is not True:
                self._last_user_was_tool_result = False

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
        return ObservedCacheRequest(
            self.session_idx, rec.req_index, ts if ts is not None else (prev.timestamp_s if prev else None),
            rec.runtime, is_sub, model_hash, prefix_key, rec.prefix_tokens, rec.epoch_full, rec.epoch_any,
            rec.after_full_compaction, after_partial,
            prev.prev_was_tool_result if prev else self._last_user_was_tool_result,
            emits_tool or (prev.emits_tool_use if prev else False), rec.has_usage,
            rec.fresh_input, rec.cache_read, rec.cache_write_5m, rec.cache_write_1h, rec.output,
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


def _classify_writes(
    sessions: Sequence[ObservedCacheSession],
    sess_gap_map: dict[tuple[int, int], tuple[Optional[float], bool]],
    ref_total: float,
) -> tuple[dict[str, Any], list[_BreakEvent]]:
    """Decompose every cache-write token into disjoint causes summing to 100% of writes."""
    causes = {c: {"events": 0, "tokens": 0, "write_1h_tokens": 0, "write_5m_tokens": 0, "units": 0.0} for c in WRITE_CAUSES}
    subcauses = {sc: {"events": 0, "tokens": 0, "units": 0.0} for sc in BREAK_SUBCAUSES}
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
                        _credit("prefix_change_cache_break", rebuilt, cw1_share, count_event=True)
                        w1 = int(round(rebuilt * cw1_share))
                        subcauses[sc]["events"] += 1
                        subcauses[sc]["tokens"] += rebuilt
                        subcauses[sc]["units"] += w1 * MULT_WRITE_1H + (rebuilt - w1) * MULT_WRITE_5M
                        break_events.append(_BreakEvent(req.session_idx, req.req_index, rebuilt, _write_mult_for_req(req), sc))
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
    for bucket in (*causes.values(), *subcauses.values()):
        bucket["pct_of_cache_writes"] = round(bucket["tokens"] * 100.0 / total_cw_tokens, 4) if total_cw_tokens else 0.0
        bucket["pct_of_bill"] = round(bucket["units"] * 100.0 / ref_total, 4) if ref_total else 0.0
        bucket["units"] = round(bucket["units"], 2)

    report = {
        "reconciliation_ok": reconciled, "total_write_tokens": total_cw_tokens,
        "total_write_units": round(total_cw_units, 2), "break_subcauses": subcauses,
    }
    report.update(causes)
    return report, break_events


def _cf_summary(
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
    return _cf_summary(ref_total, gross, lost_cost, total_cw_units, {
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

    return _cf_summary(ref_total, gross, extra_cost, total_cw_units, {
        "downgraded_write_1h_tokens": downgraded_cw1, "upgraded_write_5m_tokens": upgraded_cw5,
        "lost_hit_requests": lost_reqs, "lost_hit_tokens": lost_tok,
        "unknown_gap_requests": unk_reqs, "unknown_gap_cache_read_tokens": unk_cr_tok,
    })


def _eval_adaptive_hindsight(
    sessions: Sequence[ObservedCacheSession],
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
                use_1h = bool(next_needs_1h and (req.cache_write_total * WRITE_PREMIUM_1H_VS_5M < nxt.cache_read * REWRITE_SAVING_5M_VS_READ))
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
            segments: list[list[ObservedCacheRequest]] = []
            cur: list[ObservedCacheRequest] = []
            for req in usage_reqs:
                gap_s, _ = sess_gap_map[(req.session_idx, req.req_index)]
                if cur and (req.after_full_compaction or (gap_s is not None and gap_s > TTL_1H_SECONDS)):
                    segments.append(cur)
                    cur = []
                cur.append(req)
            if cur:
                segments.append(cur)
            for seg in segments:
                seg_cw1 = sum(r.cache_write_1h for r in seg)
                seg_cw5 = sum(r.cache_write_5m for r in seg)
                seg_lost = [r.cache_read for r in seg[1:] if r.cache_read > 0 and (g := sess_gap_map[(r.session_idx, r.req_index)][0]) is not None and TTL_5M_SECONDS < g <= TTL_1H_SECONDS]
                seg_lost_tok = sum(seg_lost)
                if (seg_cw1 * WRITE_PREMIUM_1H_VS_5M - seg_lost_tok * REWRITE_SAVING_5M_VS_READ) > (-seg_cw5 * WRITE_PREMIUM_1H_VS_5M):
                    chosen_5m += len(seg)
                    downgraded_cw1 += seg_cw1
                    gross += seg_cw1 * WRITE_PREMIUM_1H_VS_5M
                    lost_reqs += len(seg_lost)
                    lost_tok += seg_lost_tok
                    extra_cost += seg_lost_tok * REWRITE_SAVING_5M_VS_READ
                else:
                    chosen_1h += len(seg)
                    extra_cost += seg_cw5 * WRITE_PREMIUM_1H_VS_5M

    return _cf_summary(ref_total, gross, extra_cost, total_cw_units, {
        "downgraded_write_1h_tokens": downgraded_cw1, "promoted_prefix_tokens": promoted_tok,
        "lost_hit_requests": lost_reqs, "lost_hit_tokens": lost_tok,
        "one_h_chosen_requests": chosen_1h, "five_m_chosen_requests": chosen_5m,
    })


def _eval_adaptive_causal(
    sessions: Sequence[ObservedCacheSession],
    sess_gap_map: dict[tuple[int, int], tuple[Optional[float], bool]],
    ref_total: float,
    total_cw_units: float,
) -> dict[str, Any]:
    """Policy (c) causal online predictor (ZERO lookahead):
    Uses 5m during rapid tool-result bursts (prev_was_tool_result & prev_gap <= 5m) when
    causal pause rate is < 10%; uses 1h on fresh human turns or after pauses. Charges full
    1.15 * cache_read lost-hit cost whenever a 5m-chosen request precedes a 5-60m pause.
    """
    gross = extra_cost = 0.0
    downgraded_cw1 = lost_reqs = lost_tok = chosen_1h = chosen_5m = 0

    for sess in sessions:
        if sess.runtime != "claude":
            continue
        sim_prev_ttl = TTL_1H_SECONDS
        prev_gap: Optional[float] = None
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
            prev_gap = gap_s
            prev_was_tool = req.prev_was_tool_result

    return _cf_summary(ref_total, gross, extra_cost, total_cw_units, {
        "downgraded_write_1h_tokens": downgraded_cw1, "lost_hit_requests": lost_reqs,
        "lost_hit_tokens": lost_tok, "one_h_chosen_requests": chosen_1h,
        "five_m_chosen_requests": chosen_5m,
    })


def _eval_avoidable_breaks(
    break_events: Sequence[_BreakEvent], ref_total: float, total_cw_units: float, *, include_model_switches: bool,
) -> dict[str, Any]:
    kept = [ev for ev in break_events if include_model_switches or ev.subcause != "model_switch_break"]
    tok = sum(ev.rebuilt_tokens for ev in kept)
    gross = sum(ev.rebuilt_tokens * (ev.write_mult - MULT_READ) for ev in kept)
    return _cf_summary(ref_total, gross, 0.0, total_cw_units, {
        "removed_break_events": len(kept), "removed_break_tokens": tok,
    })


def _eval_keepwarm(
    sessions: Sequence[ObservedCacheSession],
    sess_gap_map: dict[tuple[int, int], tuple[Optional[float], bool]],
    ref_total: float,
    total_cw_units: float,
    *,
    hindsight: bool,
) -> dict[str, Any]:
    """Policy (e): keepwarm counterfactual on >60m gaps for already-1h Claude main sessions."""
    gross = ping_cost = 0.0
    pings = avoided = 0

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
            one_ping_u = ctx * MULT_READ + KEEPWARM_PING_FRESH + KEEPWARM_PING_OUTPUT_EST * MULT_OUTPUT
            if hindsight:
                if (nxt is not None and not nxt.after_full_compaction and nxt_gap is not None
                        and TTL_1H_SECONDS < nxt_gap <= 2 * TTL_1H_SECONDS and nxt.cache_write_total > 0):
                    rebuilt = min(nxt.cache_write_total, max(0, ctx - nxt.cache_read))
                    saving_u = rebuilt * (_write_mult_for_req(nxt) - MULT_READ)
                    if saving_u > one_ping_u:
                        pings += 1
                        ping_cost += one_ping_u
                        gross += saving_u
                        avoided += 1
            else:
                for offset in KEEPWARM_PING_OFFSETS:
                    if nxt_gap is not None and nxt_gap <= offset:
                        break
                    if ctx * KEEPWARM_REWRITE_SHARE * REWRITE_SAVING_1H_VS_READ < KEEPWARM_MARGIN * one_ping_u:
                        break
                    pings += 1
                    ping_cost += one_ping_u
                    if (nxt is not None and not nxt.after_full_compaction and nxt_gap is not None
                            and TTL_1H_SECONDS < nxt_gap <= offset + TTL_1H_SECONDS):
                        rebuilt = min(nxt.cache_write_total, max(0, ctx - nxt.cache_read))
                        gross += rebuilt * (_write_mult_for_req(nxt) - MULT_READ)
                        avoided += 1
                        break

    return _cf_summary(ref_total, gross, ping_cost, total_cw_units, {
        "pings": pings, "avoided_cold_rebuilds": avoided, "ping_cost_units": round(ping_cost, 2),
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
        observed_sessions.append(ObservedCacheSession(s_idx, rt, obs.session_is_subagent, ordered, fc, pe))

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

    claude_session_streams = [[r for r in s.requests if r.has_usage] for s in observed_sessions if s.runtime == "claude"]
    prefix_gap_pairs = {k: (v[0], v[1]) for k, v in prefix_gap_map.items()}

    explicit_reqs = sum(len(st) for st in claude_session_streams)
    sub_reqs = sum(1 for st in claude_session_streams for r in st if r.is_subagent)
    sub_sessions = sum(1 for s in observed_sessions if s.is_subagent)
    max_5m_u = cw1_tok * WRITE_PREMIUM_1H_VS_5M
    obs_5_60_cr = sess_gap_rep["all_explicit_ttl"]["5m_to_60m"]["cache_read_tokens_in_bucket"]
    phys_w_to_r = cw1_tok * REWRITE_SAVING_1H_VS_READ + cw5_tok * REWRITE_SAVING_5M_VS_READ

    report: dict[str, Any] = {
        "schema_version": 1, "aggregates_only": True,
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
        "counterfactuals": {
            "a_all_5m_session_gap": _eval_all_5m(claude_session_streams, sess_gap_map, ref_total, cw_units),
            "a_all_5m_prefix_gap": _eval_all_5m(list(p_streams.values()), prefix_gap_pairs, ref_total, cw_units),
            "b_main_1h_subagent_5m": _eval_main_1h_subagent_target(observed_sessions, sess_gap_map, prefix_gap_map, prefix_prev_state, ref_total, cw_units, subagent_ttl="5m"),
            "b_main_1h_subagent_1h": _eval_main_1h_subagent_target(observed_sessions, sess_gap_map, prefix_gap_map, prefix_prev_state, ref_total, cw_units, subagent_ttl="1h"),
            "c_adaptive_hindsight_suffix": _eval_adaptive_hindsight(observed_sessions, sess_gap_map, ref_total, cw_units, conservative_promotion=False),
            "c_adaptive_hindsight_conservative": _eval_adaptive_hindsight(observed_sessions, sess_gap_map, ref_total, cw_units, conservative_promotion=True),
            "c_adaptive_causal_turn_boundary": _eval_adaptive_causal(observed_sessions, sess_gap_map, ref_total, cw_units),
            "d_avoidable_breaks_same_model": _eval_avoidable_breaks(break_events, ref_total, cw_units, include_model_switches=False),
            "d_avoidable_breaks_all": _eval_avoidable_breaks(break_events, ref_total, cw_units, include_model_switches=True),
            "e_keepwarm_hindsight_60m_to_120m": _eval_keepwarm(observed_sessions, sess_gap_map, ref_total, cw_units, hindsight=True),
            "e_keepwarm_causal_approved": _eval_keepwarm(observed_sessions, sess_gap_map, ref_total, cw_units, hindsight=False),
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
    lines.append("  Cache-break subcauses:")
    for sc in BREAK_SUBCAUSES:
        r = wc["break_subcauses"][sc]
        lines.append(f"    {sc:30} events={r['events']:5} tokens={r['tokens']:10} units={r['units']:11.2f} (bill={r['pct_of_bill']:6.2f}%)")
    lines.extend(["", "3. Counterfactual Policies (net units saved vs baseline; positive = cheaper)"])
    for key, label in (
        ("a_all_5m_session_gap", "(a) All-5m (session gap)"),
        ("a_all_5m_prefix_gap", "(a) All-5m (prefix gap)"),
        ("b_main_1h_subagent_5m", "(b) Main 1h + Subagent 5m"),
        ("b_main_1h_subagent_1h", "(b-alt) Main 1h + Subagent 1h"),
        ("c_adaptive_hindsight_suffix", "(c) Adaptive hindsight (suffix bound)"),
        ("c_adaptive_hindsight_conservative", "(c) Adaptive hindsight (conservative)"),
        ("c_adaptive_causal_turn_boundary", "(c) Adaptive causal (turn boundary)"),
        ("d_avoidable_breaks_same_model", "(d) Avoidable breaks (same model)"),
        ("d_avoidable_breaks_all", "(d) Avoidable breaks (incl model switch)"),
        ("e_keepwarm_hindsight_60m_to_120m", "(e) Keepwarm hindsight (60-120m)"),
        ("e_keepwarm_causal_approved", "(e) Keepwarm causal (approved rules)"),
    ):
        r = cf[key]
        lines.append(f"  {label:40} gross={r['gross_saving_units']:11.2f} cost={r['lost_hit_or_extra_cost_units']:11.2f} net={r['net_units']:11.2f} ({r['pct_of_bill']:7.4f}% of bill)")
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
