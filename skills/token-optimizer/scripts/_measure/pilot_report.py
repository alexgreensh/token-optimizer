"""Weekly pilot report: `measure.py pilot-report`.

One paste-able Slack summary a pilot user can run once a week. Plain text,
under a dozen lines, no personal paths; `--json` emits the same data. Every
figure comes from the same payloads the dashboard renders, so the report can
never quote a different dollar than the Savings page.

The report uses the shipped baseline, routing, ledger and nudge readers.
"""
from __future__ import annotations

import json
import math
import os
import sqlite3
import sys
from datetime import datetime
from decimal import Decimal, ROUND_FLOOR, ROUND_HALF_UP
from pathlib import Path

from . import _compat, holdout_report
from .savings_headline import shown



def _facade(facade):
    return facade if facade is not None else _compat.facade()


def _num(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _money(value):
    if value is None:
        return None
    try:
        return "${:,.2f}".format(shown(float(value)))
    except (TypeError, ValueError):
        return None


def _exact_cents(value):
    try:
        amount = Decimal(repr(float(value)))
    except (TypeError, ValueError, OverflowError):
        return Decimal(0)
    if not amount.is_finite():
        return Decimal(0)
    return amount * 100


def _split_amounts(measured, estimated, routing):
    """Cent-rounded measured/estimated/routing parts and their exact-sum total."""
    exact = [_exact_cents(value) for value in (measured, estimated, routing)]
    target = int(sum(exact, Decimal(0)).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    cents = [int(value.to_integral_value(rounding=ROUND_FLOOR)) for value in exact]
    leftover = target - sum(cents)
    order = sorted(range(len(exact)),
                   key=lambda index: (exact[index] - cents[index], -index),
                   reverse=True)
    for index in order[:leftover]:
        cents[index] += 1
    measured_usd, estimated_usd, routing_usd = (part / 100 for part in cents)
    return {"saved_usd": target / 100,
            "measured_usd": measured_usd,
            "estimated_usd": estimated_usd,
            "routing_usd": routing_usd}


def _empty_split():
    return {"saved_usd": None, "measured_usd": None,
            "estimated_usd": None, "routing_usd": None}


# ---------------------------------------------------------------------------
# Install date
# ---------------------------------------------------------------------------

def _install(facade):
    """(date, source) of the install evidence, or (None, None)."""
    try:
        from . import baseline_provenance
        ev = baseline_provenance.install_evidence(facade) or {}
        if ev.get("date"):
            return ev.get("date"), ev.get("source")
    except Exception:
        pass
    try:
        day = facade._install_date()
        if day:
            return day, None
    except Exception:
        pass
    return None, None


# ---------------------------------------------------------------------------
# Savings payloads
# ---------------------------------------------------------------------------

def _dashboard(facade, days):
    """The dashboard savings payload for a window, or {} on any failure."""
    try:
        data = facade._dashboard_savings_data(days=days)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _capacity(before_after):
    """(+pct, basis) from a before_after payload.

    Mirrors the dashboard limits card: the counterfactual/actual cost ratio
    minus one, shown only when the transformation state is ok and the
    counterfactual actually exceeds actual. `basis` names what the "before"
    side is; a fallback window (the tool may already have been running in the
    earliest tracked month) is labeled as such instead of claiming "before".
    """
    ba = before_after if isinstance(before_after, dict) else {}
    actual = _num(ba.get("actual_monthly_usd"))
    before = _num(ba.get("counterfactual_monthly_usd"))
    if ba.get("transformation_state") != "ok" or not (actual > 0 and before > actual):
        return None, None
    pct = int(round((before / actual - 1.0) * 100))
    prov = ba.get("baseline_provenance") or {}
    if prov.get("coverage") == "pre_install":
        basis = "your 30 days before install"
    else:
        basis = "your earliest tracked month (fallback window)"
    return pct, basis


def _shortfall(before_after):
    """Keep the signed workload delta separate from overlapping action credits."""
    try:
        value = before_after.get("net_shortfall_usd")
        if value is None:
            value = round(float(before_after["counterfactual_monthly_usd"])
                          - float(before_after["actual_monthly_usd"]), 2)
        delta = float(value)
        return delta if math.isfinite(delta) else None
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


_UNIT_NAMES = {"message": "message", "api_call": "API call", "output_token": "output token"}


def unit_name(unit):
    return _UNIT_NAMES.get(unit, "message")


def unit_disclosure(before_after):
    """What the headline is measured per, and every other unit that differs from
    it by more than 10% or in direction. The API call row (or the message row, when
    API calls lead) is listed even when it agrees. {} when there is nothing to add."""
    wp = (before_after or {}).get("session_weight_pool") or {}
    pct, _ = _capacity(before_after)
    out = {}
    if wp.get("work_unit"):
        out["unit"] = wp["work_unit"]
    differing = []
    for other in wp.get("other_units") or []:
        if other.get("missing"):
            if pct is not None:
                differing.append({"unit": other.get("unit"), "capacity_pct": None, "missing": True})
            continue
        value = _num(other.get("capacity_pct"))
        base = max(abs(value), abs(pct or 0))
        always = other.get("unit") in ("api_call", "message")
        if pct is not None and (always or base > 0 and ((value > 0) != (pct > 0) or abs(value - pct) / base > 0.10)):
            differing.append({"unit": other.get("unit"), "capacity_pct": int(round(value)),
                              **({"partial": True} if other.get("partial") else {})})
    if differing:
        out["other_units"] = differing
    return out


def _more_work(pct):
    """A loss reads "no more work", not "+0%": that would claim a zero nobody measured."""
    return "no more work" if pct < 0 else "%+.0f%% more work" % pct


def print_other_units(ba):
    """The same comparison under every other unit; printed wherever the headline unit is."""
    for other in ((ba or {}).get("session_weight_pool") or {}).get("other_units") or []:
        unit = unit_name(other.get("unit"))
        if other.get("missing"):
            print(f"    Same comparison per {unit}: not recorded in both periods.")
            continue
        print(f"    Same comparison per {unit}: "
              f"{_more_work(float(other.get('capacity_pct') or 0))} for the same budget"
              + (" (some days have no call counts)." if other.get("partial") else "."))


def _unit_tail(report):
    units = report.get("capacity_units") or {}
    tail = "; ".join(
        "per %s: not recorded in both periods" % unit_name(o["unit"]) if o.get("missing") else
        "%s per %s%s" % ("no gain" if o["capacity_pct"] < 0 else "%+d%%" % o["capacity_pct"], unit_name(o["unit"]),
                         " (some days have no call counts)" if o.get("partial") else "") for o in units.get("other_units") or [])
    return " (same comparison: %s)" % tail if tail else ""


def _routing_excluded(si):
    excluded = (si or {}).get("excluded_usd") or {}
    return _num(excluded.get("routing"))


def _routing_credit_usd(si, all_in):
    components = (all_in or {}).get("components_usd") or {}
    for amount in (components.get("routing_estimated"),
                   ((si or {}).get("excluded_usd") or {}).get("routing"),
                   (all_in or {}).get("routing_usd")):
        value = _num(amount)
        if value:
            return value
    return 0.0


def _routing_evidence_blocks_credit(routing):
    return ((routing or {}).get("evidence") in ("pending", "unavailable"))


def _measured_components_usd(container):
    components = (container or {}).get("components_usd")
    keys = ("logged", "class_premium", "reread")
    if isinstance(components, dict) and any(key in components for key in keys):
        return sum(_num(components.get(key)) for key in keys)
    return None


def _floor_saved(split):
    # Keep the dashboard's legacy nonnegative "saved" field for callers.
    # The pilot headline uses the signed balance, including recovery costs.
    split["net_usd"] = split.get("saved_usd")
    if split.get("saved_usd") is not None and split["saved_usd"] < 0.0:
        split["saved_usd"] = 0.0
    return split


def _action_estimated_usd(action):
    display = (action or {}).get("display") or {}
    display_estimates = display.get("estimates_usd")
    if isinstance(display_estimates, dict):
        return sum(_num(value) for value in display_estimates.values())
    if (action or {}).get("estimated_usd") is not None:
        return _num(action.get("estimated_usd"))
    estimates = (action or {}).get("estimates_usd") or {}
    if isinstance(estimates, dict):
        return sum(_num(value) for value in estimates.values())
    return 0.0


def _action_measured_usd(action, estimated):
    display = (action or {}).get("display") or {}
    measured = _measured_components_usd(display)
    if measured is not None:
        return measured
    keys = ("logged_usd", "class_premium_usd", "reread_usd")
    if any(key in (action or {}) for key in keys):
        return sum(_num((action or {}).get(key)) for key in keys)
    total = (action or {}).get("net_total_usd")
    if total is None:
        total = (action or {}).get("total_usd")
    if total is None:
        return None
    return _num(total) - estimated


def _window_split(data):
    """One window's measured + estimated + routing split, routing included."""
    action = (data or {}).get("action_savings") or {}
    if not action:
        return _empty_split()
    estimated = _action_estimated_usd(action)
    measured = _action_measured_usd(action, estimated)
    if measured is None:
        return _empty_split()
    routing_data = (data or {}).get("model_routing") or {}
    routing = (0.0 if _routing_evidence_blocks_credit(routing_data)
               else _num(routing_data.get("realized_cost_usd")))
    return _floor_saved(_split_amounts(measured, estimated, routing))


def _since_install(data):
    """All-in saved-since-install with the measured/estimated/routing split."""
    si = (data or {}).get("since_install") or {}
    routing_data = (data or {}).get("model_routing") or {}
    blocked = _routing_evidence_blocks_credit(routing_data)
    all_in = si.get("all_in") or {}
    if isinstance(all_in, dict) and all_in:
        routing = _routing_credit_usd(si, all_in)
        if blocked or all_in.get("routing_pending"):
            routing = 0.0
        measured = _measured_components_usd(all_in)
        if measured is None and all_in.get("measured_usd") is not None:
            measured = _num(all_in.get("measured_usd"))
        if measured is None and si.get("measured_usd") is not None:
            measured = _num(si.get("measured_usd"))
        if measured is None:
            return _empty_split()
        estimated = _num(all_in.get("estimated_usd"))
        return _floor_saved(_split_amounts(measured, estimated, routing))
    if si:
        estimated = _num(si.get("estimated_usd"))
        routing = 0.0 if blocked else _routing_excluded(si)
        measured = _num(si.get("measured_usd"))
        return _floor_saved(_split_amounts(measured, estimated, routing))
    return _empty_split()


def _finite_num(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return number if math.isfinite(number) else 0.0


def _js_round(value):
    return math.floor(value + 0.5)


def _tidy_number(value):
    return int(value) if value == int(value) else value


def _weekly_limit(data):
    """The dashboard weekly-limit figure from a savings payload, or None."""
    savings = (data or {}).get("savings") if isinstance((data or {}).get("savings"), dict) else (data or {})
    since = savings.get("since_install") or {}
    headline = savings.get("overall_headline") or {}
    saved = _finite_num(headline.get("usd"))
    if saved <= 0:
        saved = _finite_num(since.get("total_usd"))
    spend = _finite_num(since.get("spend_usd"))
    if not (saved > 0 and spend > 0):
        return None
    more = saved / spend
    hours = 168 * more
    if hours < 1:
        return None
    if hours >= 36:
        amount = _tidy_number(_js_round(hours / 24 * 10) / 10)
        unit = "day" if amount == 1 else "days"
    else:
        amount = _js_round(hours)
        unit = "hour" if amount == 1 else "hours"
    pct = _tidy_number(_js_round(more * 1000) / 10)
    return {"hours": hours, "pct": pct, "label": "+%s %s" % (amount, unit)}


_BASIS_WORDS = {"standardized_reference_card": "priced on one standard model price card"}


def _routing_basis(*payloads):
    for data in payloads:
        basis = (((data or {}).get("model_routing") or {}).get("realized_basis"))
        if basis:
            return basis
    return None


def _capacity_alt(data, days=30):
    """Serge's same-budget capacity multiplier from the window's all-in saving."""
    before_after = (data or {}).get("before_after") or {}
    actual = _num(before_after.get("actual_monthly_usd"))
    saved = _window_split(data).get("saved_usd")
    if actual <= 0 or saved is None or saved <= 0 or not days:
        return None
    # `actual` is the pooled spend for this same `days` window, recorded as
    # is (not a monthly projection), so the saving is never scaled up. When the
    # baseline ran into the window, `actual` covers only the compared days and
    # nothing says on which days the saving fell, so there is no share to show.
    start = ((before_after.get("session_weight_pool") or {}).get("compared_from"))
    if start:
        try:
            compared = (datetime.now() - datetime.fromisoformat(start)).days + 1
        except ValueError:
            return None
        if compared < days:
            return None
    denominator = actual + saved
    if denominator <= 0:
        return None
    share = saved / denominator
    if not 0 < share < 1:
        return None
    return {"capacity_pct": int(round((1 / (1 - share) - 1) * 100)),
            "basis": "same budget, 1/(1-s) the work", "window_days": days}


# ---------------------------------------------------------------------------
# Routing guidance state
# ---------------------------------------------------------------------------

def _routing(facade):
    from . import routing_default
    snap = getattr(facade, 'SNAPSHOT_DIR', None)
    if snap is None:
        return {'on': False, 'since': None}
    try:
        failure = (Path(snap) / 'routing_injection_failure').read_text(encoding='utf-8').strip()
        if failure:
            return {'on': False, 'since': None, 'failure': failure[:200]}
    except OSError:
        pass
    injected, removed = routing_default.routing_credit_window(data_dir=snap)
    return {'on': bool(injected and not removed), 'since': injected if injected and not removed else None}


# ---------------------------------------------------------------------------
# Setup trims
# ---------------------------------------------------------------------------

def _trims(facade, data):
    from . import structural_ledger
    try:
        return sum(1 for row in structural_ledger.load_trims(facade.SNAPSHOT_DIR) if not row.get('closed_at'))
    except Exception:
        return None


def _nudges(facade):
    from . import nudge_followthrough
    try:
        return nudge_followthrough.weekly_counts(facade)
    except Exception:
        return {'followed': None, 'total': None}


# ---------------------------------------------------------------------------
# Report assembly
# ---------------------------------------------------------------------------

def collect(facade=None):
    """The pilot report as a plain dict. Never raises."""
    try:
        f = _facade(facade)
    except Exception:
        f = None
    report = {
        "version": None, "install_date": None, "install_source": None,
        "days_installed": None,
        "capacity_pct": None, "capacity_basis": None, "capacity_alt": None,
        "weekly_limit": None,
        "saved_since_install_usd": None,
        "saved_7d_usd": None,
        "split": {"measured_usd": None, "estimated_usd": None,
                  "routing_usd": None},
        "split_7d": {"measured_usd": None, "estimated_usd": None,
                     "routing_usd": None},
        "routing_basis": None,
        "routing": {"on": False, "since": None},
        "setup_trims_applied": None,
        "nudges": {"followed": None, "total": None},
    }
    if f is None:
        return report
    try:
        report["version"] = getattr(f, "TOKEN_OPTIMIZER_VERSION", None) or "unknown"
    except Exception:
        report["version"] = "unknown"

    install_date = install_source = None
    try:
        install_date, install_source = _install(f)
    except Exception:
        pass
    report["install_date"] = install_date
    report["install_source"] = install_source
    days_installed = None
    if install_date:
        try:
            days_installed = (f.datetime.now().date()
                              - f.datetime.fromisoformat(install_date).date()).days + 1
            days_installed = max(1, days_installed)
        except Exception:
            days_installed = None
    report["days_installed"] = days_installed

    # The capacity window is "since install": the whole post-install period,
    # bounded at 30 days for stability (the dashboard card's own window).
    capacity_days = min(30, days_installed) if days_installed else 30
    data = _dashboard(f, capacity_days)
    report["weekly_limit"] = _weekly_limit(data)
    pct, basis = _capacity(data.get("before_after"))
    report["capacity_pct"] = pct
    report["capacity_basis"] = basis
    report["capacity_days"] = capacity_days
    report["capacity_units"] = unit_disclosure(data.get("before_after")) if pct is not None else {}
    before_after = data.get("before_after") or {}
    state = before_after.get("transformation_state")
    if not state and before_after.get("reason") == "net_negative":
        state = "net_negative"
    report["transformation_state"] = state
    if state == "net_negative":
        report["net_shortfall_usd"] = _shortfall(before_after)
    report["capacity_units_disagree"] = state == "methods_disagree"
    report["capacity_units_insufficient"] = state == "insufficient_coverage"
    if pct is None:
        report["capacity_alt"] = _capacity_alt(data, capacity_days)

    try:
        routing = _routing(f)
    except Exception:
        routing = {"on": False, "since": None}
    report["routing"] = routing

    since = _since_install(data)
    report["saved_since_install_usd"] = since.get("net_usd", since["saved_usd"])
    report["split"] = {"measured_usd": since["measured_usd"],
                       "estimated_usd": since["estimated_usd"],
                       "routing_usd": since["routing_usd"]}

    try:
        data7 = data if capacity_days == 7 else _dashboard(f, 7)
        seven = _window_split(data7)
        report["saved_7d_usd"] = seven.get("net_usd", seven["saved_usd"])
        report["split_7d"] = {"measured_usd": seven["measured_usd"],
                              "estimated_usd": seven["estimated_usd"],
                              "routing_usd": seven["routing_usd"]}
        report["routing_basis"] = _routing_basis(data7, data)
        from . import routing_credit
        report["routing_note"] = routing_credit.window_note(
            data7.get("model_routing"), 7, (data.get("since_install") or {}).get("all_in"),
            days_installed, since["routing_usd"])
    except Exception:
        pass
    try:
        report["setup_trims_applied"] = _trims(f, data)
    except Exception:
        report["setup_trims_applied"] = None

    try:
        report["nudges"] = _nudges(f)
    except Exception:
        pass
    try:
        from . import lever_savings
        report["levers"] = lever_savings.pilot_levers(data)
    except Exception:
        report["levers"] = []
    try:
        import postcompact_restore  # noqa: PLC0415
        report["postcompact_restore"] = postcompact_restore.pilot_entry(data)
    except Exception:
        pass
    try:
        import postcompact_reread  # noqa: PLC0415
        report["postcompact_reread"] = postcompact_reread.pilot_entry(data)
    except Exception:
        pass
    try:
        report["paired"] = holdout_report.trials()
    except (sqlite3.Error, OSError, ValueError):
        report["paired_unavailable"] = True
    if (state == "net_negative" or (report["saved_since_install_usd"] or 0) < 0
            or any(t["verdict"] == "harm" or t["paused"] for t in report.get("paired", []))):
        report.update(capacity_pct=None, capacity_alt=None, weekly_limit=None)
    return report


def render(report):
    """Plain-text lines for Slack. Always under 12 lines, never a path."""
    report = report if isinstance(report, dict) else {}
    version = report.get("version") or "unknown"
    install = report.get("install_date") or "date not recorded"
    header = "Token Optimizer %s, installed %s" % (version, install)
    no_workload_savings = report.get("transformation_state") == "net_negative"
    workload_lines = []
    if no_workload_savings:
        # The size of a shortfall stays in the JSON (net_shortfall_usd).
        workload_lines.append("No whole-workload savings to report against baseline for the compared period.")
    paired_lines = []
    trials = report.get("paired") or []
    if report.get("paired_unavailable"):
        paired_lines.append("Local A/B unavailable. Check the local trial ledger.")
    if trials:
        paired_lines.append(holdout_report.format_pairs(trials[0]))
        if len(trials) > 1:
            paired_lines.append("See pilot-report --pairs for all %d trials." % len(trials))
        if any(t["verdict"] == "harm" or t["paused"] for t in trials):
            return [header] + workload_lines + paired_lines

    capacity_lines = []
    pct = report.get("capacity_pct")
    if no_workload_savings:
        capacity_lines.append("The action totals below are separate from the whole-workload comparison.")
    elif pct is not None:
        capacity_lines.append("Capacity, last %d days: %s from the same budget%s, vs %s%s"
                              % (report.get("capacity_days") or 30, _more_work(pct), (", per " + unit_name(report["capacity_units"]["unit"])
                                      if (report.get("capacity_units") or {}).get("unit") else ""),
                                 report.get("capacity_basis") or "your baseline period", _unit_tail(report)))
        capacity_lines[-1] += ", range not measured. A difference between two periods, not attributed to Token Optimizer"
    else:
        alt = report.get("capacity_alt") or {}
        alt_pct = alt.get("capacity_pct")
        if alt_pct is None:
            weekly = report.get("weekly_limit")
            if weekly:
                capacity_lines.append("Weekly limit since install: %s of work in every weekly limit (about +%s%% more work, estimated)"
                                      % (weekly.get("label"), weekly.get("pct")))
            else:
                capacity_lines.append("Capacity since install: not measured yet")
        else:
            capacity_lines.append("Capacity, last %d days: %s for the same budget (%s)"
                                  % (alt.get("window_days") or 30, _more_work(alt_pct),
                                     alt.get("basis") or "same budget, 1/(1-s) the work"))
        if report.get("capacity_units_disagree"):
            capacity_lines.append("Before/after: can't tell yet, cost per message and cost per API call disagree")
        elif report.get("capacity_units_insufficient"):
            capacity_lines.append("Before/after: can't tell yet, only one way of counting work has complete coverage")

    saved_parts = []
    for key, window, suffix in (("saved_since_install_usd", "since install", " (all-in, API-price equivalent)"),
                                ("saved_7d_usd", "in the last 7 days", "")):
        amount = report.get(key)
        if no_workload_savings:
            if amount is not None:
                saved_parts.append("Action credits %s total %s%s" % (window, _money(amount), suffix))
        else:
            saved_parts.append("Saved %s: %s%s" % (window, _money(amount) or "not available yet", suffix))
    saved_lines = [" | ".join(saved_parts)] if saved_parts else []

    split_keys = ("measured_usd", "estimated_usd", "routing_usd")
    routing_basis = report.get("routing_basis")
    # The payload carries an internal id; the reader gets plain words.
    routing_basis = _BASIS_WORDS.get(routing_basis, routing_basis and routing_basis.replace("_", " "))
    routing_label = " (estimated%s)" % (", " + routing_basis if routing_basis else "")

    split_lines = []
    split7 = report.get("split_7d") or {}
    parts7 = [_money(split7.get(k)) for k in split_keys]
    if any(p is not None for p in parts7):
        args7 = tuple(p if p is not None else "$0.00" for p in parts7) + (routing_label,)
        split_lines.append("Last 7 days split - measured %s / estimated %s / routing %s%s" % args7)

    split = report.get("split") or {}
    parts = [_money(split.get(k)) for k in split_keys]
    if any(p is not None for p in parts):
        args = tuple(p if p is not None else "$0.00" for p in parts) + (routing_label,)
        s_line = "Since install split - measured %s / estimated %s / routing %s%s" % args
        if report.get("routing_note"):
            s_line += ". Less routing than the last 7 days: %s" % report["routing_note"]
        split_lines.append(s_line)
    else:
        split_lines.append("Since install split: not available yet")

    routing = report.get("routing") or {}
    if routing.get("failure"):
        routing_line = "Routing guidance: failed (%s)" % routing["failure"]
    elif routing.get("on"):
        since = routing.get("since")
        routing_line = "Routing guidance: on%s" % (" since " + since if since else "")
    else:
        routing_line = "Routing guidance: off"

    trims = report.get("setup_trims_applied")
    if trims:
        trims_text = "Setup trims: %d applied" % trims
    elif trims == 0:
        trims_text = "Setup trims: none yet (run /token-optimizer)"
    else:
        trims_text = "Setup trims: not counted yet"

    nudges = report.get("nudges") or {}
    followed, total = nudges.get("followed"), nudges.get("total")
    if followed is None or total is None:
        nudges_text = "Nudges: follow-up not resolved yet"
    else:
        nudges_text = "Nudges: followed %d of %d this week" % (followed, total)

    from . import lever_savings
    raw_levers = report.get("levers")
    if isinstance(raw_levers, list) and len(lever_savings.CORE_LEVER_ORDER) <= len(raw_levers) <= len(lever_savings.LEVER_ORDER):
        levers_list = raw_levers
    else:
        levers_list = lever_savings.pilot_levers(None, include_optional=False)
    lever_lines = [lever_savings.format_pilot_line(lev) for lev in levers_list]
    if isinstance(report.get("postcompact_restore"), dict):
        import postcompact_restore as _pcr_pr  # noqa: PLC0415
        lever_lines.append(_pcr_pr.format_pilot_line(report["postcompact_restore"]))
    if isinstance(report.get("postcompact_reread"), dict):
        import postcompact_reread as _prr_pr  # noqa: PLC0415
        lever_lines.append(_prr_pr.format_pilot_line(report["postcompact_reread"]))
    status_lines = [routing_line, trims_text + " | " + nudges_text]

    def _line_count():
        return (1 + len(workload_lines) + len(paired_lines) + len(capacity_lines)
                + len(saved_lines) + len(split_lines) + len(status_lines) + len(lever_lines))

    # Collapse lower-priority non-lever lines first so the 12-line cap never clips a lever line.
    if _line_count() > 12 and len(split_lines) > 1:
        split_lines = [" | ".join(split_lines)]
    if _line_count() > 12 and len(status_lines) > 1:
        status_lines = [" | ".join(status_lines)]
    if _line_count() > 12 and len(paired_lines) > 1:
        paired_lines = [" | ".join(paired_lines)]
    if _line_count() > 12 and len(capacity_lines) > 1:
        capacity_lines = [" | ".join(capacity_lines)]
    if _line_count() > 12 and workload_lines and capacity_lines:
        workload_lines = [" ".join(workload_lines + capacity_lines)]
        capacity_lines = []

    non_lever = [header] + workload_lines + paired_lines + capacity_lines + saved_lines + split_lines + status_lines
    while len(non_lever) + len(lever_lines) > 12 and len(non_lever) > 3:
        non_lever[-2:] = [non_lever[-2] + " | " + non_lever[-1]]
    if len(non_lever) + len(lever_lines) > 12:
        # Still too long: savings without a figure share one line, so the headline lines stay readable.
        tail = ": " + lever_savings.NOT_MEASURED
        waiting = [line for line in lever_lines if line.endswith(tail)]
        if len(waiting) > 1:
            lever_lines = [line for line in lever_lines if not line.endswith(tail)] + [" | ".join(waiting)]
    while len(non_lever) + len(lever_lines) > 12 and len(non_lever) > 1:
        non_lever[-2:] = [non_lever[-2] + " | " + non_lever[-1]]
    return non_lever + lever_lines


def _trial_command(args, facade):
    import argparse
    import subprocess
    import time
    import holdout

    parser = argparse.ArgumentParser(prog="measure.py pilot-report", allow_abbrev=False)
    if args[0] == "--run":
        parser.add_argument("--run", required=True, metavar="JOB")
        for flag in ("family", "model", "effort", "context"):
            parser.add_argument("--" + flag, required=True)
        parser.add_argument("--feature", choices=holdout.FEATURES, required=True)
        parser.add_argument("--tool", default="")
        parser.add_argument("--partial", action="store_true")
        separator = args.index("--") if "--" in args else len(args)
        if "--help" in args[:separator]:
            parser.print_help()
            return 0
        if separator + 1 >= len(args):
            raise ValueError("Supply one host command after --")
        options = vars(parser.parse_args(args[:separator]))
        name = options.pop("run")
        if holdout.share() or os.environ.get(holdout.JOB_ENV):
            raise ValueError("Start trials outside any existing holdout")
        job = holdout.start_job(name, project=str(Path.cwd()), **options)
        started = time.monotonic()
        try:
            # No shell, replay, redirection or inspection of the user's command.
            # Windows hands input and output on only when they are named.
            from .runtime import _windows_stdio_kwargs
            child = subprocess.run(args[separator + 1:], env={**os.environ, holdout.JOB_ENV: job},
                                   **_windows_stdio_kwargs())
            return child.returncode
        finally:
            holdout.end_run(job, round(1000 * (time.monotonic() - started)))
    if args[0] == "--finish":
        parser.add_argument("--finish", required=True, metavar="JOB")
        parser.add_argument("--outcome", required=True, choices=holdout_report.OUTCOMES)
        parser.add_argument("--transcript", action="append", default=[])
        for key in holdout.CONFIRMATIONS:
            parser.add_argument("--" + key, type=int, default=argparse.SUPPRESS)
        options = vars(parser.parse_args(args))
        reason = holdout.finish_job(options.pop("finish"), options.pop("outcome"),
                                    options.pop("transcript"), facade=facade, **options)
        print("Feature paused for this user, " + reason if reason else "Outcome recorded.")
        return 0
    if args[0] == "--restore":
        parser.add_argument("--restore", required=True, metavar="TRIAL_ID")
        holdout.restore(parser.parse_args(args).restore)
        print("Feature restored. Trial evidence retained.")
        return 0
    parser.add_argument("--pairs", action="store_true")
    parser.add_argument("--json", action="store_true")
    opts = parser.parse_args(args)
    trials = holdout_report.trials()
    if opts.json:
        print(json.dumps(trials, indent=2, sort_keys=True))
    elif trials:
        for result in trials:
            print(holdout_report.format_pairs(result))
    else:
        print("No local A/B attempts recorded.")
    return 0


def main(argv=None, facade=None):
    """CLI entry: `pilot-report [--json]`. Returns a process exit code."""
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] in ("--run", "--finish", "--pairs", "--restore"):
        try:
            return _trial_command(args, facade)
        except ValueError as exc:
            print("Trial error, %s" % exc, file=sys.stderr)
            return 2
        except (OSError, sqlite3.Error):
            print("Check the local trial database, transcript and host command.", file=sys.stderr)
            return 1
    as_json = False
    for arg in args:
        if arg == "--json":
            as_json = True
        elif arg in ("-h", "--help"):
            print("Usage: python3 measure.py pilot-report [--json]")
            print("  Weekly pilot report for Slack. --json prints the same data as JSON.")
            print("  Local A/B options: --run JOB --help, --finish JOB --help, --pairs [--json], --restore TRIAL_ID")
            return 0
        else:
            print("[Error] Unknown pilot-report option: %s" % arg)
            return 2
    try:
        report = collect(facade)
    except Exception:
        report = {"error": "pilot report unavailable"}
    if as_json:
        print(json.dumps(report, indent=2, sort_keys=True, default=str))
    else:
        for line in render(report):
            print(line)
    return 0
