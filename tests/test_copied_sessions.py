"""A session that lies on disk twice saved its tokens once.

The backfill rebuilds bookings per session id, and a copied session has an id of
its own, so the same tool call was booked once per copy. Synthetic fixtures only.
"""
import json
import sqlite3
from datetime import timedelta

from test_counted_cumulative import _db, _iso_z, _utc_now, m  # noqa: F401
from test_transcript_backfill import _register, _session, tb

SHORT = "aaaa0000-1111-2222-3333-444455556666"
LONG = "bbbb0000-1111-2222-3333-444455556666"
OTHER = "cccc0000-1111-2222-3333-444455556666"


def _more(start, count):
    return [{"type": "assistant", "timestamp": _iso_z(start + timedelta(minutes=20 + i)), "requestId": f"more{i}",
             "message": {"model": "claude-opus-5-5", "content": [{"type": "text", "text": "ok"}], "usage": {
                 "input_tokens": 2, "cache_read_input_tokens": 50_000, "cache_creation_input_tokens": 100}}}
            for i in range(count)]


def _book(m, dbp, tmp_path, sessions, start):
    for sid, extra in sessions:
        path, _ = _session(tmp_path, sid, start=start, extra=_more(start, extra))
        _register(dbp, sid, path)
        conn = sqlite3.connect(str(dbp))
        conn.execute("UPDATE session_log SET api_calls=? WHERE session_uuid=?", (7 + extra, sid))
        conn.commit(); conn.close()
    conn = sqlite3.connect(str(dbp))
    tb.run(conn, m, "2000-01-01")
    m._update_counted_cumulative(conn, max_sessions=20, deadline_seconds=None, quiet=True)
    return conn


def _sessions(conn, view):
    return sorted(r[0] for r in conn.execute(f"SELECT session_uuid FROM {view} WHERE origin='transcript_backfill'"))


def test_a_copied_session_counts_once_and_the_longest_copy_wins(m, tmp_path, monkeypatch):
    dbp = _db(m, tmp_path, monkeypatch)
    monkeypatch.setattr(m, "CLAUDE_DIR", tmp_path / "claude")
    start = _utc_now() - timedelta(hours=3)
    conn = _book(m, dbp, tmp_path, [(SHORT, 0), (LONG, 4)], start)
    assert m._ensure_counted_views(conn)
    assert _sessions(conn, "counted_compression_events") == [LONG]
    assert _sessions(conn, "counted_savings_events") == [LONG]
    # Every booking stays stored; only the counting leaves the copy out.
    assert _sessions(conn, "main.compression_events") == [SHORT, LONG]
    conn.close()


def test_the_total_is_that_of_the_one_session(m, tmp_path, monkeypatch):
    start = _utc_now() - timedelta(hours=3)
    totals = []
    for name, sessions in (("one", [(LONG, 4)]), ("copied", [(SHORT, 0), (LONG, 4), (OTHER, 0)])):
        home = tmp_path / name
        home.mkdir()
        dbp = _db(m, home, monkeypatch)
        monkeypatch.setattr(m, "CLAUDE_DIR", home / "claude")
        _book(m, dbp, home, sessions, start).close()
        got = m._counted_cumulative_summary(days=30)
        totals.append((got["events"], got["removed_tokens"], got["reread_tokens"], got["total_usd"], got["unmeasured_events"]))
    assert totals[0][0] == 2 and totals[0][3] > 0
    assert totals[0] == totals[1]


def test_rows_counted_before_the_rule_stop_counting(m, tmp_path, monkeypatch):
    """The history of an older version holds a counted row for every copy."""
    dbp = _db(m, tmp_path, monkeypatch)
    monkeypatch.setattr(m, "CLAUDE_DIR", tmp_path / "claude")
    start = _utc_now() - timedelta(hours=3)
    conn = _book(m, dbp, tmp_path, [(LONG, 4)], start)
    path, _ = _session(tmp_path, SHORT, start=start)
    _register(dbp, SHORT, path)
    tb.run(conn, m, "2000-01-01")
    for table, pre in (("savings_events", "se"), ("compression_events", "ce")):
        new, old = (conn.execute(f"SELECT id FROM {table} WHERE session_uuid=?", (s,)).fetchone()[0] for s in (SHORT, LONG))
        conn.execute("INSERT OR REPLACE INTO counted_reread SELECT ?, source, ?, event_ts, event_month, tokens, oneshot_usd, reread_tokens, "
                     "reread_usd, turns_counted, transcript_mtime, computed_at, pricing_detail FROM counted_reread WHERE event_key=?",
                     (f"{pre}:{new}", SHORT, f"{pre}:{old}"))
    conn.commit()
    assert conn.execute("SELECT count(*) FROM counted_reread").fetchone()[0] == 4
    conn.close()
    assert m._counted_cumulative_summary(days=30)["events"] == 2


def test_different_calls_and_own_bookings_all_count(m, tmp_path, monkeypatch):
    """Same command, same second, same size: only the same tool call is the same saving."""
    dbp = _db(m, tmp_path, monkeypatch)
    monkeypatch.setattr(m, "CLAUDE_DIR", tmp_path / "claude")
    start = _utc_now() - timedelta(hours=3)
    path, _ = _session(tmp_path, OTHER, start=start)
    path.write_text(path.read_text().replace("toolu_bash1", "toolu_bash9").replace("toolu_mcp1", "toolu_mcp9"))
    _register(dbp, OTHER, path)
    conn = _book(m, dbp, tmp_path, [(LONG, 4)], start)
    conn.execute("INSERT INTO compression_events (timestamp, session_id, session_uuid, feature, original_tokens, compressed_tokens, "
                 "verified, tier) SELECT timestamp, 'own', 'own', feature, original_tokens, compressed_tokens, 1, 'measured' "
                 "FROM compression_events WHERE session_uuid=?", (LONG,))
    conn.commit()
    assert m._ensure_counted_views(conn)
    assert _sessions(conn, "counted_compression_events") == [LONG, OTHER]
    assert conn.execute("SELECT count(*) FROM counted_compression_events").fetchone()[0] == 3
    conn.close()


def test_a_store_without_a_session_list_still_counts_once(m, tmp_path, monkeypatch):
    dbp = _db(m, tmp_path, monkeypatch)
    monkeypatch.setattr(m, "CLAUDE_DIR", tmp_path / "claude")
    conn = _book(m, dbp, tmp_path, [(SHORT, 0), (LONG, 4)], _utc_now() - timedelta(hours=3))
    conn.execute("UPDATE session_log SET api_calls=NULL")
    conn.commit()
    assert m._ensure_counted_views(conn)
    assert len(_sessions(conn, "counted_compression_events")) == 1
    conn.close()
