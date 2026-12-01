"""The one-time message stamp: proof per row, bounded in a hook, marker set only when done.

Invented rows only. Bounds are query plans and SQLite steps, never wall time.
"""
import json
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"))
import measure  # noqa: E402
from _measure import upgrade_drain_control  # noqa: E402

TODAY = date.today()


def _path(n):
    return "/x/projects/p/%08d-0000-4000-8000-000000000000.jsonl" % n


def _owner(n):
    return measure._stable_hash63(measure._usage_owner_id(_path(n)))


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(measure, "SNAPSHOT_DIR", tmp_path)
    monkeypatch.setattr(measure, "TRENDS_DB", tmp_path / "trends.db")
    conn = measure._init_trends_db()
    conn.execute("DELETE FROM schema_migrations WHERE name='messages_unshared_v1'")
    conn.commit()
    yield conn
    conn.close()


def _row(conn, n, claims=1, day=TODAY, shared_with=None):
    conn.execute("INSERT INTO session_log (id,jsonl_path,date,last_activity_day,message_count,usage_parser_version) "
                 "VALUES (?,?,?,?,5,?)", (n, _path(n), day.isoformat(), day.isoformat(), measure._USAGE_PARSER_VERSION))
    _claims(conn, _owner(n), [(shared_with or n) * 100000 + k for k in range(claims)])


def _claims(conn, owner, hashes):
    conn.executemany("INSERT INTO usage_request_claims (request_hash,owner_hash,calls) VALUES (?,?,1)",
                     [(h, owner) for h in hashes])


def _stamped(conn):
    return [r[0] for r in conn.execute("SELECT id FROM session_log WHERE messages_version IS NOT NULL ORDER BY id")]


def _done(conn):
    return bool(conn.execute("SELECT 1 FROM schema_migrations WHERE name='messages_unshared_v1'").fetchone())


def _pass(conn):
    conn.commit()
    return upgrade_drain_control.stamp_unshared_messages(measure, conn)


def _steps(conn):
    """SQLite steps one pass takes."""
    conn.commit()
    count = [0]
    conn.set_progress_handler(lambda: count.__setitem__(0, count[0] + 1), 10)
    try:
        upgrade_drain_control.stamp_unshared_messages(measure, conn)
    finally:
        conn.set_progress_handler(None, 0)
    return count[0]


def test_an_owner_with_no_claims_stays_unstamped(ledger):
    _row(ledger, 1)
    _row(ledger, 2, claims=0)
    _pass(ledger)
    assert _stamped(ledger) == [1]
    assert _done(ledger)


def test_a_shared_request_stays_unstamped_for_both_owners(ledger):
    _row(ledger, 1, claims=3)
    _row(ledger, 2, claims=1, shared_with=1)
    _row(ledger, 3)
    _pass(ledger)
    assert _stamped(ledger) == [3]


def test_rows_that_cannot_enter_the_current_window_are_left(ledger, tmp_path):
    end = TODAY - timedelta(days=100)
    (tmp_path / "baseline_state.json").write_text(json.dumps(
        {"window": {"start": (end - timedelta(days=30)).isoformat(), "end": end.isoformat()}}))
    _row(ledger, 1, day=end)
    _row(ledger, 2, day=end + timedelta(days=1))
    _row(ledger, 3)
    _pass(ledger)
    assert _stamped(ledger) == [2, 3] and _done(ledger)


def test_no_frozen_baseline_leaves_no_row_out(ledger):
    _row(ledger, 1, day=TODAY - timedelta(days=900))
    _pass(ledger)
    assert _stamped(ledger) == [1]


def test_claims_of_other_sessions_cost_a_pass_nothing(ledger):
    for n in range(1, 4):
        _row(ledger, n, claims=20)
    small = _steps(ledger)
    ledger.execute("UPDATE session_log SET messages_version=NULL")
    ledger.execute("DELETE FROM schema_migrations WHERE name='messages_unshared_v1'")
    ledger.execute("DELETE FROM token_optimizer_meta WHERE key='messages_unshared_cursor'") if _has_meta(ledger) else None
    _claims(ledger, 7, range(10**9, 10**9 + 40000))
    assert _steps(ledger) <= small * 2 + 20


