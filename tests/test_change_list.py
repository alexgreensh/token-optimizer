"""`measure.py next` printed list: existing values only, sorted, each dollar counted once."""
import contextlib
import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skills/token-optimizer/scripts'))
from _measure import apply_safe, change_list, cold_guard, next_actions  # noqa: E402

NOW = 1_800_000_000


def facade(tmp_path, record=None):
    return SimpleNamespace(SNAPSHOT_DIR=tmp_path, _recs_read_record=lambda: record)


def item(kind, value, name='x'):
    return {'id': kind + ':' + name, 'kind': kind, 'label': kind, 'net_usd_month': value}


def report(items=(), **values):
    total = sum(i['net_usd_month'] or 0 for i in items)
    rows = {'skill_list': 'firm', 'cold_fresh': 'upper', 'writes': 'upper',
            'stale_reads': 'upper', 'routing': 'upper'}
    return {'schema': 1, 'as_of': '2026-12-01T09:00:00+00:00', 'items': list(items),
            'candidates': [('apply_safe', 'Apply', values.pop('apply_safe', total), 'firm', '', 'go')]
            + [(k, k, values.get(k), bound, '', 'do it') for k, bound in rows.items()],
            'overlap': [], 'has_plan_items': bool(items)}


def ids(result):
    return [line['id'] for line in result['lines']]


def test_sorted_by_value_whatever_the_bound(tmp_path):
    result = change_list.build(facade(tmp_path), report(skill_list=12, writes=30, stale_reads=20), NOW)
    assert ids(result) == ['writes', 'stale_reads', 'skill_list']
    # No overlap between these three: 30 + 20 + 12 = 62.
    assert result['total_usd_month'] == 62
    assert result['total_is_upper'] is True


def test_total_never_adds_two_overlapping_lines(tmp_path):
    result = change_list.build(facade(tmp_path), report(
        [item('unused_skill', 4, 'a'), item('unused_skill', 3, 'b'), item('unused_mcp', 5), item('autocompact_window', 10)],
        skill_list=6, cold_fresh=11, writes=8, stale_reads=2, routing=9), NOW)
    # Pools: skills 4+3=7, mcp 5, window 10, skill_list 6, cold 11, writes 8, stale 2, routing 9.
    # Carried context: skills+mcp = 12 beats cold 11, window 10 and skill_list+mcp = 11.
    # Routing: writes+stale = 10 beats routing 9.  12 + 10 = 22 (a plain sum would say 58).
    assert result['total_usd_month'] == 22
    by_id = {line['id']: line for line in result['lines']}
    kept = {i for i, line in by_id.items() if line['in_total']}
    assert kept == {'unused_skill:a', 'unused_skill:b', 'unused_mcp:x', 'writes', 'stale_reads'}
    assert by_id['routing']['overlaps'] == [by_id['writes']['n'], by_id['stale_reads']['n']]
    for a in kept:
        for b in kept:
            assert frozenset((by_id[a]['pool'], by_id[b]['pool'])) not in change_list.OVERLAPS


@pytest.mark.parametrize('items,total', [((), 40), ([item('unused_skill', 4)], 40)])
def test_plan_without_matching_items_is_one_line(tmp_path, items, total):
    result = change_list.build(facade(tmp_path), report(items, apply_safe=total, cold_fresh=30), NOW)
    assert ids(result) == ['apply_safe', 'cold_fresh']
    # Without item evidence the plan total may add overlapping changes: shown, never counted.
    assert [line['in_total'] for line in result['lines']] == [False, True]
    assert result['total_usd_month'] == 30


def test_reports_written_before_items_were_stored(tmp_path):
    old = report(apply_safe=40)
    del old['items']
    assert ids(change_list.build(facade(tmp_path), old, NOW)) == ['apply_safe']


