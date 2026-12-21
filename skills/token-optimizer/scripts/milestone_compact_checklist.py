"""Required-state checklist assembly, sidecar bridge, and scoped retention verifier.

Companion module for milestone_compact_shadow.py; stays strictly off hook paths
and outside mandatory hook bytecode readiness.
"""
from __future__ import annotations

import math
import re
from typing import Any, Mapping, Sequence

REQUIRED_STATE_FIELDS: tuple[str, ...] = (
    "active_instructions",
    "unresolved_questions",
    "decisions",
    "current_file_versions",
    "failures",
    "exact_recovery_references",
)

DELAYED_DEPENDENCY_MIN_CALLS = 10

GENERIC_FILE_OPS: frozenset[str] = frozenset({
    "modified", "modify", "edited", "edit", "written", "write",
    "created", "create", "updated", "update", "deleted", "delete",
    "changed", "change", "multiedit", "apply_patch", "notebookedit",
    "patched", "patch", "unknown",
})

_NEGATION_RE = re.compile(
    r"\b(?:do\s+not|don't|dont|not\s+keep|revert(?:ed|ing)?|rollback|rolled\s+back|"
    r"undo|undid|override|overridden|cancel(?:led|ed)?|abandon(?:ed)?|drop(?:ped)?|"
    r"no\s+longer|superseded\s+by|replaced\s+by|instead\s+of)\b"
)
_REINSTATE_RE = re.compile(
    r"\b(?:reinstate(?:d|ing)?|restore(?:d|ing)?|revert(?:ed|ing)?\s+to|back\s+to|re-?enable(?:d)?)\b"
)
_REJECTION_RE = re.compile(
    r"\b(?:supersede[sd]?|replaced|replacing|rejected|avoided|not\s+using|obsolete|"
    r"instead\s+of|do\s+not\s+use|don't\s+use|over\s+old|dropped)\b"
)
_STALE_QUALIFIER_RE = re.compile(
    r"\b(?:replaced|previously|formerly|was\s+stale|stale|superseded|old\s+version|not)\b"
)


def _nonneg_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        return default
    return int(value)


def _norm_text(text: Any) -> str:
    return " ".join(str(text or "").lower().split())


def _is_seq(value: Any) -> bool:
    return isinstance(value, Sequence) and not isinstance(value, (str, bytes))


def contains_exact_token(haystack: str, token: str) -> bool:
    """Boundary-aware match so ref-10 never satisfies ref-1 and rev-1234 never satisfies rev-123."""
    hay, tok = _norm_text(haystack), _norm_text(token)
    if not tok or not hay:
        return False
    pattern = r"(?<![a-z0-9_/-])" + re.escape(tok) + r"(?![a-z0-9_/-]|\.[a-z0-9_])"
    return re.search(pattern, hay) is not None


def _split_clauses(text: str, *, include_commas: bool = False) -> list[str]:
    if not text:
        return []
    sep = r"(?:\r?\n+|;+|(?<=[.!?])\s+|,\s+)" if include_commas else r"(?:\r?\n+|;+|(?<=[.!?])\s+)"
    return [_norm_text(part) for part in re.split(sep, text) if _norm_text(part)]


