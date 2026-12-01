"""Every headline card shows the units that disagree with it."""
import sys
from pathlib import Path

ASSETS = Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "assets"
sys.path.insert(0, str(ASSETS.parent / "scripts"))

from test_savings_story_render import full, limits_card, ok_transformation, runway, story


def test_limits_card_falls_back_to_the_itemized_figure():
    s = full()
    s['capacity_gain'] = {'pct': 2, 'kind': 'same_budget', 'window_days': 12}
    card = limits_card(story({'savings': s, 'runway': runway()}))
    assert '+2%' in card and 'more work from the same budget' in card and 'last 12 days' in card
    # The before/after ratio is never shown on this card: there is none.
    assert 'At your earliest month' not in card and 'used now' not in card


def test_other_units_are_visible_with_the_headline():
    s = full()
    s['before_after'] = dict(ok_transformation(), session_weight_pool={'work_unit': 'message'})
    s['capacity_gain'] = {'pct': 9, 'kind': 'before_after', 'window_days': 30, 'basis': 'your earliest tracked month (fallback window)',
                          'itemized_pct': 2, 'other_units': [{'unit': 'api_call', 'capacity_pct': -40}]}
    html = story({'savings': s, 'runway': runway()})
    for part in ('st-hero', 'st-transform', 'st-limits-card'):
        seg = html[html.index(part):]
        seg = seg[:seg.index('How this is calculated')]
        # owner rule 2026-12-01: other units are one sentence at text size, once per card, never a giant number.
        assert seg.count('Counted another way: 40% less work per API call.') == 1, part
        assert '\u221240%' not in seg, part


def test_api_call_row_is_listed_even_when_it_agrees():
    from _measure import pilot_report
    # Headline +10%. Per call +10.2% agrees (2% apart) and is still listed; output tokens +10.4% agrees and is not.
    ba = {"transformation_state": "ok", "actual_monthly_usd": 100.0, "counterfactual_monthly_usd": 110.0,
          "session_weight_pool": {"work_unit": "message", "other_units": [
              {"unit": "api_call", "capacity_pct": 10.2}, {"unit": "output_token", "capacity_pct": 10.4}]}}
    assert pilot_report.unit_disclosure(ba)["other_units"] == [{"unit": "api_call", "capacity_pct": 10}]


def test_weekly_whole_workload_figure_carries_the_api_call_row():
    html = (ASSETS / "dashboard.html").read_text(encoding="utf-8")
    body = html[html.index("function runwayCardHtml("):][:14000]
    assert "savingsOtherUnits(standaloneWeek.other_units)" in body
    assert "savingsOtherUnits(w.full_value.other_units)" in body


def test_no_before_after_surface_credits_token_optimizer():
    s = full()
    s['before_after'] = dict(ok_transformation(), session_weight_pool={'work_unit': 'message'})
    s['capacity_gain'] = {'pct': 9, 'kind': 'before_after', 'window_days': 30, 'unit': 'message', 'itemized_pct': 2}
    html = story({'savings': s, 'runway': runway()})
    for part in ('st-hero', 'st-transform', 'st-limits-card'):
        seg = html[html.index(part):]
        assert 'not attributed to Token Optimizer' in seg[:seg.index('How this is calculated')], part
    for phrase in ('ithout Token Optimizer', 'With Token Optimizer', 'Token Optimizer caused', 'full gap is larger'):
        assert phrase not in html