def test_unpriced_is_listed_last_and_adds_nothing(tmp_path):
    result = change_list.build(facade(tmp_path), report([item('cold_guard', None), item('unused_skill', 4)]), NOW)
    assert ids(result) == ['unused_skill:x', 'cold_guard:x']
    assert result['total_usd_month'] == 4
    assert 'not priced' in '\n'.join(change_list.render(result))


def test_declined_and_routing_off_are_absent(tmp_path, monkeypatch):
    (tmp_path / 'next_declined.json').write_text(json.dumps({'writes': '2026-12-01', 'apply_safe': '2026-12-01'}))
    monkeypatch.setenv('TOKEN_OPTIMIZER_ROUTING', '0')
    result = change_list.build(facade(tmp_path), report([item('unused_skill', 4)], writes=8, routing=9, stale_reads=2), NOW)
    assert ids(result) == ['stale_reads']


@pytest.mark.parametrize('value', [0, -3, float('nan'), None, 'x'])
def test_non_positive_or_unknown_values_are_never_shown(tmp_path, value):
    assert change_list.build(facade(tmp_path), report(writes=value), NOW)['lines'] == []


def record(**over):
    out = {'schema': 1, 'complete': True, 'window_days': 30, 'measured_ts': NOW - 3600, 'items': [
        {'id': 'compact_window', 'state': 'recommend', 'command': '/autocompact 300000', 'numbers': {'net_usd': 10}},
        {'id': 'subagent_cache', 'state': 'recommend', 'direction': 'on', 'command': 'enable', 'numbers': {'measure': 6}}]}
    out.update(over)
    return out


def test_usage_record_lines_and_plan_precedence(tmp_path):
    result = change_list.build(facade(tmp_path, record()), report(), NOW)
    assert ids(result) == ['compact_window', 'subagent_cache']
    assert result['total_usd_month'] == 16  # separate pools: 10 + 6
    # The plan's own window item is the same change, so the record's copy is dropped.
    result = change_list.build(facade(tmp_path, record()), report([item('autocompact_window', 9)]), NOW)
    assert ids(result) == ['autocompact_window:x', 'subagent_cache']


def test_turning_a_costly_setting_off_is_worth_what_it_costs(tmp_path):
    off = record(items=[{'id': 'subagent_cache', 'state': 'recommend', 'direction': 'off',
                         'command': 'disable', 'numbers': {'measure': -7}}])
    line = change_list.build(facade(tmp_path, off), report(), NOW)['lines'][0]
    assert (line['usd_month'], line['label']) == (7, 'Turn off the 1-hour subagent cache')


@pytest.mark.parametrize('over', [{'complete': False}, {'window_days': 7}, {'measured_ts': None},
                                  {'measured_ts': NOW - 8 * 86400}, {'measured_ts': NOW + 60}])
def test_partial_old_or_other_window_records_are_ignored(tmp_path, over):
    assert change_list.build(facade(tmp_path, record(**over)), report(), NOW)['lines'] == []


def test_one_line_each_and_every_amount_labeled_estimate(tmp_path):
    result = change_list.build(facade(tmp_path), report([item('unused_skill', 4)], skill_list=3, writes=8), NOW)
    out = change_list.render(result)
    rows = [row for row in out if '$' in row]
    assert len(rows) == 4 and all('est. ' in row for row in rows)  # 3 lines + total
    assert any('same dollars as #2' in row for row in rows)  # skill list (3) under the archive (4)
    # 8 + 4; the skill list's 3 repeats the archive's dollars.
    assert out[-1] == 'Counting each dollar once: est. up to $12/mo from 2 of 3 lines.'


