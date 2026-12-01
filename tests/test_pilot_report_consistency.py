"""Regression tests for pilot-report savings consistency (issue #359)."""
from __future__ import annotations

import importlib.util
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
sys.path.insert(0, str(SCRIPTS))

from helpers.measure_split import exec_source_module as _split_exec_module  # noqa: E402
from _measure import pilot_report  # noqa: E402


@pytest.fixture()
def load_measure(tmp_path, monkeypatch):
    """Load a fresh measure facade after the runtime/env override is in place."""
    def load(runtime=None):
        if runtime:
            monkeypatch.setenv("TOKEN_OPTIMIZER_RUNTIME", runtime)
        monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(tmp_path / "data"))
        monkeypatch.syspath_prepend(str(SCRIPTS))
        sys.modules.pop("measure", None)
        try:
            import runtime_env
            runtime_env.detect_runtime.cache_clear()
        except Exception:
            pass
        spec = importlib.util.spec_from_file_location("measure", SCRIPTS / "measure.py")
        mod = importlib.util.module_from_spec(spec)
        sys.modules["measure"] = mod
        _split_exec_module(mod)
        return mod
    yield load
    sys.modules.pop("measure", None)
    try:
        import runtime_env
        runtime_env.detect_runtime.cache_clear()
    except Exception:
        pass


def _install_marker(measure, days_ago=40):
    day = (datetime.now() - timedelta(days=days_ago)).date().isoformat()
    Path(measure.SNAPSHOT_DIR).mkdir(parents=True, exist_ok=True)
    (Path(measure.SNAPSHOT_DIR) / "snapshot_before.json").write_text(
        json.dumps({"timestamp": day + "T12:00:00+00:00"}), encoding="utf-8")
    return day


def _action(total, estimated=0.0):
    measured = total - estimated
    estimates = {"nudge_followed": estimated} if estimated else {}
    return {
        "total_usd": total,
        "estimated_usd": estimated,
        "logged_usd": measured,
        "class_premium_usd": 0.0,
        "reread_usd": 0.0,
        "estimates_usd": estimates,
        "display": {
            "total_usd": total,
            "components_usd": {
                "logged": measured,
                "class_premium": 0.0,
                "routing_measured": 0.0,
                "routing_estimated": 0.0,
                "reread": 0.0,
            },
            "estimates_usd": estimates,
        },
    }


def _since_install(*, measured, estimated, routing, routing_included):
    total = measured + estimated + (routing if routing_included else 0.0)
    return {
        "install_date": "2026-10-01",
        "excluded_usd": {"routing": None if routing_included else routing},
        "all_in": {
            "total_usd": total,
            "estimated_usd": estimated,
            "routing_usd": routing if routing_included else 0.0,
            "routing_baseline_source": "measured_at_install" if routing_included else None,
            "components_usd": {
                "logged": measured,
                "class_premium": 0.0,
                "routing_measured": 0.0,
                "routing_estimated": routing if routing_included else 0.0,
                "reread": 0.0,
            },
        },
    }


def _dashboard_payload(days, *, action_total, action_estimated=0.0, routing=0.0,
                       since=None, transformation_state="insufficient_history",
                       actual=65.0, counterfactual=60.0):
    data = {
        "action_savings": _action(action_total, action_estimated),
        "model_routing": {
            "realized_cost_usd": routing,
            "realized_basis": "standardized_reference_card",
            "evidence": "estimated",
        },
    }
    if days != 7:
        data["before_after"] = {
            "transformation_state": transformation_state,
            "actual_monthly_usd": actual,
            "counterfactual_monthly_usd": counterfactual,
            "baseline_provenance": {"coverage": "pre_install"},
        }
        if since is not None:
            data["since_install"] = since
    return data


def _wire_dashboard(measure, monkeypatch, *, week, month):
    monkeypatch.setattr(
        measure, "_dashboard_savings_data",
        lambda days=None, **kw: week if days == 7 else month)


def _split_sum(split):
    return round(sum(split[key] for key in ("measured_usd", "estimated_usd", "routing_usd")), 2)


