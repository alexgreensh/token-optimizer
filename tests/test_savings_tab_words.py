"""Savings tab and CLI wording: singulars, separators, named days, named quantities. Invented data."""
import copy
import re
import sqlite3

import pytest

import test_savings_story_render as tr  # adds the scripts dir to sys.path
from _measure import counted_closes as closes
from test_savings_card_young_install import measure  # noqa: F401

# Every counted noun: a lone 1 in front of any of them in the plural is the bug.
PLURAL = re.compile(r'(?<![\d.,$])1 (?:of your )?(?:events|actions|calls|outputs|sessions|days|tokens|dispatches|'
                    r'restores|compactions|fresh starts|nudges|calibrated nudges|hints used|credits|debits|'
                    r'removals|full-file Writes|of your Writes|unused skills|loops|served sessions|times)\b')


def text(html):
    return re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', ' ', html).replace('&rsquo;', "'"))


def ones():
    """A payload whose every count is 1, with each optional row present."""
    s = tr.full()
    s['period_days'] = 1
    s['session_effect']['per_session']['by_place']['local']['sessions'] = 1
    s['session_effect']['coverage'] = {'sessions': 1, 'ran_sessions': 1,
                                       'classes': {'ledger': {'sessions': 1, 'traffic_share': 1}}}
    s['structural_detail']['trims'][0].update(tokens_per_call=1, requests=1)
    s['since_install']['days'] = 1
    s['by_category'] = {k: {'events': 1, 'tokens_saved': 5000, 'cost_saved_usd': 2.0} for k in
                        ('bash_compress_git', 'builtin_grep', 'builtin_glob', 'tool_archive', 'mod_clean')}
    s['mod_compaction_actions'] = {'events': 1, 'unpriced_events': 1}
    s['mod_fresh_estimated'] = {'events': 1, 'cost_saved_usd': 2.0}
    s['progressive_disclosure'] = {'full_bash_fetches': 1, 'full_bash_tokens': 1}
    for key, count in (('behavioral_estimate', 'loop_events'), ('uncaptured_runtime', 'subagent_dispatches'),
                       ('checkpoint_restore_estimated', 'events'), ('autocompact_window_estimated', 'events'),
                       ('cold_guard_estimated', 'events'), ('verbosity_steer', 'events'), ('hint_followed', 'events'),
                       ('verbosity_output_estimated', 'events'), ('handover_rerun', 'restored_sessions')):
        s[key] = {count: 1, 'cost_saved_usd': 2.0}
    s['stale_reads_reclaimable'] = {'cost_usd': 2.0, 'tokens': 1, 'sessions': 1}
    s['cache_drop'] = {'drop_sessions': 1, 'tokens': 9000, 'cost_usd': 2.0}
    return s


def test_the_check_sees_the_bug():
    assert PLURAL.search('x (1 events)') and not PLURAL.search('11 events, 1 event, 2.1 calls, $1 events')


def test_no_story_row_says_one_plural():
    html = tr.story({'savings': ones()})
    found = PLURAL.findall(text(html)) and [m.group(0) for m in PLURAL.finditer(text(html))]
    assert not found, found
    assert '(1 event, $2.00)' in html and '1 action.' in html and 'across 1 call,' in html
    assert '1 action is not yet priced' in html and '1 session' in html and 'last 1 day' in html


@pytest.mark.parametrize('story_on', [True, False])
def test_no_tab_row_says_one_plural(story_on):
    s = ones()
    if not story_on:
        s.pop('session_effect')
    out = text(tr.render_savings(s))
    found = [m.group(0) for m in PLURAL.finditer(out)]
    assert not found, found


def test_coverage_fold_singular():
    out = tr.call('savingsCoverageFold(data)', {'savings': ones()})
    assert ': 1 session, ' in out


def test_many_stays_plural():
    s = ones()
    s['by_category']['builtin_grep']['events'] = 1200
    html = tr.story({'savings': s})
    assert 'across 1,200 calls,' in html and '(1,200 events, ' in html


