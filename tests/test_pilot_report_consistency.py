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


def test_since_install_uses_all_in_routing_field_when_exclusion_row_is_missing():
    split = pilot_report._since_install({
        "since_install": {
            "all_in": {
                "total_usd": 98.0,
                "estimated_usd": 25.0,
                "routing_usd": 12.0,
                "components_usd": {"routing_estimated": 0.0},
            },
        },
    }, False)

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
        "basis": "same work, 1/(1-s) the budget",
    }
    text = "\n".join(pilot_report.render(report))
    assert "+54%" in text
    assert "same work, 1/(1-s) the budget" in text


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