def test_split_invariants_and_routing_included_in_both_windows(load_measure, monkeypatch):
    measure = load_measure()
    _install_marker(measure)
    week = _dashboard_payload(7, action_total=20.0, action_estimated=4.0, routing=8.0)
    month = _dashboard_payload(
        30, action_total=30.0, routing=9.0,
        since=_since_install(measured=73.0, estimated=25.0, routing=12.0,
                             routing_included=False))
    _wire_dashboard(measure, monkeypatch, week=week, month=month)

    report = pilot_report.collect(measure)

    assert report["saved_7d_usd"] == 28.0
    assert report["split_7d"] == {
        "measured_usd": 16.0,
        "estimated_usd": 4.0,
        "routing_usd": 8.0,
    }
    assert _split_sum(report["split_7d"]) == report["saved_7d_usd"]

    # The Codex shape carries since-install routing in excluded_usd. The pilot
    # headline still counts it once, labeled as routing, rather than dropping it.
    assert report["saved_since_install_usd"] == 110.0
    assert report["split"] == {
        "measured_usd": 73.0,
        "estimated_usd": 25.0,
        "routing_usd": 12.0,
    }
    assert _split_sum(report["split"]) == report["saved_since_install_usd"]
    assert report["routing_basis"] == "standardized_reference_card"

    text = "\n".join(pilot_report.render(report))
    assert "Last 7 days split" in text
    assert "routing $8.00 (estimated" in text
    assert "routing $12.00 (estimated" in text


def test_fractional_cent_split_rounding_preserves_the_exact_sum():
    split = pilot_report._split_amounts(10.005, 4.005, 8.005)

    assert split["saved_usd"] == 22.02
    assert _split_sum(split) == split["saved_usd"]


def test_display_measured_keys_match_dashboard_total_exactly():
    display = {
        "total_usd": 10.01,
        "components_usd": {
            "logged": 10.0,
            "class_premium": 0.0,
            "routing_measured": 0.0,
            "routing_estimated": 0.0,
            "reread": 0.0,
        },
        "estimates_usd": {"nudge_followed": 0.01},
    }
    action = {
        "total_usd": 10.0125,
        "estimated_usd": 0.0045,
        "logged_usd": 10.004,
        "class_premium_usd": 0.0,
        "reread_usd": 0.004,
        "estimates_usd": {"nudge_followed": 0.0045},
        "display": display,
    }

    split = pilot_report._window_split({
        "action_savings": action,
        "model_routing": {"realized_cost_usd": 0.0, "evidence": "estimated"},
    })

    assert split["measured_usd"] == 10.0
    assert split["estimated_usd"] == 0.01
    assert round(split["measured_usd"] + split["estimated_usd"], 2) == display["total_usd"]
    assert split["saved_usd"] == display["total_usd"]


def test_clamped_action_never_reports_negative_saved_and_keeps_measured():
    action = {
        "total_usd": 0.0,
        "net_total_usd": -4.0,
        "total_clamped": True,
        "estimated_usd": -5.0,
        "logged_usd": 1.0,
        "class_premium_usd": 0.0,
        "reread_usd": 0.0,
        "estimates_usd": {"expand_overhead": -5.0},
        "display": {
            "total_usd": 0.0,
            "components_usd": {
                "logged": 1.0,
                "class_premium": 0.0,
                "routing_measured": 0.0,
                "routing_estimated": 0.0,
                "reread": 0.0,
            },
            "estimates_usd": {"expand_overhead": -5.0},
        },
    }

    split = pilot_report._window_split({
        "action_savings": action,
        "model_routing": {"realized_cost_usd": 0.0, "evidence": "estimated"},
    })

    assert split["saved_usd"] == 0.0
    assert split["measured_usd"] == 1.0
    assert split["estimated_usd"] == -5.0
    assert split["routing_usd"] == 0.0


def test_since_install_clamped_reads_measured_components_without_back_solving():
    split = pilot_report._since_install({
        "since_install": {
            "all_in": {
                "total_usd": 0.0,
                "estimated_usd": -5.0,
                "routing_usd": 0.0,
                "components_usd": {
                    "logged": 1.0,
                    "class_premium": 0.0,
                    "routing_measured": 0.0,
                    "routing_estimated": 0.0,
                    "reread": 0.0,
                },
            },
        },
    })

    assert split["saved_usd"] == 0.0
    assert split["measured_usd"] == 1.0
    assert split["estimated_usd"] == -5.0
    assert split["routing_usd"] == 0.0


@pytest.mark.parametrize("evidence", ["pending", "unavailable"])
def test_window_routing_pending_or_unavailable_is_not_credited(evidence):
    split = pilot_report._window_split({
        "action_savings": _action(10.0),
        "model_routing": {
            "realized_cost_usd": 8.0,
            "realized_basis": "standardized_reference_card",
            "evidence": evidence,
        },
    })

    assert split["saved_usd"] == 10.0
    assert split["routing_usd"] == 0.0


