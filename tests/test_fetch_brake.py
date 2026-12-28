"""The brake for archived MCP results weighs what the ledger charges: the extra request at its
real context, and later re-reads on both sides. Rare tools are judged with their server."""
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'skills/token-optimizer/scripts'))

from _measure.mcp_archive_tripwire import decide, record  # noqa: E402

TOOL = 'mcp__shop__orders'
NOW = 100000


def _store(path):
    conn = sqlite3.connect(path)
    conn.executescript(
        'CREATE TABLE savings_events(id INTEGER PRIMARY KEY, timestamp TEXT, event_type TEXT, session_id TEXT,'
        ' detail TEXT, tokens_saved INTEGER);'
        'CREATE TABLE counted_reread(event_key TEXT PRIMARY KEY, turns_counted INTEGER);'
        'CREATE TABLE archive_verifications(session_id TEXT, tool_use_id TEXT, event_id INTEGER,'
        ' PRIMARY KEY(session_id, tool_use_id));')
    conn.close()
    return path


def _event(conn, kind, detail, tokens, turns):
    event = conn.execute('INSERT INTO savings_events(timestamp,event_type,session_id,detail,tokens_saved) VALUES (?,?,?,?,?)',
                         (datetime.fromtimestamp(NOW + 50).isoformat(), kind, 's', detail, tokens)).lastrowid
    if turns is not None:
        conn.execute('INSERT INTO counted_reread VALUES (?,?)', ('se:%d' % event, turns))
    return event


def _results(db, count, fetched, context, turns, tool=TOOL, saved=1000, known=None, state=' cache request=r%d'):
    """`count` results of 1,000 saved tokens; the first `fetched` came back in full with one extra request."""
    for i in range(count):
        key = '%s-%d' % (tool, i)
        record(db, tool, 's', key, saved, now=NOW + i / 100)
        conn = sqlite3.connect(db)
        if known is None or i < known:
            event = _event(conn, 'tool_archive', 'replaced', saved, turns)
            conn.execute('INSERT INTO archive_verifications VALUES (?,?,?)', ('s', key, event))
        if i < fetched:
            _event(conn, 'tool_archive_reexpand', '%s (%s)' % (key, tool), 1000, turns)
            suffix = state % i if '%d' in state else state
            _event(conn, 'expand_round_trip', '%s (%s)%s' % (key, tool, suffix), context, None)
        conn.commit()
        conn.close()


def _decide(db, tool=TOOL):
    return decide(db, tool, now=NOW + 1000)


def test_large_context_stops_and_small_context_stays(tmp_path):
    large, small = _store(tmp_path / 'large.db'), _store(tmp_path / 'small.db')
    _results(large, 20, 5, 150000, turns=10)
    _results(small, 20, 5, 20000, turns=10)
    assert _decide(large)
    assert not _decide(small)


def test_many_rereads_with_few_fetches_stay(tmp_path):
    db = _store(tmp_path / 't.db')
    _results(db, 20, 5, 150000, turns=200)
    assert not _decide(db)


def test_rereads_count_on_the_fetched_text_too(tmp_path):
    # Fetched text is a little larger than what was saved, and both are read again 100 times.
    db = _store(tmp_path / 't.db')
    _results(db, 20, 19, 0, turns=100, saved=960)
    assert _decide(db)


def test_without_known_rereads_the_requests_are_left_out_too(tmp_path):
    db = _store(tmp_path / 't.db')
    _results(db, 20, 5, 150000, turns=10, known=9)
    assert not _decide(db)


def test_shared_and_pending_requests_cost_nothing(tmp_path):
    for name, state in (('a', ' round_trip_unknown'), ('b', ' shared request=r%d'), ('c', ' no extra request')):
        db = _store(tmp_path / (name + '.db'))
        _results(db, 20, 5, 150000, turns=10, state=state)
        assert not _decide(db), state


def test_rare_losers_stop_with_their_server_one_after_the_other(tmp_path):
    db = _store(tmp_path / 't.db')
    _results(db, 12, 8, 150000, turns=5, tool='mcp__web__page')
    _results(db, 11, 8, 150000, turns=5, tool='mcp__web__batch')
    assert _decide(db, 'mcp__web__page')
    assert _decide(db, 'mcp__web__batch')


def test_a_rare_tool_that_pays_or_is_new_survives_a_losing_server(tmp_path):
    db = _store(tmp_path / 't.db')
    _results(db, 18, 16, 150000, turns=5, tool='mcp__web__page')
    _results(db, 5, 0, 0, turns=5, tool='mcp__web__good')
    _results(db, 2, 2, 150000, turns=5, tool='mcp__web__new')
    assert not _decide(db, 'mcp__web__good')
    assert not _decide(db, 'mcp__web__new')
    assert _decide(db, 'mcp__web__page')


def test_a_rare_loser_stays_while_its_server_pays_or_is_another(tmp_path):
    db = _store(tmp_path / 't.db')
    _results(db, 16, 0, 0, turns=50, tool='mcp__web__good')
    _results(db, 4, 4, 150000, turns=5, tool='mcp__web__bad')
    _results(db, 20, 20, 150000, turns=5, tool='mcp__webshop__bad')
    _results(db, 4, 4, 150000, turns=5, tool='mcp__we__bad')
    assert not _decide(db, 'mcp__web__bad')
    assert not _decide(db, 'mcp__we__bad')


def test_judging_a_paying_tool_neither_writes_nor_waits(tmp_path):
    db = _store(tmp_path / 't.db')
    _results(db, 20, 5, 20000, turns=10)
    writer = sqlite3.connect(db)
    writer.execute('BEGIN IMMEDIATE')
    before = db.read_bytes()
    began = time.monotonic()
    assert not _decide(db)
    assert time.monotonic() - began < 1
    assert db.read_bytes() == before
    writer.close()


def test_a_store_without_fetch_calls_is_judged_from_the_ledger(tmp_path):
    db = _store(tmp_path / 't.db')
    _results(db, 20, 5, 150000, turns=10)
    conn = sqlite3.connect(db)
    conn.execute('DROP TABLE mcp_archive_expand_calls')
    conn.commit()
    conn.close()
    assert _decide(db)
