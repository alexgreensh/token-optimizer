"""The since-install headline can stand above its own lines; the page then says by how much and why.

Synthetic payloads only; runs the real savings_story.js in Node.
"""
import copy
import json
import re

import pytest

from test_savings_story_render import base, call, story

EARLIER = ' more comes from earlier, less strict counts that the lines above no longer include.'
AGAIN = 'They are being checked again.'
COST = 'Own costs, such as notes and fetching back shortened results '
NET_COST = 'Own costs, such as notes and fetching back shortened results, beyond the estimated savings '


def payload(headline=800.18, estimated=40.0, rechecking=False, **all_in):
    s = copy.deepcopy(base())
    # 100 logged + 200 re-reads + 10 cache writes + estimates
    s['since_install']['all_in'].update(estimated_usd=estimated, total_usd=310.0 + estimated, **all_in)
    if headline is not None:
        s['overall_headline'] = {'usd': headline, 'since': '2025-11-01', 'rechecking': rechecking}
    return {'savings': s}


def both(data):
    """The hero's fold and the full ledger: the two places that list the lines."""
    return [re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', ' ', call(name, data).replace('&#39;', "'")))
            for name in ('savingsStoryHtml(data)', 'savingsLedgerHtml(data)')]


def test_the_gap_is_named_with_its_amount_at_both_breakdowns():
    for text in both(payload()):
        assert text.count('$450.18' + EARLIER) == 1
        assert 'Own costs' not in text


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
        assert NET_COST + '$88.04' in text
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
    *shown, saved, cost, stays = amounts(ledger)
    assert cost == 25.0 and 5.0 in shown and round(sum(shown), 2) == saved
    assert round(saved - cost, 2) == stays > 0
    for text in both(data):
        assert text.count(COST + '$25.00 What stays') == 1 and '-$' not in text


def test_since_install_shows_the_saving_and_the_cost_each_in_full():
    # Lines 310.00 + 128.00, costs 216.04: 221.96. The headline adds 578.22.
    data = payload(estimated=-88.04, estimates_usd={'resume_lean_verified': 128.0, 'injected_context': -216.04})
    ledger = both(data)[1].split('Since you installed')[1]
    *shown, saved, cost, stays, gap = amounts(ledger)
    assert (shown[-1], cost, stays, gap) == (128.0, 216.04, 221.96, 578.22)
    assert round(sum(shown), 2) == saved and round(saved - cost, 2) == stays and round(stays + gap, 2) == 800.18
    for text in both(data):
        assert 'Saved $438.00 ' + COST + '$216.04 What stays $221.96 $578.22' + EARLIER in text and '$128.00' in text and '-$' not in text


def test_a_page_from_before_the_update_keeps_the_net_wording():
    # Only the net is known: it must not be called the whole cost.
    for text in both(payload(estimated=-88.04)):
        assert NET_COST + '$88.04 What stays $221.96' in text and COST + '$' not in text


def test_the_page_data_carries_the_since_install_entries():
    import ast
    from pathlib import Path
    source = (Path(__file__).resolve().parents[1] / 'skills/token-optimizer/scripts/_measure/savings.py').read_text(encoding='utf-8')
    function = next(n for n in ast.parse(source).body if getattr(n, 'name', '') == '_savings_since_install')
    all_in = next(n.value for n in ast.walk(function) if isinstance(n, ast.Assign) and getattr(n.targets[0], 'id', '') == 'all_in' and isinstance(n.value, ast.Dict))
    assert 'estimates_usd' in [getattr(k, 'value', None) for k in all_in.keys]


def test_since_install_names_the_cost_without_a_headline_too():
    data = payload(None, estimated=-88.04, estimates_usd={'resume_lean_verified': 128.0, 'injected_context': -216.04})
    *shown, saved, cost, stays = amounts(both(data)[1].split('Since you installed')[1])
    assert cost == 216.04 and round(sum(shown), 2) == saved and round(saved - cost, 2) == stays == 221.96


def test_without_a_cost_the_last_30_days_say_nothing_about_one():
    for text in both(last_days({'hint_followed': 5.0})):
        assert 'Own costs' not in text and 'What stays' not in text


def test_a_share_is_never_below_zero():
    data = {'savings': copy.deepcopy(base())}
    data['savings']['session_effect']['per_session'] = {
        'by_place': {'local': {'sessions': 885, 'net_median': -0.001, 'net_p75': -0.0008}}}
    data['savings']['session_effect'].setdefault('fleet', {})['cost_share_net'] = -0.0011
    text = both(data)[0]
    assert 'typical 0%, top quarter 0% or more' in text
    assert 'where Token Optimizer ran: 0%.' in text
    assert not re.search(r'-\d[\d.]*%', text)