@pytest.mark.parametrize('complete', [True, False])
def test_main_reads_the_stored_report_and_changes_nothing(tmp_path, complete):
    f = facade(tmp_path)
    if complete:
        (tmp_path / next_actions.REPORT_NAME).write_text(json.dumps(report(writes=8)))
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    out = io.StringIO()
    with patch.object(apply_safe, 'build_plan', side_effect=AssertionError('built a plan')), \
         patch.object(cold_guard, 'pool', side_effect=AssertionError('read the pool')), \
         patch.object(next_actions, '_cached_summary', return_value=({}, None)), \
         patch.object(next_actions, '_start_refresh'), contextlib.redirect_stdout(out):
        assert next_actions.main(f, []) == 0
        assert next_actions.main(f, ['--bogus']) == 2
    assert ('est. up to $8.00' in out.getvalue()) is complete
    assert ('being prepared' in out.getvalue()) is not complete
    assert before == {p.name: p.read_bytes() for p in tmp_path.iterdir()}


def test_refresh_stores_the_plan_items(tmp_path):
    f = facade(tmp_path)
    f._get_merged_savings = lambda days: {'period_days': 30, 'skill_listing_budget': {}}
    plan = {'items': [item('unused_skill', 4)], 'total_net_usd_month': 4}
    with patch.object(apply_safe, 'build_plan', return_value=plan), patch.object(cold_guard, 'pool', return_value={}):
        assert next_actions._refresh(f) == 0
    stored = json.loads((tmp_path / next_actions.REPORT_NAME).read_text())
    assert ids(change_list.build(f, stored, NOW)) == ['unused_skill:x']


def test_next_lists_record_only_changes_instead_of_nothing_to_do(tmp_path, capsys):
    record = {'complete': True, 'window_days': 30, 'measured_ts': NOW, 'items': [
        {'id': 'subagent_cache', 'state': 'recommend', 'direction': 'on', 'numbers': {'measure': 12.0}}]}
    f = facade(tmp_path, record)
    with patch.object(next_actions, '_foreground_report', return_value=(report(), True)), \
            patch.object(next_actions, '_refresh_quietly'), patch.object(change_list.time, 'time', return_value=NOW):
        assert next_actions.main(f, []) == 0
        assert 'est. $12  Turn on the 1-hour subagent cache' in capsys.readouterr().out
        f._recs_read_record = lambda: None
        assert next_actions.main(f, []) == 0
        assert 'Nothing to do right now' in capsys.readouterr().out


@pytest.mark.parametrize('items', [
    [item('new_safe_kind', 25.0)],
    [item('unused_skill', 10.0), item('new_safe_kind', 15.0)],
    [item('unused_skill', 25.0), item('new_safe_kind', None)],
    [dict(item('unused_skill', 25.0), kind=None)],
    [dict(item('unused_skill', 25.0), kind=['unused_skill'])],
    [dict(item('unused_skill', 25.0), kind={'a': 1})],
    [dict(item('unused_skill', 25.0), label=['x'])],
])
def test_unknown_plan_kind_keeps_the_whole_plan_as_one_line(tmp_path, items):
    # Every case sums to 25 (25; 10 + 15; 25 + unpriced; 25 for the rest): the amount stays visible,
    # but a total the items cannot back is left out of the combined figure.
    result = change_list.build(facade(tmp_path), report(items, apply_safe=25.0), NOW)
    assert [(line['id'], line['usd_month']) for line in result['lines']] == [('apply_safe', 25.0)]
    assert result['total_usd_month'] == 0
    assert result['lines'][0]['in_total'] is False
    assert change_list.render(result)[-1].endswith('(not in the total)')


def test_older_cached_report_never_counts_an_opaque_plan_sum(tmp_path):
    # An older schema-1 report: an $8 window change and a $5 skill trim stored only as one $13 total.
    old = report(apply_safe=13.0, writes=2.0)
    del old['items']
    old['has_plan_items'] = True
    (tmp_path / next_actions.REPORT_NAME).write_text(json.dumps(old))
    f = facade(tmp_path)
    with patch.object(next_actions, '_cached_summary', return_value=({}, None)):
        rebuilt, complete = next_actions._foreground_report(f)
    assert complete is False and rebuilt['items'] == []
    result = change_list.build(f, old, NOW)
    assert result['total_usd_month'] == 2.0
    assert {line['id']: line['in_total'] for line in result['lines']} == {'apply_safe': False, 'writes': True}