@pytest.mark.parametrize('story_on', [True, False])
def test_negative_tokens_have_separators(story_on):
    s = ones()
    s['by_category'] = {'bash_archive_reexpand': {'events': 3, 'tokens_saved': -235734, 'cost_saved_usd': -1.0}}
    if not story_on:
        s.pop('session_effect')
    out = tr.render_savings(s)
    assert '235734' not in out
    if story_on:
        assert '-235,734 tokens' in out


def test_positive_token_rounding_is_unchanged():
    # 999 -> 999, 1,500 -> 2K, 1.25M -> 1.3M (toFixed), 2.5B -> 2.50B, as before.
    got = tr.call("[999,1500,3867802,2.5e9].map(savingsStoryFmt().tok).join(' ')", {})
    assert got == '999 2K 3.9M 2.50B'


def test_open_fold_names_the_card_it_sits_in():
    s = tr.full()
    s['overall_headline'] = {'usd': 100, 'since': '2025-11-01', 'last_correction': None, 'display': {'long': 'x'}}
    for overall, name in ((True, 'beyond Could save.'), (False, 'beyond Still on the table.')):
        p = copy.deepcopy(s)
        if not overall:
            p.pop('overall_headline')
        p['stale_reads_reclaimable'] = {'cost_usd': 2.0, 'tokens': 5000, 'sessions': 2}
        out = tr.story({'savings': dict(p, model_routing=tr.routed()['model_routing'])})
        html = tr.call("savingsOnTableHtml(data, {parts: ['a change']})",
                       {'savings': dict(p, model_routing=tr.routed()['model_routing'])})
        assert out and name in html, name
        assert ('Still on the table' in html) is (not overall)


def test_bash_rows_say_what_they_count():
    s = tr.full()
    s['by_category'] = {'bash_compress_git': {'events': 4, 'tokens_saved': 3910000, 'cost_saved_usd': 9.0},
                        'codex_command_compress': {'events': 4, 'tokens_saved': 2000000, 'cost_saved_usd': 5.0},
                        'bash_archive_reexpand': {'events': 2, 'tokens_saved': -4000, 'cost_saved_usd': 0},
                        'delta_read': {'events': 2, 'tokens_saved': 5000, 'cost_saved_usd': 1.0}}
    s['category_labels'] = {}
    html = tr.story({'savings': s})
    said = 'command output removed, before repeat-reads'
    assert re.search(r'bash_compress_git[^<]*, ' + said + r': 3\.9M tokens', html)
    assert re.search(r'codex_command_compress[^<]*, ' + said + r': 2\.0M tokens', html)
    # Not removed command output: output put back, and file reads.
    assert 'bash_archive_reexpand, ' not in html and 'delta_read, ' not in html
    s.pop('session_effect')
    legacy = tr.render_savings(s)
    assert 'bash_compress_git, ' + said + ': <strong>' in legacy


@pytest.fixture
def ledger():
    conn = sqlite3.connect(':memory:')
    closes._create_counted(conn)
    conn.execute("CREATE TABLE IF NOT EXISTS token_optimizer_meta (key TEXT PRIMARY KEY, value TEXT)")
    return conn


DEBIT = ('net_debit', 'Recorded costs exceeded the savings for this day.')


def test_correction_names_the_corrected_day_not_the_day_it_was_applied(ledger):
    closes._write_correction(ledger, 'counted', '2026-11-03', '2026-11-19T08:00:00+00:00', 0, -4, DEBIT)
    last = closes.total(ledger)['last_correction']
    assert last['reason'] == 'Recorded costs exceeded the savings for Nov 3, 2026.'
    assert last['date'] == '2026-11-19' and last['delta_usd'] == -4
    from datetime import date
    assert closes.corrections(ledger, date(2026, 11, 20))[0]['reason'].endswith('for Nov 3, 2026.')


def test_correction_of_several_days_or_no_day_does_not_say_this_day(ledger):
    for day in ('2026-11-03', '2026-11-04'):
        closes._write_correction(ledger, 'counted', day, '2026-11-19T08:00:00+00:00', 0, -4, DEBIT)
    last = closes.total(ledger)['last_correction']
    assert last['reason'] == 'Recorded costs exceeded the savings.' and last['delta_usd'] == -8
    ledger.execute('DELETE FROM counted_corrections')
    closes._write_correction(ledger, 'counted', '', '2026-11-19T08:00:00+00:00', 0, -4,
                             ('recount', closes._RECOUNT))
    assert closes.total(ledger)['last_correction']['reason'] == 'A recount could not reproduce the earlier figure.'


