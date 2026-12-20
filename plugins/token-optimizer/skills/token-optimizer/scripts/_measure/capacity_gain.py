"""Capacity gain for the dashboard: the same number pilot-report leads with.

One source of truth: this reuses pilot_report's own capacity helpers so the
dashboard and the Slack report can never disagree. A measured before/after
ratio wins; otherwise the same-budget formula 1/(1-s) on the window's all-in
saving. The window is the last 30 days, or the whole install when younger.
"""
from __future__ import annotations


def _window_days(savings):
    si = savings.get("since_install") or {}
    try:
        tracked = int(si.get("days") or 0)
    except (TypeError, ValueError):
        tracked = 0
    try:
        period = int(savings.get("period_days") or 30)
    except (TypeError, ValueError):
        period = 30
    return max(1, min(period, tracked)) if tracked > 0 else max(1, period)


def compute(savings):
    """{pct, basis, window_days} or None when there is nothing honest to show."""
    if not isinstance(savings, dict) or not savings:
        return None
    from . import pilot_report
    action = savings.get("action_savings") or {}
    since = savings.get("since_install") or {}
    if (action.get("pricing_complete") is False or since.get("pricing_complete") is False
            or float(since.get("total_usd") or 0) < 0
            or (savings.get("before_after") or {}).get("transformation_state") == "net_negative"
            or (pilot_report._window_split(savings).get("net_usd") or 0) < 0):
        return None
    days = _window_days(savings)
    pct, basis = pilot_report._capacity(savings.get("before_after"))
    alt = pilot_report._capacity_alt(savings, days)
    if pct is not None and pct > 0:
        # The itemized share is a floor under the whole before/after picture.
        floor = alt.get("capacity_pct") if alt else None
        return {"pct": pct, "basis": basis, "window_days": days, "kind": "before_after",
                "itemized_pct": floor if floor and 0 < floor < pct else None,
                **pilot_report.unit_disclosure(savings.get("before_after"))}
    if alt and alt.get("capacity_pct", 0) > 0:
        return {"pct": alt["capacity_pct"], "basis": alt.get("basis"),
                "window_days": days, "kind": "same_budget"}
    return None


def attach(savings):
    """Return the payload with `capacity_gain` set. Never raises."""
    if not isinstance(savings, dict):
        return savings
    try:
        gain = compute(savings)
    except Exception:
        gain = None
    if gain is not None:
        savings["capacity_gain"] = gain
    else:
        savings.pop("capacity_gain", None)
    return savings
