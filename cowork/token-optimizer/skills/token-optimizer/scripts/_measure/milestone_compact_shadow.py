"""Shadow milestone-compaction policy, required-state checklist, and unit economics.

Shadow mode only: evaluates safe milestone boundaries across candidate context
thresholds (150K, 200K, 250K, 300K), records what compaction would do, builds
the required-state checklist that any summary must retain, verifies candidate
summaries deterministically, and prices per-boundary unit economics and
break-even hits. Never mutates settings, prompts, checkpoints, or model-visible
output. Runs strictly off hook paths.
"""
from __future__ import annotations

import math
import statistics
from typing import Any, Mapping, Sequence

SHADOW_THRESHOLDS: tuple[int, ...] = (150_000, 200_000, 250_000, 300_000)

REQUIRED_STATE_FIELDS: tuple[str, ...] = (
    "active_instructions",
    "unresolved_questions",
    "decisions",
    "current_file_versions",
    "failures",
    "exact_recovery_references",
)

# Planning budget for safe-milestone compaction (input-equivalent limit units).
DEFAULT_BUDGET: dict[str, float | int] = {
    "eligible_boundaries": 10,
    "removed_cached_tokens_per_boundary": 100_000,
    "subsequent_requests_per_boundary": 150,
    "overhead_units_per_boundary": 200_000.0,
    "gross_units": 15_000_000.0,
    "net_units": 13_000_000.0,
    "break_even_hits": 20.0,
}

# Standard input-equivalent ratios for unit-priced fixtures without a live
# model card. Exact model-card ratios take precedence when facade+model exist.
DEFAULT_UNIT_RATIOS: dict[str, float] = {
    "input": 1.0,
    "cache_read": 0.1,
    "cache_write_5m": 1.25,
    "cache_write_1h": 2.0,
    "output": 5.0,
}

DEFAULT_SUMMARY_OUTPUT_TOKENS = 20_000
DEFAULT_POST_COMPACT_RATIO = 0.25
DEFAULT_POST_COMPACT_FLOOR = 25_000
DELAYED_DEPENDENCY_MIN_CALLS = 10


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


def _resolve_ratios(facade: Any = None, model: str | None = None, *, full_input: int = 0, as_of: Any = None) -> tuple[dict[str, float], str]:
    """Return (ratios_dict, basis_label) using exact model cards when available."""
    if facade is not None and model:
        try:
            from . import limit_units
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


def _has_unresolved_failing_test(state: Mapping[str, Any]) -> bool:
    """True when the latest verification check failed or an active failure is mid-fix."""
    if state.get("failing_test_mid_fix") is True:
        return True
    checks = state.get("checks")
    if _is_seq(checks):
        latest_by_target: dict[str, str] = {}
        for item in checks:
            if not isinstance(item, Mapping):
                continue
            target = _norm_text(item.get("target") or item.get("command") or item.get("id") or "")
            outcome = _norm_text(item.get("outcome") or item.get("status") or "")
            if target and outcome:
                latest_by_target[target] = outcome
        if any(outcome in ("failed", "fail", "error") for outcome in latest_by_target.values()):
            return True
    failures = state.get("failures")
    if _is_seq(failures):
        for item in failures:
            if isinstance(item, Mapping) and (
                item.get("mid_fix") is True
                or (item.get("resolved") is False and item.get("blocks_compaction") is True)
            ):
                return True
    return False


def _has_unsettled_edit(state: Mapping[str, Any]) -> bool:
    """True when any file edit is unsettled, interrupted, or in-flight."""
    if state.get("unsettled_edit") is True or state.get("interrupted_edit") is True or state.get("settled") is False:
        return True
    in_flight = state.get("in_progress_edits") or state.get("unsettled_files")
    if _is_seq(in_flight) and len(in_flight) > 0:
        return True
    tool_calls = state.get("open_tool_calls")
    if _is_seq(tool_calls):
        for call in tool_calls:
            name = _norm_text(call.get("name") if isinstance(call, Mapping) else call)
            if name in ("edit", "write", "multiedit", "notebookedit", "apply_patch"):
                return True
    return False


