"""A dearer model is the person's choice: it adds $0 to every total. Our own costs still count.

Release 5.13.89 nearly showed a net loss of over a thousand dollars because the
signed model-choice amount went into the big number. Synthetic data only.
"""
import re

import pytest

from test_action_savings_components import measure  # noqa: F401
from test_savings_story_render import ASSETS, ESC, STORY, _node, base, story
from _measure import savings_headline, savings_story  # noqa: E402 - the test modules above set the path

NOTE = ("The models you run now cost about $1,000.00 more in the last 30 days than your starting mix would have. "
        "That is your choice of model, so it is not counted here.")
# Each of these is a cost Token Optimizer caused, so it must reach the total.
OURS = {
    "injected_context": {"session_effect": {"available": True, "overhead": {"usd": 7.0, "expand_usd": 0}}},
    "expand_overhead": {"session_effect": {"available": True, "overhead": {"usd": 7.0, "expand_usd": 7.0}}},
    "keepwarm_estimated": {"keepwarm_estimated": {"events": 2, "cost_saved_usd": -7.0}},
    "resume_lean_verified": {"resume_lean_verified": {"events": 1, "cost_saved_usd": -7.0}},
}


def _dearer(realized=0.0):
    return {"evidence": "estimated", "realized_cost_usd": realized, "standardized_baseline_cost_usd": 500.0,
            "standardized_actual_cost_usd": 1500.0, "baseline_opus_share": 0.8, "current_opus_share": 0.9}


@pytest.mark.parametrize("realized", [0.0, -1000.0])
def test_a_dearer_mix_adds_nothing_to_the_total_or_the_status_bar(measure, realized):  # noqa: F811
    summary = {"total_cost_usd": 40.0, "model_routing": _dearer(realized)}
    action = measure._action_savings_components(summary, {"available": True, "reread_usd": 0})
    assert (action["total_usd"], action["routing_usd"], action["routing_estimated_usd"]) == (40.0, 0, 0)
    line = savings_headline.build(dict(summary, action_savings=action))
    assert line["usd_30d"] == 40.0


@pytest.mark.parametrize("realized", [0.0, -1000.0])
def test_the_page_shows_the_same_total_and_says_why(realized):
    s = base()
    s["model_routing"] = _dearer()
    plain = story({"runtime": "claude", "savings": s})
    s["model_routing"].update(realized_cost_usd=realized, not_counted=NOTE)
    s["action_savings"]["routing_usd"] = realized
    page = story({"runtime": "claude", "savings": s})
    assert page.count(NOTE) == 1
    assert page.replace("<p>" + NOTE + "</p>", "") == plain
    assert "Net change" not in page


def test_the_sentence_only_appears_for_a_dearer_mix(measure):  # noqa: F811
    from _measure import routing_credit
    assert routing_credit.not_counted(_dearer(), 30) == NOTE
    cheaper = dict(_dearer(50.0), standardized_baseline_cost_usd=1550.0)
    assert routing_credit.not_counted(cheaper, 30) == ""
    assert routing_credit.not_counted(dict(_dearer(), evidence="pending"), 30) == ""
    assert savings_story.routing_value(cheaper) == 50.0


@pytest.mark.parametrize("name", sorted(OURS))
def test_our_own_costs_still_make_the_total_negative(measure, name):  # noqa: F811
    summary = dict(OURS[name], total_cost_usd=0.0, model_routing=_dearer())
    action = measure._action_savings_components(summary, {"available": True, "reread_usd": 0})
    assert action["estimates_usd"][name] == -7.0
    assert action["total_usd"] == -7.0
    assert savings_headline.build(dict(summary, action_savings=action))["usd_30d"] == -7.0
    s = base()
    s.update(action_savings=action, model_routing=_dearer(), since_install={}, structural_potential={})
    page = story({"runtime": "claude", "savings": s})
    assert re.search(r"st-tip-total\">\$0\.00<", page)  # with own costs beside it, the total shows cents
    assert not re.search(r"([-\u2212]|&minus;)\$|Net change|net loss", page)



def test_the_pilot_report_leaves_it_out_too(measure):  # noqa: F811
    from _measure import pilot_report
    summary = {"total_cost_usd": 40.0, "model_routing": _dearer()}
    action = measure._action_savings_components(summary, {"available": True, "reread_usd": 0})
    split = pilot_report._window_split({"action_savings": action, "model_routing": _dearer()})
    assert (split["measured_usd"], split["routing_usd"]) == (40.0, 0)


def test_the_weekly_limit_card_stays_when_the_mix_is_dearer():
    savings = {"since_install": {"total_usd": 100.0, "spend_usd": 1000.0, "install_date": "2026-01-01"},
               "action_savings": {"total_usd": 40.0, "routing_usd": -1000.0}}
    script = (ESC + STORY.read_text() + (ASSETS / "weekly_limit_card.js").read_text()
              + "\nprocess.stdout.write(weeklyLimitCardHtml(JSON.parse(process.argv[2]), ''));")
    dearer = _node(script, {"savings": savings})
    savings["action_savings"]["routing_usd"] = 0
    assert dearer and dearer == _node(script, {"savings": savings})
    savings["action_savings"]["total_usd"] = -40.0
    assert _node(script, {"savings": savings}) == ""
