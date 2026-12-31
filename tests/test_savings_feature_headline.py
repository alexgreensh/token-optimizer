"""Exercise the Savings page with the same signed inputs as its period headline."""
import re
from decimal import Decimal

import pytest

from test_savings_story_render import effect, render_savings


def render(estimates, *, logged=20, story=True):
    savings = {
        "period_days": 30,
        "overall_headline": {"usd": 250},
        "action_savings": {
            "logged_usd": logged,
            "estimated_usd": sum(estimates.values()),
            "estimates_usd": estimates,
            "reread_usd": 4,
            "routing_usd": 3,
            "total_usd": logged + sum(estimates.values()) + 4,
        },
        "autocompact_window_estimated": {"events": 14, "cost_saved_usd": 120},
        "by_category": {"tool_schema_deferral": {"label": "Tools loaded on demand", "cost_saved_usd": 8}},
        "lever_savings": {
            "keepwarm": {"status": "ok", "cost_saved_usd": 85},
            "cache_write_policy": {"status": "ok", "cost_saved_usd": 86},
            "shared_prefix": {"status": "ok", "cost_saved_usd": 87},
            "attachment_waste_estimated": {"status": "ok", "cost_saved_usd": 88},
            "postcompact_restore": {"status": "ok", "cost_saved_usd": 89},
            "carry_result_shrink": {"status": "ok", "cost_saved_usd": 91},
        },
    }
    if story:
        savings["session_effect"] = effect()
    page = render_savings(savings)
    card = page.split('data-card="lever-savings"', 1)[1].split("<details", 1)[0]
    amounts = re.findall(r'class="st-v">\$([\d,.]+)', card)
    headline = re.search(r'st-mega--usd st-tip" aria-describedby="st-tip-total">\$([\d,]+)</', page)
    if not story:
        headline = list(re.finditer(r'st-mega--usd">\$([\d,]+)</', page))[-1]
    return card, [Decimal(amount.replace(",", "")) for amount in amounts], Decimal(headline[1].replace(",", ""))


def test_earlier_compaction_leads_and_each_booked_amount_appears_once():
    card, amounts, _ = render({
        "autocompact_window_estimated": 120,
        "keepwarm_estimated": 2,
        "cache_ttl_policy_estimated": 6,
        "cache_break_avoided_estimated": 1,
        "shared_prefix_estimated": 5,
        "attachment_waste_estimated": 7,
        "cold_guard_estimated": 0,
    })
    assert amounts == [120, 8, 7, 6, 5, 4, 3, 2, 1]
    assert re.search(r'Earlier auto-compact.*14 events.*\$120\.00.*\[estimated\]', card)
    assert "Cold-session guard" not in card


@pytest.mark.parametrize("story", [True, False])
def test_rows_plus_remainder_match_the_headline_with_own_costs(story):
    card, amounts, headline = render({
        "autocompact_window_estimated": 120, "injected_context": -7,
        "keepwarm_estimated": -2, "expand_overhead": -1,
    }, story=story)
    remainder = Decimal(re.search(r'Other savings \$([\d.]+)', card)[1])
    assert sum(amounts) + remainder == headline == 137
    assert "The total is after what Token Optimizer itself uses." in card
    assert "Keep-warm" not in card
    assert "-$" not in card


def test_when_deductions_exceed_unlisted_savings_no_deduction_amount_appears():
    card, amounts, headline = render({
        "autocompact_window_estimated": 120, "injected_context": -17,
    }, logged=8)
    assert sum(amounts) == 135 and headline == 118
    assert "The total is after what Token Optimizer itself uses." in card
    assert "Other savings" not in card and "$17" not in card and "-$" not in card


def _story(by_category, levers):
    total = sum(row["cost_saved_usd"] for row in by_category.values())
    page = render_savings({
        "period_days": 30, "overall_headline": {"usd": total}, "session_effect": effect(),
        "action_savings": {"logged_usd": total, "estimated_usd": 0, "estimates_usd": {}, "routing_usd": 0, "total_usd": total},
        "by_category": by_category, "lever_savings": levers,
    })
    return page.split('data-card="lever-savings"', 1)[1]


def test_setup_trims_keep_their_name_and_their_own_event_count():
    card = _story({"structural_savings": {"label": "Structural (cumulative)", "events": 9000, "cost_saved_usd": 50}},
                  {"unused_setup": {"status": "ok", "tier": "measured", "events": 21, "cost_saved_usd": 50.001}})
    assert re.search(r"Unused-setup trims.*21 events.*\$50\.00.*\[measured\]", card)
    assert "Structural" not in card and "9,000" not in card


def test_rows_under_a_dollar_share_one_fold_that_states_their_sum():
    rows = {"big": 20, "a": .9, "b": .5, "c": .25}
    card = _story({key: {"label": key, "cost_saved_usd": usd} for key, usd in rows.items()}, {})
    before, inside = card.split("<details", 1)
    assert "3 smaller savings, $1.65 together" in inside
    assert "$20.00" in before and "$0.90" not in before
