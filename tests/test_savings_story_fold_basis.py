"""H21/H22: the fold labels modeled repeat reads as modeled, and known token
quantities count even when no price is known, each row once.

Synthetic payloads only; runs the real savings_story.js in Node.
"""
import re

from test_savings_story_render import call, story


def _base(**over):
    s = {'period_days': 30,
         'action_savings': {'logged_usd': 10.0, 'reread_usd': 5.0, 'reread_available': True},
         'token_headline': {'context_removed_tokens': 1000, 'output_not_generated_tokens': 0,
                            'reload_avoided_tokens': 0, 'reread_tokens': 100},
         'counted_period': {'available': True}, 'session_effect': {'available': True}}
    s.update(over)
    return {'savings': s}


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
