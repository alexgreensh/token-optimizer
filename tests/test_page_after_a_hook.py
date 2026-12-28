"""The Savings page a hook leaves behind is the whole page (5.13.90).

A hook hands the rebuild to a process of its own. That process inherited the hook's
variable, so 5.13.89 left out our own costs, and with them the whole savings story:
no heading, no tokens, dollars before costs. One token without a price also took the
weekly limit away, on a page of any origin.
"""
import json
import os
import subprocess

import pytest

from test_golden_user import golden  # noqa: F401 - a fixture
from test_pilot_report_weekly_limit import card_html
from test_savings_story_render import _harness
from _measure import archive_proof, capacity_gain, headline, pilot_report, report_work, session_effect

HOOK = "TOKEN_OPTIMIZER_HOOK_STARTED_WALL"


def _page(measure):
    text = measure.DASHBOARD_PATH.read_text(encoding="utf-8")
    return json.JSONDecoder().raw_decode(text.split("window.__TOKEN_DATA__ = ", 1)[1])[0]


def _built(measure):
    assert measure.generate_standalone_dashboard(days=30, quiet=True, force=True)
    return _page(measure)


def _tab(data):
    return _harness("  function renderSavings()", "  function renderHealth()",
                    "renderSavings(); process.stdout.write(el.innerHTML);", data)


def test_a_page_built_after_a_hook_tells_the_whole_story(golden, monkeypatch):  # noqa: F811
    measure = golden["measure"]
    monkeypatch.setenv("TOKEN_OPTIMIZER_INTERACTIVE", "1")  # as the detached build runs
    monkeypatch.delenv(HOOK, raising=False)
    by_hand = _built(measure)
    monkeypatch.setenv(HOOK, "1.0")
    data = _built(measure)
    savings = data["savings"]
    assert savings["session_effect"]["available"] is True
    assert savings["action_savings"]["costs_pending"] is False
    for key in ("action_savings", "token_headline"):
        assert savings[key] == by_hand["savings"][key]
    assert savings["since_install"]["total_usd"] == by_hand["savings"]["since_install"]["total_usd"]
    # Enough saved for a weekly figure, and one token nobody has a price for.
    savings["overall_headline"] = {"usd": 800.0, "since": "2026-03-03"}
    savings["since_install"].update(spend_usd=10000.0, pricing_complete=False)
    html = _tab(data)
    for text in ("What Token Optimizer saved", "since install", "30 days", "tokens", "+13 hours"):
        assert text.lower() in html.lower(), text


@pytest.mark.parametrize("name,runs", [(name, True) for name in sorted(archive_proof.REPORTS)]
                         + [(archive_proof.WORKER, True), (None, False), ("_get_merged_savings", False)])
def test_only_a_page_build_reads_our_costs_after_a_hook(monkeypatch, name, runs):
    monkeypatch.setenv(HOOK, "1.0")
    monkeypatch.setattr(report_work, "building", lambda: name)
    monkeypatch.setattr(session_effect, "summary", lambda days, since=None: {"available": True})
    assert headline.effect(30)["available"] is runs


def test_the_build_a_hook_starts_is_not_a_hook(golden, monkeypatch):  # noqa: F811
    measure, seen = golden["measure"], []

    class Child:
        pid = os.getpid()

        def __init__(self, argv, **kw):
            # Never the environment itself: a failed assertion would print its keys into a log.
            seen.append((HOOK in kw["env"], kw["env"].get("TOKEN_OPTIMIZER_INTERACTIVE")))
    monkeypatch.setattr(measure, "_dashboard_heal_spawn_due", lambda: True)
    monkeypatch.setattr(subprocess, "Popen", Child)
    monkeypatch.setenv(HOOK, "1.0")
    assert measure._spawn_detached_dashboard_selfheal(days=30) is True
    assert seen == [(False, "1")]


NOTE = "Some tokens have no known price and are left out."


@pytest.mark.parametrize("where", ["since_install", "action_savings"])
def test_a_token_without_a_price_does_not_hide_the_weekly_limit(where):
    savings = {"overall_headline": {"usd": 800.0}, "action_savings": {"total_usd": 5.0},
               "since_install": {"install_date": "2026-03-03", "total_usd": 100.0, "spend_usd": 10000.0}}
    assert "+13 hours" in card_html(savings) and NOTE not in card_html(savings)
    savings[where]["pricing_complete"] = False
    html = card_html(savings)
    assert "+13 hours" in html and html.count(NOTE) == 1
    savings["since_install"]["total_usd"] = -1.0
    assert card_html(savings) == ""  # a loss still shows no gain


def test_a_token_without_a_price_does_not_hide_the_capacity(monkeypatch):
    monkeypatch.setattr(pilot_report, "_capacity", lambda ba: (None, None))
    monkeypatch.setattr(pilot_report, "_capacity_alt", lambda d, days=30: {"capacity_pct": 6})
    savings = {"period_days": 30, "action_savings": {"pricing_complete": False},
               "since_install": {"days": 200, "total_usd": 5, "pricing_complete": False}}
    assert capacity_gain.compute(savings)["pct"] == 6
    savings["since_install"]["total_usd"] = -5
    assert capacity_gain.compute(savings) is None
