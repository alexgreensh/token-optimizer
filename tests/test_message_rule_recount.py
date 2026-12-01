"""A message-rule change re-counts stored rows a few at a time; rows it cannot
re-count stay out of the message evidence instead of corroborating it."""
from test_usage_counted_once import SID_A, SID_B, _chunk, _load, _noon, _projects, _write


def _state(measure):
    conn = measure._init_trends_db()
    try:
        return conn.execute("SELECT jsonl_path, message_count, messages_version FROM session_log "
                            "ORDER BY jsonl_path").fetchall()
    finally:
        conn.close()


def _as_an_older_version_left_them(measure):
    # Same parser version, same mtime, but counted before the replay rule: an
    # inflated count and no message stamp.
    conn = measure._init_trends_db()
    conn.execute("UPDATE session_log SET messages_version = NULL, message_count = message_count + 7, "
                 "daily_metrics_json = NULL")
    conn.commit()
    conn.close()


def test_rows_counted_under_the_older_rule_are_recounted_in_bounded_passes(tmp_path, monkeypatch):
    measure = _load(tmp_path, monkeypatch)
    import session_activity
    when = _noon()
    for sid, mid in ((SID_A, "m1"), (SID_B, "m2")):
        _write(_projects(tmp_path) / "-repo" / f"{sid}.jsonl", [_chunk(when, mid=mid)])
    measure.collect_sessions(days=30, quiet=True)
    fresh = _state(measure)
    assert [r[2] for r in fresh] == [session_activity.MESSAGES_VERSION] * 2
    _as_an_older_version_left_them(measure)

    monkeypatch.setattr(measure, "_COLLECT_MAX_PER_RUN", 1)
    measure.collect_sessions(days=30, quiet=True)
    assert sum(1 for r in _state(measure) if r[2] is None) == 1   # one per pass, the rest waits
    measure.collect_sessions(days=30, quiet=True)
    assert _state(measure) == fresh                               # same counts as a fresh install


def test_an_unrecountable_row_counts_its_messages_as_missing(tmp_path, monkeypatch):
    measure = _load(tmp_path, monkeypatch)
    import session_activity
    when = _noon()
    path = _projects(tmp_path) / "-repo" / f"{SID_A}.jsonl"
    _write(path, [_chunk(when, mid="m1")])
    measure.collect_sessions(days=30, quiet=True)
    day = when.strftime("%Y-%m-%d")
    conn = measure._init_trends_db()
    before = session_activity.ledger_window_units(conn, day, day, measure._USAGE_PARSER_VERSION)
    priced = measure._price_parent_window(conn, "AND date = ?", (day,), "anthropic")
    conn.close()
    assert before[0] == 2 and before[2] == 0 and priced["messages"] == 2

    _as_an_older_version_left_them(measure)
    path.unlink()                                  # transcript gone: never re-counted
    measure.collect_sessions(days=30, quiet=True)
    conn = measure._init_trends_db()
    after = session_activity.ledger_window_units(conn, day, day, measure._USAGE_PARSER_VERSION)
    priced = measure._price_parent_window(conn, "AND date = ?", (day,), "anthropic")
    conn.close()
    assert after[0] == 0 and after[2] == after[1] > 0
    assert priced["messages"] == 0 and priced["unmessaged_tokens"] == priced["tokens"] > 0
    from _measure import own_price_card
    assert not own_price_card.messages_complete(priced)
