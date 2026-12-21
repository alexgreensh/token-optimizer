"""Prefix cost report with approve-to-apply cuts (SPEC-prefix-cost).

Advisory ONLY: reports what each always-on prefix component costs in limit units
and weekly window share, paired with local usage counts. Never auto-applies any
change, never proposes removing an item used in the window, and never touches
project files.
"""
from __future__ import annotations

import json
from typing import Any

from . import limit_units as lu
from . import usage_coverage


STATUS_BAR_HINT_THRESHOLD_PCT = 2.0


def _proposed_fix(comp: dict[str, Any]) -> str | None:
    """Return existing approve-to-apply command or manual step, ONLY for provably unused items."""
    if not comp.get("unused_here"):
        return None
    if comp.get("uses") is None or int(comp.get("uses") or 0) > 0:
        return None
    kind = str(comp.get("kind") or "")
    name = str(comp.get("name") or "")
    if kind == "mcp_server":
        return f"Review mcp/disable {name} in Dashboard > Manage and confirm the displayed server."
    if kind == "skill":
        return f"manual: add `disable-model-invocation: true` to skill {name}"
    if kind == "rule":
        return f"manual: add `paths:` glob frontmatter to rule {name}"
    if kind == "agent":
        return f"manual: archive or disable unused agent definition {name}"
    return f"manual: trim unused prefix component {name}"