def test_since_install_pending_routing_flag_is_not_credited():
    split = pilot_report._since_install({
        "model_routing": {"realized_cost_usd": 12.0, "evidence": "estimated"},
        "since_install": {
            "excluded_usd": {"routing": 12.0},
            "all_in": {
                "total_usd": 110.0,
                "estimated_usd": 25.0,
                "routing_usd": 12.0,
                "routing_pending": True,
                "components_usd": {
                    "logged": 73.0,
                    "class_premium": 0.0,
                    "routing_measured": 0.0,
                    "routing_estimated": 12.0,
                    "reread": 0.0,
                },
            },
        },
    })

    assert split["saved_usd"] == 98.0
    assert split["measured_usd"] == 73.0
    assert split["estimated_usd"] == 25.0
    assert split["routing_usd"] == 0.0


@pytest.mark.parametrize("evidence", ["pending", "unavailable"])
def test_since_install_pending_or_unavailable_routing_evidence_is_not_credited(evidence):
    split = pilot_report._since_install({
        "model_routing": {"realized_cost_usd": 12.0, "evidence": evidence},
        "since_install": {
            "excluded_usd": {"routing": 12.0},
            "all_in": {
                "total_usd": 98.0,
                "estimated_usd": 25.0,
                "routing_usd": 12.0,
                "routing_pending": False,
                "components_usd": {
                    "logged": 73.0,
                    "class_premium": 0.0,
                    "routing_measured": 0.0,
                    "routing_estimated": 0.0,
                    "reread": 0.0,
                },
            },
        },
    })

    assert split["saved_usd"] == 98.0
    assert split["measured_usd"] == 73.0
    assert split["estimated_usd"] == 25.0
    assert split["routing_usd"] == 0.0


def test_since_install_uses_all_in_routing_field_when_exclusion_row_is_missing():
    split = pilot_report._since_install({
        "since_install": {
            "all_in": {
                "total_usd": 98.0,
                "estimated_usd": 25.0,
                "routing_usd": 12.0,
                "components_usd": {
                    "logged": 73.0,
                    "class_premium": 0.0,
                    "routing_measured": 0.0,
                    "routing_estimated": 0.0,
                    "reread": 0.0,
                },
            },
        },
    })

    assert split["saved_usd"] == 110.0
    assert split["routing_usd"] == 12.0
    assert _split_sum(split) == split["saved_usd"]


def test_since_install_does_not_double_count_routing_already_inside_all_in(load_measure, monkeypatch):
    measure = load_measure()
    _install_marker(measure)
    week = _dashboard_payload(7, action_total=0.0, routing=0.0)
    month = _dashboard_payload(
        30, action_total=0.0, routing=0.0,
        since=_since_install(measured=73.0, estimated=25.0, routing=12.0,
                             routing_included=True))
    _wire_dashboard(measure, monkeypatch, week=week, month=month)

    report = pilot_report.collect(measure)

    assert report["saved_since_install_usd"] == 110.0
    assert report["split"]["routing_usd"] == 12.0
    assert _split_sum(report["split"]) == report["saved_since_install_usd"]


def test_capacity_alt_uses_serge_share_and_rounds_35_percent_to_54(load_measure, monkeypatch):
    measure = load_measure()
    _install_marker(measure)
    # 27 measured/estimated action savings + 8 routing = 35 saved against
    # 65 actual spend, so s = 35 / (65 + 35) = 35%.
    week = _dashboard_payload(7, action_total=0.0, routing=0.0)
    month = _dashboard_payload(
        30, action_total=27.0, routing=8.0,
        since=_since_install(measured=0.0, estimated=0.0, routing=0.0,
                             routing_included=False),
        transformation_state="methods_disagree", actual=65.0, counterfactual=60.0)
    _wire_dashboard(measure, monkeypatch, week=week, month=month)

    report = pilot_report.collect(measure)

    assert report["capacity_pct"] is None
    assert report["capacity_alt"] == {
        "capacity_pct": 54,
        "basis": "same budget, 1/(1-s) the work",
        "window_days": 30,
    }
    text = "\n".join(pilot_report.render(report))
    assert "+54%" in text
    assert "same budget, 1/(1-s) the work" in text
    assert "Capacity, last 30 days: +54%" in text