def test_cached_plan_without_items_is_not_used(tmp_path):
    stamp = next_actions._now()
    path = tmp_path / next_actions.PLAN_NAME
    path.write_text(json.dumps({'computed_at': stamp.isoformat(), 'plan': {'total_net_usd_month': 13.0}}))
    assert next_actions._cached_plan(path, stamp) == (None, None)
    path.write_text(json.dumps({'computed_at': stamp.isoformat(),
                                'plan': {'items': [item('unused_skill', 5)], 'total_net_usd_month': 5}}))
    assert next_actions._cached_plan(path, stamp)[0]['items'] == [item('unused_skill', 5)]


@pytest.mark.parametrize('kind', [['unused_skill'], {'a': 1}, 7])
def test_malformed_cached_kind_drops_only_that_item(tmp_path, kind):
    plan = {'items': [dict(item('unused_skill', 5, 'bad'), kind=kind), item('unused_mcp', 4)],
            'total_net_usd_month': 9}
    rebuilt = next_actions._report({}, None, plan, {})
    assert [i['id'] for i in rebuilt['items']] == ['unused_mcp:x']
    # The remaining item no longer backs the plan total, so the plan is shown but not counted.
    result = change_list.build(facade(tmp_path), rebuilt, NOW)
    assert ids(result) == ['apply_safe'] and result['total_usd_month'] == 0


def test_malformed_cached_kind_keeps_the_foreground_view(tmp_path):
    stamp = next_actions._now()
    (tmp_path / next_actions.PLAN_NAME).write_text(json.dumps({'computed_at': stamp.isoformat(), 'plan': {
        'items': [dict(item('unused_skill', 5), kind=['unused_skill']), item('unused_mcp', 4)],
        'total_net_usd_month': 4}}))
    with patch.object(next_actions, '_cached_summary', return_value=({}, None)):
        rebuilt, complete = next_actions._foreground_report(facade(tmp_path))
    assert complete is False and [i['id'] for i in rebuilt['items']] == ['unused_mcp:x']
    assert ids(change_list.build(facade(tmp_path), rebuilt, NOW)) == ['unused_mcp:x']


@pytest.mark.parametrize('items', [7, 'text', {'a': 1}])
def test_unreadable_plan_items_keep_the_plan_as_one_line(tmp_path, items):
    result = change_list.build(facade(tmp_path), dict(report(apply_safe=25.0), items=items), NOW)
    assert [(line['id'], line['usd_month']) for line in result['lines']] == [('apply_safe', 25.0)]


def test_plan_whose_items_all_filter_out_still_lists_the_plan(tmp_path):
    result = change_list.build(facade(tmp_path), report([item('unused_skill', 0.0)], apply_safe=0.0), NOW)
    assert [(line['id'], line['usd_month']) for line in result['lines']] == [('apply_safe', None)]
    assert result['total_usd_month'] == 0


@pytest.mark.parametrize('items', ['missing', None, 7, 'text', {'a': 1}])
def test_malformed_usage_record_items_do_not_hide_the_list(tmp_path, items):
    record = {'complete': True, 'window_days': 30, 'measured_ts': NOW, 'items': items}
    if items == 'missing':
        del record['items']
    result = change_list.build(facade(tmp_path, record), report(skill_list=12), NOW)
    assert ids(result) == ['skill_list'] and result['total_usd_month'] == 12


def test_malformed_usage_record_numbers_do_not_hide_the_list(tmp_path):
    record = {'complete': True, 'window_days': 30, 'measured_ts': NOW, 'items': [
        {'id': 'subagent_cache', 'state': 'recommend', 'direction': 'on', 'numbers': [1]}]}
    assert ids(change_list.build(facade(tmp_path, record), report(skill_list=12), NOW)) == ['skill_list']