def figures(html):
    """The three figures of every headline block, in page order, with their labels."""
    head = html.split('<details')[0]
    return [re.findall(r'class="(st-mega(?: [^"]*)?)"[^>]*>(\$[\d,.]+)<.*?class="st-mega__unit">([^<]*)<', block, re.S)
            for block in head.split('class="st-three"')[1:]]


def test_the_30_day_block_shows_saved_costs_and_what_stays_at_one_size():
    (block,) = figures(story(last_days({'hint_followed': 5.0, 'injected_context': -25.0})))
    assert [label for _, _, label in block[:3]] == ['saved', 'own costs', 'stays']
    saved, cost, stays = [float(v[1:].replace(',', '')) for _, v, _ in block[:3]]
    assert cost == 25.0 and round(saved - cost, 2) == stays > 0
    assert all('--card' not in cls for cls, _, _ in block[:3])
    assert figures(story(last_days({'hint_followed': 5.0}))) == []      # no cost: one number, as before


def test_the_correction_is_in_the_fold_and_not_beside_the_headline():
    data = payload()
    data['savings']['overall_headline']['last_correction'] = {'date': '2026-12-23', 'delta_usd': -244.79, 'reason': 'Copies were counted twice.'}
    head, fold = story(data).split('<details', 1)
    assert 'Copies were counted twice (Dec 23, $244.79 lower).' in fold
    assert 'lower' not in head and '244.79' not in head and 'corrected' not in head


def test_costs_are_never_added_back_to_the_since_install_headline():
    # The stored headline has only part of the costs taken off: 800.18 + 216.04 would count the rest twice.
    data = payload(estimated=-88.04, estimates_usd={'resume_lean_verified': 128.0, 'injected_context': -216.04})
    html = story(data)
    assert '1,016.22' not in html and '1,016' not in both(data)[1]
    head = re.sub(r'<[^>]+>', ' ', html.split('<details')[0])
    assert re.search(r'\$800\s+saved since you installed', head) and '216.04' not in head


@pytest.mark.parametrize('routing,word', [(2000.0, 'Mostly'), (50.0, 'Partly')])
def test_the_estimate_for_cheaper_models_is_named_beside_the_number(routing, word):
    data = payload(estimated=-216.04, headline=93.96 + routing, estimates_usd={'injected_context': -216.04})
    ai = data['savings']['since_install']['all_in']
    ai.update(total_usd=93.96 + routing, routing_usd=routing)
    ai['components_usd'] = dict(ai['components_usd'], routing_estimated=routing, routing_measured=0.0)
    head = re.sub(r'<[^>]+>', ' ', story(data).split('<details')[0].split('saved since you installed')[1])
    assert f'{word} an estimate: about ${routing:,.0f} from cheaper models.' in head


@pytest.mark.parametrize('headline,shown', [(3800.0, True), (350.0, False)])
def test_an_estimate_being_counted_again_is_still_named_beside_the_number(headline, shown):
    # The lines are 350.00 without the estimate. A headline equal to them holds none.
    head = story(payload(headline, routing_pending=True)).split('<details')[0]
    assert ('This can include an estimate that is being counted again.' in head) is shown
    assert 'from cheaper models' not in head.split('saved since you installed')[1].split('st-tip-total')[0]
    assert 'being counted again' not in story(payload(headline)).split('<details')[0]


def test_an_estimate_that_was_the_only_saving_is_named_while_it_is_counted_again():
    data = payload(3800.0, estimated=0.0, routing_pending=True)
    ai = data['savings']['since_install']['all_in']
    ai.update(total_usd=0.0, routing_usd=0.0, estimates_usd={})
    ai['components_usd'] = {k: 0.0 for k in ai['components_usd']}
    assert 'This can include an estimate' in story(data).split('<details')[0]


def test_earlier_auto_compact_has_its_own_row_since_install():
    # Made-up amounts: 30.00 from earlier compaction, 10.00 from other estimates.
    entries = {'resume_lean_verified': 10.0, 'autocompact_window_estimated': 30.0, 'injected_context': -25.0}
    fold, ledger = both(payload(None, estimated=15.0, estimates_usd=entries))
    assert fold.count('Earlier auto-compact, estimated: $30.00.') == 1
    since = ledger.split('Since you installed')[1]
    *shown, saved, cost, stays = amounts(since)
    assert since.count('Earlier auto-compact (estimated) $30.00') == 1 and shown[-2:] == [30.0, 10.0]
    assert round(sum(shown), 2) == saved and round(saved - cost, 2) == stays == 325.0
    assert 'Earlier auto-compact' not in ' '.join(both(payload(None)))


LOSS = 'Own costs: earlier auto-compact '


