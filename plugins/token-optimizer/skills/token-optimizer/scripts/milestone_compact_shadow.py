"""Shadow milestone-compaction policy, required-state checklist, and unit economics.

Shadow mode only: evaluates safe milestone boundaries across candidate context
thresholds (150K, 200K, 250K, 300K), delegates checklist/retention verification
to milestone_compact_checklist, and prices per-boundary unit economics and
unrounded break-even. Never mutates settings, prompts, checkpoints, or
model-visible output. Runs strictly off hook paths and outside mandatory hook
bytecode readiness.
"""
from __future__ import annotations

from datetime import datetime, timezone
import math
import statistics
from typing import Any, Mapping, Sequence

from milestone_compact_checklist import (
    DELAYED_DEPENDENCY_MIN_CALLS,
    GENERIC_FILE_OPS,
    REQUIRED_STATE_FIELDS,
    build_required_state_checklist,
    checklist_from_sidecar,
    verify_summary_retention,
)

SHADOW_THRESHOLDS: tuple[int, ...] = (150_000, 200_000, 250_000, 300_000)

DEFAULT_BUDGET: dict[str, float | int] = {
    "eligible_boundaries": 10,
    "removed_cached_tokens_per_boundary": 100_000,
    "subsequent_requests_per_boundary": 150,
    "overhead_units_per_boundary": 200_000.0,
    "gross_units": 15_000_000.0,
    "net_units": 13_000_000.0,
    "break_even_hits": 20.0,
}

DEFAULT_UNIT_RATIOS: dict[str, float] = {
    "input": 1.0,
    "cache_read": 0.1,
    "cache_write_5m": 1.25,
    "cache_write_1h": 2.0,
    "output": 5.0,
}

DEFAULT_CACHE_WRITE_TTL = "1h"
DEFAULT_SUMMARY_OUTPUT_TOKENS = 20_000
DEFAULT_POST_COMPACT_RATIO = 0.25
DEFAULT_POST_COMPACT_FLOOR = 25_000
COLLAPSE_RATIO = 0.50

_MUTATING_TOOLS: frozenset[str] = frozenset({
    "edit", "write", "multiedit", "notebookedit", "apply_patch",
    "bash", "shell", "exec", "exec_command", "shell_command", "local_shell",
})
_FAIL_OUTCOMES: frozenset[str] = frozenset({"failed", "fail", "error", "errored", "timeout", "timed_out", "crashed", "aborted"})
_PASS_OUTCOMES: frozenset[str] = frozenset({"passed", "pass", "ok", "success", "succeeded", "green"})
_RUNNING_OUTCOMES: frozenset[str] = frozenset({"running", "in_progress", "pending", "queued", "started"})


def _nonneg_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        return default
    return int(value)


