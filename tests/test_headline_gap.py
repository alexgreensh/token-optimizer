"""The since-install headline can stand above its own lines; the page then says by how much and why.

Synthetic payloads only; runs the real savings_story.js in Node.
"""
import copy
import re

import pytest

from test_savings_story_render import base, call, story

EARLIER = ' more comes from earlier, less strict counts that the lines above no longer include.'
AGAIN = 'They are being checked again.'
COST = " comes off the total: Token Optimizer's own notes and fetching back shortened results."
NET_COST = " comes off the total: what Token Optimizer's own notes and fetching back shortened results cost beyond the estimated savings."


def payload(headline=800.18, estimated=40.0, rechecking=False, **all_in):
    s = copy.deepcopy(base())
    # 100 logged + 200 re-reads + 10 cache writes + estimates
    s['since_install']['all_in'].update(estimated_usd=estimated, total_usd=310.0 + estimated, **all_in)
    if headline is not None:
        s['overall_headline'] = {'usd': headline, 'since': '2025-11-01', 'rechecking': rechecking}
    return {'savings': s}


def both(data):
    """The hero's fold and the full ledger: the two places that list the lines."""
    return [re.sub(r'<[^>]+>', ' ', call(name, data).replace('&#39;', "'"))
            for name in ('savingsStoryHtml(data)', 'savingsLedgerHtml(data)')]


def test_the_gap_is_named_with_its_amount_at_both_breakdowns():
    for text in both(payload()):
        assert text.count('$450.18' + EARLIER) == 1
        assert 'comes off the total' not in text


@pytest.mark.parametrize('headline', [None, 350.0, 350.99, 351.0, 300.0])
def test_without_a_gap_above_one_dollar_there_is_no_sentence(headline):
    for text in both(payload(headline)):
        assert 'comes from earlier' not in text


@pytest.mark.parametrize('state', [{'rechecking': True}, {'remeasuring': True}, {'routing_pending': True}])
def test_a_figure_still_being_checked_does_not_blame_missing_files(state):
    for text in both(payload(**state)):
        assert '$450.18 more comes from earlier counts. ' + AGAIN in text
        assert EARLIER not in text


def test_a_cost_the_lines_cannot_show_is_named_so_the_lines_add_up():
    # Lines show $310.00 and $0.00. 310.00 - 88.04 + 578.22 = 800.18
    for text in both(payload(estimated=-88.04)):
        assert '$578.22' + EARLIER in text
        assert 'Another $88.04' + NET_COST in text
        assert '-$' not in text


def test_the_sentence_changes_no_number():
    with_gap, without = story(payload()), story(payload(None))
    for amount in ('$310.00', '$40.00'):
        assert with_gap.count(amount) == without.count(amount) > 0


def last_days(estimates):
    s = copy.deepcopy(base())
    s['action_savings'].update(estimated_usd=sum(estimates.values()), estimates_usd=estimates)
    return {'savings': s}


def amounts(block):
    return [float(x.replace(',', '')) for x in re.findall(r'\$([\d,]+\.\d\d)', block)]


def test_the_last_30_days_show_the_saving_and_the_cost_each_in_full():
    data = last_days({'hint_followed': 5.0, 'expand_overhead': -1.0, 'injected_context': -24.0})
    ledger = both(data)[1].split('Since you installed')[0]
    *shown, total, cost = amounts(ledger)
    assert cost == 25.0 and 5.0 in shown
    assert round(sum(shown) - cost, 2) == total > 0
    for text in both(data):
        assert text.count('Another $25.00' + COST) == 1 and '-$' not in text


def test_since_install_shows_the_saving_and_the_cost_each_in_full():
    # Lines 310.00 + 128.00, costs 216.04: 221.96. The headline adds 578.22.
    data = payload(estimated=-88.04, estimates_usd={'resume_lean_verified': 128.0, 'injected_context': -216.04})
    ledger = both(data)[1].split('Since you installed')[1]
    *shown, gap, cost = amounts(ledger)
    assert (shown[-1], gap, cost) == (128.0, 578.22, 216.04)
    assert round(sum(shown) + gap - cost, 2) == 800.18
    for text in both(data):
        assert 'Another $216.04' + COST in text and '$128.00' in text and '-$' not in text


def test_a_page_from_before_the_update_keeps_the_net_wording():
    # Only the net is known: it must not be called the whole cost.
    for text in both(payload(estimated=-88.04)):
        assert 'Another $88.04' + NET_COST in text and COST not in text


def test_the_page_data_carries_the_since_install_entries():
    import ast
    from pathlib import Path
    source = (Path(__file__).resolve().parents[1] / 'skills/token-optimizer/scripts/_measure/savings.py').read_text(encoding='utf-8')
    function = next(n for n in ast.parse(source).body if getattr(n, 'name', '') == '_savings_since_install')
    all_in = next(n.value for n in ast.walk(function) if isinstance(n, ast.Assign) and getattr(n.targets[0], 'id', '') == 'all_in' and isinstance(n.value, ast.Dict))
    assert 'estimates_usd' in [getattr(k, 'value', None) for k in all_in.keys]


def test_since_install_names_the_cost_without_a_headline_too():
    data = payload(None, estimated=-88.04, estimates_usd={'resume_lean_verified': 128.0, 'injected_context': -216.04})
    *shown, total, cost = amounts(both(data)[1].split('Since you installed')[1])
    assert cost == 216.04 and round(sum(shown) - cost, 2) == total == 221.96


def test_without_a_cost_the_last_30_days_say_nothing_about_one():
    for text in both(last_days({'hint_followed': 5.0})):
        assert COST not in text


def test_a_share_is_never_below_zero():
    data = {'savings': copy.deepcopy(base())}
    data['savings']['session_effect']['per_session'] = {
        'by_place': {'local': {'sessions': 885, 'net_median': -0.001, 'net_p75': -0.0008}}}
    data['savings']['session_effect'].setdefault('fleet', {})['cost_share_net'] = -0.0011
    text = both(data)[0]
    assert 'typical 0%, top quarter 0% or more' in text
    assert 'where Token Optimizer ran: 0%.' in text
    assert not re.search(r'-\d[\d.]*%', text)