def test_insufficient_coverage_names_why_there_is_no_before_after(load_measure, monkeypatch):
    measure = load_measure()
    _install_marker(measure)
    week = _dashboard_payload(7, action_total=0.0, routing=0.0)
    month = _dashboard_payload(
        30, action_total=27.0, routing=8.0,
        since=_since_install(measured=0.0, estimated=0.0, routing=0.0,
                             routing_included=False),
        transformation_state="insufficient_coverage", actual=65.0, counterfactual=100.0)
    _wire_dashboard(measure, monkeypatch, week=week, month=month)

    report = pilot_report.collect(measure)

    assert report["capacity_pct"] is None
    text = "\n".join(pilot_report.render(report))
    assert "only one way of counting work has complete coverage" in text
    assert "Capacity, last 30 days: +54%" in text  # the counted figure stays in front


def test_capacity_alt_stays_empty_when_before_after_capacity_is_available(load_measure, monkeypatch):
    measure = load_measure()
    _install_marker(measure)
    week = _dashboard_payload(7, action_total=0.0, routing=0.0)
    month = _dashboard_payload(
        30, action_total=27.0, routing=8.0,
        since=_since_install(measured=0.0, estimated=0.0, routing=0.0,
                             routing_included=False),
        transformation_state="ok", actual=65.0, counterfactual=100.0)
    _wire_dashboard(measure, monkeypatch, week=week, month=month)

    report = pilot_report.collect(measure)

    assert report["capacity_pct"] == 54
    assert report["capacity_alt"] is None


def test_antigravity_estimated_billing_has_no_capacity_alt(load_measure, monkeypatch):
    measure = load_measure("antigravity")
    assert measure.detect_runtime() == "antigravity"
    _install_marker(measure)
    week = _dashboard_payload(7, action_total=10.0, routing=0.0)
    month = _dashboard_payload(
        30, action_total=35.0, routing=0.0,
        since=_since_install(measured=35.0, estimated=0.0, routing=0.0,
                             routing_included=False),
        transformation_state=None, actual=0.0, counterfactual=0.0)
    month["before_after"]["reason"] = "estimated_billing"
    _wire_dashboard(measure, monkeypatch, week=week, month=month)

    report = pilot_report.collect(measure)

    assert report["capacity_pct"] is None
    assert report["capacity_alt"] is None


@pytest.mark.parametrize("runtime", ["antigravity", "codex"])
def test_report_contract_holds_on_foreign_runtimes(load_measure, monkeypatch, runtime):
    measure = load_measure(runtime)
    assert measure.detect_runtime() == runtime
    _install_marker(measure)
    week = _dashboard_payload(7, action_total=20.0, action_estimated=4.0, routing=8.0)
    month = _dashboard_payload(
        30, action_total=30.0, routing=9.0,
        since=_since_install(measured=73.0, estimated=25.0, routing=12.0,
                             routing_included=False))
    _wire_dashboard(measure, monkeypatch, week=week, month=month)

    report = pilot_report.collect(measure)

    assert report["saved_7d_usd"] == 28.0
    assert report["split_7d"]["routing_usd"] == 8.0
    assert _split_sum(report["split_7d"]) == report["saved_7d_usd"]
    assert report["saved_since_install_usd"] == 110.0
    assert report["split"]["routing_usd"] == 12.0
    assert _split_sum(report["split"]) == report["saved_since_install_usd"]


def test_capacity_alt_keeps_a_young_install_on_its_own_window(monkeypatch):
    # The pooled actual is the spend for the same 10-day window, not a monthly
    # bill: 35/3 saved against 65 spent is +18%. Scaling the saving by 30/10
    # would report +54% from the same inputs.
    monkeypatch.setattr(pilot_report, "_window_split", lambda _d: {"saved_usd": 35.0 / 3})
    alt = pilot_report._capacity_alt({"before_after": {"actual_monthly_usd": 65.0}}, 10)
    assert alt == {"capacity_pct": 18, "basis": "same budget, 1/(1-s) the work", "window_days": 10}


def test_routing_basis_renders_in_plain_words():
    report = {"routing_basis": "standardized_reference_card", "saved_7d_usd": 1.0,
              "split_7d": {"measured_usd": 1.0, "estimated_usd": 0.0, "routing_usd": 0.0}}
    text = "\n".join(pilot_report.render(report))
    assert "standardized_reference_card" not in text
    assert "priced on one standard model price card" in text