def _nonneg_float(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        return default
    return float(value)


def _norm_text(text: Any) -> str:
    return " ".join(str(text or "").lower().split())


def _is_seq(value: Any) -> bool:
    return isinstance(value, Sequence) and not isinstance(value, (str, bytes))


def _parse_utc_naive(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt
    except ValueError:
        return None


def _resolve_ratios(facade: Any = None, model: str | None = None, *, full_input: int = 0, as_of: Any = None) -> tuple[dict[str, float], str]:
    """Return (ratios_dict, basis_label) using exact per-request model cards when available."""
    if facade is not None and model:
        try:
            from _measure import limit_units
            card = limit_units.model_card_ratios(facade, model, per_request=True, full_input=full_input, as_of=as_of)
            if isinstance(card, dict) and card.get("cache_read") is not None:
                return {
                    "input": float(card.get("input", 1.0)),
                    "cache_read": float(card["cache_read"]),
                    "cache_write_5m": float(card.get("cache_write_5m", 1.25)),
                    "cache_write_1h": float(card.get("cache_write_1h", 2.0)),
                    "output": float(card.get("output", 5.0)),
                }, f"model_card:{model}"
        except Exception:
            pass
    return dict(DEFAULT_UNIT_RATIOS), "standard_unit_ratios"


def _is_explicit_check_pass(item: Mapping[str, Any], outcome: str) -> bool:
    if outcome in _PASS_OUTCOMES:
        return item.get("is_error") is not True and item.get("passed") is not False
    if outcome == "completed":
        if item.get("explicit_success") is False or item.get("is_error") is True or item.get("passed") is False:
            return False
        return item.get("exit_code") in (None, 0)
    return False


def _analyze_checks(state: Mapping[str, Any]) -> tuple[bool, bool, bool]:
    """Return (has_unresolved_failure, has_running_check, has_explicit_pass)."""
    if state.get("failing_test_mid_fix") is True:
        return True, False, False
    failed_targets: set[str] = set()
    running_targets: set[str] = set()
    has_explicit_pass = False
    checks = state.get("checks")
    if _is_seq(checks):
        for item in checks:
            if not isinstance(item, Mapping):
                continue
            target = _norm_text(item.get("target") or item.get("command") or item.get("id") or "")
            outcome = _norm_text(item.get("outcome") or item.get("status") or "")
            if not target or not outcome:
                continue
            if outcome in _FAIL_OUTCOMES or item.get("is_error") is True:
                failed_targets.add(target)
                running_targets.discard(target)
            elif _is_explicit_check_pass(item, outcome):
                failed_targets.discard(target)
                running_targets.discard(target)
                has_explicit_pass = True
            elif outcome in _RUNNING_OUTCOMES:
                running_targets.add(target)
    failures = state.get("failures")
    if _is_seq(failures):
        for item in failures:
            if isinstance(item, Mapping) and (
                item.get("mid_fix") is True or (item.get("resolved") is False and item.get("blocks_compaction") is True)
            ):
                return True, bool(running_targets), has_explicit_pass
    return bool(failed_targets), bool(running_targets), has_explicit_pass


def _open_tool_blockers(state: Mapping[str, Any]) -> set[str]:
    blockers: set[str] = set()
    if state.get("unsettled_edit") is True or state.get("interrupted_edit") is True or state.get("settled") is False or state.get("unfinished_work") is True:
        blockers.add("unsettled_edit")
    for field in ("in_progress_edits", "unsettled_files", "open_mutations"):
        val = state.get(field)
        if _is_seq(val) and len(val) > 0:
            blockers.add("unsettled_edit")
    if state.get("incomplete_batch") is True or state.get("pending_tool_batch") is True or _nonneg_int(state.get("pending_tool_calls")) > 0:
        blockers.add("incomplete_batch")
    tool_calls = state.get("open_tool_calls")
    if _is_seq(tool_calls) and len(tool_calls) > 0:
        blockers.add("open_tool_call")
        for call in tool_calls:
            name = _norm_text(call.get("name") if isinstance(call, Mapping) else call)
            if name in _MUTATING_TOOLS or (isinstance(call, Mapping) and call.get("mutating") is True):
                blockers.add("unsettled_edit")
            if name in ("askuserquestion", "ask_question"):
                blockers.add("pending_question")
    return blockers


def _has_pending_question(state: Mapping[str, Any]) -> bool:
    if state.get("pending_question") is True or state.get("unanswered_question") is True or state.get("pending_work") is True or state.get("completion_cue") is False:
        return True
    questions = state.get("unresolved_questions")
    if _is_seq(questions):
        for item in questions:
            if isinstance(item, Mapping) and (item.get("blocking") is True or item.get("awaiting_answer") is True):
                return True
    return False


def detect_safe_boundary(state: Mapping[str, Any], *, context_tokens: int, threshold: int) -> dict[str, Any]:
    """Evaluate whether a turn state is a safe compaction milestone at *threshold*.

    Requires affirmative settlement, safe-pause, and work-state evidence.
    Unknown or missing state abstains (unknown_state=True, would_compact=False).
    """
    ctx, thr = _nonneg_int(context_tokens), _nonneg_int(threshold)
    blockers: set[str] = set()
    unknown_reasons: set[str] = set()
    if ctx < thr:
        blockers.add("below_threshold")
    blockers.update(_open_tool_blockers(state))
    has_failed_check, has_running_check, has_explicit_pass = _analyze_checks(state)
    if has_failed_check:
        blockers.add("failing_test_mid_fix")
    if has_running_check:
        blockers.add("in_progress_check")
    if _has_pending_question(state):
        blockers.add("pending_question")
    if state.get("safe_pause") is False:
        blockers.add("mid_turn")
    if "tool_calls" in state and "user_turns" in state:
        if _nonneg_int(state.get("tool_calls")) < 5 and _nonneg_int(state.get("user_turns")) < 2 and state.get("completion_cue") is not True:
            blockers.add("no_progress")

    if state.get("settled") is not True and state.get("settled") is not False:
        unknown_reasons.add("unknown_settlement")
    if state.get("safe_pause") is not True and state.get("safe_pause") is not False:
        unknown_reasons.add("unknown_pause_state")
    if state.get("work_state_observed") is False:
        unknown_reasons.add("unknown_work_state")
    else:
        has_completion = state.get("completion_cue") is True or state.get("work_state_observed") is True or has_explicit_pass
        if not has_completion and state.get("completion_cue") is not False:
            unknown_reasons.add("unknown_work_state")

    hard_safety = sorted(b for b in blockers if b != "below_threshold")
    unknown_sorted = sorted(unknown_reasons)
    unknown_state = bool(unknown_sorted) and not hard_safety
    all_blockers = sorted(blockers | unknown_reasons)
    safety_blockers = sorted(set(hard_safety) | unknown_reasons)
    safe_boundary = len(safety_blockers) == 0
    would_compact = safe_boundary and ctx >= thr
    return {
        "threshold": thr, "context_tokens": ctx, "safe_boundary": safe_boundary,
        "unknown_state": unknown_state, "unknown_reasons": unknown_sorted,
        "would_compact": would_compact, "blockers": all_blockers,
        "safety_blockers": safety_blockers, "hard_safety_blockers": hard_safety,
        "reason": "safe_milestone" if would_compact else ",".join(all_blockers),
    }


def score_boundary_economics(
    *,
    before_tokens: int,
    after_tokens: int,
    subsequent_requests: float,
    ratios: Mapping[str, float] | None = None,
    cache_write_ttl: str = DEFAULT_CACHE_WRITE_TTL,
    summary_input_tokens: int | None = None,
    summary_input_cache_class: str = "cache_read",
    summary_output_tokens: int | None = None,
    rebuild_tokens: int | None = None,
    recovery_tokens: int | None = None,
    recovery_rate_ratio: float = 1.0,
    summarization_units_override: float | None = None,
    rebuild_units_override: float | None = None,
    recovery_units_override: float | None = None,
    gross_units_override: float | None = None,
    pricing_basis: str = "standard_unit_ratios",
) -> dict[str, Any]:
    """Compute per-boundary gross savings, costs, net units, and unrounded break-even."""
    r = dict(DEFAULT_UNIT_RATIOS)
    if ratios:
        for k, v in ratios.items():
            if k in r and isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v):
                r[k] = float(v)

    before, after = _nonneg_int(before_tokens), _nonneg_int(after_tokens)
    removed, hits = max(0, before - after), _nonneg_float(subsequent_requests)
    read_ratio = r["cache_read"]
    ttl_norm = "5m" if str(cache_write_ttl).lower() == "5m" else "1h"
    write_ratio = r["cache_write_5m"] if ttl_norm == "5m" else r["cache_write_1h"]
    output_ratio = r["output"]
    gross = _nonneg_float(gross_units_override) if gross_units_override is not None else (removed * hits * read_ratio)

    if summarization_units_override is not None:
        summ = _nonneg_float(summarization_units_override)
    else:
        sum_in = before if summary_input_tokens is None else _nonneg_int(summary_input_tokens)
        sum_out = min(after, DEFAULT_SUMMARY_OUTPUT_TOKENS) if summary_output_tokens is None else _nonneg_int(summary_output_tokens)
        in_class = str(summary_input_cache_class or "cache_read").lower()
        in_ratio = read_ratio if in_class == "cache_read" else (
            r["cache_write_1h"] if in_class == "cache_write_1h" else (
                r["cache_write_5m"] if in_class == "cache_write_5m" else r["input"]
            )
        )
        summ = sum_in * in_ratio + sum_out * output_ratio

    reb = _nonneg_float(rebuild_units_override) if rebuild_units_override is not None else (
        (after if rebuild_tokens is None else _nonneg_int(rebuild_tokens)) * write_ratio
    )
    recovery_unobserved = (recovery_units_override is None) and (recovery_tokens is None)
    if recovery_units_override is not None:
        rec = _nonneg_float(recovery_units_override)
    elif recovery_tokens is not None:
        rec = _nonneg_int(recovery_tokens) * _nonneg_float(recovery_rate_ratio, 1.0)
    else:
        rec = 0.0

    total_cost = summ + reb + rec
    net = gross - total_cost
    per_hit = removed * read_ratio
    break_even_exact = (total_cost / per_hit) if per_hit > 0 else None
    return {
        "before_tokens": before, "after_tokens": after, "removed_cached_tokens": removed,
        "subsequent_requests": round(hits, 4), "cache_write_ttl": ttl_norm,
        "cache_read_ratio": read_ratio, "cache_write_ratio": write_ratio, "output_ratio": output_ratio,
        "pricing_basis": pricing_basis, "gross_saved_units": round(gross, 2),
        "summarization_units": round(summ, 2), "rebuild_units": round(reb, 2),
        "recovery_units": round(rec, 2), "recovery_unobserved": recovery_unobserved,
        "total_cost_units": round(total_cost, 2), "net_saved_units": round(net, 2),
        "savings_per_hit_units": round(per_hit, 2),
        "break_even_hits": round(break_even_exact, 2) if break_even_exact is not None else None,
        "clears_break_even": (per_hit > 0.0) and (net >= 0.0),
    }


def _estimate_after_tokens(turn: Mapping[str, Any], effective_before: int) -> int:
    explicit = turn.get("estimated_after_tokens")
    if explicit is not None:
        return min(effective_before, _nonneg_int(explicit))
    return min(effective_before, max(DEFAULT_POST_COMPACT_FLOOR, int(effective_before * DEFAULT_POST_COMPACT_RATIO)))


def _turn_cache_read(turn: Mapping[str, Any]) -> int | None:
    for key in ("cache_read_tokens", "cache_read"):
        if key in turn and turn.get(key) is not None:
            return _nonneg_int(turn.get(key))
    return None


def _session_default_ttl(session: Mapping[str, Any], turns: Sequence[Mapping[str, Any]]) -> str:
    explicit = session.get("cache_write_ttl")
    if explicit is not None and str(explicit).strip():
        return "5m" if str(explicit).strip().lower() == "5m" else "1h"
    w1 = sum(_nonneg_int(t.get("cache_write_1h_tokens", t.get("cache_creation_1h", 0))) for t in turns)
    w5 = sum(_nonneg_int(t.get("cache_write_5m_tokens", t.get("cache_creation_5m", 0))) for t in turns)
    return "1h" if w1 > 0 else ("5m" if w5 > 0 else DEFAULT_CACHE_WRITE_TTL)


def _turn_ttl(turn: Mapping[str, Any], session_ttl: str) -> str:
    if turn.get("cache_write_ttl"):
        return "5m" if str(turn["cache_write_ttl"]).lower() == "5m" else "1h"
    if _nonneg_int(turn.get("cache_write_1h_tokens", turn.get("cache_creation_1h", 0))) > 0:
        return "1h"
    if _nonneg_int(turn.get("cache_write_5m_tokens", turn.get("cache_creation_5m", 0))) > 0:
        return "5m"
    return session_ttl


def _is_reset_transition(prev_turn: Mapping[str, Any] | None, cur_turn: Mapping[str, Any]) -> bool:
    if cur_turn.get("compaction_boundary") is True or cur_turn.get("eviction_boundary") is True:
        return True
    if prev_turn is None:
        return False
    for key in ("epoch", "branch_id"):
        if prev_turn.get(key) is not None and cur_turn.get(key) is not None and cur_turn.get(key) != prev_turn.get(key):
            return True
    if prev_turn.get("model") and cur_turn.get("model") and cur_turn.get("model") != prev_turn.get("model"):
        return True
    prev_cr, cur_cr = _turn_cache_read(prev_turn), _turn_cache_read(cur_turn)
    if prev_cr is not None and prev_cr > 0 and cur_cr == 0:
        return True
    prev_ctx, cur_ctx = _nonneg_int(prev_turn.get("context_tokens")), _nonneg_int(cur_turn.get("context_tokens"))
    return prev_ctx > 0 and cur_ctx < prev_ctx * COLLAPSE_RATIO


def evaluate_shadow_session(
    session: Mapping[str, Any],
    *,
    thresholds: Sequence[int] = SHADOW_THRESHOLDS,
    facade: Any = None,
    survival: Any = None,
    compaction_history: Sequence[tuple[str, int]] | None = None,
) -> dict[str, Any]:
    """Simulate shadow milestone compaction for one session across all candidate thresholds."""
    sid = str(session.get("session_id") or "synthetic-session")
    session_model = session.get("model")
    turns = list(session.get("turns") or ())
    session_ttl = _session_default_ttl(session, turns)

    req_ratios: list[tuple[dict[str, float], str]] = []
    epoch_ids: list[int] = []
    baseline_cache_read_units = baseline_requests = 0.0
    cur_epoch = 0
    prev_turn: Mapping[str, Any] | None = None
    for turn in turns:
        if _is_reset_transition(prev_turn, turn):
            cur_epoch += 1
        epoch_ids.append(cur_epoch)
        ctx = _nonneg_int(turn.get("context_tokens"))
        ratios, basis = _resolve_ratios(facade, turn.get("model") or session_model, full_input=ctx, as_of=turn.get("timestamp"))
        req_ratios.append((ratios, basis))
        explicit_cr = _turn_cache_read(turn)
        baseline_cache_read_units += (explicit_cr if explicit_cr is not None else ctx) * ratios["cache_read"]
        baseline_requests += 1.0
        prev_turn = turn

    per_threshold: dict[int, dict[str, Any]] = {}
    for threshold in thresholds:
        would_compact_events, refused_unsafe_events, unknown_events = [], [], []
        active_in_epoch: list[dict[str, Any]] = []
        all_pending: list[dict[str, Any]] = []
        cumulative_reduction, last_epoch = 0, -1

        for idx, turn in enumerate(turns):
            ep = epoch_ids[idx]
            if ep != last_epoch:
                active_in_epoch, cumulative_reduction, last_epoch = [], 0, ep
            raw_ctx = _nonneg_int(turn.get("context_tokens"))
            ratios, basis = req_ratios[idx]
            explicit_cr = _turn_cache_read(turn)
            actual_cr = explicit_cr if explicit_cr is not None else raw_ctx

            if active_in_epoch:
                rem_cr = actual_cr
                for item in active_in_epoch:
                    item["raw_later_requests"] += 1
                    item["future_contexts"].append(raw_ctx)
                    credit_tok = min(item["removed"], rem_cr)
                    if credit_tok > 0:
                        rem_cr -= credit_tok
                        item["credited_token_requests"] += credit_tok
                        item["credited_units"] += credit_tok * ratios["cache_read"]

            effective_ctx = max(0, raw_ctx - cumulative_reduction)
            decision = detect_safe_boundary(turn, context_tokens=effective_ctx, threshold=threshold)
            turn_id = turn.get("turn_id") or f"turn-{idx + 1}"

            if effective_ctx >= threshold and decision["unknown_state"]:
                unknown_events.append({
                    "session_id": sid, "turn_index": idx, "turn_id": turn_id,
                    "threshold": threshold, "context_tokens": effective_ctx, "blockers": decision["unknown_reasons"],
                })
                continue
            if effective_ctx >= threshold and not decision["safe_boundary"]:
                refused_unsafe_events.append({
                    "session_id": sid, "turn_index": idx, "turn_id": turn_id,
                    "threshold": threshold, "context_tokens": effective_ctx, "blockers": decision["safety_blockers"],
                })
                continue
            if not decision["would_compact"]:
                continue

            after = _estimate_after_tokens(turn, effective_ctx)
            removed = max(0, effective_ctx - after)
            if removed <= 0:
                continue

            checklist = build_required_state_checklist(turn)
            cand_summary = turn.get("candidate_summary")
            indep_rec, outcome_par = turn.get("independent_recovery_passed"), turn.get("outcome_parity_passed")
            retention = (
                verify_summary_retention(checklist, cand_summary, independent_recovery_passed=indep_rec, outcome_parity_passed=outcome_par)
                if isinstance(cand_summary, str) else None
            )
            ev = {
                "session_id": sid, "turn_index": idx, "turn_id": turn_id, "threshold": threshold, "epoch": ep,
                "before_tokens": effective_ctx, "estimated_after_tokens": after,
                "estimated_removed_cached_tokens": removed, "safe_boundary": True, "would_compact": True,
                "required_state_checklist": checklist, "retention_check": retention,
                "independent_recovery_passed": indep_rec, "outcome_parity_passed": outcome_par,
            }
            record = {
                "idx": idx, "epoch": ep, "ev": ev, "turn": turn, "removed": removed,
                "ratios": ratios, "basis": basis, "before_cr": actual_cr,
                "raw_later_requests": 0, "future_contexts": [], "credited_token_requests": 0, "credited_units": 0.0,
            }
            active_in_epoch.append(record)
            all_pending.append(record)
            cumulative_reduction += removed

        projected_used_epochs: set[int] = set()
        for rec in all_pending:
            ev, turn, removed, ratios, basis = rec["ev"], rec["turn"], rec["removed"], rec["ratios"], rec["basis"]
            ttl = _turn_ttl(turn, session_ttl)
            summary_class = str(turn.get("summary_input_cache_class") or ("cache_read" if rec["before_cr"] > 0 else "input"))

            if rec["raw_later_requests"] > 0:
                raw_hits = float(rec["raw_later_requests"])
                verified_hits = (rec["credited_token_requests"] / float(removed)) if removed > 0 else 0.0
                gross_override = rec["credited_units"]
                b_surv = survival
                if compaction_history is not None:
                    b_dt = _parse_utc_naive(turn.get("timestamp"))
                    if b_dt is not None:
                        from _measure import compaction_survival
                        b_surv = compaction_survival.for_event(compaction_history, b_dt, ev["before_tokens"])
                if b_surv is not None and getattr(b_surv, "usable", False) and rec["future_contexts"]:
                    from _measure import compaction_survival
                    weighted = compaction_survival.survival_weighted_hits(b_surv, ev["before_tokens"], rec["future_contexts"])
                    scale = (weighted / raw_hits) if raw_hits > 0 else 0.0
                    verified_hits *= scale
                    gross_override *= scale
            elif turn.get("subsequent_requests") is not None and rec["epoch"] not in projected_used_epochs:
                projected_used_epochs.add(rec["epoch"])
                raw_hits = _nonneg_float(turn.get("subsequent_requests"))
                if _turn_cache_read(turn) == 0:
                    verified_hits, gross_override = 0.0, 0.0
                else:
                    verified_hits = raw_hits
                    gross_override = removed * verified_hits * ratios["cache_read"]
                    baseline_cache_read_units += ev["before_tokens"] * raw_hits * ratios["cache_read"]
                    baseline_requests += raw_hits
            else:
                raw_hits = verified_hits = gross_override = 0.0

            ev["raw_subsequent_requests"] = round(raw_hits, 4)
            ev["economics"] = score_boundary_economics(
                before_tokens=ev["before_tokens"], after_tokens=ev["estimated_after_tokens"],
                subsequent_requests=verified_hits, ratios=ratios, cache_write_ttl=ttl,
                summary_input_tokens=turn.get("summary_input_tokens"), summary_input_cache_class=summary_class,
                summary_output_tokens=turn.get("summary_output_tokens"), rebuild_tokens=turn.get("rebuild_tokens"),
                recovery_tokens=turn.get("recovery_tokens"),
                summarization_units_override=turn.get("summarization_units"),
                rebuild_units_override=turn.get("rebuild_units"),
                recovery_units_override=turn.get("recovery_units"),
                gross_units_override=gross_override, pricing_basis=basis,
            )
            would_compact_events.append(ev)

        per_threshold[threshold] = {
            "would_compact_events": would_compact_events,
            "refused_unsafe_events": refused_unsafe_events,
            "unknown_events": unknown_events,
        }

    return {
        "session_id": sid, "model": session_model, "turns": len(turns),
        "baseline_requests": round(baseline_requests, 2),
        "baseline_cache_read_units": round(baseline_cache_read_units, 2),
        "by_threshold": per_threshold,
    }


def _aggregate_threshold(
    threshold: int,
    events: list[dict[str, Any]],
    refused: list[dict[str, Any]],
    unknowns: list[dict[str, Any]],
    active_budget: Mapping[str, float | int],
    theoretical_headroom_units: float,
) -> dict[str, Any]:
    blocker_counts: dict[str, int] = {}
    for row in refused + unknowns:
        for b in row["blockers"]:
            blocker_counts[b] = blocker_counts.get(b, 0) + 1

    gross = sum(e["economics"]["gross_saved_units"] for e in events)
    summ = sum(e["economics"]["summarization_units"] for e in events)
    reb = sum(e["economics"]["rebuild_units"] for e in events)
    rec = sum(e["economics"]["recovery_units"] for e in events)
    total_cost = sum(e["economics"]["total_cost_units"] for e in events)
    net = sum(e["economics"]["net_saved_units"] for e in events)
    break_evens = [e["economics"]["break_even_hits"] for e in events if e["economics"]["break_even_hits"] is not None]
    clears = sum(1 for e in events if e["economics"]["clears_break_even"])

    checked = [e["retention_check"] for e in events if e.get("retention_check") is not None]
    retention_failures = sum(1 for r in checked if r.get("verdict") == "fail")
    retention_unknowns = (len(events) - len(checked)) + sum(1 for r in checked if r.get("verdict") == "unknown")
    delayed_dep_failures = sum(len(r.get("delayed_dependency_failures") or ()) for r in checked)
    stale_regressions = sum(len(r.get("stale_regressions") or ()) for r in checked)
    superseded_res = sum(len(r.get("superseded_resurrections") or ()) for r in checked)
    negated_decs = sum(len(r.get("negated_decisions") or ()) for r in checked)

    indep_rec_failures = sum(1 for e in events if e.get("independent_recovery_passed") is False)
    indep_rec_unknowns = sum(1 for e in events if e.get("independent_recovery_passed") is None)
    outcome_failures = sum(1 for e in events if e.get("outcome_parity_passed") is False)
    outcome_unknowns = sum(1 for e in events if e.get("outcome_parity_passed") is None)
    recovery_cost_unobserved = sum(1 for e in events if e["economics"].get("recovery_unobserved") is True)

    avg_removed = round(sum(e["estimated_removed_cached_tokens"] for e in events) / len(events), 2) if events else 0.0
    avg_hits = round(sum(e["economics"]["subsequent_requests"] for e in events) / len(events), 2) if events else 0.0
    avg_cost = round(total_cost / len(events), 2) if events else 0.0
    median_be = round(statistics.median(break_evens), 2) if break_evens else None
    mean_be = round(sum(break_evens) / len(break_evens), 2) if break_evens else None
    headroom_pct = round(net * 100.0 / theoretical_headroom_units, 2) if theoretical_headroom_units > 0 else None

    meets_boundary = len(events) >= int(active_budget["eligible_boundaries"])
    meets_removed = bool(events) and (avg_removed >= float(active_budget["removed_cached_tokens_per_boundary"]))
    meets_hits = bool(events) and (avg_hits >= float(active_budget["subsequent_requests_per_boundary"]))
    meets_overhead = bool(events) and (avg_cost <= float(active_budget["overhead_units_per_boundary"]))
    meets_gross = gross >= float(active_budget["gross_units"])
    meets_net = net >= float(active_budget["net_units"])
    meets_break_even = (median_be is not None) and (median_be <= float(active_budget["break_even_hits"]))

    all_ret_verified = bool(events) and retention_unknowns == 0
    zero_lost = all_ret_verified and retention_failures == 0 and superseded_res == 0 and negated_decs == 0
    zero_recovery_fail = all_ret_verified and delayed_dep_failures == 0 and stale_regressions == 0 and indep_rec_failures == 0 and indep_rec_unknowns == 0
    zero_outcome_reg = bool(events) and outcome_failures == 0 and outcome_unknowns == 0
    positive_net = net > 0.0

    has_hard_reject = bool(
        retention_failures or delayed_dep_failures or stale_regressions or superseded_res or negated_decs
        or indep_rec_failures or outcome_failures or (bool(events) and not positive_net)
    )
    has_unobservable = bool(not events or retention_unknowns or indep_rec_unknowns or outcome_unknowns or recovery_cost_unobserved)
    trial_verdict = "reject" if has_hard_reject else ("unknown" if has_unobservable else "pass")
    accepted = (trial_verdict == "pass")
    meets_full_budget = accepted and meets_boundary and meets_removed and meets_hits and meets_overhead and meets_gross and meets_net and meets_break_even

    reasons: list[str] = []
    for cond, msg in (
        (not events, "no_eligible_boundaries"),
        (bool(unknowns), f"unknown_boundaries:{len(unknowns)}"),
        (bool(retention_failures), f"lost_required_facts:{retention_failures}"),
        (bool(retention_unknowns), f"retention_unverified:{retention_unknowns}"),
        (bool(delayed_dep_failures or stale_regressions), f"failed_recovery:delayed={delayed_dep_failures},stale={stale_regressions}"),
        (bool(indep_rec_failures), f"independent_recovery_failed:{indep_rec_failures}"),
        (bool(indep_rec_unknowns), f"independent_recovery_unknown:{indep_rec_unknowns}"),
        (bool(outcome_failures), f"outcome_regressions:{outcome_failures}"),
        (bool(outcome_unknowns), f"outcome_parity_unknown:{outcome_unknowns}"),
        (bool(recovery_cost_unobserved), f"recovery_cost_unobserved:{recovery_cost_unobserved}"),
        (not positive_net, "non_positive_net_units"),
        (not meets_boundary, f"boundaries_below_budget:{len(events)}<{int(active_budget['eligible_boundaries'])}"),
        (not meets_removed, f"removed_below_budget:{avg_removed}<{float(active_budget['removed_cached_tokens_per_boundary'])}"),
        (not meets_hits, f"hits_below_budget:{avg_hits}<{float(active_budget['subsequent_requests_per_boundary'])}"),
        (not meets_overhead, f"overhead_above_budget:{avg_cost}>{float(active_budget['overhead_units_per_boundary'])}"),
        (not meets_gross, f"gross_below_budget:{round(gross, 2)}<{float(active_budget['gross_units'])}"),
        (not meets_net, f"net_below_budget:{round(net, 2)}<{float(active_budget['net_units'])}"),
        (not meets_break_even, f"break_even_above_budget:{median_be}>{float(active_budget['break_even_hits'])}"),
    ):
        if cond:
            reasons.append(msg)

    return {
        "threshold": threshold, "eligible_boundaries": len(events), "refused_unsafe_boundaries": len(refused),
        "unknown_boundaries": len(unknowns), "blocker_counts": dict(sorted(blocker_counts.items())),
        "avg_removed_cached_tokens": avg_removed, "avg_subsequent_requests": avg_hits,
        "avg_cost_units_per_boundary": avg_cost, "gross_saved_units": round(gross, 2),
        "summarization_units": round(summ, 2), "rebuild_units": round(reb, 2),
        "recovery_units": round(rec, 2), "total_cost_units": round(total_cost, 2),
        "net_saved_units": round(net, 2), "median_break_even_hits": median_be, "mean_break_even_hits": mean_be,
        "boundaries_clearing_break_even": clears, "retention_checked": len(checked),
        "retention_failures": retention_failures, "retention_unknowns": retention_unknowns,
        "delayed_dependency_failures": delayed_dep_failures, "stale_file_regressions": stale_regressions,
        "independent_recovery_failures": indep_rec_failures, "outcome_regressions": outcome_failures,
        "headroom_capture_pct": headroom_pct, "trial_verdict": trial_verdict,
        "falsifier": {
            "trial_verdict": trial_verdict, "accepted_for_live_trial": accepted,
            "meets_full_plan_budget": meets_full_budget, "zero_lost_required_facts": zero_lost,
            "zero_failed_recovery": zero_recovery_fail, "zero_outcome_regressions": zero_outcome_reg,
            "meets_boundary_budget": meets_boundary, "meets_removed_budget": meets_removed,
            "meets_hits_budget": meets_hits, "meets_overhead_budget": meets_overhead,
            "meets_gross_budget": meets_gross, "meets_net_budget": meets_net,
            "meets_break_even_budget": meets_break_even, "reasons": reasons,
        },
        "events": events, "refused_events": refused, "unknown_events": unknowns,
    }


def strip_private_details(report: Mapping[str, Any]) -> dict[str, Any]:
    """Return a fresh allowlisted aggregates-only report free of IDs, paths, checklists, or text."""
    by_thr_out: dict[str, dict[str, Any]] = {}
    for k, row in (report.get("by_threshold") or {}).items():
        if not isinstance(row, Mapping):
            continue
        f = row.get("falsifier") or {}
        by_thr_out[str(k)] = {
            "threshold": int(row.get("threshold", 0)),
            "eligible_boundaries": int(row.get("eligible_boundaries", 0)),
            "refused_unsafe_boundaries": int(row.get("refused_unsafe_boundaries", 0)),
            "unknown_boundaries": int(row.get("unknown_boundaries", 0)),
            "blocker_counts": {str(bk): int(bv) for bk, bv in (row.get("blocker_counts") or {}).items()},
            "avg_removed_cached_tokens": float(row.get("avg_removed_cached_tokens", 0.0)),
            "avg_subsequent_requests": float(row.get("avg_subsequent_requests", 0.0)),
            "avg_cost_units_per_boundary": float(row.get("avg_cost_units_per_boundary", 0.0)),
            "gross_saved_units": float(row.get("gross_saved_units", 0.0)),
            "summarization_units": float(row.get("summarization_units", 0.0)),
            "rebuild_units": float(row.get("rebuild_units", 0.0)),
            "recovery_units": float(row.get("recovery_units", 0.0)),
            "total_cost_units": float(row.get("total_cost_units", 0.0)),
            "net_saved_units": float(row.get("net_saved_units", 0.0)),
            "median_break_even_hits": row.get("median_break_even_hits"),
            "mean_break_even_hits": row.get("mean_break_even_hits"),
            "boundaries_clearing_break_even": int(row.get("boundaries_clearing_break_even", 0)),
            "retention_checked": int(row.get("retention_checked", 0)),
            "retention_failures": int(row.get("retention_failures", 0)),
            "retention_unknowns": int(row.get("retention_unknowns", 0)),
            "delayed_dependency_failures": int(row.get("delayed_dependency_failures", 0)),
            "stale_file_regressions": int(row.get("stale_file_regressions", 0)),
            "independent_recovery_failures": int(row.get("independent_recovery_failures", 0)),
            "outcome_regressions": int(row.get("outcome_regressions", 0)),
            "headroom_capture_pct": row.get("headroom_capture_pct"),
            "trial_verdict": str(row.get("trial_verdict", "unknown")),
            "falsifier": {
                "trial_verdict": str(f.get("trial_verdict", "unknown")),
                "accepted_for_live_trial": bool(f.get("accepted_for_live_trial", False)),
                "meets_full_plan_budget": bool(f.get("meets_full_plan_budget", False)),
                "zero_lost_required_facts": bool(f.get("zero_lost_required_facts", False)),
                "zero_failed_recovery": bool(f.get("zero_failed_recovery", False)),
                "zero_outcome_regressions": bool(f.get("zero_outcome_regressions", False)),
                "meets_boundary_budget": bool(f.get("meets_boundary_budget", False)),
                "meets_removed_budget": bool(f.get("meets_removed_budget", False)),
                "meets_hits_budget": bool(f.get("meets_hits_budget", False)),
                "meets_overhead_budget": bool(f.get("meets_overhead_budget", False)),
                "meets_gross_budget": bool(f.get("meets_gross_budget", False)),
                "meets_net_budget": bool(f.get("meets_net_budget", False)),
                "meets_break_even_budget": bool(f.get("meets_break_even_budget", False)),
                "reasons": [str(r) for r in (f.get("reasons") or ())],
            },
        }
    ceiling = report.get("oracle_ceiling") or {}
    return {
        "schema_version": int(report.get("schema_version", 2)),
        "aggregates_only": True,
        "shadow_mode": bool(report.get("shadow_mode", True)),
        "model_visible_changes": int(report.get("model_visible_changes", 0)),
        "sessions_evaluated": int(report.get("sessions_evaluated", 0)),
        "turns_evaluated": int(report.get("turns_evaluated", 0)),
        "thresholds_compared": [int(t) for t in (report.get("thresholds_compared") or ())],
        "budget": dict(report.get("budget") or DEFAULT_BUDGET),
        "oracle_ceiling": {
            "baseline_requests": float(ceiling.get("baseline_requests", 0.0)),
            "baseline_cache_read_units": float(ceiling.get("baseline_cache_read_units", 0.0)),
            "indispensable_floor_tokens": int(ceiling.get("indispensable_floor_tokens", 0)),
            "indispensable_floor_units": float(ceiling.get("indispensable_floor_units", 0.0)),
            "theoretical_headroom_units": float(ceiling.get("theoretical_headroom_units", 0.0)),
        },
        "best_candidate_threshold": report.get("best_candidate_threshold"),
        "by_threshold": by_thr_out,
    }


def evaluate_shadow_corpus(
    sessions: Sequence[Mapping[str, Any]],
    *,
    thresholds: Sequence[int] = SHADOW_THRESHOLDS,
    facade: Any = None,
    survival: Any = None,
    compaction_history: Sequence[tuple[str, int]] | None = None,
    budget: Mapping[str, float | int] | None = None,
    indispensable_floor_tokens: int | None = None,
    aggregates_only: bool = False,
) -> dict[str, Any]:
    """Run shadow milestone evaluation across a corpus and compare all thresholds."""
    active_budget = dict(DEFAULT_BUDGET)
    if budget:
        active_budget.update(budget)
    session_results = [
        evaluate_shadow_session(s, thresholds=thresholds, facade=facade, survival=survival, compaction_history=compaction_history)
        for s in sessions
    ]
    total_turns = sum(sr["turns"] for sr in session_results)
    baseline_requests = round(sum(sr["baseline_requests"] for sr in session_results), 2)
    baseline_cache_read_units = round(sum(sr["baseline_cache_read_units"] for sr in session_results), 2)
    floor_tokens = _nonneg_int(indispensable_floor_tokens, 0)
    floor_units = round(baseline_requests * floor_tokens * DEFAULT_UNIT_RATIOS["cache_read"], 2) if floor_tokens else 0.0
    theoretical_headroom_units = round(max(0.0, baseline_cache_read_units - floor_units), 2)

    threshold_reports: dict[str, dict[str, Any]] = {}
    for threshold in thresholds:
        events = [e for sr in session_results for e in sr["by_threshold"][threshold]["would_compact_events"]]
        refused = [r for sr in session_results for r in sr["by_threshold"][threshold]["refused_unsafe_events"]]
        unknowns = [u for sr in session_results for u in sr["by_threshold"][threshold]["unknown_events"]]
        threshold_reports[str(threshold)] = _aggregate_threshold(threshold, events, refused, unknowns, active_budget, theoretical_headroom_units)

    ranked = sorted(
        threshold_reports.values(),
        key=lambda row: (1 if row["falsifier"]["accepted_for_live_trial"] else 0, row["net_saved_units"]),
        reverse=True,
    )
    best_candidate = ranked[0]["threshold"] if ranked and ranked[0]["falsifier"]["accepted_for_live_trial"] else None
    report = {
        "schema_version": 2, "aggregates_only": False, "shadow_mode": True, "model_visible_changes": 0,
        "sessions_evaluated": len(session_results), "turns_evaluated": total_turns,
        "thresholds_compared": list(thresholds), "budget": active_budget,
        "oracle_ceiling": {
            "baseline_requests": baseline_requests, "baseline_cache_read_units": baseline_cache_read_units,
            "indispensable_floor_tokens": floor_tokens, "indispensable_floor_units": floor_units,
            "theoretical_headroom_units": theoretical_headroom_units,
        },
        "best_candidate_threshold": best_candidate, "by_threshold": threshold_reports,
    }
    return strip_private_details(report) if aggregates_only else report


def format_shadow_report_markdown(report: Mapping[str, Any]) -> str:
    """Render a concise privacy-safe markdown comparison table for the shadow milestone report."""
    ceiling = report.get("oracle_ceiling") or {}
    lines = [
        "# Milestone Compaction Shadow Report", "",
        f"- Mode: shadow (`model_visible_changes={report.get('model_visible_changes', 0)}`) | Sessions: {report.get('sessions_evaluated', 0)} | Turns: {report.get('turns_evaluated', 0)}",
        f"- Baseline cache-read units: {ceiling.get('baseline_cache_read_units', 0):,.2f} | Theoretical headroom: {ceiling.get('theoretical_headroom_units', 0):,.2f} | Best candidate: {report.get('best_candidate_threshold')}",
        "",
        "| Threshold | Safe Boundaries | Refused Unsafe | Unknown | Avg Removed | Gross Units | Cost Units | Net Units | Median Break-Even | Retention Fails | Trial Verdict |",
        "|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    by_thr = report.get("by_threshold") or {}
    for thr in report.get("thresholds_compared") or sorted(int(k) for k in by_thr):
        row = by_thr.get(str(thr)) or {}
        be = row.get("median_break_even_hits")
        be_str = f"{be:.2f}" if isinstance(be, (int, float)) else "n/a"
        verdict = str((row.get("falsifier") or {}).get("trial_verdict") or row.get("trial_verdict") or "unknown").upper()
        lines.append(
            f"| {int(thr) // 1000}K | {row.get('eligible_boundaries', 0)} | {row.get('refused_unsafe_boundaries', 0)} | "
            f"{row.get('unknown_boundaries', 0)} | {row.get('avg_removed_cached_tokens', 0):,.0f} | "
            f"{row.get('gross_saved_units', 0):,.0f} | {row.get('total_cost_units', 0):,.0f} | "
            f"{row.get('net_saved_units', 0):,.0f} | {be_str} | {row.get('retention_failures', 0)} | {verdict} |"
        )
    lines.append("")
    return "\n".join(lines)