def _clean_version_identity(raw_ver: Any) -> tuple[str, bool]:
    ver = str(raw_ver or "").strip()
    if not ver or _norm_text(ver) in GENERIC_FILE_OPS:
        return "", True
    return ver, False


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
            entry: dict[str, Any] = {
                "id": f"file-{idx + 1}", "path": item.strip(),
                "version": "", "version_unobservable": True, "stale_versions": [],
            }
        elif isinstance(item, Mapping):
            stale_raw = item.get("stale_versions") or []
            stale = (
                [stale_raw.strip()] if isinstance(stale_raw, str) and stale_raw.strip() else (
                    [str(s).strip() for s in stale_raw if str(s).strip()] if _is_seq(stale_raw) else []
                )
            )
            raw_ver = (
                item.get("version") or item.get("revision") or item.get("git_sha")
                or item.get("sha") or item.get("hash") or item.get("content_hash") or item.get("etag") or ""
            )
            ver, unobs = _clean_version_identity(raw_ver)
            if item.get("version_unobservable") is True:
                unobs = True
            entry = {
                "id": str(item.get("id") or f"file-{idx + 1}"),
                "path": str(item.get("path") or item.get("file") or "").strip(),
                "version": ver, "version_unobservable": unobs, "stale_versions": stale,
            }
            _attach_optional_meta(entry, item)
        else:
            continue
        key = f"{entry['path']}::{entry['version']}::{entry['version_unobservable']}"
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
        "active_instructions": _normalize_text_items(
            state.get("active_instructions") or state.get("user_constraints") or state.get("constraints") or [], "instr"
        ),
        "unresolved_questions": _normalize_text_items(
            state.get("unresolved_questions") or state.get("open_questions") or [], "question"
        ),
        "decisions": _normalize_text_items(state.get("decisions") or [], "decision"),
        "current_file_versions": _normalize_file_versions(
            state.get("current_file_versions") or state.get("modified_files") or []
        ),
        "failures": _normalize_failures(state.get("failures") or state.get("dead_ends") or []),
        "exact_recovery_references": _normalize_recovery_refs(
            state.get("exact_recovery_references") or state.get("recovery_references") or state.get("archive_pointers") or []
        ),
    }
    counts = {field: len(items[field]) for field in REQUIRED_STATE_FIELDS}
    declared_empty = sorted({str(c) for c in (state.get("declared_empty_categories") or ()) if str(c) in REQUIRED_STATE_FIELDS})
    unobs_ver = sum(1 for f in items["current_file_versions"] if f.get("version_unobservable") or not f.get("version"))
    delayed = sum(
        1 for r in items["exact_recovery_references"]
        if r.get("needed_after_calls") is not None and r["needed_after_calls"] > DELAYED_DEPENDENCY_MIN_CALLS
    )
    return {
        "fields": list(REQUIRED_STATE_FIELDS),
        "items": items,
        "counts": counts,
        "total_items": sum(counts.values()),
        "declared_empty_categories": declared_empty,
        "unobservable_versions": unobs_ver,
        "delayed_dependencies_beyond_10_calls": delayed,
    }