def test_a_loss_from_earlier_auto_compact_comes_off_under_its_own_name():
    # Made-up amounts: 30.00 lost to earlier compaction, 25.00 for notes, 10.00 saved by hints.
    entries = {'hint_followed': 10.0, 'autocompact_window_estimated': -30.0, 'injected_context': -25.0}
    s = last_days(entries)
    since = payload(None, estimated=-45.0, estimates_usd=entries)
    s['savings']['since_install'] = since['savings']['since_install']
    fold, ledger = both(s)
    for text in (fold, ledger):
        assert text.count(COST + '$25.00 ' + LOSS + '$30.00 What stays') == 2 and '-$' not in text
        assert '$55.00 ' + LOSS not in text
    for block in ledger.split('Since you installed'):
        *shown, saved, notes, loss, stays = amounts(block)
        assert block.count('Earlier auto-compact (estimated) $0.00') == 1
        assert (notes, loss) == (25.0, 30.0)
        assert round(sum(shown), 2) == saved and round(saved - notes - loss, 2) == stays
    assert 'Such as notes, fetching back shortened results and earlier auto-compact.' in fold
    assert 'modeled $30.40, estimated $10.00, routing $50.00' in fold


def test_a_loss_without_other_costs_names_no_notes():
    entries = {'hint_followed': 10.0, 'autocompact_window_estimated': -3.0}
    for text in both(payload(None, estimated=7.0, estimates_usd=entries)):
        assert LOSS + '$3.00 What stays $317.00' in text
        assert COST + '$0.00' not in text


def test_earlier_auto_compact_as_the_only_estimate_leaves_no_empty_row():
    saved, cost = 30.01, 215.47
    assert (saved - cost) + cost != saved  # the rounding rest that used to show as a row of its own
    entries = {'autocompact_window_estimated': saved, 'injected_context': -cost}
    fold, ledger = both(payload(None, estimated=saved - cost, estimates_usd=entries))
    since = ledger.split('Since you installed')[1]
    assert 'Estimates $0.00' not in since and 'Estimated: $0.00' not in fold
    assert 'Earlier auto-compact (estimated) $30.01' in since


def test_older_page_data_with_a_net_estimate_below_zero_gets_no_empty_row():
    # No split in the data: -88.04 is only known as a net amount, and the cost line names it.
    fold, ledger = both(payload(None, estimated=-88.04))
    assert 'Estimates $0.00' not in ledger and 'Estimated: $0.00' not in fold
    assert NET_COST + '$88.04' in ledger


def test_how_earlier_auto_compact_is_counted_is_said_in_plain_words():
    from test_savings_story_render import ASSETS, ESC, STORY, _node
    script = (ESC + STORY.read_text() + (ASSETS / 'lever_savings.js').read_text() +
              '\nprocess.stdout.write(savingsStoryHtml(JSON.parse(process.argv[2])));')
    data = last_days({'autocompact_window_estimated': 30.0})
    assert 'because of a smaller window' not in _node(script, data)
    data['savings']['autocompact_window_estimated'] = {'events': 2, 'tokens_saved': 5, 'cost_saved_usd': 30.0}
    assert _node(script, data).count('because of a smaller window') == 1


@pytest.mark.parametrize('saved', [30.0, -30.0])
@pytest.mark.parametrize('rows_from', ['lever_savings.js', 'savings_story.js'])
def test_earlier_auto_compact_counts_dollars_but_no_tokens(rows_from, saved):
    # Its tokens are gross and its dollars net, and the command line and the status line leave the tokens out.
    from _measure.headline import token_headline
    from test_savings_story_render import ASSETS, ESC, STORY, _node
    script = (ESC + STORY.read_text() + ((ASSETS / rows_from).read_text() if rows_from == 'lever_savings.js' else '') +
              '\nvar d = JSON.parse(process.argv[2]), b = savingsStoryBands(d);'
              'process.stdout.write(JSON.stringify([b.totalTok, b.totalUsd, savingsStoryHtml(d)]));')

    def page(entries):
        data = last_days(entries)
        s = data['savings']
        s.update(total_tokens=2_000_000, resume_lean_verified={'tokens_saved': 1_000_000},
                 counted_period={'available': True, 'reread_tokens': 80_000_000},
                 autocompact_window_estimated={'events': 2, 'tokens_saved': 10_600_000_000, 'cost_saved_usd': saved})
        s['token_headline'] = token_headline(s)  # what the command line prints
        return json.loads(_node(script, data)), s['token_headline']['total_tokens']
    (tokens, usd, html), headline = page({'resume_lean_verified': 10.0, 'autocompact_window_estimated': saved})
    (_, usd_without, html_without), _ = page({'resume_lean_verified': 10.0})
    assert tokens == headline == 79_000_000  # 2M + 1M + 80M, minus 4M for our own notes
    assert round(usd - usd_without, 2) == saved
    note = 'Earlier auto-compact is not in this token count.'
    assert html.count(note) == 1 and note not in html_without
