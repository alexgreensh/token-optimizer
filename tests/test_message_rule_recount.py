"""A message-rule change re-counts stored rows a few at a time. A row that
shares no request with another session already follows the rule and counts at
once; a row that shares one counts as missing on the current side until it is
re-counted, and keeps its stored count on the baseline side."""
import os

from test_usage_counted_once import SID_A, SID_B, _chunk, _load, _noon, _projects, _write


def _state(measure):
    conn = measure._init_trends_db()
    try:
        return conn.execute("SELECT jsonl_path, message_count, messages_version FROM session_log "
                            "ORDER BY jsonl_path").fetchall()
    finally:
        conn.close()


def _as_an_older_version_left_them(measure, inflate=0):
    # Same parser version, same mtime, but counted before the replay rule: no
    # message stamp and no record of the one-time unshared stamp. `inflate`
    # adds the replayed replies an old count of a copy held.
    conn = measure._init_trends_db()
    conn.execute("UPDATE session_log SET messages_version = NULL, message_count = message_count + ?, "
                 "daily_metrics_json = NULL", (inflate,))
    conn.execute("DELETE FROM schema_migrations WHERE name = 'messages_unshared_v1'")
    conn.commit()
    conn.close()


def _priced(measure, day, baseline=False):
    conn = measure._init_trends_db()
    try:
        return measure._price_parent_window(conn, "AND date = ?", (day,), "anthropic", baseline=baseline)
    finally:
        conn.close()


def _copies(tmp_path, when):
    """SID_B resumed SID_A: it repeats SID_A's reply m1 and adds its own m2."""
    a = _projects(tmp_path) / "-repo" / f"{SID_A}.jsonl"
    b = _projects(tmp_path) / "-repo" / f"{SID_B}.jsonl"
    _write(a, [_chunk(when, mid="m1")])
    _write(b, [_chunk(when, mid="m1"), _chunk(when, mid="m2")])
    return a, b


def test_shared_rows_are_recounted_newest_first_in_bounded_passes(tmp_path, monkeypatch):
    measure = _load(tmp_path, monkeypatch)
    import session_activity
    when = _noon()
    a, b = _copies(tmp_path, when)
    os.utime(a, (1_000_000_000, 1_000_000_000))
    measure.collect_sessions(days=30, quiet=True)
    fresh = _state(measure)
    assert [r[2] for r in fresh] == [session_activity.MESSAGES_VERSION] * 2
    _as_an_older_version_left_them(measure, inflate=7)

    monkeypatch.setattr(measure, "_COLLECT_MAX_PER_RUN", 1)
    measure.collect_sessions(days=30, quiet=True)
    state = {r[0]: r[2] for r in _state(measure)}
    assert state == {str(a): None, str(b): session_activity.MESSAGES_VERSION}  # newest transcript first
    measure.collect_sessions(days=30, quiet=True)
    assert _state(measure) == fresh                               # same counts as a fresh install


def test_unshared_rows_count_at_once_even_with_the_transcript_gone(tmp_path, monkeypatch):
    measure = _load(tmp_path, monkeypatch)
    import session_activity
    when = _noon()
    paths = []
    for sid, mid in ((SID_A, "m1"), (SID_B, "m2")):
        paths.append(_projects(tmp_path) / "-repo" / f"{sid}.jsonl")
        _write(paths[-1], [_chunk(when, mid=mid)])
    measure.collect_sessions(days=30, quiet=True)
    day = when.strftime("%Y-%m-%d")
    fresh, priced = _state(measure), _priced(measure, day)
    _as_an_older_version_left_them(measure)
    assert _priced(measure, day)["messages"] == 0                 # the upgrade gap the stamp closes
    for p in paths:
        p.unlink()                                                # nothing left to re-parse
    monkeypatch.setattr(measure, "_COLLECT_MAX_PER_RUN", 1)
    measure.collect_sessions(days=30, quiet=True)
    assert _state(measure) == fresh
    assert [r[2] for r in _state(measure)] == [session_activity.MESSAGES_VERSION] * 2
    assert _priced(measure, day)["messages"] == priced["messages"] > 0


