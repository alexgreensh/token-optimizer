#!/usr/bin/env python3
"""Real-session milestone-compaction oracle evaluator (aggregates only, fail-closed privacy).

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
import re
import statistics
import sys
from typing import Any, Optional, Sequence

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

DEFAULT_THRESHOLDS: tuple[int, ...] = (150_000, 200_000, 250_000, 300_000)

ORACLE_V2_EXPECTED = {
    "sessions": 12,
    "sessions_claude": 9,
    "sessions_codex": 3,
    "requests_with_usage": 3211,
    "cache_read": 993_288_646,
    "cache_write_1h": 11_134_861,
    "cache_write_5m": 0,
    "full_compactions": 5,
    "reference_units_total": 136_669_641.60,
}

TARGET_TEN_PCT_RATIO = 0.10
SURVIVAL_MIN_OBSERVATIONS = 10

SCENARIO_ASSUMPTIONS: dict[str, dict[str, float | int]] = {
    "low": {"retained_ratio": 0.20, "retained_floor": 20_000, "summary_output_tokens": 10_000, "recovery_reread_frac": 0.05, "recovery_carry_hits": 2},
    "base": {"retained_ratio": 0.25, "retained_floor": 25_000, "summary_output_tokens": 20_000, "recovery_reread_frac": 0.15, "recovery_carry_hits": 5},
    "high": {"retained_ratio": 0.35, "retained_floor": 35_000, "summary_output_tokens": 30_000, "recovery_reread_frac": 0.30, "recovery_carry_hits": 10},
}

_MUTATING_TOOLS = frozenset({
    "Edit", "Write", "MultiEdit", "NotebookEdit", "apply_patch", "Bash",
})

_VERIFICATION_CMD_RE = re.compile(
    r"\b(?:pytest|unittest|jest|vitest|cargo\s+test|go\s+test|"
    r"(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?test|tsc|mypy|ruff|flake8|eslint|rspec|make\s+test)\b",
    re.IGNORECASE,
)

_QUESTION_TAIL_RE = re.compile(r"\?\s*$")

# Strict static allowlist for every dict key and string value in the emitted report.
ALLOWED_REPORT_STRINGS: frozenset[str] = frozenset({
    # Top-level and section keys
    "schema_version", "aggregates_only", "selection", "calibration", "scenarios_spec",
    "thresholds", "by_threshold", "hindsight_ceiling", "holdout", "privacy_self_check",
    # Selection keys
    "validated_oracle_v2", "sessions", "sessions_by_runtime", "claude", "codex", "unknown",
    "requests_with_usage", "cache_read_tokens", "cache_write_1h_tokens", "cache_write_5m_tokens",
    "full_compactions", "reference_units_total", "ten_percent_target_units",
    "perfect_cache_read_units",
    # Calibration keys
    "observed_full_compactions", "survival_model_min_required", "survival_model_confident",
    "observed_pre_tokens_median", "observed_post_tokens_median", "observed_retained_ratio_median",
    # Scenario keys
    "low", "base", "high", "retained_ratio", "retained_floor", "summary_output_tokens",
    "recovery_reread_frac", "recovery_carry_hits",
    # Per-threshold keys
    "threshold", "sessions_covered", "crossings", "eligible_boundaries", "refused_boundaries",
    "unknown_boundaries", "blocker_counts", "removed_cached_tokens", "removed_cached_tokens_mean",
    "later_requests", "full_equivalent_hits", "mean_full_equivalent_hits",
    "gross_units", "summary_units", "rebuild_units", "recovery_units", "total_cost_units",
    "net_units", "pct_of_reference_bill", "scenarios", "break_even_distribution",
    "p25", "median", "mean", "p75", "max", "clearing_count", "total_boundaries",
    "retention_coverage", "checked", "total", "pct", "delayed_recovery_failures",
    "outcome_regressions", "trial_verdict",
    # Hindsight / holdout keys
    "boundaries", "cost_units", "train_sessions", "holdout_sessions",
    "selected_threshold", "holdout_boundaries", "holdout_net_units",
    "holdout_pct_of_reference_bill", "holdout_verdict",
    # Blocker labels and verdicts
    "open_tool_call", "open_mutation", "incomplete_batch", "failing_check_mid_fix",
    "unanswered_question", "no_progress", "unknown_work_state", "missing_completion_evidence",
    "zero_cached_prefix", "pass", "reject", "passed", "insufficient_sessions",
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


def _hash_target(text: str) -> str:
    return hashlib.sha256(text.strip().lower().encode("utf-8", errors="replace")).hexdigest()[:16]


@dataclass
class ObservedRequest:
    req_index: int
    timestamp_s: Optional[float]
    runtime: str
    raw_model: str
    safe_model: str
    epoch_full: int
    epoch_any: int
    after_full_compaction: bool
    branch_changed: bool
    has_usage: bool
    fresh_input: int
    raw_input: int
    cache_read: int
    cache_write_5m: int
    cache_write_1h: int
    output: int
    reasoning_output: int
    full_input: int
    prefix_tokens: int
    # Safety & work-state evidence observed at this request
    work_state_observable: bool
    open_tool_calls: int
    open_mutations: int
    incomplete_batch: bool
    unresolved_failed_checks: int
    unanswered_question: bool
    has_completion_evidence: bool
    completed_tool_calls: int
    user_turns: int
    decisions_observed: int
    summary_observed_at_boundary: bool


@dataclass
class ObservedSession:
    runtime: str
    requests: list[ObservedRequest] = field(default_factory=list)
    full_compactions: int = 0
    observed_compaction_pairs: list[tuple[int, int]] = field(default_factory=list)
    has_1h_writes: bool = False
    has_5m_writes: bool = False


class MilestoneObserver:
    """In-memory single-pass observer attached to oracle_workload_session.parse_session."""

    def __init__(self) -> None:
        self.snapshots: dict[int, ObservedRequest] = {}
        self.current_branch: Optional[str] = None
        self.branch_changed_pending = False
        self.work_state_events = self.user_turns = self.completed_tools = self.decisions_count = self.last_req_full_input = 0
        self.open_tools: dict[str, tuple[str, bool]] = {}
        self.failed_check_targets: set[str] = set()
        self.last_assistant_question = self.last_clean_completion = self.summary_seen_for_epoch = False
        self.pending_pre_compact_tokens: Optional[int] = None
        self.compaction_pairs: list[tuple[int, int]] = []
        self._last_ts: Optional[float] = None

    def _extract_ts(self, row: dict[str, Any]) -> Optional[float]:
        for key in ("timestamp", "ts", "created_at"):
            val = row.get(key)
            if val:
                ts = _parse_ts_seconds(val)
                if ts is not None:
                    self._last_ts = ts
                    return ts
        payload = row.get("payload")
        if isinstance(payload, dict):
            for key in ("timestamp", "ts"):
                if payload.get(key):
                    ts = _parse_ts_seconds(payload[key])
                    if ts is not None:
                        self._last_ts = ts
                        return ts
        return self._last_ts

    def on_row(self, row: dict[str, Any], raw_line: str, line_no: int, session_cwd: str) -> None:
        self._extract_ts(row)
        branch = row.get("gitBranch")
        payload = row.get("payload") if isinstance(row.get("payload"), dict) else None
        if not branch and payload:
            git_info = payload.get("git")
            if isinstance(git_info, dict):
                branch = git_info.get("branch")
        if isinstance(branch, str) and branch.strip():
            b_norm = branch.strip()
            if self.current_branch is not None and b_norm != self.current_branch:
                self.branch_changed_pending = True
            self.current_branch = b_norm

        rtype = row.get("type")
        if rtype == "system" and row.get("subtype") == "compact_boundary":
            meta = row.get("compactMetadata") if isinstance(row.get("compactMetadata"), dict) else {}
            pre_tok = _sess.safe_int(meta.get("preTokens"))
            post_tok = _sess.safe_int(meta.get("postTokens"))
            if pre_tok and post_tok:
                self.compaction_pairs.append((pre_tok, post_tok))
                self.pending_pre_compact_tokens = None
            elif pre_tok:
                self.pending_pre_compact_tokens = pre_tok
            elif self.last_req_full_input > 0:
                self.pending_pre_compact_tokens = self.last_req_full_input

        if row.get("isCompactSummary") is True or rtype == "compacted":
            self.summary_seen_for_epoch = True

        if rtype == "user" and isinstance(row.get("message"), dict) and row.get("isCompactSummary") is not True:
            self.work_state_events += 1
            ucontent = row["message"].get("content")
            has_tool_res = isinstance(ucontent, list) and any(
                isinstance(b, dict) and b.get("type") == "tool_result" for b in ucontent
            )
            if not has_tool_res:
                self.user_turns += 1
                self.last_assistant_question = False
                if not self.open_tools and not self.failed_check_targets:
                    self.last_clean_completion = True

        elif rtype == "assistant" and isinstance(row.get("message"), dict):
            self.work_state_events += 1
            acontent = row["message"].get("content")
            if isinstance(acontent, list):
                has_tool_use = False
                text_parts: list[str] = []
                for blk in acontent:
                    if not isinstance(blk, dict):
                        continue
                    bkind = blk.get("type")
                    if bkind == "tool_use":
                        has_tool_use = True
                    elif bkind == "text" and isinstance(blk.get("text"), str):
                        text_parts.append(blk["text"])
                joined = "\n".join(text_parts).strip()
                if joined and not has_tool_use:
                    self.last_assistant_question = bool(_QUESTION_TAIL_RE.search(joined))
                    if not self.last_assistant_question and not self.open_tools and not self.failed_check_targets:
                        self.last_clean_completion = True
                    if re.search(r"\b(?:decided|decision|we will use|chosen|keeping)\b", joined, re.IGNORECASE):
                        self.decisions_count += 1
                elif has_tool_use:
                    self.last_clean_completion = False

        elif rtype == "response_item" and payload:
            self.work_state_events += 1
            ptype = payload.get("type")
            if ptype == "message":
                role = payload.get("role")
                txt = _replay.size_content(payload.get("content", "")).clean_text.strip()
                if role == "user" and txt and not txt.startswith(_parse._INJECTED_CODEX_PREFIXES):
                    self.user_turns += 1
                    self.last_assistant_question = False
                    if not self.open_tools and not self.failed_check_targets:
                        self.last_clean_completion = True
                elif role == "assistant" and txt:
                    self.last_assistant_question = bool(_QUESTION_TAIL_RE.search(txt))
                    if not self.last_assistant_question and not self.open_tools and not self.failed_check_targets:
                        self.last_clean_completion = True

    def on_boundary(self, btype: str, epoch_full: int, epoch_any: int) -> None:
        if btype == "full_compaction":
            if self.pending_pre_compact_tokens is None and self.last_req_full_input > 0:
                self.pending_pre_compact_tokens = self.last_req_full_input
            self.summary_seen_for_epoch = False

    def on_tool_start(self, host: str, key: str, name: str, args: dict[str, Any], batch_id: int, row: dict[str, Any]) -> None:
        self.work_state_events += 1
        is_mut = name in _MUTATING_TOOLS
        self.open_tools[key] = (name, is_mut)
        self.last_clean_completion = False
        if name in ("AskUserQuestion", "ask_question"):
            self.last_assistant_question = True
        if self.snapshots:
            cur_snap = self.snapshots[max(self.snapshots)]
            cur_snap.open_tool_calls = max(cur_snap.open_tool_calls, len(self.open_tools))
            cur_snap.open_mutations = max(
                cur_snap.open_mutations,
                sum(1 for _, m in self.open_tools.values() if m),
            )
            cur_snap.incomplete_batch = True
            cur_snap.has_completion_evidence = False
            if name in ("AskUserQuestion", "ask_question"):
                cur_snap.unanswered_question = True

    def on_tool_result(
        self,
        host: str,
        key: str,
        call: Any,
        raw: str,
        rec_call: Any,
        batch_id: int,
        row: dict[str, Any],
    ) -> None:
        self.work_state_events += 1
        self.open_tools.pop(key, None)
        self.completed_tools += 1
        if call.name in ("AskUserQuestion", "ask_question"):
            self.last_assistant_question = False
        if call.name == "Bash":
            cmd = str(call.args.get("command") or "")
            if _VERIFICATION_CMD_RE.search(cmd):
                tkey = _hash_target(cmd)
                if rec_call.error:
                    self.failed_check_targets.add(tkey)
                else:
                    self.failed_check_targets.discard(tkey)

    def _snapshot(self, rec: _billing.RequestRecord, row: dict[str, Any], pending: dict[str, Any]) -> ObservedRequest:
        open_cnt = max(len(self.open_tools), len(pending))
        open_mut = sum(1 for _, is_mut in self.open_tools.values() if is_mut)
        if len(pending) > len(self.open_tools):
            open_mut += sum(1 for c in pending.values() if getattr(c, "name", "") in _MUTATING_TOOLS)
        snap = ObservedRequest(
            req_index=rec.req_index, timestamp_s=self._extract_ts(row), runtime=rec.runtime,
            raw_model=rec.raw_model, safe_model=rec.safe_model, epoch_full=rec.epoch_full,
            epoch_any=rec.epoch_any, after_full_compaction=rec.after_full_compaction,
            branch_changed=self.branch_changed_pending, has_usage=rec.has_usage,
            fresh_input=rec.fresh_input, raw_input=rec.raw_input, cache_read=rec.cache_read,
            cache_write_5m=rec.cache_write_5m, cache_write_1h=rec.cache_write_1h,
            output=rec.output, reasoning_output=rec.reasoning_output,
            full_input=rec.full_input, prefix_tokens=rec.prefix_tokens,
            work_state_observable=self.work_state_events > 0, open_tool_calls=open_cnt,
            open_mutations=open_mut, incomplete_batch=open_cnt > 0,
            unresolved_failed_checks=len(self.failed_check_targets),
            unanswered_question=self.last_assistant_question,
            has_completion_evidence=bool(self.last_clean_completion and open_cnt == 0 and not self.failed_check_targets and not self.last_assistant_question),
            completed_tool_calls=self.completed_tools, user_turns=self.user_turns,
            decisions_observed=self.decisions_count, summary_observed_at_boundary=self.summary_seen_for_epoch,
        )
        self.branch_changed_pending = False
        return snap

    def on_request_created(self, rec: _billing.RequestRecord, row: dict[str, Any], pending: dict[str, Any]) -> None:
        snap = self._snapshot(rec, row, pending)
        self.snapshots[rec.req_index] = snap
        if rec.has_usage and rec.full_input > 0:
            if self.pending_pre_compact_tokens is not None and rec.after_full_compaction:
                self.compaction_pairs.append((self.pending_pre_compact_tokens, rec.full_input))
                self.pending_pre_compact_tokens = None
            self.last_req_full_input = rec.full_input

    def on_request_updated(self, rec: _billing.RequestRecord, row: dict[str, Any], pending: dict[str, Any]) -> None:
        snap = self.snapshots.get(rec.req_index)
        if snap is None:
            self.on_request_created(rec, row, pending)
            return
        snap.has_usage = rec.has_usage
        snap.fresh_input = rec.fresh_input
        snap.raw_input = rec.raw_input
        snap.cache_read = rec.cache_read
        snap.cache_write_5m = rec.cache_write_5m
        snap.cache_write_1h = rec.cache_write_1h
        snap.output = rec.output
        snap.reasoning_output = rec.reasoning_output
        snap.full_input = rec.full_input
        if rec.has_usage and rec.full_input > 0:
            if self.pending_pre_compact_tokens is not None and rec.after_full_compaction:
                self.compaction_pairs.append((self.pending_pre_compact_tokens, rec.full_input))
                self.pending_pre_compact_tokens = None
            self.last_req_full_input = rec.full_input

    def on_session_end(self, session: _sess.SessionData, pending: dict[str, Any]) -> None:
        pass


def _req_reference_units(r: ObservedRequest) -> float:
    return (
        r.fresh_input * 1.0
        + r.cache_read * 0.1
        + r.cache_write_5m * 1.25
        + r.cache_write_1h * 2.0
        + r.output * 5.0
    )


def _write_multiplier(req: ObservedRequest, sess: ObservedSession) -> float:
    if req.runtime == "codex":
        return 1.0
    if req.cache_write_1h > 0 or sess.has_1h_writes:
        return 2.0
    if req.cache_write_5m > 0 or sess.has_5m_writes:
        return 1.25
    return 2.0


def _is_epoch_reset(prev: Optional[ObservedRequest], cur: ObservedRequest) -> bool:
    if cur.after_full_compaction or cur.branch_changed:
        return True
    if prev is None:
        return False
    if cur.epoch_full != prev.epoch_full or cur.epoch_any != prev.epoch_any:
        return True
    if cur.runtime != prev.runtime:
        return True
    if prev.safe_model != cur.safe_model and prev.safe_model != "unknown" and cur.safe_model != "unknown":
        return True
    # Incompatible cache transition: warm cache followed by cold rebuild (cache_read == 0).
    if prev.cache_read > 0 and cur.cache_read == 0 and (cur.cache_write_1h > 0 or cur.cache_write_5m > 0):
        return True
    return False


def _boundary_safety(req: ObservedRequest) -> tuple[str, list[str]]:
    """Causal safety decision using ONLY information available at req."""
    hard: list[str] = []
    if req.open_tool_calls > 0:
        hard.append("open_tool_call")
    if req.open_mutations > 0:
        hard.append("open_mutation")
    if req.incomplete_batch:
        hard.append("incomplete_batch")
    if req.unresolved_failed_checks > 0:
        hard.append("failing_check_mid_fix")
    if req.unanswered_question:
        hard.append("unanswered_question")
    if req.completed_tool_calls < 3 and req.user_turns < 2 and not req.has_completion_evidence:
        hard.append("no_progress")
    if hard:
        return "refused", sorted(set(hard))
    if not req.work_state_observable:
        return "unknown", ["unknown_work_state"]
    if not req.has_completion_evidence:
        return "unknown", ["missing_completion_evidence"]
    return "eligible", []


def _price_boundary_overhead(
    *, effective_ctx: int, effective_cached: int, after_tokens: int,
    write_mult: float, later_requests: int, next_already_cold_rebuild: bool,
    scenario: dict[str, float | int],
) -> tuple[float, float, float]:
    """Return (summary_units, rebuild_units, recovery_units) without double-charging rebuild."""
    cached_in = min(effective_ctx, max(0, effective_cached))
    fresh_in = max(0, effective_ctx - cached_in)
    sum_out = min(after_tokens, int(scenario["summary_output_tokens"]))
    summary_units = cached_in * 0.1 + fresh_in * 1.0 + sum_out * 5.0
    rebuild_units = 0.0 if next_already_cold_rebuild else (after_tokens * write_mult)
    rec_tokens = int(after_tokens * float(scenario["recovery_reread_frac"]))
    carry_hits = min(later_requests, int(scenario["recovery_carry_hits"]))
    return summary_units, rebuild_units, rec_tokens * (1.0 + 0.1 * carry_hits)


def _evaluate_threshold_on_sessions(sessions: Sequence[ObservedSession], threshold: int, ref_bill_total: float) -> dict[str, Any]:
    """Evaluate one threshold independently across sessions with causal decisions."""
    sessions_covered = crossings = eligible = refused = unknown = base_clearing = base_later_requests_total = 0
    blocker_counts: Counter = Counter()
    scenario_totals: dict[str, dict[str, float]] = {
        name: {"gross": 0.0, "summary": 0.0, "rebuild": 0.0, "recovery": 0.0, "net": 0.0, "removed": 0.0, "saved_tr": 0.0}
        for name in ("low", "base", "high")
    }
    base_break_evens: list[float] = []

    for sess in sessions:
        usage_reqs = [r for r in sess.requests if r.has_usage]
        if not usage_reqs:
            continue
        sess_had_crossing = False
        for sc_name, sc in SCENARIO_ASSUMPTIONS.items():
            is_base = (sc_name == "base")
            active: list[dict[str, Any]] = []
            all_b: list[dict[str, Any]] = []
            cum_red = prev_eff_ctx = 0
            prev_req: Optional[ObservedRequest] = None
            for idx, req in enumerate(usage_reqs):
                if _is_epoch_reset(prev_req, req):
                    active = []
                    cum_red = 0
                    prev_eff_ctx = 0

                # Credit active earlier boundaries ONCE per saved token-request.
                avail_cr = req.cache_read
                for b in active:
                    b["later_requests"] += 1
                    saved_tok = min(b["removed"], avail_cr)
                    if saved_tok > 0:
                        avail_cr -= saved_tok
                        b["saved_tr"] += saved_tok
                        b["gross"] += saved_tok * 0.1

                eff_ctx = max(0, req.full_input - cum_red)
                eff_cr = max(0, req.cache_read - cum_red)
                if is_base and prev_eff_ctx < threshold <= eff_ctx:
                    crossings += 1
                    sess_had_crossing = True
                prev_eff_ctx = eff_ctx
                prev_req = req

                if eff_ctx < threshold:
                    continue

                status, blockers = _boundary_safety(req)
                if status == "refused":
                    if is_base:
                        refused += 1
                        for bl in blockers:
                            blocker_counts[bl] += 1
                    continue
                if status == "unknown":
                    if is_base:
                        unknown += 1
                        for bl in blockers:
                            blocker_counts[bl] += 1
                    continue

                after = min(eff_ctx, max(int(sc["retained_floor"]), int(eff_ctx * float(sc["retained_ratio"]))))
                removed = max(0, min(eff_ctx - after, eff_cr))
                if removed <= 0:
                    if is_base:
                        refused += 1
                        blocker_counts["zero_cached_prefix"] += 1
                    continue

                if is_base:
                    eligible += 1
                nxt_cold = (
                    idx + 1 < len(usage_reqs)
                    and usage_reqs[idx + 1].epoch_any == req.epoch_any
                    and usage_reqs[idx + 1].cache_read == 0
                    and (usage_reqs[idx + 1].cache_write_1h > 0 or usage_reqs[idx + 1].cache_write_5m > 0)
                )
                b_rec = {
                    "eff_ctx": eff_ctx,
                    "eff_cr": eff_cr,
                    "after": after,
                    "removed": removed,
                    "write_mult": _write_multiplier(req, sess),
                    "nxt_cold": nxt_cold,
                    "later_requests": 0,
                    "saved_tr": 0,
                    "gross": 0.0,
                }
                active.append(b_rec)
                all_b.append(b_rec)
                cum_red += removed

            for b in all_b:
                summ_u, reb_u, rec_u = _price_boundary_overhead(
                    effective_ctx=b["eff_ctx"], effective_cached=b["eff_cr"], after_tokens=b["after"],
                    write_mult=b["write_mult"], later_requests=b["later_requests"],
                    next_already_cold_rebuild=b["nxt_cold"], scenario=sc,
                )
                tot_cost = summ_u + reb_u + rec_u
                net_u = b["gross"] - tot_cost
                slot = scenario_totals[sc_name]
                slot["gross"] += b["gross"]; slot["summary"] += summ_u; slot["rebuild"] += reb_u
                slot["recovery"] += rec_u; slot["net"] += net_u; slot["removed"] += b["removed"]; slot["saved_tr"] += b["saved_tr"]
                if is_base:
                    base_later_requests_total += b["later_requests"]
                    per_hit = b["removed"] * 0.1
                    if per_hit > 0:
                        base_break_evens.append(tot_cost / per_hit)
                        if net_u >= 0.0:
                            base_clearing += 1

        if sess_had_crossing:
            sessions_covered += 1

    base = scenario_totals["base"]
    base_cost = base["summary"] + base["rebuild"] + base["recovery"]
    full_eq_hits = (base["saved_tr"] / base["removed"]) if base["removed"] > 0 else 0.0
    mean_removed = (base["removed"] / eligible) if eligible > 0 else 0.0

    be_sorted = sorted(base_break_evens)
    if be_sorted:
        n_be = len(be_sorted)
        be_dist = {
            "p25": round(be_sorted[int(0.25 * (n_be - 1))], 2),
            "median": round(statistics.median(be_sorted), 2),
            "mean": round(sum(be_sorted) / n_be, 2),
            "p75": round(be_sorted[int(0.75 * (n_be - 1))], 2),
            "max": round(be_sorted[-1], 2),
            "clearing_count": base_clearing,
            "total_boundaries": eligible,
        }
    else:
        be_dist = {
            "p25": None, "median": None, "mean": None, "p75": None, "max": None,
            "clearing_count": 0, "total_boundaries": 0,
        }

    # In transcript-only evaluation without candidate summary + recovery/outcome tests,
    # missing recovery/retention evidence must remain unknown (never pass).
    if eligible == 0 or base["net"] <= 0.0:
        trial_verdict = "reject"
    else:
        trial_verdict = "unknown"

    scenarios_out = {}
    for sc_name in ("low", "base", "high"):
        s = scenario_totals[sc_name]
        sc_cost = s["summary"] + s["rebuild"] + s["recovery"]
        scenarios_out[sc_name] = {
            "gross_units": round(s["gross"], 2),
            "summary_units": round(s["summary"], 2),
            "rebuild_units": round(s["rebuild"], 2),
            "recovery_units": round(s["recovery"], 2),
            "total_cost_units": round(sc_cost, 2),
            "net_units": round(s["net"], 2),
            "pct_of_reference_bill": round(s["net"] * 100.0 / ref_bill_total, 4) if ref_bill_total > 0 else 0.0,
        }

    return {
        "threshold": threshold, "sessions_covered": sessions_covered, "crossings": crossings,
        "eligible_boundaries": eligible, "refused_boundaries": refused, "unknown_boundaries": unknown,
        "blocker_counts": {k: blocker_counts[k] for k in sorted(blocker_counts)},
        "removed_cached_tokens": int(round(base["removed"])), "removed_cached_tokens_mean": round(mean_removed, 2),
        "later_requests": base_later_requests_total, "full_equivalent_hits": round(full_eq_hits, 2),
        "mean_full_equivalent_hits": round(full_eq_hits, 2), "gross_units": round(base["gross"], 2),
        "summary_units": round(base["summary"], 2), "rebuild_units": round(base["rebuild"], 2),
        "recovery_units": round(base["recovery"], 2), "total_cost_units": round(base_cost, 2),
        "net_units": round(base["net"], 2),
        "pct_of_reference_bill": round(base["net"] * 100.0 / ref_bill_total, 4) if ref_bill_total > 0 else 0.0,
        "scenarios": scenarios_out, "break_even_distribution": be_dist,
        "retention_coverage": {"checked": 0, "total": eligible, "pct": 0.0},
        "delayed_recovery_failures": "unknown", "outcome_regressions": "unknown", "trial_verdict": trial_verdict,
    }


def _compute_hindsight_ceiling(sessions: Sequence[ObservedSession], ref_bill_total: float) -> dict[str, Any]:
    """Compute constrained hindsight ceiling over non-overlapping feasible intervals (base costs)."""
    sc = SCENARIO_ASSUMPTIONS["base"]
    tot_gross = 0.0
    tot_cost = 0.0
    tot_net = 0.0
    tot_boundaries = 0

    for sess in sessions:
        usage_reqs = [r for r in sess.requests if r.has_usage]
        if not usage_reqs:
            continue
        # Partition into contiguous epochs separated by real resets.
        epochs: list[list[ObservedRequest]] = []
        cur: list[ObservedRequest] = []
        prev: Optional[ObservedRequest] = None
        for req in usage_reqs:
            if cur and _is_epoch_reset(prev, req):
                epochs.append(cur)
                cur = []
            cur.append(req)
            prev = req
        if cur:
            epochs.append(cur)

        for ep in epochs:
            m = len(ep)
            if m < 2:
                continue
            # DP over non-overlapping intervals [i, j) where i is a safe boundary.
            # dp[k] = (net, gross, cost, count) best from index k..m-1
            dp: list[tuple[float, float, float, int]] = [(0.0, 0.0, 0.0, 0)] * (m + 1)
            for i in range(m - 1, -1, -1):
                best = dp[i + 1]
                req = ep[i]
                status, _ = _boundary_safety(req)
                if status == "eligible" and req.cache_read > 0:
                    after = min(req.full_input, max(int(sc["retained_floor"]), int(req.full_input * float(sc["retained_ratio"]))))
                    removed = max(0, min(req.full_input - after, req.cache_read))
                    if removed > 0:
                        wmult = _write_multiplier(req, sess)
                        nxt_cold = (
                            i + 1 < m
                            and ep[i + 1].cache_read == 0
                            and (ep[i + 1].cache_write_1h > 0 or ep[i + 1].cache_write_5m > 0)
                        )
                        gross_acc = 0.0
                        for j in range(i + 1, m):
                            gross_acc += min(removed, ep[j].cache_read) * 0.1
                            summ_u, reb_u, rec_u = _price_boundary_overhead(
                                effective_ctx=req.full_input, effective_cached=req.cache_read, after_tokens=after,
                                write_mult=wmult, later_requests=j - i, next_already_cold_rebuild=nxt_cold, scenario=sc,
                            )
                            cost_u = summ_u + reb_u + rec_u
                            net_u = gross_acc - cost_u
                            if net_u > 0.0:
                                nxt_dp = dp[j + 1]
                                cand = (net_u + nxt_dp[0], gross_acc + nxt_dp[1], cost_u + nxt_dp[2], 1 + nxt_dp[3])
                                if cand[0] > best[0]:
                                    best = cand
                dp[i] = best
            tot_net += dp[0][0]
            tot_gross += dp[0][1]
            tot_cost += dp[0][2]
            tot_boundaries += dp[0][3]

    return {
        "boundaries": tot_boundaries,
        "gross_units": round(tot_gross, 2),
        "cost_units": round(tot_cost, 2),
        "net_units": round(tot_net, 2),
        "pct_of_reference_bill": round(tot_net * 100.0 / ref_bill_total, 4) if ref_bill_total > 0 else 0.0,
    }


def _compute_holdout(
    sessions: Sequence[ObservedSession],
    thresholds: Sequence[int],
    ref_bill_total: float,
) -> dict[str, Any]:
    """Session-group holdout: select best threshold on train group, score on holdout group."""
    n = len(sessions)
    if n < 2:
        return {
            "train_sessions": n,
            "holdout_sessions": 0,
            "selected_threshold": None,
            "holdout_boundaries": 0,
            "holdout_net_units": 0.0,
            "holdout_pct_of_reference_bill": 0.0,
            "holdout_verdict": "insufficient_sessions",
        }
    # Deterministic interleaved split by runtime so both groups preserve runtime mix.
    train_s: list[ObservedSession] = []
    holdout_s: list[ObservedSession] = []
    for idx, sess in enumerate(sessions):
        if idx % 3 == 2:
            holdout_s.append(sess)
        else:
            train_s.append(sess)
    if not holdout_s:
        holdout_s.append(train_s.pop())

    best_thr = thresholds[0]
    best_net = -float("inf")
    for thr in thresholds:
        row = _evaluate_threshold_on_sessions(train_s, thr, ref_bill_total)
        if row["net_units"] > best_net:
            best_net = row["net_units"]
            best_thr = thr

    hold_ref = sum(_req_reference_units(r) for s in holdout_s for r in s.requests if r.has_usage)
    h_row = _evaluate_threshold_on_sessions(holdout_s, best_thr, hold_ref if hold_ref > 0 else ref_bill_total)
    return {
        "train_sessions": len(train_s),
        "holdout_sessions": len(holdout_s),
        "selected_threshold": best_thr,
        "holdout_boundaries": h_row["eligible_boundaries"],
        "holdout_net_units": h_row["net_units"],
        "holdout_pct_of_reference_bill": round(h_row["net_units"] * 100.0 / hold_ref, 4) if hold_ref > 0 else 0.0,
        "holdout_verdict": h_row["trial_verdict"],
    }


def analyze_milestone_folder(
    folder: Path,
    *,
    thresholds: Sequence[int] = DEFAULT_THRESHOLDS,
    expect_oracle_v2: bool = False,
) -> tuple[dict[str, Any], list[Path]]:
    """Parse exported sessions in-memory, validate selection, and evaluate candidate thresholds."""
    paths = list(_replay.exports(folder))
    if not paths:
        raise ValueError("no_transcripts")

    observed_sessions: list[ObservedSession] = []
    runtime_counts: Counter = Counter()
    all_raw_reqs: list[list[_billing.RequestRecord]] = []
    total_full_compactions = 0
    all_compaction_pairs: list[tuple[int, int]] = []

    for path in paths:
        obs = MilestoneObserver()
        sess = _sess.parse_session(path, observer=obs)
        if not sess.calls and sess.counts["api_requests"] == 0:
            continue
        rt = sess.runtime or "unknown"
        runtime_counts[rt] += 1
        all_raw_reqs.append(sess.requests)
        total_full_compactions += sess.counts["full_compactions"]
        all_compaction_pairs.extend(obs.compaction_pairs)

        ordered_snaps = [obs.snapshots[r.req_index] for r in sess.requests if r.req_index in obs.snapshots]
        observed_sessions.append(
            ObservedSession(
                runtime=rt,
                requests=ordered_snaps,
                full_compactions=sess.counts["full_compactions"],
                observed_compaction_pairs=list(obs.compaction_pairs),
                has_1h_writes=any(r.cache_write_1h > 0 for r in ordered_snaps),
                has_5m_writes=any(r.cache_write_5m > 0 for r in ordered_snaps),
            )
        )

    if not observed_sessions:
        raise ValueError("no_nonempty_sessions")

    billing = _billing.aggregate_billing(all_raw_reqs)
    dt = billing["disjoint_tokens"]
    ru = billing["reference_units"]
    reqs_with_usage = sum(1 for reqs in all_raw_reqs for r in reqs if r.has_usage)

    if expect_oracle_v2:
        checks = (
            len(observed_sessions) == ORACLE_V2_EXPECTED["sessions"],
            runtime_counts.get("claude", 0) == ORACLE_V2_EXPECTED["sessions_claude"],
            runtime_counts.get("codex", 0) == ORACLE_V2_EXPECTED["sessions_codex"],
            reqs_with_usage == ORACLE_V2_EXPECTED["requests_with_usage"],
            dt["cache_read"] == ORACLE_V2_EXPECTED["cache_read"],
            dt["cache_write_1h"] == ORACLE_V2_EXPECTED["cache_write_1h"],
            dt["cache_write_5m"] == ORACLE_V2_EXPECTED["cache_write_5m"],
            total_full_compactions == ORACLE_V2_EXPECTED["full_compactions"],
            round(float(ru["total"]), 2) == ORACLE_V2_EXPECTED["reference_units_total"],
        )
        if not all(checks):
            raise SelectionValidationError("oracle_v2_selection_mismatch")

    ref_total = float(ru["total"])
    by_threshold = {
        str(thr): _evaluate_threshold_on_sessions(observed_sessions, thr, ref_total)
        for thr in thresholds
    }

    pre_vals = [p for p, _ in all_compaction_pairs if p > 0]
    post_vals = [q for _, q in all_compaction_pairs if q > 0]
    rat_vals = [q / float(p) for p, q in all_compaction_pairs if p > 0 and q > 0]

    report: dict[str, Any] = {
        "schema_version": 1, "aggregates_only": True,
        "selection": {
            "validated_oracle_v2": bool(expect_oracle_v2), "sessions": len(observed_sessions),
            "sessions_by_runtime": {k: runtime_counts[k] for k in sorted(runtime_counts)},
            "requests_with_usage": reqs_with_usage, "cache_read_tokens": dt["cache_read"],
            "cache_write_1h_tokens": dt["cache_write_1h"], "cache_write_5m_tokens": dt["cache_write_5m"],
            "full_compactions": total_full_compactions, "reference_units_total": round(ref_total, 2),
            "ten_percent_target_units": round(ref_total * TARGET_TEN_PCT_RATIO, 2),
            "perfect_cache_read_units": round(float(ru["cache_read"]), 2),
        },
        "calibration": {
            "observed_full_compactions": total_full_compactions,
            "survival_model_min_required": SURVIVAL_MIN_OBSERVATIONS,
            "survival_model_confident": total_full_compactions >= SURVIVAL_MIN_OBSERVATIONS,
            "observed_pre_tokens_median": round(statistics.median(pre_vals)) if pre_vals else None,
            "observed_post_tokens_median": round(statistics.median(post_vals)) if post_vals else None,
            "observed_retained_ratio_median": round(statistics.median(rat_vals), 4) if rat_vals else None,
        },
        "scenarios_spec": {k: dict(v) for k, v in SCENARIO_ASSUMPTIONS.items()},
        "thresholds": list(thresholds), "by_threshold": by_threshold,
        "hindsight_ceiling": _compute_hindsight_ceiling(observed_sessions, ref_total),
        "holdout": _compute_holdout(observed_sessions, thresholds, ref_total),
        "privacy_self_check": "passed",
    }
    return report, paths


def format_milestone_report(report: dict[str, Any]) -> str:
    """Format aggregates-only human-readable output with zero path separators."""
    sel = report["selection"]
    cal = report["calibration"]
    hc = report["hindsight_ceiling"]
    ho = report["holdout"]
    lines = [
        "Milestone Compaction Oracle (aggregates only)",
        f"Selection: sessions={sel['sessions']} ({sel['sessions_by_runtime']}), "
        f"requests_with_usage={sel['requests_with_usage']}, full_compactions={sel['full_compactions']}",
        f"Billing: cache_read={sel['cache_read_tokens']}, write_1h={sel['cache_write_1h_tokens']}, "
        f"write_5m={sel['cache_write_5m_tokens']}, ref_units={sel['reference_units_total']:.2f}, "
        f"target_10pct={sel['ten_percent_target_units']:.2f}",
        f"Calibration: observed_compactions={cal['observed_full_compactions']} "
        f"(min_required={cal['survival_model_min_required']}, confident={cal['survival_model_confident']})",
        "",
        "Threshold Summary (base scenario; low and high published below)",
    ]
    for thr in report["thresholds"]:
        row = report["by_threshold"][str(thr)]
        be_med = row["break_even_distribution"]["median"]
        be_str = f"{be_med:.2f}" if isinstance(be_med, (int, float)) else "unknown"
        sc = row["scenarios"]
        lines.append(
            f"  threshold={thr}: sessions={row['sessions_covered']}, crossings={row['crossings']}, "
            f"eligible={row['eligible_boundaries']}, refused={row['refused_boundaries']}, "
            f"unknown={row['unknown_boundaries']}, removed_cached={row['removed_cached_tokens']}, "
            f"later_reqs={row['later_requests']}, full_eq_hits={row['full_equivalent_hits']:.2f}, "
            f"gross={row['gross_units']:.2f}, summary={row['summary_units']:.2f}, "
            f"rebuild={row['rebuild_units']:.2f}, recovery={row['recovery_units']:.2f}, "
            f"net={row['net_units']:.2f} ({row['pct_of_reference_bill']:.4f}%), "
            f"be_median={be_str}, retention={row['retention_coverage']['checked']}of{row['retention_coverage']['total']}, "
            f"delayed_fail={row['delayed_recovery_failures']}, outcome_reg={row['outcome_regressions']}, "
            f"verdict={row['trial_verdict']}"
        )
        lines.append(
            f"    scenarios_net: low={sc['low']['net_units']:.2f}, "
            f"base={sc['base']['net_units']:.2f}, high={sc['high']['net_units']:.2f}; "
            f"blockers={row['blocker_counts']}"
        )
    lines.extend([
        "",
        f"Hindsight ceiling: boundaries={hc['boundaries']}, gross={hc['gross_units']:.2f}, "
        f"cost={hc['cost_units']:.2f}, net={hc['net_units']:.2f} ({hc['pct_of_reference_bill']:.4f}%)",
        f"Holdout: train={ho['train_sessions']}, holdout={ho['holdout_sessions']}, "
        f"selected_threshold={ho['selected_threshold']}, boundaries={ho['holdout_boundaries']}, "
        f"net={ho['holdout_net_units']:.2f} ({ho['holdout_pct_of_reference_bill']:.4f}%), "
        f"verdict={ho['holdout_verdict']}",
        f"Privacy self-check: {report['privacy_self_check']}",
    ])
    return "\n".join(lines) + "\n"


def _parse_thresholds(raw: str) -> tuple[int, ...]:
    vals = [int(p) for p in (x.strip() for x in raw.split(",")) if p.isdigit() and int(p) > 0]
    if not vals or len(vals) != len(raw.split(",")):
        raise ValueError("invalid_thresholds")
    return tuple(vals)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Privacy-safe aggregate milestone-compaction oracle.")
    parser.add_argument("folder", type=Path, help="Approved exported transcript directory.")
    parser.add_argument("--thresholds", default="150000,200000,250000,300000")
    parser.add_argument("--expect-oracle-v2", action="store_true")
    parser.add_argument("--aggregates-only", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        report, paths = analyze_milestone_folder(args.folder, thresholds=_parse_thresholds(args.thresholds), expect_oracle_v2=args.expect_oracle_v2)
        rendered = (json.dumps(report, indent=2, sort_keys=True) + "\n") if args.json else format_milestone_report(report)
        _fmt.privacy_self_check(rendered, report, paths, allowed_strings=ALLOWED_REPORT_STRINGS, check_short=True)
    except SelectionValidationError:
        sys.stderr.write("milestone-oracle: oracle_v2_selection_mismatch\n")
        return 3
    except _fmt.PrivacyCheckError:
        sys.stderr.write("milestone-oracle: privacy_self_check_failed\n")
        return 4
    except Exception:
        sys.stderr.write("milestone-oracle: evaluation_failed\n")
        return 2
    sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