def _has_pending_question(state: Mapping[str, Any]) -> bool:
    """True when an unanswered blocking question or unfinished work blocks a safe boundary."""
    if state.get("pending_question") is True or state.get("pending_work") is True or state.get("completion_cue") is False:
        return True
    questions = state.get("unresolved_questions")
    if _is_seq(questions):
        for item in questions:
            if isinstance(item, Mapping) and (item.get("blocking") is True or item.get("awaiting_answer") is True):
                return True
    return False


def detect_safe_boundary(state: Mapping[str, Any], *, context_tokens: int, threshold: int) -> dict[str, Any]:
    """Evaluate whether a turn state is a safe compaction milestone at *threshold*."""
    ctx, thr = _nonneg_int(context_tokens), _nonneg_int(threshold)
    blockers: list[str] = []
    if ctx < thr:
        blockers.append("below_threshold")
    if _has_unsettled_edit(state):
        blockers.append("unsettled_edit")
    if _has_unresolved_failing_test(state):
        blockers.append("failing_test_mid_fix")
    if _has_pending_question(state):
        blockers.append("pending_question")
    if state.get("safe_pause") is False:
        blockers.append("mid_turn")
    if "tool_calls" in state and "user_turns" in state:
        if _nonneg_int(state.get("tool_calls")) < 5 and _nonneg_int(state.get("user_turns")) < 2 and state.get("completion_cue") is not True:
            blockers.append("no_progress")

    safety_blockers = sorted(b for b in blockers if b != "below_threshold")
    safe_boundary = len(safety_blockers) == 0
    would_compact = safe_boundary and ctx >= thr
    blockers_sorted = sorted(blockers)
    return {
        "threshold": thr,
        "context_tokens": ctx,
        "safe_boundary": safe_boundary,
        "would_compact": would_compact,
        "blockers": blockers_sorted,
        "safety_blockers": safety_blockers,
        "reason": "safe_milestone" if would_compact else ",".join(blockers_sorted),
    }


def _attach_optional_meta(entry: dict[str, Any], item: Mapping[str, Any]) -> None:
    if item.get("must_contain"):
        entry["must_contain"] = list(item["must_contain"])
    if item.get("needed_after_calls") is not None:
        entry["needed_after_calls"] = _nonneg_int(item["needed_after_calls"])


def _normalize_text_items(raw: Any, prefix: str) -> list[dict[str, Any]]:
    out, seen = [], set()
    if not _is_seq(raw):
        return out
    for idx, item in enumerate(raw):
        if isinstance(item, str):
            entry: dict[str, Any] = {"id": f"{prefix}-{idx + 1}", "text": " ".join(item.split()).strip()}
        elif isinstance(item, Mapping):
            entry = dict(item)
            entry.setdefault("id", f"{prefix}-{idx + 1}")
            entry["text"] = " ".join(str(item.get("text") or item.get("summary") or item.get("target") or "").split()).strip()
        else:
            continue
        key = _norm_text(entry.get("text") or entry.get("id"))
        if key and key not in seen:
            seen.add(key)
            out.append(entry)
    return out


def _normalize_file_versions(raw: Any) -> list[dict[str, Any]]:
    out, seen = [], set()
    if not _is_seq(raw):
        return out
    for idx, item in enumerate(raw):
        if isinstance(item, str):
            entry: dict[str, Any] = {"id": f"file-{idx + 1}", "path": item.strip(), "version": "", "stale_versions": []}
        elif isinstance(item, Mapping):
            stale_raw = item.get("stale_versions") or []
            stale = [stale_raw.strip()] if isinstance(stale_raw, str) and stale_raw.strip() else (
                [str(s).strip() for s in stale_raw if str(s).strip()] if _is_seq(stale_raw) else []
            )
            entry = {
                "id": str(item.get("id") or f"file-{idx + 1}"),
                "path": str(item.get("path") or item.get("file") or "").strip(),
                "version": str(item.get("version") or item.get("revision") or item.get("hash") or "").strip(),
                "stale_versions": stale,
            }
            _attach_optional_meta(entry, item)
        else:
            continue
        key = f"{entry['path']}::{entry['version']}"
        if entry["path"] and key not in seen:
            seen.add(key)
            out.append(entry)
    return out