def _ledger_activity(facade, conn, days: int) -> dict[str, Any]:
    """Read per-model request counts, session starts, cold rewrites, and window limit units."""
    cutoff = (facade.datetime.now() - facade.timedelta(days=days)).date().isoformat()
    today = facade.datetime.now().date().isoformat()
    columns = {row[1] for row in conn.execute("PRAGMA table_info(session_log)")}
    usage_col = "parent_daily_usage_json" if "parent_daily_usage_json" in columns else "daily_usage_json"
    calls_col = "daily_calls_json" if "daily_calls_json" in columns else "NULL"

    requests_by_model: dict[str, int] = {}
    writes_events_by_model: dict[str, int] = {}
    denom_units = 0.0
    unpriced_tokens = 0
    total_requests = 0
    sessions_count = 0

    for raw_usage, raw_calls in conn.execute(f"SELECT {usage_col}, {calls_col} FROM session_log"):
        try:
            daily = json.loads(raw_usage or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(daily, dict):
            continue
        calls_map = {}
        if raw_calls:
            try:
                parsed = json.loads(raw_calls)
                if isinstance(parsed, dict):
                    calls_map = parsed
            except (TypeError, ValueError):
                pass
        session_started = False
        for day, models in sorted(daily.items()):
            if not (isinstance(day, str) and cutoff <= day <= today and isinstance(models, dict)):
                continue
            day_calls = int(calls_map.get(day) or 0)
            model_items = [(m, u) for m, u in models.items() if isinstance(u, dict)]
            if not model_items:
                continue
            for model, usage in model_items:
                res = lu.limit_units({"model": model, **usage}, facade=facade)
                if res["priced"]:
                    denom_units += res["units"]
                else:
                    unpriced_tokens += res["unpriced_tokens"]
                n_req = max(1, int(usage.get("requests") or day_calls or 1))
                requests_by_model[model] = requests_by_model.get(model, 0) + n_req
                total_requests += n_req
                # Session start + cold rewrites (where cache_read < 50% of prompt)
                starts = 0 if session_started else 1
                if not session_started:
                    sessions_count += 1
                session_started = True
                cr = int(usage.get("cache_read") or 0)
                cw = int(usage.get("cache_create") or usage.get("cache_create_1h") or 0)
                cold = int(usage.get("cold_rewrites") or (1 if cw > cr and cw > 0 else 0))
                writes_events_by_model[model] = writes_events_by_model.get(model, 0) + starts + cold

    cov = usage_coverage.db_observed_history(conn, days=days)
    return {
        "requests_by_model": requests_by_model,
        "writes_events_by_model": writes_events_by_model,
        "denominator_units": denom_units,
        "unpriced_tokens": unpriced_tokens,
        "total_requests": total_requests,
        "sessions": sessions_count,
        "observed_days": cov["observed_days"],
        "earliest_day": cov["earliest_day"],
        "span_days": cov["span_days"],
        "has_full_window": bool(cov["complete"]),
        "incomplete": bool(cov.get("incomplete")),
        "coverage_state": cov["state"],
    }


def expected_units_per_session(facade, activity: dict[str, Any], tokens: int) -> float | None:
    """Compute expected input-equivalent carry limit units saved per session for `tokens`."""
    tok = max(0, int(tokens or 0))
    req_by_model = activity.get("requests_by_model") or {}
    wr_by_model = activity.get("writes_events_by_model") or {}
    sessions = int(activity.get("sessions") or 0)
    if tok <= 0 or not req_by_model:
        return None
    if sessions <= 0:
        sessions = 1
    total_units = 0.0
    for model, n_req in req_by_model.items():
        n_wr = int(wr_by_model.get(model, 0) or 0)
        res = lu.limit_units({
            "model": model,
            "input": 0,
            "cache_read": tok * int(n_req),
            "cache_write_1h": tok * n_wr,
            "output": 0,
        }, facade=facade)
        if not res.get("priced"):
            return None
        total_units += float(res["units"])
    return round(total_units / sessions, 2)


def _component_tokens(comp: dict[str, Any], deferred_tools: bool) -> int:
    """Compute effective prefix tokens for a component, honoring deferred-tools setups."""
    if comp.get("kind") == "mcp_server":
        observed = comp.get("schema_cost")
        if observed:
            return max(0, int(observed["prefix_tokens"]))
        if deferred_tools and comp.get("deferred", True):
            return max(0, int(comp.get("deferred_tokens") or 0))
    return max(0, int(comp.get("tokens") or 0))


def prefix_cost_report(
    facade,
    conn=None,
    *,
    days: int = 30,
    inventory: list[dict[str, Any]] | None = None,
    usage_counts: dict[str, int] | None = None,
    deferred_tools: bool = False,
    coverage_complete: bool | None = None,
) -> dict[str, Any]:
    """Build ranked advisory prefix-cost report in limit units and weekly window share."""
    close_conn = False
    if conn is None:
        conn = facade._init_trends_db()
        close_conn = True
    try:
        act = _ledger_activity(facade, conn, days)
    finally:
        if close_conn:
            conn.close()

    inv = list(inventory) if inventory is not None else []
    counts = dict(usage_counts or {})
    effective_complete = (
        bool(coverage_complete)
        if coverage_complete is not None
        else (bool(act.get("has_full_window")) and not bool(act.get("incomplete")))
    )
    denom_units = act["denominator_units"]
    req_by_model = act["requests_by_model"]
    wr_by_model = act["writes_events_by_model"]
    sessions_count = int(act.get("sessions") or 0)

    rows: list[dict[str, Any]] = []
    total_prefix_units = 0.0
    unpriced_prefix_tokens = 0

    for item in inv:
        name = str(item.get("name") or "")
        kind = str(item.get("kind") or "other")
        tok = _component_tokens(item, deferred_tools=deferred_tools)
        uses_raw = counts[name] if name in counts else item.get("uses")
        item_status = item.get("usage_status")
        if uses_raw is None or item_status in (
            usage_coverage.STATE_UNKNOWN,
            usage_coverage.STATE_OBSERVING,
            usage_coverage.STATE_AMBIGUOUS,
        ):
            uses = None
            usage_status = item_status or usage_coverage.STATE_UNKNOWN
            unused_here = False
        elif int(uses_raw) > 0:
            uses = int(uses_raw)
            usage_status = usage_coverage.STATE_USED
            unused_here = False
        elif not effective_complete:
            uses = None
            usage_status = act.get("coverage_state") or usage_coverage.STATE_OBSERVING
            unused_here = False
        else:
            uses = 0
            usage_status = usage_coverage.STATE_COMPLETE_ZERO
            unused_here = True

        comp_units = 0.0
        comp_unpriced = 0
        for model, n_req in req_by_model.items():
            n_wr = wr_by_model.get(model, 0)
            row_lu = lu.limit_units({
                "model": model,
                "input": 0,
                "cache_read": tok * n_req,
                "cache_write_1h": tok * n_wr,
                "output": 0,
            }, facade=facade)
            if row_lu["priced"]:
                comp_units += row_lu["units"]
            else:
                comp_unpriced += row_lu["unpriced_tokens"]

        total_prefix_units += comp_units
        unpriced_prefix_tokens += comp_unpriced
        share_pct = (comp_units / denom_units * 100.0) if denom_units > 0 else 0.0
        if uses is None:
            summary_line = f"costs you {share_pct:.1f}% of a weekly window, usage unknown"
        else:
            summary_line = f"costs you {share_pct:.1f}% of a weekly window, used {uses} times"
        units_per_sess = round(comp_units / sessions_count, 2) if sessions_count > 0 and comp_unpriced == 0 else None
        row = {
            "name": name,
            "kind": kind,
            "tokens": tok,
            "uses": uses,
            "usage_status": usage_status,
            "unused_here": unused_here,
            "limit_units": round(comp_units, 2),
            "expected_units_per_session": units_per_sess,
            "weekly_window_share_pct": round(share_pct, 2),
            "summary_line": summary_line,
            "proposed_fix": _proposed_fix({"name": name, "kind": kind, "uses": uses, "unused_here": unused_here}),
        }
        if kind == "mcp_server":
            observed = item.get("schema_cost")
            if observed:
                row["schema_cost"] = observed
                row["proposed_fix"] = None
            elif deferred_tools and item.get("deferred", True) and "deferred_tokens" not in item:
                row.update(cost_unknown=True, proposed_fix=None, summary_line="Deferred schema cost unknown")
        rows.append(row)

    # Rank descending by limit_units, then name for determinism
    rows.sort(key=lambda r: (-r["limit_units"], r["name"]))
    top10 = rows[:10]

    unused_top3_pct = sum(r["weekly_window_share_pct"] for r in [r for r in rows if r["unused_here"]][:3])
    status_bar_hint = (
        f"Prefix audit: top unused items cost {unused_top3_pct:.1f}% of your window (run measure.py audit)"
        if unused_top3_pct > STATUS_BAR_HINT_THRESHOLD_PCT
        else None
    )

    return {
        "advisory": True,
        "auto_applied": False,
        "days": days,
        "sessions": sessions_count,
        "deferred_tools": bool(deferred_tools),
        "label": lu.LIMIT_UNITS_LABEL,
        "denominator_units": round(denom_units, 2),
        "total_prefix_limit_units": round(total_prefix_units, 2),
        "unpriced_tokens": act["unpriced_tokens"] + unpriced_prefix_tokens,
        "top_10": top10,
        "all_components": rows,
        "status_bar_hint": status_bar_hint,
    }


def record_applied_prefix_cut(facade, component_name: str, tokens_before: int,
                              tokens_after: int, session_id: str | None = None) -> int:
    """Log user-approved prefix trim as setup_optimization (Estimated tier, no new class)."""
    delta = max(0, int(tokens_before) - int(tokens_after))
    if delta > 0:
        facade._log_savings_event(
            "setup_optimization", delta, session_id=session_id,
            detail=f"prefix_cut:{component_name} ({tokens_before}->{tokens_after})",
        )
    return delta