def test_a_shared_row_with_its_transcript_gone(tmp_path, monkeypatch):
    measure = _load(tmp_path, monkeypatch)
    import session_activity
    from _measure import own_price_card
    when = _noon()
    a, b = _copies(tmp_path, when)
    measure.collect_sessions(days=30, quiet=True)
    day = when.strftime("%Y-%m-%d")
    fresh_now = _priced(measure, day)
    _as_an_older_version_left_them(measure, inflate=7)
    stored = sum(r[1] for r in _state(measure))
    a.unlink()
    b.unlink()                                     # transcripts gone: never re-counted
    for _ in range(3):
        measure.collect_sessions(days=30, quiet=True)
    assert [r[2] for r in _state(measure)] == [None, None]

    # CURRENT side: a replay may have inflated it, so its messages are missing.
    now = _priced(measure, day)
    assert now["messages"] == 0 and now["unmessaged_tokens"] == now["tokens"] > 0
    assert not own_price_card.messages_complete(now)
    # BASELINE side: the stored count stands, never lost, never zeroed.
    # (Only the copy that bills the shared reply has a priced row; the other
    # bills nothing that day and is left out, as on a fresh install.)
    base = _priced(measure, day, baseline=True)
    assert base["messages"] == fresh_now["messages"] + 7 and stored > base["messages"]
    assert own_price_card.messages_complete(base)
    conn = measure._init_trends_db()
    try:
        units = session_activity.ledger_window_units(conn, day, day, measure._USAGE_PARSER_VERSION)
    finally:
        conn.close()
    assert units[0] == base["messages"] and units[2] == 0


def test_mixed_ledger_counts_the_unshared_row_and_waits_on_the_copies(tmp_path, monkeypatch):
    measure = _load(tmp_path, monkeypatch)
    import session_activity
    when = _noon()
    a, b = _copies(tmp_path, when)
    solo = _projects(tmp_path) / "-repo" / "cccccccc-2222-4333-8444-555555555553.jsonl"
    _write(solo, [_chunk(when, mid="m9")])
    measure.collect_sessions(days=30, quiet=True)
    fresh = _state(measure)
    _as_an_older_version_left_them(measure)
    monkeypatch.setattr(measure, "_parse_session_jsonl", lambda *a, **k: None)  # no re-parse this pass
    monkeypatch.setattr(measure, "_COLLECT_MAX_PER_RUN", 0)
    stale = measure._stale_usage_row_paths(measure._init_trends_db())
    assert stale == {str(a), str(b)}
    state = {r[0]: r[2] for r in _state(measure)}
    assert state == {str(a): None, str(b): None, str(solo): session_activity.MESSAGES_VERSION}
    assert {r[0]: r[1] for r in _state(measure)} == {r[0]: r[1] for r in fresh}


def test_copies_with_one_mtime_count_the_same_in_any_listing_order(tmp_path, monkeypatch):
    # A copy that kept its mtime, or a coarse clock tick on Windows, ties the two
    # copies; the copy collected first bills the shared reply, so which one that
    # is must not follow the order the folder happens to list them in.
    import pathlib
    real_glob = pathlib.Path.glob
    seen = []
    for reverse in (False, True):
        root = tmp_path / ("reversed" if reverse else "listed")
        monkeypatch.setattr(pathlib.Path, "glob", lambda self, pattern, *a, _r=reverse, **k:
                            iter(sorted(real_glob(self, pattern, *a, **k), reverse=_r)))
        measure = _load(root, monkeypatch)
        when = _noon()
        for path in _copies(root, when):
            os.utime(path, (1_000_000_000, 1_000_000_000))
        measure.collect_sessions(days=30, quiet=True)
        day = when.strftime("%Y-%m-%d")
        seen.append(tuple((p["messages"], p["tokens"]) for p in
                          (_priced(measure, day), _priced(measure, day, baseline=True))))
    assert seen[0] == seen[1]