def _normalize_failures(raw: Any) -> list[dict[str, Any]]:
    out, seen = [], set()
    if not _is_seq(raw):
        return out
    for idx, item in enumerate(raw):
        if isinstance(item, str):
            entry: dict[str, Any] = {"id": f"fail-{idx + 1}", "target": "", "error": " ".join(item.split()).strip(), "resolved": False}
        elif isinstance(item, Mapping):
            entry = {
                "id": str(item.get("id") or f"fail-{idx + 1}"),
                "target": " ".join(str(item.get("target") or item.get("command") or "").split()).strip(),
                "error": " ".join(str(item.get("error") or item.get("error_signature") or item.get("text") or "").split()).strip(),
                "resolved": bool(item.get("resolved", False)),
            }
            _attach_optional_meta(entry, item)
        else:
            continue
        key = _norm_text(entry["target"] + " " + entry["error"])
        if key and key not in seen:
            seen.add(key)
            out.append(entry)
    return out


def _normalize_recovery_refs(raw: Any) -> list[dict[str, Any]]:
    out, seen = [], set()
    if not _is_seq(raw):
        return out
    for idx, item in enumerate(raw):
        if isinstance(item, str):
            entry: dict[str, Any] = {"ref_id": f"ref-{idx + 1}", "reference": item.strip(), "needed_after_calls": None}
        elif isinstance(item, Mapping):
            needed_after = item.get("needed_after_calls")
            entry = {
                "ref_id": str(item.get("ref_id") or item.get("id") or f"ref-{idx + 1}"),
                "kind": str(item.get("kind") or "reference"),
                "reference": str(item.get("reference") or item.get("ref") or item.get("target") or item.get("path") or "").strip(),
                "detail": " ".join(str(item.get("detail") or item.get("text") or "").split()).strip(),
                "needed_after_calls": _nonneg_int(needed_after) if needed_after is not None else None,
            }
            if item.get("must_contain"):
                entry["must_contain"] = list(item["must_contain"])
        else:
            continue
        key = _norm_text(entry["reference"])
        if entry["reference"] and key not in seen:
            seen.add(key)
            out.append(entry)
    return out


def build_required_state_checklist(state: Mapping[str, Any]) -> dict[str, Any]:
    """Assemble the 6-category required-state checklist a compaction summary must preserve."""
    items = {
        "active_instructions": _normalize_text_items(state.get("active_instructions") or state.get("constraints") or [], "instr"),
        "unresolved_questions": _normalize_text_items(state.get("unresolved_questions") or state.get("open_questions") or [], "question"),
        "decisions": _normalize_text_items(state.get("decisions") or [], "decision"),
        "current_file_versions": _normalize_file_versions(state.get("current_file_versions") or state.get("modified_files") or []),
        "failures": _normalize_failures(state.get("failures") or state.get("dead_ends") or []),
        "exact_recovery_references": _normalize_recovery_refs(
            state.get("exact_recovery_references") or state.get("recovery_references") or state.get("archive_pointers") or []
        ),
    }
    counts = {field: len(items[field]) for field in REQUIRED_STATE_FIELDS}
    delayed = sum(
        1 for r in items["exact_recovery_references"]
        if r.get("needed_after_calls") is not None and r["needed_after_calls"] > DELAYED_DEPENDENCY_MIN_CALLS
    )
    return {
        "fields": list(REQUIRED_STATE_FIELDS),
        "items": items,
        "counts": counts,
        "total_items": sum(counts.values()),
        "delayed_dependencies_beyond_10_calls": delayed,
    }


