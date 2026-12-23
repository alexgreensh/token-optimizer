"""The since-install headline can stand above its own lines; the page then says by how much and why.

Synthetic payloads only; runs the real savings_story.js in Node.
"""
import copy
import re

import pytest

from test_savings_story_render import base, call, story

GONE = "Some of those session files are gone, so it can't be checked line by line."
AGAIN = 'They are being checked again.'
COST = " comes off the total: what Token Optimizer's own notes and fetching back shortened results cost beyond the estimated savings."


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
        assert text.count('$450.18 more comes from earlier counts. ' + GONE) == 1
        assert 'comes off the total' not in text


@pytest.mark.parametrize('headline', [None, 350.0, 350.99, 351.0, 300.0])
def test_without_a_gap_above_one_dollar_there_is_no_sentence(headline):
    for text in both(payload(headline)):
        assert 'earlier counts' not in text


@pytest.mark.parametrize('state', [{'rechecking': True}, {'remeasuring': True}, {'routing_pending': True}])
def test_a_figure_still_being_checked_does_not_blame_missing_files(state):
    for text in both(payload(**state)):
        assert '$450.18 more comes from earlier counts. ' + AGAIN in text
        assert GONE not in text


def test_a_cost_the_lines_cannot_show_is_named_so_the_lines_add_up():
    # Lines show $310.00 and $0.00. 310.00 - 88.04 + 578.22 = 800.18
    for text in both(payload(estimated=-88.04)):
        assert "$578.22 more comes from earlier counts. " + GONE in text
        assert 'Another $88.04' + COST in text
        assert '-$' not in text


def test_the_sentence_changes_no_number():
    with_gap, without = story(payload()), story(payload(None))
    for amount in ('$310.00', '$40.00'):
        assert with_gap.count(amount) == without.count(amount) > 0


def last_days(estimates):
    s = copy.deepcopy(base())
    s['action_savings'].update(estimated_usd=sum(estimates.values()), estimates_usd=estimates)
    return {'savings': s}


def test_the_last_30_days_name_the_cost_their_lines_cannot_show():
    data = last_days({'hint_followed': 5.0, 'injected_context': -25.0})
    ledger = both(data)[1].split('Since you installed')[0]
    lines = [float(x) for x in re.findall(r'\$(\d+\.\d\d)', ledger)]
    *shown, total, cost = lines
    assert cost == 20.0 and round(sum(shown) - cost, 2) == total > 0
    for text in both(data):
        assert text.count('Another $20.00' + COST) == 1 and '-$' not in text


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
