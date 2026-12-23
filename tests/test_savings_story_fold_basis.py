"""H21/H22: the fold labels modeled repeat reads as modeled, and known token
quantities count even when no price is known, each row once.

Synthetic payloads only; runs the real savings_story.js in Node.
"""
import re

from test_savings_story_render import base, call, story


def _base(**over):
    s = {'period_days': 30,
         'action_savings': {'logged_usd': 10.0, 'reread_usd': 5.0, 'reread_available': True},
         'token_headline': {'context_removed_tokens': 1000, 'output_not_generated_tokens': 0,
                            'reload_avoided_tokens': 0, 'reread_tokens': 100},
         'counted_period': {'available': True}, 'session_effect': {'available': True}}
    s.update(over)
    return {'savings': s}


def test_totals_say_so_far_while_our_own_cost_is_being_counted():
    s = base()
    s['overall_headline'] = {'usd': 74.55, 'since': '2025-11-01'}
    html = story({'runtime': 'claude', 'savings': s})
    assert ', so far' not in html and 'st-progress' not in html
    s['action_savings'].update(costs_pending=True, costs_pending_sessions=12)
    s['since_install']['all_in'].update(remeasuring=True, costs_pending=True, remeasuring_sessions=12)
    html = story({'runtime': 'claude', 'savings': s})
    assert html.count(', so far') == 3  # since install, 30 days, tokens
    assert 'Still counting what Token Optimizer itself added to your sessions (12 sessions left)' in html
    assert 'These totals can still go up or down.' in html and 'after an upgrade' not in html


def _fold(html):
    return html[html.index('How this is calculated'):]


def test_h21_modeled_rereads_are_not_in_the_measured_subtotal():
    html = _fold(story(_base()))
    assert 'Measured, counted event by event, $10.00' in html
    assert 'Measured, counted event by event, $15.00' not in html
    assert re.search(r'Modeled[^<]*, \$5\.00', html)
    # The full itemized amount stays.
    assert '$15.00' in html


def test_h21_ledger_row_says_modeled():
    html = call('savingsLedgerHtml(data)', _base())
    assert 'Re-reads avoided (modeled)' in html
    assert 'Re-reads avoided (measured)' not in html
    assert '$15.00' in html


def test_h22_unpriced_removed_tokens_still_count():
    d = _base(action_savings={'logged_usd': 0, 'reread_usd': 0.5, 'reread_available': True})
    assert call('String(savingsStoryBands(data).totalTok)', d) == '1100'


def test_h22_all_unpriced_still_shows_tokens():
    d = _base(action_savings={'logged_usd': 0, 'reread_usd': 0, 'reread_available': True})
    assert call('String(savingsStoryBands(data).totalTok)', d) == '1100'
    html = story(d)
    assert 'tokens kept out of context in 30 days' in html


def test_h22_each_token_counted_once_priced_or_not():
    priced = call('String(savingsStoryBands(data).totalTok)', _base())
    unpriced = call('String(savingsStoryBands(data).totalTok)',
                    _base(action_savings={'logged_usd': 0, 'reread_usd': 0, 'reread_available': True}))
    assert priced == unpriced == '1100'
    # Setup-cleanup tokens move out of "Context removed" once, priced or not.
    sd = {'method': 'trim_ledger', 'cost_saved_usd': 0, 'tokens_saved': 300, 'trims': []}
    d = _base(structural_detail=sd, action_savings={'logged_usd': 0, 'reread_usd': 0, 'reread_available': True})
    assert call('String(savingsStoryBands(data).totalTok)', d) == '1100'


def test_h22_fold_discloses_unpriced_and_modeled_tokens():
    d = _base(action_savings={'logged_usd': 0, 'reread_usd': 0.5, 'reread_available': True})
    html = _fold(story(d))
    assert 'have no price yet' in html
    assert 'modeled re-reads' in html
