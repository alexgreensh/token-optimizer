"""Typical-session effect, evidence-keyed coverage, fleet share and TO overhead.

Synthetic fixtures only: a tiny trends.db plus hand-written transcripts.
"""
import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / 'skills/token-optimizer/scripts'
sys.path.insert(0, str(SCRIPTS))

from _measure import session_effect as se  # noqa: E402
from _measure.headline import token_headline  # noqa: E402

START, END = '2026-10-01', '2026-10-31T23:59:59'


def _usage(day, fresh=0, cache_read=0, output=0):
    return json.dumps({day: {'opus': {'fresh_input': fresh, 'cache_create': 0,
                                      'cache_read': cache_read, 'output': output}}})


def _line(obj):
    return json.dumps(obj, separators=(',', ':'))


def _assistant(req, day='2026-10-05'):
    return _line({'type': 'assistant', 'requestId': req, 'timestamp': day + 'T10:00:00Z',
                  'message': {'id': 'm' + req, 'content': []}})


def _inject(text, kind='hook_additional_context', day='2026-10-05'):
    return _line({'type': 'attachment', 'timestamp': day + 'T10:00:00Z',
                  'attachment': {'type': kind, 'content': [text], 'hookName': 'UserPromptSubmit'}})


def _db(tmp_path):
    db = sqlite3.connect(str(tmp_path / 'trends.db'))
    db.executescript('''
        CREATE TABLE counted_reread(event_key TEXT PRIMARY KEY, source TEXT, session_uuid TEXT,
            event_ts TEXT, tokens INTEGER, oneshot_usd REAL, reread_tokens INTEGER, reread_usd REAL);
        CREATE TABLE session_log(session_uuid TEXT, jsonl_path TEXT, input_tokens INTEGER,
            parent_daily_usage_json TEXT, daily_usage_json TEXT, is_sidechain INTEGER);
        CREATE TABLE savings_events(timestamp TEXT, session_uuid TEXT);
        CREATE TABLE compression_events(timestamp TEXT, session_uuid TEXT);
    ''')
    return db


def _session(db, su, path, inp, traffic, side=0):
    db.execute('INSERT INTO session_log VALUES (?,?,?,?,NULL,?)',
               (su, str(path) if path else None, inp, _usage('2026-10-05', cache_read=traffic), side))


def _counted(db, su, tokens, reread, usd=0.0, key=None):
    db.execute('INSERT INTO counted_reread VALUES (?,?,?,?,?,?,?,?)',
               (key or su + str(tokens), 'ce', su, '2026-10-05T10:00:00', tokens, usd / 2, reread, usd / 2))


def _write(path, lines):
    path.write_text('\n'.join(lines) + '\n')
    return path


