#!/usr/bin/env python3
"""Aggregate meter for automatic skill-listing policy: listing tokens before/after per session.

Emits strictly anonymous aggregates (never skill names, file paths, or transcript text)
and enforces `oracle_workload_format.privacy_self_check` before printing.

Uses ONLY the canonical usage recognizer (`_measure/usage_evidence.py`) and
`skill_listing_policy.py` safety/ambiguity/coverage rules to compute:
  - Per-session `listing_tokens_before`, `listing_tokens_after`, `tokens_saved_per_request`,
    `restore_overhead_tokens`, `before_carry_units`, `after_carry_units`, `net_saved_units`
  - Corpus totals, medians, p95, oracle name-only ceiling, policy capture fraction,
    and net share of reference bill.

Compatible with Python 3.9 and isolated stdlib-only invocation:
  python3 -I -S -B scripts/meter_skill_listing.py <corpus_dir> [--json]
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import re
import statistics
import sys
from typing import Any, Dict, List, Optional, Set, Tuple

_SCRIPTS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _SCRIPTS_DIR.parent
_PLUGIN_SCRIPTS_DIR = _REPO_ROOT / "skills" / "token-optimizer" / "scripts"

for _p in (str(_SCRIPTS_DIR), str(_PLUGIN_SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import bench_replay as _replay  # noqa: E402
import oracle_workload_billing as _billing  # noqa: E402
import oracle_workload_format as _fmt  # noqa: E402
import oracle_workload_session as _sess  # noqa: E402
import skill_listing_classify as _slc  # noqa: E402
import skill_listing_policy as _slp  # noqa: E402
from _measure import usage_evidence as _ue  # noqa: E402

SCHEMA_VERSION = 1
_SKILL_LINE_RE = re.compile(r"^(?:\s*(?:[-*]\s+)?/?)([\w.-]+(?::[\w.-]+)*)(?::\s*(.*)|\s*)$")

ALLOWED_REPORT_STRINGS: frozenset = frozenset({
    "schema_version", "aggregates_only", "mode", "policy_counterfactual", "observed_before_after",
    "window_days", "observed_span_days", "coverage_complete", "corpus", "sessions",
    "sessions_with_listing", "requests_with_usage", "reference_bill_units",
    "oracle_ceiling", "all_skill_listing_units", "all_skill_listing_pct_of_bill",
    "name_only_ceiling_units", "name_only_ceiling_pct_of_bill",
    "policy_summary", "listing_tokens_before_total", "listing_tokens_after_total",
    "listing_tokens_before_median", "listing_tokens_after_median",
    "listing_tokens_before_p95", "listing_tokens_after_p95",
    "tokens_saved_per_request_median", "pct_listing_reduced_median",
    "skills_total_median", "skills_kept_complete_median", "skills_name_only_median",
    "skills_restored_total", "restore_overhead_tokens_total",
    "before_carry_units", "after_carry_units", "restore_overhead_units",
    "net_saved_units", "net_pct_of_bill", "capture_pct_of_all_listing",
    "capture_pct_of_name_only_ceiling",
    "per_session", "session_ordinal", "runtime", "claude", "codex", "unknown",
    "listing_tokens_before", "listing_tokens_after", "tokens_saved_per_request",
    "pct_listing_reduced", "skills_total", "skills_kept_complete", "skills_name_only",
    "skills_restored_on_use", "restore_overhead_tokens", "privacy_self_check", "passed",
})


def _pct(part: float, whole: float) -> float:
    return round((part * 100.0 / whole), 4) if whole > 0 else 0.0


def _p95(values: List[int]) -> int:
    if not values:
        return 0
    ordered = sorted(values)
    idx = max(0, min(len(ordered) - 1, int(math.ceil(0.95 * len(ordered))) - 1))
    return int(ordered[idx])


def _parse_listing_entries(content: str) -> Tuple[str, List[Dict[str, str]]]:
    """Split a skill_listing attachment into (framing, [{'name': ..., 'description': ...}])."""
    framing_lines: List[str] = []
    entries: List[Dict[str, str]] = []
    cur_name: Optional[str] = None
    cur_desc: List[str] = []

    def _flush() -> None:
        nonlocal cur_name
        if cur_name is not None:
            entries.append({"name": cur_name, "description": " ".join(cur_desc).strip()})
        cur_name = None
        cur_desc.clear()

    for line in content.splitlines():
        stripped = line.strip()
        if not stripped:
            _flush()
            continue
        if stripped.startswith(("-", "*")) or (cur_name is not None and not line.startswith((" ", "\t")) and ":" in stripped):
            m = _SKILL_LINE_RE.match(line)
            if m:
                _flush()
                cur_name = m.group(1).strip()
                desc = (m.group(2) or "").strip()
                if desc:
                    cur_desc.append(desc)
                continue
        if cur_name is not None and line.startswith((" ", "\t")):
            cur_desc.append(stripped)
        elif not entries and cur_name is None:
            framing_lines.append(line)
        else:
            # Bare line without bullet: check `name: description`
            m = _SKILL_LINE_RE.match(line)
            if m and ":" in line:
                _flush()
                cur_name = m.group(1).strip()
                desc = (m.group(2) or "").strip()
                if desc:
                    cur_desc.append(desc)
            elif cur_name is not None:
                cur_desc.append(stripped)
            else:
                framing_lines.append(line)
    _flush()
    return "\n".join(framing_lines), entries


_READ_RATIO = float(_billing._REF_CARD["cache_read"]) / float(_billing._REF_CARD["input"])


def _request_prefix_mult(req: _billing.RequestRecord, is_first: bool) -> float:
    card = _billing._REF_CARD
    inp = float(card.get("input") or 1.0)
    if is_first or (req.cache_read == 0 and req.cache_write_total > 0):
        return _billing.oneshot_unit_mult(card, req.cache_class)[0]
    if req.cache_read > 0:
        return float(card.get("cache_read", 0.1)) / inp
    return 1.0 if req.fresh_input > 0 else float(card.get("cache_read", 0.1)) / inp


def _parse_iso_day(ts: Any) -> Optional[str]:
    if not isinstance(ts, str) or len(ts) < 10:
        return None
    day = ts[:10]
    try:
        datetime.strptime(day, "%Y-%m-%d")
        return day
    except ValueError:
        return None


def _iter_jsonl(folder: Path) -> List[Path]:
    target = _replay.checked(folder)
    if target.is_file():
        return [target]
    return sorted(p for p in target.rglob("*.jsonl") if p.is_file())


def _collect_session_data(path: Path) -> Dict[str, Any]:
    rows: List[Dict[str, Any]] = []
    days: Set[str] = set()
    listings: List[str] = []
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            rows.append(rec)
            d = _parse_iso_day(rec.get("timestamp"))
            if d:
                days.add(d)
            if rec.get("type") == "attachment":
                att = rec.get("attachment")
                if isinstance(att, dict) and att.get("type") == "skill_listing":
                    c = att.get("content")
                    if isinstance(c, str) and c.strip():
                        listings.append(c)

    sess = _sess.parse_session(path)
    return {
        "path": path,
        "rows": rows,
        "days": days,
        "listings": listings,
        "session": sess,
    }


def _classify_corpus_skills(
    entries_by_name: Dict[str, str],
    used_skills: Set[str],
    *,
    coverage_complete: bool,
    window_days: int,
) -> Dict[str, str]:
    """Apply `skill_listing_policy` protection & ambiguity rules to corpus skill catalog."""
    if not coverage_complete or window_days < _slp.DEFAULT_WINDOW_DAYS:
        return {}
    names = sorted(entries_by_name.keys())
    ambiguous = _slc.detect_ambiguous_names(names, {}, ())
    used_norm = {_slc.norm_ident(u) for u in used_skills if u}

    overrides: Dict[str, str] = {}
    for name in names:
        desc = entries_by_name.get(name, "")
        bare = name.split(":")[-1]
        if (
            name in used_skills
            or bare in used_skills
            or _slc.norm_ident(name) in used_norm
            or _slc.norm_ident(bare) in used_norm
            or name in ambiguous
            or bare.lower().startswith(("token-optimizer", "token-coach", "token-dashboard", "fleet-auditor", "resume-checkpoint"))
            or _slc._SAFETY_NAME_RE.search(name)
            or _slc._REQUIRED_DESC_RE.search(desc)
        ):
            continue
        full_tok = _slp.estimate_tokens_fast(f"- {name}: {desc}" if desc else f"- {name}")
        short_tok = _slp.estimate_tokens_fast(f"- {name}")
        if max(0, full_tok - short_tok) < _slp.MIN_DESC_TOKENS_SAVED:
            continue
        overrides[name] = "name-only"
    return overrides


def meter_corpus(
    folder: Path,
    *,
    window_days: int = _slp.DEFAULT_WINDOW_DAYS,
    require_full_window: bool = True,
) -> Dict[str, Any]:
    """Compute per-session and aggregate skill-listing before/after metrics."""
    paths = _iter_jsonl(folder)
    if not paths:
        raise ValueError("no_transcripts")

    sessions_data = [_collect_session_data(p) for p in paths]
    all_days: Set[str] = set()
    catalog_entries: Dict[str, str] = {}
    for sd in sessions_data:
        all_days.update(sd["days"])
        for content in sd["listings"]:
            _, entries = _parse_listing_entries(content)
            for e in entries:
                nm = e["name"]
                if len(e["description"]) >= len(catalog_entries.get(nm, "")):
                    catalog_entries[nm] = e["description"]

    span_days = 0
    if all_days:
        d_min = datetime.strptime(min(all_days), "%Y-%m-%d").date()
        d_max = datetime.strptime(max(all_days), "%Y-%m-%d").date()
        span_days = max(0, (d_max - d_min).days)
    coverage_complete = (span_days >= window_days) if require_full_window else True

    components = {
        "skills": {
            "names": sorted(catalog_entries.keys()),
            "dir_to_name": {k: k for k in catalog_entries},
            "name_to_dir": {k: k for k in catalog_entries},
        },
        "plugin_skills": {"names": []},
        "commands": {"names": []},
        "plugin_commands": {"names": []},
    }

    # First pass: collect canonical skill usage across sessions using ONLY usage_evidence.
    # For causal evaluation without peeking into the same session, track cumulative prior usage
    # when sessions span time, or full prior-window usage when evaluating counterfactual policy.
    used_all: Set[str] = set()
    per_sess_used: List[Set[str]] = []
    for sd in sessions_data:
        s_used: Set[str] = set()
        for rec in sd["rows"]:
            if rec.get("type") == "user":
                for cmd_name, _ in _ue.extract_slash_commands(rec):
                    for target in _ue.resolve_slash_targets(cmd_name, components):
                        s_used.add(target)
            elif rec.get("type") == "assistant":
                msg = rec.get("message")
                content = msg.get("content") if isinstance(msg, dict) else rec.get("content")
                if isinstance(content, list):
                    for blk in content:
                        if isinstance(blk, dict) and blk.get("type") == "tool_use" and blk.get("name") == "Skill":
                            inp = blk.get("input") if isinstance(blk.get("input"), dict) else {}
                            sk = str(inp.get("skill") or inp.get("name") or "").strip().lstrip("/")
                            for target in (_ue.resolve_slash_targets(sk, components) or ([sk] if sk in catalog_entries else [])):
                                s_used.add(target)
            for ind in _ue.extract_indirect_skills(rec, components):
                s_used.add(ind)
        expanded = _ue.expand_used_skills(s_used, components)
        per_sess_used.append(expanded)
        used_all.update(expanded)

    policy_overrides = _classify_corpus_skills(
        catalog_entries,
        used_all,
        coverage_complete=coverage_complete,
        window_days=window_days,
    )

    all_reqs: List[List[_billing.RequestRecord]] = []
    per_session: List[Dict[str, Any]] = []
    before_list: List[int] = []
    after_list: List[int] = []
    saved_per_req_list: List[int] = []
    pct_red_list: List[float] = []
    skills_tot_list: List[int] = []
    skills_kept_list: List[int] = []
    skills_short_list: List[int] = []

    tot_before_u = 0.0
    tot_after_u = 0.0
    tot_name_only_ceil_u = 0.0
    tot_restore_u = 0.0
    tot_restore_tok = 0
    tot_restored_cnt = 0
    sessions_with_listing = 0
    total_reqs_with_usage = 0

    for idx, sd in enumerate(sessions_data, start=1):
        sess = sd["session"]
        all_reqs.append(sess.requests)
        rt = sess.runtime if sess.runtime in ("claude", "codex") else "unknown"
        reqs_u = [r for r in sess.requests if r.has_usage]
        total_reqs_with_usage += len(reqs_u)

        if not sd["listings"]:
            per_session.append({
                "session_ordinal": idx,
                "runtime": rt,
                "requests_with_usage": len(reqs_u),
                "listing_tokens_before": 0,
                "listing_tokens_after": 0,
                "tokens_saved_per_request": 0,
                "pct_listing_reduced": 0.0,
                "skills_total": 0,
                "skills_kept_complete": 0,
                "skills_name_only": 0,
                "skills_restored_on_use": 0,
                "restore_overhead_tokens": 0,
                "before_carry_units": 0.0,
                "after_carry_units": 0.0,
                "net_saved_units": 0.0,
            })
            continue

        sessions_with_listing += 1
        framing, entries = _parse_listing_entries(sd["listings"][0])
        before_render = _slp.render_host_skill_listing(entries, {}, framing=framing)
        after_render = _slp.render_host_skill_listing(entries, policy_overrides, framing=framing)
        ceil_overrides = {e["name"]: "name-only" for e in entries}
        ceil_render = _slp.render_host_skill_listing(entries, ceil_overrides, framing=framing)

        tok_before = int(before_render["tokens"])
        tok_after = int(after_render["tokens"])
        tok_ceil = int(ceil_render["tokens"])
        tok_saved = max(0, tok_before - tok_after)
        tok_ceil_saved = max(0, tok_before - tok_ceil)

        shortened_here = list(after_render["name_only_names"])
        restore_info = _slp.detect_shortened_skill_invocations(sd["rows"], shortened_here, components=components)
        restored_cnt = len(restore_info["invoked"])
        restore_tok = int(restore_info["restore_overhead_tokens"])

        sess_before_u = 0.0
        sess_after_u = 0.0
        sess_ceil_u = 0.0
        for r_i, req in enumerate(reqs_u):
            mult = _request_prefix_mult(req, is_first=(r_i == 0))
            sess_before_u += tok_before * mult
            sess_after_u += tok_after * mult
            sess_ceil_u += tok_ceil_saved * mult

        sess_restore_u = float(restore_tok) * (1.0 + _READ_RATIO * max(0, len(reqs_u) - 1)) if restore_tok > 0 and reqs_u else 0.0
        sess_net_u = (sess_before_u - sess_after_u) - sess_restore_u

        tot_before_u += sess_before_u
        tot_after_u += sess_after_u
        tot_name_only_ceil_u += sess_ceil_u
        tot_restore_u += sess_restore_u
        tot_restore_tok += restore_tok
        tot_restored_cnt += restored_cnt

        pct_red = _pct(tok_saved, tok_before)
        before_list.append(tok_before)
        after_list.append(tok_after)
        saved_per_req_list.append(tok_saved)
        pct_red_list.append(pct_red)
        skills_tot_list.append(len(entries))
        skills_kept_list.append(len(after_render["full_desc_names"]))
        skills_short_list.append(len(shortened_here))

        per_session.append({
            "session_ordinal": idx,
            "runtime": rt,
            "requests_with_usage": len(reqs_u),
            "listing_tokens_before": tok_before,
            "listing_tokens_after": tok_after,
            "tokens_saved_per_request": tok_saved,
            "pct_listing_reduced": pct_red,
            "skills_total": len(entries),
            "skills_kept_complete": len(after_render["full_desc_names"]),
            "skills_name_only": len(shortened_here),
            "skills_restored_on_use": restored_cnt,
            "restore_overhead_tokens": restore_tok,
            "before_carry_units": round(sess_before_u, 2),
            "after_carry_units": round(sess_after_u, 2),
            "net_saved_units": round(sess_net_u, 2),
        })

    bill = _billing.aggregate_billing(all_reqs)
    ref_bill = float(bill["reference_units"]["total"])
    net_saved_u = (tot_before_u - tot_after_u) - tot_restore_u

    report: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "aggregates_only": True,
        "mode": "policy_counterfactual",
        "window_days": window_days,
        "observed_span_days": span_days,
        "coverage_complete": coverage_complete,
        "corpus": {
            "sessions": len(sessions_data),
            "sessions_with_listing": sessions_with_listing,
            "requests_with_usage": total_reqs_with_usage,
            "reference_bill_units": round(ref_bill, 2),
        },
        "oracle_ceiling": {
            "all_skill_listing_units": round(tot_before_u, 2),
            "all_skill_listing_pct_of_bill": _pct(tot_before_u, ref_bill),
            "name_only_ceiling_units": round(tot_name_only_ceil_u, 2),
            "name_only_ceiling_pct_of_bill": _pct(tot_name_only_ceil_u, ref_bill),
        },
        "policy_summary": {
            "listing_tokens_before_total": sum(before_list),
            "listing_tokens_after_total": sum(after_list),
            "listing_tokens_before_median": int(round(statistics.median(before_list))) if before_list else 0,
            "listing_tokens_after_median": int(round(statistics.median(after_list))) if after_list else 0,
            "listing_tokens_before_p95": _p95(before_list),
            "listing_tokens_after_p95": _p95(after_list),
            "tokens_saved_per_request_median": int(round(statistics.median(saved_per_req_list))) if saved_per_req_list else 0,
            "pct_listing_reduced_median": round(statistics.median(pct_red_list), 2) if pct_red_list else 0.0,
            "skills_total_median": int(round(statistics.median(skills_tot_list))) if skills_tot_list else 0,
            "skills_kept_complete_median": int(round(statistics.median(skills_kept_list))) if skills_kept_list else 0,
            "skills_name_only_median": int(round(statistics.median(skills_short_list))) if skills_short_list else 0,
            "skills_restored_total": tot_restored_cnt,
            "restore_overhead_tokens_total": tot_restore_tok,
            "before_carry_units": round(tot_before_u, 2),
            "after_carry_units": round(tot_after_u, 2),
            "restore_overhead_units": round(tot_restore_u, 2),
            "net_saved_units": round(net_saved_u, 2),
            "net_pct_of_bill": _pct(net_saved_u, ref_bill),
            "capture_pct_of_all_listing": _pct(net_saved_u, tot_before_u),
            "capture_pct_of_name_only_ceiling": _pct(net_saved_u, tot_name_only_ceil_u),
        },
        "per_session": per_session,
        "privacy_self_check": {"passed": True},
    }
    output_json = json.dumps(report, indent=2, sort_keys=True)
    _fmt.privacy_self_check(output_json, report, paths, allowed_strings=ALLOWED_REPORT_STRINGS)
    return report


def format_text(report: Dict[str, Any]) -> str:
    c = report["corpus"]
    oc = report["oracle_ceiling"]
    ps = report["policy_summary"]
    lines = [
        f"Skill-Listing Policy Meter (sessions={c['sessions']}, with_listing={c['sessions_with_listing']}, "
        f"requests={c['requests_with_usage']}, span_days={report['observed_span_days']}, "
        f"coverage_complete={report['coverage_complete']})",
        f"  Oracle ceiling: all_listing={oc['all_skill_listing_units']:.2f}u ({oc['all_skill_listing_pct_of_bill']:.2f}% bill) | "
        f"name_only_ceiling={oc['name_only_ceiling_units']:.2f}u ({oc['name_only_ceiling_pct_of_bill']:.2f}% bill)",
        f"  Listing tokens per session (median): {ps['listing_tokens_before_median']} -> {ps['listing_tokens_after_median']} "
        f"(saved {ps['tokens_saved_per_request_median']} per req, -{ps['pct_listing_reduced_median']:.1f}%)",
        f"  Skills per session (median): total={ps['skills_total_median']}, kept_complete={ps['skills_kept_complete_median']}, "
        f"name_only={ps['skills_name_only_median']}, restored={ps['skills_restored_total']}",
        f"  Net units saved: {ps['net_saved_units']:.2f}u ({ps['net_pct_of_bill']:.2f}% bill | "
        f"{ps['capture_pct_of_name_only_ceiling']:.1f}% of name-only ceiling)",
    ]
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Aggregate before/after meter for skill-listing policy.")
    parser.add_argument("corpus", type=Path, help="Synthetic JSONL file or directory")
    parser.add_argument("--window-days", type=int, default=_slp.DEFAULT_WINDOW_DAYS)
    parser.add_argument("--allow-short-window", action="store_true",
                        help="Simulate policy even when synthetic fixture spans <30 days")
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args(argv)
    report = meter_corpus(
        args.corpus,
        window_days=args.window_days,
        require_full_window=not args.allow_short_window,
    )
    if args.as_json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(format_text(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