def test_saved_payload_without_a_day_does_not_say_this_day():
    change = {'date': '2026-11-19', 'delta_usd': -4, 'reason': DEBIT[1]}
    s = tr.full()
    s['overall_headline'] = {'usd': 100, 'since': '2025-11-01', 'last_correction': change, 'display': {'long': 'x'}}
    s['counted_headline'] = {'usd': 90, 'since': '2025-11-01', 'last_correction': change}
    html = tr.story({'savings': s})
    assert 'this day' not in html and 'Recorded costs exceeded the savings (Nov 19, -$4.00).' in html
    assert 'Recorded costs exceeded the savings.</p>' in html


def test_cli_lines_have_singulars_and_separators(measure, monkeypatch, capsys):
    import json
    from _measure import cold_guard
    summary = {
        "period_days": 1, "total_cost_usd": 10.0, "total_events": 1, "by_category": {}, "daily_avg_usd": 0.33,
        "behavioral_estimate": {"cost_saved_usd": 2.0, "loop_events": 1, "prevented_iterations": 2},
        "uncaptured_runtime": {"cost_saved_usd": 2.0, "subagent_dispatches": 1},
        "checkpoint_restore_estimated": {"cost_saved_usd": 2.0, "events": 1},
        "hint_followed": {"cost_saved_usd": 2.0, "events": 1},
        "stale_reads_reclaimable": {"cost_usd": 2.0, "tokens": 5000, "sessions": 1},
        "output_waste": {"cost_saved_usd": 2.0, "avoidable_writes": 1, "writes": 1},
        "structural_potential": {"cost_saved_usd": 2.0, "unused_skills": 1, "recoverable_tokens": 5000},
        "progressive_disclosure": {"archived": 1234, "reexpanded": 1, "net_collapsed_tokens": 5000},
        "cache_drop": {"drop_sessions": 1, "est_drops": 1, "prefix_tokens": 9000, "cost_saved_usd": 2.0},
        "cold_guard_estimated": {"events": 1, "unpriced_events": 1, "cost_saved_usd": 2.0},
        "counted_period": {"oneshot_premium": {"removal_events": 1, "class_events": 1}},
    }
    monkeypatch.setattr(measure, "_get_merged_savings", lambda **kw: json.loads(json.dumps(summary)))
    monkeypatch.setattr(measure, "_counted_cumulative_summary", lambda **kw: {"available": False})
    monkeypatch.setattr(measure, "_savings_since_install", lambda: {"days": 1})
    monkeypatch.setattr(measure, "_install_date", lambda: None)
    measure.savings_report()
    cold_guard.print_estimate({cold_guard.ESTIMATE_KEY: {'events': 1, 'unpriced_events': 1}}, {}, '{:.2f}'.format, '')
    out = re.sub(r'\s+', ' ', capsys.readouterr().out)
    found = [m.group(0) for m in PLURAL.finditer(out)]
    assert not found, found
    assert '(1 loop caught' in out and '1,234 tool results archived' in out and '(1 fresh start, ' in out
    assert 'across 1 session' in out and '1 of 1 full-file Write could be a targeted Edit.' in out


def test_runway_session_counts_are_singular():
    html = tr.TEMPLATE.read_text(encoding='utf-8')
    body = html[html.index('  function runwayCardHtml('):]
    body = body[:body.index('\n  }\n') + 4]
    helper = re.search(r'function sessionsOf\(v\) \{.*?\}\n', body).group(0)
    assert tr._node(helper + "process.stdout.write([0, 1, 2, 1200].map(sessionsOf).join('|'));", {}) == (
        '0 sessions|1 session|2 sessions|1,200 sessions')
    # every session count in the card goes through it
    assert body.count('sessionsOf(') == 4 and "total_sessions) + ' sessions" not in body
