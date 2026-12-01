"""Before/after card: units that disagree are said in words; units that agree stay neutral."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"))

from test_savings_story_render import full, limits_card, ok_transformation, runway, story  # noqa: E402

GREEN = "st-mega--usd"


def _seg(html, start):
    seg = html[html.index(start):]
    return seg[:seg.index("How this is calculated")] if "How this is calculated" in seg else seg


def _disagree(call_pct=-20.0, other=None, lead="compared with your earliest tracked month (2026-03-01 to 2026-03-30)."):
    s = full()
    # message cost 0.20 -> 0.15 is 25% lower; per call -20% capacity = cost up 1/0.8 - 1 = 25% higher.
    s["before_after"] = dict(ok_transformation(), transformation_state="methods_disagree", reason="methods_disagree",
                             monthly_savings_usd=0.0, baseline_provenance={"lead": lead},
                             session_weight_pool={"work_unit": "message", "before_cost_per_unit": 0.20,
                                                  "after_cost_per_unit": 0.15,
                                                  "other_units": other or [{"unit": "api_call", "capacity_pct": call_pct},
                                                                           {"unit": "output_token", "capacity_pct": 4.0}]})
    s["capacity_gain"] = {"pct": 2, "kind": "same_budget", "window_days": 30}
    return story({"savings": s, "runway": runway()})


def test_disagreement_is_words_with_no_number_in_green():
    html = _disagree()
    card = html[html.index("st-transform"):]
    card = card[:card.index("</div>")]
    assert "Can&rsquo;t tell yet whether your budget goes further." in card
    assert "Cost per message is 25% lower than in your earliest tracked month (Mar 1 to Mar 30), cost per API call is 25% higher." in card
    # The sentence already gives the API call (25% higher = 20% less work), so only the output token is left.
    assert card.count("Counted another way: 4% more work per output token.") == 1
    assert "less work per API call" not in card
    assert GREEN not in card and "$" not in card


def test_a_unit_the_sentence_could_not_state_stays_in_the_list():
    html = _disagree(other=[{"unit": "api_call", "missing": True}, {"unit": "output_token", "capacity_pct": 4.0}])
    assert "Counted another way: per API call was not recorded in both periods, 4% more work per output token." in html


def test_no_list_when_the_sentence_gives_every_unit_and_the_partial_note_moves_into_it():
    html = _disagree(other=[{"unit": "api_call", "capacity_pct": -20.0, "partial": True}])
    card = html[html.index("st-transform"):]
    card = card[:card.index("</div>")]
    assert "Counted another way" not in card
    assert "cost per API call is 25% higher (some days have no call counts)." in card


def test_same_direction_but_far_apart_is_still_not_a_number():
    # +100% per call is cost 1/2 - 1 = 50% lower: both lower, more than 10% apart.
    html = _disagree(call_pct=100.0)
    assert "cost per API call is 50% lower." in html and "Can&rsquo;t tell yet" in html


def test_no_card_says_goes_further_when_the_units_disagree():
    html = _disagree()
    assert "Your limits go further" not in html
    assert "attributed" not in html or "not attributed" in html


def test_agreeing_units_are_neutral_and_say_the_range_is_not_measured():
    s = full()
    s["before_after"] = dict(ok_transformation(), session_weight_pool={"work_unit": "message"})
    s["capacity_gain"] = {"pct": 17, "kind": "before_after", "unit": "message", "window_days": 30, "basis": "your earliest tracked month"}
    html = story({"savings": s, "runway": runway()})
    hero = _seg(html, "st-hero")
    at = hero.index("+17%")
    assert GREEN not in hero[at - 60:at] and "range not measured" in hero[at:at + 200]
    for part in ("st-transform", "st-limits-card"):
        seg = _seg(html, part)
        assert GREEN not in seg and "range not measured" in seg.lower(), part  # it starts the sentence on one card
    assert "Your limits go further" not in limits_card(html)


def test_counted_savings_stay_large_and_colored():
    assert GREEN in _seg(_disagree(), "st-hero")


def test_insufficient_coverage_is_words_with_no_number_in_green():
    """Only one unit has complete coverage: the card says it cannot tell yet,
    keeps the available evidence in words, and shows no amount or color."""
    s = full()
    s["before_after"] = dict(ok_transformation(), transformation_state="insufficient_coverage",
                             reason="insufficient_coverage", monthly_savings_usd=0.0,
                             session_weight_pool={"work_unit": "api_call", "crosscheck": None})
    html = story({"savings": s, "runway": runway()})
    card = html[html.index("st-transform"):]
    card = card[:card.index("</div>")]
    assert "Can&rsquo;t tell yet whether your budget goes further." in card
    assert "Only one way of counting work has complete coverage" in card
    assert GREEN not in card and "$" not in card