def test_per_session_percentiles_include_sidechains_and_skip_zero_input(tmp_path):
    db = _db(tmp_path)
    shares = []
    for i in range(10):
        su = 's%d' % i
        saved = (i + 1) * 10
        _session(db, su, None, 1000 - saved, 1000, side=int(i == 9))
        _counted(db, su, saved // 2, saved - saved // 2)
        shares.append(saved / 1000.0)
    _session(db, 'zero', None, 0, 0)
    _counted(db, 'zero', 5, 5)
    r = se.compute(db, START, END, scan_budget_s=None)
    ps = r['per_session']
    assert ps['sessions'] == 10
    assert ps['median'] == pytest.approx(shares[5])
    assert ps['p75'] == pytest.approx(shares[7])
    assert ps['p90'] == pytest.approx(shares[9])
    assert ps['max'] == pytest.approx(shares[-1])
    assert ps['net_max'] == pytest.approx(shares[-1])


def test_rows_outside_window_are_ignored(tmp_path):
    db = _db(tmp_path)
    _session(db, 'a', None, 900, 1000)
    db.execute("INSERT INTO counted_reread VALUES ('old','ce','a','2026-09-01T00:00:00',500,0,500,0)")
    _counted(db, 'a', 50, 50)
    assert se.compute(db, START, END)['per_session']['median'] == pytest.approx(0.1)


def test_coverage_is_keyed_on_evidence_not_directory(tmp_path):
    db = _db(tmp_path)
    stubs = tmp_path / 'cloud-stubs'
    stubs.mkdir()
    ran = _write(tmp_path / 'ran.jsonl', [_inject('[Token Optimizer] Context 40% of 1M'), _assistant('r1')])
    quiet_stub = _write(stubs / 'quiet.jsonl', [_assistant('q1')])
    quoted = _write(tmp_path / 'quoted.jsonl', [
        _line({'type': 'user', 'message': {'content': 'why does [Token Optimizer] say that?'}}),
        _inject('Other hook said [Token Optimizer] once'), _assistant('x1')])
    _session(db, 'ledger', None, 900, 1000)
    _counted(db, 'ledger', 50, 50)
    _session(db, 'logged', None, 0, 2000)
    db.execute("INSERT INTO savings_events VALUES ('2026-10-05T10:00:00','logged')")
    _session(db, 'ran', ran, 0, 3000)
    _session(db, 'stub', quiet_stub, 0, 4000)
    _session(db, 'quoted', quoted, 0, 5000)
    _session(db, 'missing', tmp_path / 'gone.jsonl', 0, 6000)
    _session(db, 'idle', None, 0, 0)
    cov = se.compute(db, START, END, scan_budget_s=None)['coverage']
    c = cov['classes']
    assert c['ledger']['sessions'] == 1 and c['logged_no_ledger']['sessions'] == 1
    assert c['ran_unlogged']['sessions'] == 1 and c['ran_unlogged']['traffic_tokens'] == 3000
    assert c['not_ran']['sessions'] == 2  # the cloud-stubs folder alone proves nothing
    assert c['unknown']['sessions'] == 1  # missing transcript is never "not ran"
    assert cov['sessions'] == 6  # no traffic and no rows: outside the window
    assert cov['ran_no_ledger_sessions'] == 2
    assert cov['ran_traffic_share'] == pytest.approx(6000 / 21000.0, abs=1e-6)


def test_overhead_rereads_until_compaction_and_restores_not_netted(tmp_path):
    big = '[Token Optimizer] ' + 'x' * 400
    checkpoint = '[Token Optimizer] Post-compact recovery (auto checkpoint): ' + 'y' * 400
    lean = '[Token Optimizer] Cold-resume lean ' + 'z' * 400
    path = _write(tmp_path / 't.jsonl', [
        _inject(big), _assistant('a'), _assistant('a'), _assistant('b'), _assistant('c'),
        _line({'type': 'system', 'subtype': 'compact_boundary'}), _assistant('d'),
        _inject(checkpoint), _inject(lean),
        _assistant('e'),
        _inject('[Token Optimizer] WARNING: 202+ tool calls', kind='hook_system_message'),
        _assistant('f')])
    scan = se.scan_transcript(str(path))
    t = se._tokens(big)
    assert scan['injections'] == 2 and scan['markers'] == 4
    restore = se._tokens(checkpoint)
    assert scan['days']['2026-10-05'] == [t + restore, 2 * t + restore, 0, 0]
    assert scan['restore_tokens'] == se._tokens(lean) > 0


def test_fleet_shares_and_net_of_overhead(tmp_path):
    db = _db(tmp_path)
    path = _write(tmp_path / 'l.jsonl', [_inject('[Token Optimizer] ' + 'z' * 400),
                                         _assistant('a'), _assistant('b')])
    _session(db, 'l', path, 9000, 9000)
    _counted(db, 'l', 400, 600, usd=1.0)
    _session(db, 'r', _write(tmp_path / 'r.jsonl', [_inject('[Token Optimizer] hi'), _assistant('a')]), 0, 1000)
    _session(db, 'n', _write(tmp_path / 'n.jsonl', [_assistant('a')]), 0, 50000)
    r = se.compute(db, START, END, scan_budget_s=None, price=lambda models: 0.001 * sum(
        b['cache_read'] for b in models.values()))
    f = r['fleet']
    assert f['sessions'] == 2 and f['traffic_tokens'] == 10000  # 'n' never ran TO
    assert f['token_share'] == pytest.approx(1000 / 11000.0, abs=1e-6)
    assert f['cost_share'] == pytest.approx(1.0 / 11.0, abs=1e-6)
    assert f['token_share_net'] < f['token_share'] and f['cost_share_net'] < f['cost_share']
    assert f['cost_tier'] == 'estimated'
    oh = r['overhead']
    assert oh['injected_tokens'] > 0 and oh['reread_tokens'] > 0 and oh['usd'] > 0
    assert r['per_session']['net_median'] < r['per_session']['median']
    assert r['per_session']['net_max'] < r['per_session']['max']


def test_scan_cache_and_budget(tmp_path):
    db = _db(tmp_path)
    p1 = _write(tmp_path / 'a.jsonl', [_inject('[Token Optimizer] hi'), _assistant('a')])
    _session(db, 'a', p1, 0, 100)
    assert se.compute(db, START, END, scan_budget_s=None)['coverage']['classes']['ran_unlogged']['sessions'] == 1
    assert db.execute('SELECT COUNT(*) FROM to_session_evidence').fetchone()[0] == 1
    p2 = _write(tmp_path / 'b.jsonl', [_inject('[Token Optimizer] hi'), _assistant('a')])
    _session(db, 'b', p2, 0, 100)
    r = se.compute(db, START, END, scan_budget_s=-1)  # budget spent: cached a, unscanned b
    assert r['coverage']['classes']['ran_unlogged']['sessions'] == 1
    assert r['coverage']['unknown_sessions'] == 1


def test_unscanned_sessions_are_pending_whatever_their_class(tmp_path):
    db = _db(tmp_path)
    lines = [_inject('[Token Optimizer] ' + 'x' * 400), _assistant('a'), _assistant('b')]
    for su in ('saved', 'plain'):
        _session(db, su, _write(tmp_path / (su + '.jsonl'), lines), 9000, 9000)
    _counted(db, 'saved', 400, 600, usd=1.0)
    _session(db, 'gone', tmp_path / 'gone.jsonl', 0, 100)
    first = se.compute(db, START, END, scan_budget_s=-1)
    assert first['overhead']['usd'] == 0 and first['coverage']['classes']['ledger']['sessions'] == 1
    assert first['overhead']['pending_sessions'] == 2  # a deleted transcript never holds the count open
    done = se.compute(db, START, END, scan_budget_s=None)
    assert done['overhead']['usd'] > 0 and done['overhead']['pending_sessions'] == 0
    again = se.compute(db, START, END, scan_budget_s=20)
    assert again['overhead'] == done['overhead']


def test_a_session_that_keeps_growing_does_not_hold_the_count_open(tmp_path, monkeypatch):
    db = _db(tmp_path)
    lines = [_inject('[Token Optimizer] ' + 'x' * 400), _assistant('a'), _assistant('b')]
    live = _write(tmp_path / 'live.jsonl', lines)
    _session(db, 'live', live, 9000, 9000)
    _counted(db, 'live', 400, 600, usd=1.0)
    real = se.scan_transcript

    def grows(path):
        scan = real(path)
        with open(path, 'a') as handle:
            handle.write(_assistant('during') + '\n')
        return scan
    monkeypatch.setattr(se, 'scan_transcript', grows)
    assert se.compute(db, START, END, scan_budget_s=20)['overhead']['pending_sessions'] == 0
    monkeypatch.setattr(se, 'scan_transcript', real)
    counted = se.compute(db, START, END, scan_budget_s=20)['overhead']
    with live.open('a') as handle:
        handle.write(_assistant('later') + '\n')
    # No time left for it: the last count stays, not zero.
    busy = se.compute(db, START, END, scan_budget_s=-1)['overhead']
    assert busy['usd'] == counted['usd'] > 0 and busy['pending_sessions'] == 0


def test_new_transcripts_are_scanned_before_changed_ones(tmp_path, monkeypatch):
    db = _db(tmp_path)
    old = _write(tmp_path / 'old.jsonl', [_inject('[Token Optimizer] hi'), _assistant('a')])
    _session(db, 'old', old, 0, 100)
    se.compute(db, START, END, scan_budget_s=None)
    with old.open('a') as handle:
        handle.write(_assistant('b') + '\n')
    new = _write(tmp_path / 'new.jsonl', [_inject('[Token Optimizer] hi'), _assistant('a')])
    _session(db, 'new', new, 0, 100)
    order, real = [], se.scan_transcript
    monkeypatch.setattr(se, 'scan_transcript', lambda path: (order.append(path), real(path))[1])
    se.compute(db, START, END, scan_budget_s=None)
    assert order == [str(new), str(old)]


@pytest.mark.parametrize('indexed,left', [(0, 1), (99_999_000, 0)])
def test_only_a_whole_pass_still_to_come_keeps_a_huge_transcript_pending(tmp_path, monkeypatch, indexed, left):
    db = _db(tmp_path)
    path = _write(tmp_path / 'huge.jsonl', [_inject('[Token Optimizer] hi'), _assistant('a')])
    _session(db, 'huge', path, 0, 100)
    real = se.os.stat
    # needs_resume stays true for good after one skipped record.
    monkeypatch.setattr(se.transcript_stream, 'needs_resume', lambda p: True)
    monkeypatch.setattr(se.transcript_stream, 'status', lambda p: {'indexed_bytes': indexed})

    class Big:
        st_size, st_mtime, st_mtime_ns, st_ino = 100_000_000, 1.0, 1, 1
    monkeypatch.setattr(se.os, 'stat', lambda p, *a, **k: Big if str(p) == str(path) else real(p, *a, **k))
    assert se.compute(db, START, END, scan_budget_s=None)['overhead']['pending_sessions'] == left


def test_reading_in_slices_counts_the_same_as_one_pass(tmp_path, monkeypatch):
    """Cut a transcript everywhere it can hurt; every cut ends at the single-pass count."""
    from _measure import transcript_stream as stream
    monkeypatch.setenv('TOKEN_OPTIMIZER_SNAPSHOT_DIR', str(tmp_path / 'data'))
    lines = [_inject('[Token Optimizer] ' + 'x' * 400), _assistant('a'), _assistant('b'), _assistant('b'),
             _inject('[Token Optimizer] ' + 'y' * 800, day='2026-10-06'), _assistant('c', '2026-10-06'),
             _line({'type': 'assistant', 'requestId': 'd', 'timestamp': '2026-10-06T10:00:00Z', 'message': {
                 'id': 'md', 'content': [{'type': 'tool_use', 'id': 't1', 'name': 'Bash', 'input': {
                     'command': 'python3 measure.py expand abc123'}}]}}), _assistant('e', '2026-10-06'), _assistant('e2', '2026-10-06'),
             _line({'type': 'system', 'subtype': 'compact_boundary', 'timestamp': '2026-10-07T10:00:00Z'}),
             _assistant('f', '2026-10-07'), _inject('[Token Optimizer] ' + 'z' * 200, day='2026-10-07'),
             _assistant('g', '2026-10-07'), _assistant('h', '2026-10-07')]
    whole = ('\n'.join(lines) + '\n').encode()
    single = se.scan_transcript(_write(tmp_path / 'single.jsonl', lines))
    assert sum(d[0] for d in single['days'].values()) > 0 and sum(d[1] for d in single['days'].values()) > 0
    assert sum(d[3] for d in single['days'].values()) > 0

    monkeypatch.setattr(stream, 'LARGE_BYTES', 0)
    # One line per pass: a boundary between any two records.
    monkeypatch.setattr(stream, 'PASS_BYTES', 1)
    path = _write(tmp_path / 'sliced.jsonl', lines)
    passes = 0
    while passes == 0 or stream.needs_resume(path):
        scan, passes = se.scan_transcript(path), passes + 1
        assert passes <= len(lines)
    assert passes == len(lines) and scan == single
    assert se.scan_transcript(path) == single
    # The file ends at the cut and grows later: line ends, one byte off them, and the middle of each line.
    monkeypatch.setattr(stream, 'PASS_BYTES', 64 * 1024 * 1024)
    ends = [i + 1 for i, byte in enumerate(whole) if byte == 10]
    cuts = sorted({c + d for c in ends[:-1] for d in (-1, 0, 1)} | {(a + b) // 2 for a, b in zip([0] + ends, ends)})
    for cut in cuts:
        path = tmp_path / ('cut%d.jsonl' % cut)
        path.write_bytes(whole[:cut])
        se.scan_transcript(path)
        with path.open('ab') as handle:
            handle.write(whole[cut:])
        assert se.scan_transcript(path) == single, cut


def test_missing_tables_unavailable(tmp_path):
    db = sqlite3.connect(str(tmp_path / 'empty.db'))
    assert se.compute(db, START, END)['available'] is False


def test_cli_lines_render(tmp_path):
    db = _db(tmp_path)
    _session(db, 'a', None, 900, 1000)
    _counted(db, 'a', 50, 50)
    lines = se.cli_lines(se.compute(db, START, END))
    text = '\n'.join(lines)
    assert lines[0] == '  Token Optimizer ran in 1 of your 1 sessions.'  # absolute first
    assert "share of that session's own context" in text and 'this computer: typical 10.0%' in text
    assert 'traffic' not in text and 'Your limits' not in text  # never a share of all traffic
    assert se.cli_lines({'available': False}) == []


def test_per_session_split_by_where_it_ran(tmp_path):
    db = sqlite3.connect(str(tmp_path / 'trends.db'))
    db.executescript('''
        CREATE TABLE counted_reread(event_key TEXT PRIMARY KEY, source TEXT, session_uuid TEXT,
            event_ts TEXT, tokens INTEGER, oneshot_usd REAL, reread_tokens INTEGER, reread_usd REAL);
        CREATE TABLE session_log(session_uuid TEXT, jsonl_path TEXT, input_tokens INTEGER,
            parent_daily_usage_json TEXT, daily_usage_json TEXT, is_sidechain INTEGER);
        CREATE TABLE savings_events(timestamp TEXT, session_uuid TEXT, origin TEXT);
        CREATE TABLE compression_events(timestamp TEXT, session_uuid TEXT, origin TEXT);
    ''')
    for su, inp in (('l1', 900), ('l2', 400), ('c1', 100)):
        _session(db, su, None, inp, 1000)
        _counted(db, su, 50, 50)
    db.execute("INSERT INTO compression_events VALUES ('2026-10-05', 'l1', NULL)")
    db.execute("INSERT INTO compression_events VALUES ('2026-10-05', 'c1', 'transcript_backfill')")
    bp = se.compute(db, START, END)['per_session']['by_place']
    assert bp['local']['sessions'] == 2 and bp['cloud']['sessions'] == 1
    assert bp['cloud']['median'] == pytest.approx(0.5)
    assert bp['local']['median'] == pytest.approx(100 / 500.0) and bp['local']['p75'] == pytest.approx(0.2)
    # No origin column (older ledger): every session is local, nothing guessed.
    assert se.compute(_old(tmp_path), START, END)['per_session']['by_place']['cloud']['sessions'] == 0


def _old(tmp_path):
    d = tmp_path / 'old'
    d.mkdir()
    db = _db(d)
    _session(db, 'a', None, 900, 1000)
    _counted(db, 'a', 50, 50)
    return db


def test_headline_splits_the_removed_pool_by_what_it_is():
    h = token_headline({'total_tokens': 1000,
                        'by_category': {'verbosity_steer_measured': {'tokens_saved': 300},
                                        'bash_compress_pipeline': {'tokens_saved': 700}},
                        'resume_lean_estimated': {'tokens_saved': 200},
                        'checkpoint_restore_estimated': {'tokens_saved': 50},
                        'mcp_cap_estimated': {'tokens_saved': 25}})
    # The MCP-cap estimate is no longer counted anywhere (dropped from totals).
    assert h['removed_tokens'] == 700
    assert h['output_not_generated_tokens'] == 0
    assert h['reload_avoided_tokens'] == 0
    assert h['context_removed_tokens'] == 700
    assert h['context_removed_tokens'] + h['output_not_generated_tokens'] + h['reload_avoided_tokens'] == h['removed_tokens']


def test_no_surface_renders_the_fresh_label_or_fresh_only_multiplier():
    root = SCRIPTS.parents[2]
    for rel in ('skills/token-optimizer/assets/dashboard.html',
                'plugins/token-optimizer/skills/token-optimizer/assets/dashboard.html',
                'cowork/token-optimizer/skills/token-optimizer/assets/dashboard.html'):
        html = (root / rel).read_text(encoding='utf-8')
        assert "' fresh &middot; '" not in html, rel
        assert 'tokenSplitText(' in html, rel
    source = (SCRIPTS / '_measure/savings.py').read_text(encoding='utf-8')
    # The context multiplier divides by dated traffic that includes cache reads and writes.
    assert 'consumed = traffic["tokens"]' in source
    assert "('fresh_input', 'cache_create', 'cache_read', 'output')" in (
        SCRIPTS / '_measure/headline.py').read_text(encoding='utf-8')


def test_expand_tool_call_is_counted_as_overhead_until_compaction(tmp_path):
    command = 'python3 /plugin/scripts/measure.py expand abcdef0123456789'
    expand = _line({'type': 'assistant', 'requestId': 'r1', 'timestamp': '2026-10-05T10:00:00Z',
                    'message': {'id': 'm1', 'content': [{'type': 'tool_use', 'id': 'u1', 'name': 'Bash', 'input': {'command': command}}]}})
    path = _write(tmp_path / 'expand.jsonl', [expand, _assistant('r2'), _assistant('r3'), _line({'type': 'system', 'subtype': 'compact_boundary'}), _assistant('r4')])
    scan = se.scan_transcript(str(path))
    assert scan['injections'] == 1
    assert scan['days']['2026-10-05'] == [se._tokens(command), se._tokens(command), se._tokens(command), se._tokens(command)]


def test_expand_call_does_not_hide_previous_injection_reread(tmp_path):
    prior = '[Token Optimizer] ' + 'p' * 300
    command = 'python3 /plugin/scripts/measure.py expand abcdef0123456789'
    expand = _line({'type': 'assistant', 'requestId': 'r2', 'timestamp': '2026-10-05T10:00:00Z',
                    'message': {'id': 'm2', 'content': [{'type': 'tool_use', 'id': 'u1', 'name': 'Bash', 'input': {'command': command}}]}})
    path = _write(tmp_path / 'both.jsonl', [_inject(prior), _assistant('r1'), expand, _assistant('r3'), _assistant('r4')])
    a, b = se._tokens(prior), se._tokens(command)
    assert se.scan_transcript(str(path))['days']['2026-10-05'] == [a + b, 3 * a + b, b, b]


def test_expand_overhead_is_separately_priced_in_session_summary(tmp_path):
    db = _db(tmp_path)
    command = 'python3 /plugin/scripts/measure.py expand abcdef0123456789'
    expand = _line({'type': 'assistant', 'requestId': 'r1', 'timestamp': '2026-10-05T10:00:00Z',
                    'message': {'id': 'm1', 'content': [{'type': 'tool_use', 'id': 'u1', 'name': 'Bash', 'input': {'command': command}}]}})
    path = _write(tmp_path / 'l.jsonl', [expand, _assistant('r2'), _assistant('r3')])
    _session(db, 's', path, 1000, 1000)
    _counted(db, 's', 100, 100, usd=10)
    result = se.compute(db, START, END, scan_budget_s=None)
    overhead = result['overhead']
    assert overhead['expand_tokens'] == se._tokens(command)
    assert overhead['expand_reread_tokens'] == se._tokens(command)
    assert 0 < overhead['expand_usd'] <= overhead['usd']


def _plain(text, event, kind='hook_success'):
    return _line({'type': 'attachment', 'timestamp': '2026-10-05T10:00:00Z',
                  'attachment': {'type': kind, 'hookEvent': event, 'content': text, 'stdout': text}})


@pytest.mark.parametrize('event,charged', [('SessionStart', True), ('UserPromptSubmit', True), ('Stop', False), ('PostToolUse', False)])
def test_a_note_printed_as_plain_text_costs_where_the_model_reads_it(tmp_path, event, charged):
    note = '[Token Optimizer] ' + 'n' * 400
    scan = se.scan_transcript(str(_write(tmp_path / 't.jsonl', [_plain(note, event), _assistant('a'), _assistant('b')])))
    t = se._tokens(note) if charged else 0
    assert scan['days'].get('2026-10-05', [0, 0, 0, 0]) == [t, t, 0, 0]
    assert scan['injections'] == scan['markers'] == int(charged)


def test_a_hook_answer_in_json_is_charged_once(tmp_path):
    note = '[Token Optimizer] ' + 'n' * 400
    answer = _line({'type': 'attachment', 'timestamp': '2026-10-05T10:00:00Z', 'attachment': {
        'type': 'hook_success', 'hookEvent': 'UserPromptSubmit', 'content': '',
        'stdout': json.dumps({'hookSpecificOutput': {'additionalContext': note}})}})
    scan = se.scan_transcript(str(_write(tmp_path / 't.jsonl', [answer, _inject(note), _assistant('a')])))
    assert scan['injections'] == 1 and scan['days']['2026-10-05'][0] == se._tokens(note)


def test_plain_text_of_somebody_else_that_quotes_our_mark_is_not_ours(tmp_path):
    scan = se.scan_transcript(str(_write(tmp_path / 't.jsonl', [_plain('see [Token Optimizer] ' + 'n' * 400, 'SessionStart'), _assistant('a')])))
    assert scan['injections'] == 0


def test_a_transcript_scanned_before_plain_notes_counted_is_read_again(tmp_path):
    note = '[Token Optimizer] ' + 'n' * 400
    path = str(_write(tmp_path / 't.jsonl', [_plain(note, 'SessionStart'), _assistant('a')]))
    db = _db(tmp_path)
    se._ensure_cache(db)
    st = os.stat(path)
    db.execute('INSERT INTO to_session_evidence VALUES (?,?,?,?,?,?,?,?,?)', (path, st.st_size, st.st_mtime, 6, 0, 0, 0, '[{}, {}]', 'x'))
    assert se._evidence(db, [path], None)[path]['injections'] == 1


def test_a_scan_of_the_last_format_stands_in_for_a_deleted_transcript(tmp_path):
    db = _db(tmp_path)
    se._ensure_cache(db)
    gone = str(tmp_path / 'gone.jsonl')
    days = {'2026-10-05': [7, 7, 0, 0]}
    db.execute('INSERT INTO to_session_evidence VALUES (?,?,?,?,?,?,?,?,?)', (gone, 1, 1.0, 6, 1, 1, 0, json.dumps([days, {}]), 'x'))
    assert se._evidence(db, [gone], None)[gone]['days'] == days
