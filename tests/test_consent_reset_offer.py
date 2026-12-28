"""`consent --reset` neither adds a keep-warm offer nor raises the plan's total.

Every expectation is what 39a35b0f shows, where the plan did not depend on the reset.
Invented config and forecast only.
"""
import sys

import pytest

from test_keepwarm_arm_dedup import m  # noqa: F401
from test_keepwarm_default_on import fresh, told, paths, auto, budget, LIMIT  # noqa: F401
from _measure import apply_safe, autocompact_advice, cold_guard, transcript_product

KEY = "enterprise_consent_shown"
FORECAST = {"positive": True, "available": True, "net_usd": 7.0, "ping_cost_usd": 2.0,
            "avoided_writes": 3, "pings": 4}


@pytest.fixture
def f(fresh, monkeypatch):  # noqa: F811
    monkeypatch.setattr(fresh.f, "keepwarm_forecast", lambda **kw: dict(FORECAST))
    monkeypatch.setattr(auto, "_mod_active", lambda facade, now: True)
    return fresh.f


def flag(f, key, value):
    f._write_config_flag(key, value)
    sys.modules["_measure.config_cache"].clear()


def default_on(f):
    told(f)


def said_off(f):
    told(f)
    flag(f, "keepwarm_auto", False)


def said_on(f):
    told(f)
    flag(f, "keepwarm_auto", True)


def declined(f):
    told(f)
    flag(f, "keepwarm_consent", "declined")


def headless_yes(f):
    told(f)
    flag(f, "keepwarm_consent", "enabled")


def no_notice(f):
    pass


def zero_budget(f):
    told(f)
    flag(f, LIMIT, 0)


# Offered whenever keep-warm in session is not on. An older yes covers it since the resumed-copy ping went off.
STATES = pytest.mark.parametrize("state, offered", [
    (default_on, False), (said_on, False), (said_off, True), (declined, True),
    (headless_yes, False), (no_notice, True), (zero_budget, True)])
CONSENT = pytest.mark.parametrize("consent", [None, True, False])


@STATES
@CONSENT
def test_the_offer_does_not_depend_on_a_reset(f, state, offered, consent):
    state(f)
    if consent is not None:
        flag(f, KEY, consent)
    item = auto.plan_item(f)
    assert (item is not None) is offered
    if offered:
        assert (item["net_usd_month"], item["own_cost_usd_month"]) == (7.0, 2.0)


@STATES
@pytest.mark.parametrize("gap", ["other_runtime", "remote", "switch"])
def test_a_reset_hides_no_offer_either(f, monkeypatch, state, offered, gap):
    state(f)
    if gap == "other_runtime":
        monkeypatch.setattr(f, "detect_runtime", lambda: "codex")
    elif gap == "remote":
        monkeypatch.setattr(f, "_remote_lean_profile", lambda: True)
    else:
        monkeypatch.setattr(f, "_keepwarm_llm_ping_disabled", lambda env=None: True)
    before = auto.plan_item(f)
    flag(f, KEY, False)
    assert auto.plan_item(f) == before


@STATES
def test_the_total_does_not_depend_on_a_reset(f, monkeypatch, state, offered):
    f._init_trends_db().close()
    for name, value in (("measure_components", {}), ("_collect_management_data", {}),
                        ("_find_all_jsonl_files", [])):
        monkeypatch.setattr(f, name, lambda *a, _v=value, **k: _v)
    monkeypatch.setattr(transcript_product, "from_facade", lambda *a, **k: {"incomplete": True})
    monkeypatch.setattr(autocompact_advice, "recommend", lambda facade: None)
    monkeypatch.setattr(cold_guard, "plan_item", lambda facade: None)
    state(f)
    for consent in (True, False):
        flag(f, KEY, consent)
        assert apply_safe.build_plan(f)["total_net_usd_month"] == (7.0 if offered else 0)


def test_pings_stay_off_after_a_reset(f):
    default_on(f)
    flag(f, KEY, False)
    assert paths(f) == (False, False) and auto.plan_item(f) is None


def test_missing_settings_forecast_cannot_approve_a_change(f, monkeypatch, capsys):
    from _measure import change_list, cleanup_targets, next_actions

    monkeypatch.setattr(cold_guard, "plan_item", lambda facade: None)
    said_off(f)
    before = f.CONFIG_PATH.read_bytes()
    assert not f.SETTINGS_PATH.exists()
    with pytest.raises(FileNotFoundError):
        cleanup_targets.snapshot(f)
    plan = apply_safe.build_plan(f)
    item, = plan["items"]
    assert item["id"] == "keepwarm_auto:on" and item["default_selected"] is False
    assert plan["preview_only"] and plan["token"] is None
    report = next_actions._report({}, None, plan, {})
    candidate, = [row for row in report["candidates"] if row[0] == "apply_safe"]
    assert candidate[2:4] == (7.0, "upper")
    assert change_list._plan_lines(report) is None
    token = apply_safe.plan_token([item])
    assert not apply_safe.validate_token(f, [item["id"]], token)
    assert not apply_safe.apply(f, plan, [item["id"]], token)["ok"]
    args = ["--only", item["id"]]
    assert apply_safe.main(f, args) == 0
    output = capsys.readouterr().out
    assert "Preview only" in output and "Plan token" not in output
    assert apply_safe.main(f, args + ["--yes", "--token", token]) == 1
    assert not f.SETTINGS_PATH.exists() and f.CONFIG_PATH.read_bytes() == before


def test_missing_settings_preview_still_checks_profile_and_config(f, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(f, "detect_runtime", lambda: "codex")
        with pytest.raises(ValueError, match="wrong runtime"):
            apply_safe.build_plan(f)
    f.SETTINGS_PATH.write_text("invalid", encoding="utf-8")
    with pytest.raises(ValueError):
        apply_safe.build_plan(f)


def test_first_settings_file_requires_fresh_approval(f, monkeypatch):
    monkeypatch.setattr(cold_guard, "plan_item", lambda facade: None)
    monkeypatch.setattr(autocompact_advice, "recommend", lambda facade: None)
    monkeypatch.setattr(f, "measure_components", lambda: {})
    monkeypatch.setattr(f, "_collect_management_data", lambda **kw: {})
    monkeypatch.setattr(f, "_find_all_jsonl_files", lambda **kw: [])
    monkeypatch.setattr(transcript_product, "from_facade", lambda *a, **kw: {"incomplete": True})
    f._init_trends_db().close()
    said_off(f)
    preview = apply_safe.build_plan(f)
    f.SETTINGS_PATH.write_text("{}", encoding="utf-8")
    plan = apply_safe.build_plan(f)
    item, = plan["items"]
    assert item["default_selected"] and item["target_scope"]["settings"] == str(f.SETTINGS_PATH.resolve())
    assert plan["total_net_usd_month"] == preview["total_net_usd_month"] == 7.0
    assert not apply_safe.validate_token(f, [item["id"]], apply_safe.plan_token(preview["items"]))
    assert apply_safe.validate_token(f, [item["id"]], plan["token"])