def _has_meta(conn):
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE name='token_optimizer_meta'").fetchone())


def test_claims_are_only_ever_searched_by_owner_or_key(ledger):
    for n in range(1, 4):
        _row(ledger, n, claims=5)
    ledger.commit()
    seen = []
    ledger.set_trace_callback(seen.append)
    upgrade_drain_control.stamp_unshared_messages(measure, ledger)
    ledger.set_trace_callback(None)
    reads = [s for s in seen if "usage_request_claims" in s and "SELECT" in s.upper()]
    plans = [r[3] for s in reads for r in ledger.execute("EXPLAIN QUERY PLAN " + s)]
    assert reads and any("idx_usage_request_claims_owner" in p for p in plans)
    assert not [p for p in plans if p.startswith("SCAN") and "session_log" not in p]


def test_a_hook_pass_is_bounded_and_the_marker_waits_for_the_last_row(ledger, monkeypatch):
    monkeypatch.setattr(upgrade_drain_control, "STAMP_ROWS_PER_PASS", 4, raising=False)
    for n in range(1, 11):
        _row(ledger, n, claims=0 if n == 9 else 1)
    _row(ledger, 11, claims=1, shared_with=10)
    _pass(ledger)
    assert _stamped(ledger) == [8] and not _done(ledger)          # 11 and 10 share, 9 has no claim
    _pass(ledger)
    assert _stamped(ledger) == [4, 5, 6, 7, 8] and not _done(ledger)
    _pass(ledger)
    assert _stamped(ledger) == [1, 2, 3, 4, 5, 6, 7, 8] and _done(ledger)


def test_a_pass_also_stops_at_its_claims_budget(ledger, monkeypatch):
    monkeypatch.setattr(upgrade_drain_control, "STAMP_CLAIMS_PER_PASS", 20, raising=False)
    for n in range(1, 6):
        _row(ledger, n, claims=15)
    _pass(ledger)
    assert _stamped(ledger) == [4, 5] and not _done(ledger)       # at most one owner over the budget


def test_already_stamped_rows_count_towards_a_pass(ledger, monkeypatch):
    monkeypatch.setattr(upgrade_drain_control, "STAMP_ROWS_PER_PASS", 4, raising=False)
    for n in range(1, 11):
        _row(ledger, n)
    ledger.execute("UPDATE session_log SET messages_version=1 WHERE id > 4")
    _pass(ledger)
    assert not _done(ledger) and _stamped(ledger) == [5, 6, 7, 8, 9, 10]


def test_the_drain_finishes_in_one_call(ledger, monkeypatch):
    monkeypatch.setattr(upgrade_drain_control, "STAMP_ROWS_PER_PASS", 2, raising=False)
    monkeypatch.setattr(measure, "_collect_drain_mode", lambda: "full")
    for n in range(1, 8):
        _row(ledger, n)
    _pass(ledger)
    assert len(_stamped(ledger)) == 7 and _done(ledger)


def test_a_write_that_did_not_land_moves_neither_cursor_nor_marker(ledger, monkeypatch):
    _row(ledger, 1)
    real = upgrade_drain_control.session_write
    monkeypatch.setattr(upgrade_drain_control, "session_write", lambda *a, **k: None)
    assert _pass(ledger) == 0 and not _done(ledger)
    monkeypatch.setattr(upgrade_drain_control, "session_write", real)
    _pass(ledger)
    assert _stamped(ledger) == [1] and _done(ledger)


def test_one_collect_spends_one_pass(ledger, monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(upgrade_drain_control, "stamp_unshared_messages", lambda f, conn: calls.append(1))
    monkeypatch.setattr(measure, "CLAUDE_DIR", tmp_path / "claude")
    for files in ([], [(tmp_path / "gone.jsonl", 0, "p")]):
        calls.clear()
        monkeypatch.setattr(measure, "_find_all_jsonl_files", lambda *a, f=files: f)
        measure.collect_sessions(days=30, quiet=True)
        assert calls == [1]