def checklist_from_sidecar(sidecar: Mapping[str, Any] | None, task_state: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Build a required-state checklist from a continuity checkpoint sidecar and task_state."""
    sc = sidecar if isinstance(sidecar, Mapping) else {}
    ts = task_state if isinstance(task_state, Mapping) else (sc.get("task_state") if isinstance(sc.get("task_state"), Mapping) else {})

    instructions = [
        {"text": str(row["text"]), "source": row.get("source")}
        for row in list(ts.get("constraints") or ()) + list(ts.get("current_direction") or ())
        if isinstance(row, Mapping) and row.get("text")
    ]
    questions = [{"text": str(q), "blocking": True} for q in sc.get("open_questions") or ()]
    for req in ts.get("requirements") or ():
        if isinstance(req, Mapping) and req.get("text") and str(req.get("status") or "").lower() not in ("completed", "done", "complete"):
            questions.append({"text": str(req["text"]), "blocking": False})

    file_versions = []
    for f in ts.get("changed_files") or sc.get("modified_files") or ():
        if isinstance(f, Mapping):
            file_versions.append({
                "path": str(f.get("path") or ""),
                "version": str(f.get("version") or f.get("op") or "modified"),
                "stale_versions": list(f.get("stale_versions") or ()),
            })
        elif isinstance(f, (list, tuple)) and f:
            file_versions.append({"path": str(f[0]), "version": str(f[1]) if len(f) > 1 else "modified", "stale_versions": []})
        elif isinstance(f, str):
            file_versions.append({"path": f, "version": "modified", "stale_versions": []})

    failures = [
        {"target": str(de.get("target") or ""), "error": str(de.get("error") or de.get("text") or ""), "resolved": False}
        for de in ts.get("dead_ends") or () if isinstance(de, Mapping)
    ] + [
        {"target": str(chk.get("target") or ""), "error": str(chk.get("summary") or "failed"), "resolved": False}
        for chk in ts.get("checks") or () if isinstance(chk, Mapping) and str(chk.get("outcome") or "").lower() == "failed"
    ]

    recovery_refs = (
        [{"kind": "archive_pointer", "reference": str(p)} for p in ts.get("archive_pointers") or sc.get("archive_pointers") or ()]
        + [{"kind": "recent_read", "reference": str(r)} for r in sc.get("recent_reads") or ()]
    )
    return build_required_state_checklist({
        "active_instructions": instructions,
        "unresolved_questions": questions,
        "decisions": list(sc.get("key_decisions") or ()),
        "current_file_versions": file_versions,
        "failures": failures,
        "exact_recovery_references": recovery_refs,
    })


def _item_match_tokens(category: str, item: Mapping[str, Any]) -> list[str]:
    explicit = item.get("must_contain")
    if _is_seq(explicit):
        tokens = [_norm_text(t) for t in explicit if _norm_text(t)]
        if tokens:
            return tokens
    if category == "current_file_versions":
        return [t for t in (_norm_text(item.get("path")), _norm_text(item.get("version"))) if t]
    if category == "failures":
        return [t for t in (_norm_text(item.get("target")), _norm_text(item.get("error"))) if t]
    if category == "exact_recovery_references":
        ref = _norm_text(item.get("reference"))
        return [ref] if ref else []
    text = _norm_text(item.get("text"))
    return [text] if text else []


def verify_summary_retention(checklist: Mapping[str, Any], summary_text: str) -> dict[str, Any]:
    """Deterministically verify that *summary_text* retains every required state item."""
    norm_summary = _norm_text(summary_text)
    items_by_cat = checklist.get("items") if isinstance(checklist, Mapping) else {}
    missing, stale_regressions, superseded_resurrections, delayed_failures = [], [], [], []
    by_category: dict[str, dict[str, Any]] = {}
    total_required = preserved_count = 0

    for category in REQUIRED_STATE_FIELDS:
        entries = list((items_by_cat or {}).get(category) or ())
        cat_missing, cat_preserved = [], 0
        for entry in entries:
            total_required += 1
            tokens = _item_match_tokens(category, entry)
            matched = bool(tokens) and all(tok in norm_summary for tok in tokens)

            if category == "current_file_versions":
                cur_ver = _norm_text(entry.get("version"))
                for stale in entry.get("stale_versions") or ():
                    stale_norm = _norm_text(stale)
                    if stale_norm and stale_norm in norm_summary and (not cur_ver or cur_ver not in norm_summary):
                        stale_regressions.append({
                            "path": entry.get("path"),
                            "stale_version": stale,
                            "expected_version": entry.get("version"),
                        })
                        matched = False

            if category == "decisions" and entry.get("supersedes"):
                old_norm = _norm_text(entry.get("supersedes"))
                if old_norm and old_norm in norm_summary and not matched:
                    superseded_resurrections.append({
                        "id": entry.get("id"),
                        "superseded": entry.get("supersedes"),
                        "active": entry.get("text"),
                    })

            if matched:
                preserved_count += 1
                cat_preserved += 1
            else:
                miss_record: dict[str, Any] = {
                    "category": category,
                    "id": entry.get("id") or entry.get("ref_id"),
                    "expected_tokens": tokens,
                }
                needed_after = entry.get("needed_after_calls")
                if needed_after is not None and _nonneg_int(needed_after) > DELAYED_DEPENDENCY_MIN_CALLS:
                    miss_record["needed_after_calls"] = _nonneg_int(needed_after)
                    delayed_failures.append(miss_record)
                cat_missing.append(miss_record)
                missing.append(miss_record)

        by_category[category] = {"required": len(entries), "preserved": cat_preserved, "missing": cat_missing}

    passed = not (missing or stale_regressions or superseded_resurrections or delayed_failures)
    return {
        "passed": passed,
        "total_required": total_required,
        "preserved_count": preserved_count,
        "missing": missing,
        "stale_regressions": stale_regressions,
        "superseded_resurrections": superseded_resurrections,
        "delayed_dependency_failures": delayed_failures,
        "by_category": by_category,
    }


def score_boundary_economics(
    *,
    before_tokens: int,
    after_tokens: int,
    subsequent_requests: float,
    ratios: Mapping[str, float] | None = None,
    cache_write_ttl: str = "5m",
    summary_input_tokens: int | None = None,
    summary_output_tokens: int | None = None,
    rebuild_tokens: int | None = None,
    recovery_tokens: int = 0,
    recovery_rate_ratio: float = 1.0,
    summarization_units_override: float | None = None,
    rebuild_units_override: float | None = None,
    recovery_units_override: float | None = None,
    pricing_basis: str = "standard_unit_ratios",
) -> dict[str, Any]:
    """Compute per-boundary gross savings, compaction/rebuild/recovery costs, net units, and break-even hits."""
    r = dict(DEFAULT_UNIT_RATIOS)
    if ratios:
        for k, v in ratios.items():
            if k in r and isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v):
                r[k] = float(v)

    before, after = _nonneg_int(before_tokens), _nonneg_int(after_tokens)
    removed, hits = max(0, before - after), _nonneg_float(subsequent_requests)
    read_ratio = r["cache_read"]
    write_ratio = r["cache_write_1h"] if cache_write_ttl == "1h" else r["cache_write_5m"]
    output_ratio = r["output"]
    gross = removed * hits * read_ratio

    if summarization_units_override is not None:
        summ = _nonneg_float(summarization_units_override)
    else:
        sum_in = before if summary_input_tokens is None else _nonneg_int(summary_input_tokens)
        sum_out = min(after, DEFAULT_SUMMARY_OUTPUT_TOKENS) if summary_output_tokens is None else _nonneg_int(summary_output_tokens)
        summ = sum_in * read_ratio + sum_out * output_ratio

    reb = _nonneg_float(rebuild_units_override) if rebuild_units_override is not None else (
        (after if rebuild_tokens is None else _nonneg_int(rebuild_tokens)) * write_ratio
    )
    rec = _nonneg_float(recovery_units_override) if recovery_units_override is not None else (
        _nonneg_int(recovery_tokens) * _nonneg_float(recovery_rate_ratio, 1.0)
    )
    total_cost = summ + reb + rec
    net = gross - total_cost
    per_hit = removed * read_ratio
    break_even = round(total_cost / per_hit, 2) if per_hit > 0 else None

    return {
        "before_tokens": before,
        "after_tokens": after,
        "removed_cached_tokens": removed,
        "subsequent_requests": round(hits, 4),
        "cache_read_ratio": read_ratio,
        "cache_write_ratio": write_ratio,
        "output_ratio": output_ratio,
        "pricing_basis": pricing_basis,
        "gross_saved_units": round(gross, 2),
        "summarization_units": round(summ, 2),
        "rebuild_units": round(reb, 2),
        "recovery_units": round(rec, 2),
        "total_cost_units": round(total_cost, 2),
        "net_saved_units": round(net, 2),
        "savings_per_hit_units": round(per_hit, 2),
        "break_even_hits": break_even,
        "clears_break_even": break_even is not None and hits >= break_even,
    }


def _estimate_after_tokens(turn: Mapping[str, Any], effective_before: int) -> int:
    explicit = turn.get("estimated_after_tokens")
    if explicit is not None:
        return min(effective_before, _nonneg_int(explicit))
    return min(effective_before, max(DEFAULT_POST_COMPACT_FLOOR, int(effective_before * DEFAULT_POST_COMPACT_RATIO)))


def evaluate_shadow_session(
    session: Mapping[str, Any],
    *,
    thresholds: Sequence[int] = SHADOW_THRESHOLDS,
    facade: Any = None,
    survival: Any = None,
) -> dict[str, Any]:
    """Simulate shadow milestone compaction for one session across all candidate thresholds."""
    sid = str(session.get("session_id") or "synthetic-session")
    model = session.get("model")
    ttl = str(session.get("cache_write_ttl") or "5m")
    turns = list(session.get("turns") or ())
    ratios, basis = _resolve_ratios(facade, model)

    baseline_cache_read_units = 0.0
    baseline_requests = 0.0
    for idx, turn in enumerate(turns):
        ctx = _nonneg_int(turn.get("context_tokens"))
        baseline_cache_read_units += ctx * ratios["cache_read"]
        baseline_requests += 1.0
        if turn.get("subsequent_requests") is not None:
            extra_projected = max(0.0, _nonneg_float(turn.get("subsequent_requests")) - max(0, len(turns) - idx - 1))
            if extra_projected > 0:
                baseline_cache_read_units += ctx * extra_projected * ratios["cache_read"]
                baseline_requests += extra_projected

    per_threshold: dict[int, dict[str, Any]] = {}
    for threshold in thresholds:
        would_compact_events, refused_unsafe_events, boundary_indices, pending_events = [], [], [], []
        cumulative_reduction = 0

        for idx, turn in enumerate(turns):
            effective_ctx = max(0, _nonneg_int(turn.get("context_tokens")) - cumulative_reduction)
            decision = detect_safe_boundary(turn, context_tokens=effective_ctx, threshold=threshold)
            turn_id = turn.get("turn_id") or f"turn-{idx + 1}"

            if effective_ctx >= threshold and not decision["safe_boundary"]:
                refused_unsafe_events.append({
                    "session_id": sid, "turn_index": idx, "turn_id": turn_id,
                    "threshold": threshold, "context_tokens": effective_ctx,
                    "blockers": decision["safety_blockers"],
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
            retention = verify_summary_retention(checklist, cand_summary) if isinstance(cand_summary, str) else None
            ev = {
                "session_id": sid, "turn_index": idx, "turn_id": turn_id, "threshold": threshold,
                "before_tokens": effective_ctx, "estimated_after_tokens": after,
                "estimated_removed_cached_tokens": removed, "safe_boundary": True, "would_compact": True,
                "required_state_checklist": checklist, "retention_check": retention,
            }
            boundary_indices.append(idx)
            pending_events.append((idx, ev, turn))
            cumulative_reduction += removed

        for pos, (b_idx, ev, turn) in enumerate(pending_events):
            next_b_idx = boundary_indices[pos + 1] if pos + 1 < len(boundary_indices) else len(turns)
            raw_hits = _nonneg_float(turn["subsequent_requests"]) if turn.get("subsequent_requests") is not None else float(max(0, next_b_idx - b_idx - 1))
            effective_hits = raw_hits
            if survival is not None and getattr(survival, "usable", False):
                from . import compaction_survival
                future_ctxs = [_nonneg_int(turns[j].get("context_tokens")) for j in range(b_idx + 1, next_b_idx)]
                if future_ctxs:
                    effective_hits = compaction_survival.survival_weighted_hits(survival, ev["before_tokens"], future_ctxs)

            ev["raw_subsequent_requests"] = round(raw_hits, 4)
            ev["economics"] = score_boundary_economics(
                before_tokens=ev["before_tokens"], after_tokens=ev["estimated_after_tokens"],
                subsequent_requests=effective_hits, ratios=ratios, cache_write_ttl=ttl,
                summary_input_tokens=turn.get("summary_input_tokens"),
                summary_output_tokens=turn.get("summary_output_tokens"),
                rebuild_tokens=turn.get("rebuild_tokens"),
                recovery_tokens=_nonneg_int(turn.get("recovery_tokens")),
                summarization_units_override=turn.get("summarization_units"),
                rebuild_units_override=turn.get("rebuild_units"),
                recovery_units_override=turn.get("recovery_units"),
                pricing_basis=basis,
            )
            would_compact_events.append(ev)

        per_threshold[threshold] = {
            "would_compact_events": would_compact_events,
            "refused_unsafe_events": refused_unsafe_events,
        }

    return {
        "session_id": sid, "model": model, "turns": len(turns),
        "baseline_requests": round(baseline_requests, 2),
        "baseline_cache_read_units": round(baseline_cache_read_units, 2),
        "by_threshold": per_threshold,
    }


def _aggregate_threshold(
    threshold: int,
    events: list[dict[str, Any]],
    refused: list[dict[str, Any]],
    active_budget: Mapping[str, float | int],
    theoretical_headroom_units: float,
) -> dict[str, Any]:
    blocker_counts: dict[str, int] = {}
    for ref in refused:
        for b in ref["blockers"]:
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
    retention_failures = sum(1 for r in checked if not r["passed"])
    delayed_dep_failures = sum(len(r["delayed_dependency_failures"]) for r in checked)
    stale_regressions = sum(len(r["stale_regressions"]) for r in checked)

    avg_removed = round(sum(e["estimated_removed_cached_tokens"] for e in events) / len(events), 2) if events else 0.0
    avg_hits = round(sum(e["economics"]["subsequent_requests"] for e in events) / len(events), 2) if events else 0.0
    avg_cost = round(total_cost / len(events), 2) if events else 0.0
    headroom_pct = round(net * 100.0 / theoretical_headroom_units, 2) if theoretical_headroom_units > 0 else None

    meets_boundary = len(events) >= int(active_budget["eligible_boundaries"])
    meets_net = net >= float(active_budget["net_units"])
    meets_overhead = (not events) or (avg_cost <= float(active_budget["overhead_units_per_boundary"]))
    zero_lost = retention_failures == 0
    zero_recovery_fail = delayed_dep_failures == 0 and stale_regressions == 0
    positive_net = net > 0.0

    reasons: list[str] = []
    if not zero_lost:
        reasons.append(f"lost_required_facts:{retention_failures}")
    if not zero_recovery_fail:
        reasons.append(f"failed_recovery:delayed={delayed_dep_failures},stale={stale_regressions}")
    if not positive_net:
        reasons.append("non_positive_net_units")
    if not meets_boundary:
        reasons.append(f"boundaries_below_budget:{len(events)}<{int(active_budget['eligible_boundaries'])}")
    if not meets_net:
        reasons.append(f"net_below_budget:{round(net, 2)}<{float(active_budget['net_units'])}")
    if not meets_overhead:
        reasons.append(f"overhead_above_budget:{avg_cost}>{float(active_budget['overhead_units_per_boundary'])}")

    return {
        "threshold": threshold,
        "eligible_boundaries": len(events),
        "refused_unsafe_boundaries": len(refused),
        "blocker_counts": dict(sorted(blocker_counts.items())),
        "avg_removed_cached_tokens": avg_removed,
        "avg_subsequent_requests": avg_hits,
        "avg_cost_units_per_boundary": avg_cost,
        "gross_saved_units": round(gross, 2),
        "summarization_units": round(summ, 2),
        "rebuild_units": round(reb, 2),
        "recovery_units": round(rec, 2),
        "total_cost_units": round(total_cost, 2),
        "net_saved_units": round(net, 2),
        "median_break_even_hits": round(statistics.median(break_evens), 2) if break_evens else None,
        "mean_break_even_hits": round(sum(break_evens) / len(break_evens), 2) if break_evens else None,
        "boundaries_clearing_break_even": clears,
        "retention_checked": len(checked),
        "retention_failures": retention_failures,
        "delayed_dependency_failures": delayed_dep_failures,
        "stale_file_regressions": stale_regressions,
        "headroom_capture_pct": headroom_pct,
        "falsifier": {
            "accepted_for_live_trial": positive_net and zero_lost and zero_recovery_fail,
            "meets_full_plan_budget": meets_boundary and meets_net and meets_overhead and zero_lost and zero_recovery_fail,
            "zero_lost_required_facts": zero_lost,
            "zero_failed_recovery": zero_recovery_fail,
            "meets_boundary_budget": meets_boundary,
            "meets_net_budget": meets_net,
            "meets_overhead_budget": meets_overhead,
            "reasons": reasons,
        },
        "events": events,
        "refused_events": refused,
    }


def evaluate_shadow_corpus(
    sessions: Sequence[Mapping[str, Any]],
    *,
    thresholds: Sequence[int] = SHADOW_THRESHOLDS,
    facade: Any = None,
    survival: Any = None,
    budget: Mapping[str, float | int] | None = None,
    indispensable_floor_tokens: int | None = None,
) -> dict[str, Any]:
    """Run shadow milestone evaluation across a corpus and compare all thresholds."""
    active_budget = dict(DEFAULT_BUDGET)
    if budget:
        active_budget.update(budget)

    session_results = [evaluate_shadow_session(s, thresholds=thresholds, facade=facade, survival=survival) for s in sessions]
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
        threshold_reports[str(threshold)] = _aggregate_threshold(
            threshold, events, refused, active_budget, theoretical_headroom_units
        )

    ranked = sorted(
        threshold_reports.values(),
        key=lambda row: (1 if row["falsifier"]["accepted_for_live_trial"] else 0, row["net_saved_units"]),
        reverse=True,
    )
    best_candidate = ranked[0]["threshold"] if ranked and ranked[0]["falsifier"]["accepted_for_live_trial"] else None

    return {
        "schema_version": 1,
        "shadow_mode": True,
        "model_visible_changes": 0,
        "sessions_evaluated": len(session_results),
        "turns_evaluated": total_turns,
        "thresholds_compared": list(thresholds),
        "budget": active_budget,
        "oracle_ceiling": {
            "baseline_requests": baseline_requests,
            "baseline_cache_read_units": baseline_cache_read_units,
            "indispensable_floor_tokens": floor_tokens,
            "indispensable_floor_units": floor_units,
            "theoretical_headroom_units": theoretical_headroom_units,
        },
        "best_candidate_threshold": best_candidate,
        "by_threshold": threshold_reports,
    }


def format_shadow_report_markdown(report: Mapping[str, Any]) -> str:
    """Render a concise markdown comparison table for the shadow milestone report."""
    ceiling = report.get("oracle_ceiling") or {}
    lines = [
        "# Milestone Compaction Shadow Report",
        "",
        f"- Mode: shadow (`model_visible_changes={report.get('model_visible_changes', 0)}`) | Sessions: {report.get('sessions_evaluated', 0)} | Turns: {report.get('turns_evaluated', 0)}",
        f"- Baseline cache-read units: {ceiling.get('baseline_cache_read_units', 0):,.2f} | Theoretical headroom: {ceiling.get('theoretical_headroom_units', 0):,.2f} | Best candidate: {report.get('best_candidate_threshold')}",
        "",
        "| Threshold | Safe Boundaries | Refused Unsafe | Avg Removed | Gross Units | Cost Units | Net Units | Median Break-Even | Retention Fails | Trial Gate |",
        "|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    by_thr = report.get("by_threshold") or {}
    for thr in report.get("thresholds_compared") or sorted(int(k) for k in by_thr):
        row = by_thr.get(str(thr)) or {}
        be = row.get("median_break_even_hits")
        be_str = f"{be:.2f}" if isinstance(be, (int, float)) else "n/a"
        gate = "PASS" if (row.get("falsifier") or {}).get("accepted_for_live_trial") else "REJECT"
        lines.append(
            f"| {int(thr) // 1000}K | {row.get('eligible_boundaries', 0)} | {row.get('refused_unsafe_boundaries', 0)} | "
            f"{row.get('avg_removed_cached_tokens', 0):,.0f} | {row.get('gross_saved_units', 0):,.0f} | "
            f"{row.get('total_cost_units', 0):,.0f} | {row.get('net_saved_units', 0):,.0f} | {be_str} | "
            f"{row.get('retention_failures', 0)} | {gate} |"
        )
    lines.append("")
    return "\n".join(lines)