def checklist_from_sidecar(sidecar: Mapping[str, Any] | None, task_state: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Build a required-state checklist from continuity.py sidecars and checkpoint_state.py task_state."""
    sc = sidecar if isinstance(sidecar, Mapping) else {}
    ts = task_state if isinstance(task_state, Mapping) else (sc.get("task_state") if isinstance(sc.get("task_state"), Mapping) else {})

    raw_constraints = list(ts.get("user_constraints") or ()) + list(ts.get("constraints") or ()) + list(ts.get("current_direction") or ())
    instructions = []
    for row in raw_constraints:
        if isinstance(row, Mapping) and row.get("text"):
            instructions.append({"text": str(row["text"]), "source": row.get("source")})
        elif isinstance(row, str) and row.strip():
            instructions.append({"text": row.strip()})

    questions = [{"text": str(q), "blocking": True} for q in (sc.get("open_questions") or ()) if str(q).strip()]
    for req in ts.get("requirements") or ():
        if isinstance(req, Mapping) and req.get("text") and str(req.get("status") or "").lower() not in ("completed", "done", "complete"):
            questions.append({"text": str(req["text"]), "blocking": False})

    decisions = list(sc.get("decisions") or ())
    for legacy_dec in sc.get("key_decisions") or ():
        if legacy_dec not in decisions:
            decisions.append(legacy_dec)

    file_versions = []
    for f in list(ts.get("changed_files") or ()) + list(sc.get("modified_files") or ()):
        if isinstance(f, Mapping):
            path = str(f.get("path") or "").strip()
            if not path:
                continue
            raw_ver = (
                f.get("version") or f.get("revision") or f.get("git_sha")
                or f.get("sha") or f.get("hash") or f.get("content_hash") or f.get("etag") or ""
            )
            ver, unobs = _clean_version_identity(raw_ver)
            file_versions.append({"path": path, "version": ver, "version_unobservable": unobs, "stale_versions": list(f.get("stale_versions") or ())})
        elif isinstance(f, (list, tuple)) and f:
            ver, unobs = _clean_version_identity(f[1] if len(f) > 1 else "")
            file_versions.append({"path": str(f[0]).strip(), "version": ver, "version_unobservable": unobs, "stale_versions": []})
        elif isinstance(f, str) and f.strip():
            file_versions.append({"path": f.strip(), "version": "", "version_unobservable": True, "stale_versions": []})

    failures = [
        {"target": str(de.get("target") or ""), "error": str(de.get("error") or de.get("text") or ""), "resolved": False}
        for de in ts.get("dead_ends") or () if isinstance(de, Mapping)
    ] + [
        {"target": str(chk.get("target") or ""), "error": str(chk.get("summary") or "failed"), "resolved": False}
        for chk in ts.get("checks") or () if isinstance(chk, Mapping) and str(chk.get("outcome") or "").lower() == "failed"
    ] + [
        {"target": str(ec.get("fix") or ""), "error": str(ec.get("error") or ""), "resolved": bool(ec.get("fix"))}
        for ec in sc.get("error_context") or () if isinstance(ec, Mapping) and ec.get("error")
    ]

    recovery_refs = (
        [{"kind": "archive_pointer", "reference": str(p)} for p in ts.get("archive_pointers") or sc.get("archive_pointers") or () if str(p).strip()]
        + [{"kind": "recent_read", "reference": str(r)} for r in sc.get("recent_reads") or () if str(r).strip()]
    )
    return build_required_state_checklist({
        "active_instructions": instructions,
        "unresolved_questions": questions,
        "decisions": decisions,
        "current_file_versions": file_versions,
        "failures": failures,
        "exact_recovery_references": recovery_refs,
        "declared_empty_categories": list(sc.get("declared_empty_categories") or ()),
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


def _check_file_version_scoped(entry: Mapping[str, Any], summary_text: str) -> tuple[bool, list[dict[str, Any]], bool]:
    path = _norm_text(entry.get("path"))
    cur_ver, unobs = _clean_version_identity(entry.get("version"))
    if entry.get("version_unobservable") is True or unobs or not path:
        return False, [], True
    path_clauses = [c for c in _split_clauses(summary_text, include_commas=True) if contains_exact_token(c, path)]
    stale_hits: list[dict[str, Any]] = []
    for stale in entry.get("stale_versions") or ():
        stale_norm = _norm_text(stale)
        if not stale_norm:
            continue
        for clause in path_clauses:
            if contains_exact_token(clause, stale_norm) and not _STALE_QUALIFIER_RE.search(clause):
                stale_hits.append({"path": entry.get("path"), "stale_version": stale, "expected_version": entry.get("version")})
                break
    if stale_hits:
        return False, stale_hits, False
    return any(contains_exact_token(clause, cur_ver) for clause in path_clauses), [], False


def _decision_clause_negated(clause: str, tokens: list[str]) -> bool:
    for m in _NEGATION_RE.finditer(clause):
        tail = clause[m.end():]
        if any(contains_exact_token(tail, tok) for tok in tokens):
            return True
    return False


def _check_decision_scoped(entry: Mapping[str, Any], tokens: list[str], summary_text: str) -> tuple[bool, bool, bool]:
    clauses = _split_clauses(summary_text, include_commas=False)
    active_matched, negated_active = False, False
    for clause in clauses:
        if all(contains_exact_token(clause, tok) for tok in tokens):
            if _decision_clause_negated(clause, tokens):
                negated_active = True
            else:
                active_matched = True
    superseded_resurrected = False
    supersedes = _norm_text(entry.get("supersedes"))
    if supersedes:
        sup_tokens = [supersedes]
        if ":" in supersedes:
            head, tail = [p.strip() for p in supersedes.split(":", 1)]
            sup_tokens.extend(p for p in (head, tail) if p)
        for clause in clauses:
            if not any(contains_exact_token(clause, st) for st in sup_tokens):
                continue
            if _REINSTATE_RE.search(clause) or not _REJECTION_RE.search(clause):
                superseded_resurrected = True
                break
    if negated_active or superseded_resurrected:
        return False, negated_active, superseded_resurrected
    return active_matched, False, False


def verify_summary_retention(
    checklist: Mapping[str, Any],
    summary_text: str,
    *,
    independent_recovery_passed: bool | None = None,
    outcome_parity_passed: bool | None = None,
) -> dict[str, Any]:
    """Verify summary retains every required state item with exact scoped identity matching."""
    items_by_cat = checklist.get("items") if isinstance(checklist, Mapping) else {}
    declared_empty = set(checklist.get("declared_empty_categories") or ()) if isinstance(checklist, Mapping) else set()
    missing, stale_regressions, superseded_resurrections, negated_decisions, delayed_failures = [], [], [], [], []
    unobservable_items, unverified_empty_categories = [], []
    by_category: dict[str, dict[str, Any]] = {}
    total_required = preserved_count = 0

    for category in REQUIRED_STATE_FIELDS:
        entries = list((items_by_cat or {}).get(category) or ())
        if not entries and category not in declared_empty:
            unverified_empty_categories.append(category)
        cat_missing, cat_preserved = [], 0
        for entry in entries:
            total_required += 1
            tokens = _item_match_tokens(category, entry)
            if category == "current_file_versions":
                matched, stale_hits, is_unobs = _check_file_version_scoped(entry, summary_text)
                stale_regressions.extend(stale_hits)
                if is_unobs:
                    unobservable_items.append({"category": category, "id": entry.get("id")})
            elif category == "decisions":
                matched, neg, res = _check_decision_scoped(entry, tokens, summary_text)
                if neg:
                    negated_decisions.append({"id": entry.get("id")})
                if res:
                    superseded_resurrections.append({"id": entry.get("id"), "superseded": entry.get("supersedes"), "active": entry.get("text")})
            else:
                matched = bool(tokens) and all(contains_exact_token(summary_text, tok) for tok in tokens)

            if matched:
                preserved_count += 1
                cat_preserved += 1
            else:
                miss_record: dict[str, Any] = {"category": category, "id": entry.get("id") or entry.get("ref_id"), "expected_tokens": tokens}
                needed_after = entry.get("needed_after_calls")
                if needed_after is not None and _nonneg_int(needed_after) > DELAYED_DEPENDENCY_MIN_CALLS:
                    miss_record["needed_after_calls"] = _nonneg_int(needed_after)
                    delayed_failures.append(miss_record)
                cat_missing.append(miss_record)
                missing.append(miss_record)
        by_category[category] = {"required": len(entries), "preserved": cat_preserved, "missing": cat_missing}

    coverage_complete = not unverified_empty_categories and (total_required > 0 or len(declared_empty) == len(REQUIRED_STATE_FIELDS))
    has_hard_failure = bool(
        stale_regressions or superseded_resurrections or negated_decisions or delayed_failures
        or (missing and len(missing) > len(unobservable_items))
        or independent_recovery_passed is False or outcome_parity_passed is False
    )
    has_unknown = bool(not coverage_complete or unobservable_items)
    verdict = "fail" if has_hard_failure else ("unknown" if has_unknown else "pass")
    return {
        "passed": verdict == "pass",
        "verdict": verdict,
        "coverage_complete": coverage_complete,
        "unverified_empty_categories": unverified_empty_categories,
        "unobservable_items": unobservable_items,
        "total_required": total_required,
        "preserved_count": preserved_count,
        "missing": missing,
        "stale_regressions": stale_regressions,
        "superseded_resurrections": superseded_resurrections,
        "negated_decisions": negated_decisions,
        "delayed_dependency_failures": delayed_failures,
        "independent_recovery_passed": independent_recovery_passed,
        "outcome_parity_passed": outcome_parity_passed,
        "by_category": by_category,
    }
