"""A Hermes session collected mid-session must not freeze its token totals.

WHY THIS EXISTS
---------------
Hermes rows are keyed ``hermes:<slug>`` and were written INSERT OR IGNORE. A
dashboard refresh or ``hermes-summary`` that collected a session while it was
still running stored its totals at that moment, and every later collect
(including the session's own end rollup) only refreshed grade and skills, so
the row stayed at the partial totals forever. Later collects now replace the
per-session numbers when the new snapshot is further along, and a stale
snapshot (behind on any counter) never overwrites a newer row.
"""
from __future__ import annotations

import json
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import hermes_state  # noqa: E402
import measure  # noqa: E402

# Keep the fake session (started 10 min before NOW) on one UTC day: right after
# midnight it would start yesterday and today's totals would read zero.
NOW = max(time.time(), time.time() // 86400 * 86400 + 900)


def _row(**over):
    row = {
        "id": "sess-grow", "model": "gpt-4o",
        "started_at": NOW - 600, "ended_at": None,
        "message_count": 6, "api_call_count": 3,
        "input_tokens": 10_000, "output_tokens": 1_000,
        "cache_read_tokens": 0, "cache_write_tokens": 0,
        "cost_status": "unknown",
    }
    row.update(over)
    return row


@pytest.fixture()
def env(tmp_path, monkeypatch):
    db = tmp_path / "trends.db"
    monkeypatch.setattr(measure, "TRENDS_DB", db)
    monkeypatch.setattr(measure, "SNAPSHOT_DIR", tmp_path)
    monkeypatch.setattr(measure, "_HERMES_ROLLUP_CONTEXT", {}, raising=False)
    monkeypatch.setattr(measure, "_HERMES_ROLLUP_SKILLS", {}, raising=False)
    state = {"row": _row()}
    monkeypatch.setattr(
        hermes_state, "recent_sessions",
        lambda days=30, max_rows=2000: [dict(state["row"])],
    )
    return db, state


def _stored(db):
    conn = sqlite3.connect(str(db))
    try:
        rows = conn.execute(
            "SELECT input_tokens, output_tokens, message_count, api_calls "
            "FROM session_log WHERE jsonl_path = 'hermes:sess-grow'"
        ).fetchall()
        daily = conn.execute(
            "SELECT COALESCE(SUM(total_input),0), COALESCE(SUM(total_output),0), "
            "COALESCE(SUM(session_count),0) FROM daily_stats"
        ).fetchone()
        return rows, daily
    finally:
        conn.close()


def test_later_collect_updates_totals_of_mid_session_row(env):
    db, state = env
    assert measure._collect_hermes_sessions(quiet=True) == 1
    rows, _ = _stored(db)
    assert rows == [(10_000, 1_000, 6, 3)]

    # The session keeps running: more messages and usage land in state.db.
    state["row"] = _row(message_count=20, api_call_count=10,
                        input_tokens=55_000, output_tokens=7_000,
                        ended_at=NOW)
    assert measure._collect_hermes_sessions(quiet=True) == 0
    rows, daily = _stored(db)
    assert rows == [(55_000, 7_000, 20, 10)], "totals froze at the mid-session collect"
    # Replaced, not added: one session, full-session totals in the aggregates.
    assert daily == (55_000, 7_000, 1)

    # A repeat collect with the same snapshot is a no-op (no double count).
    assert measure._collect_hermes_sessions(quiet=True) == 0
    rows, daily = _stored(db)
    assert rows == [(55_000, 7_000, 20, 10)]
    assert daily == (55_000, 7_000, 1)


def test_stale_collect_does_not_overwrite_final_rollup(env, monkeypatch):
    db, state = env
    # Final rollup at session end writes the full session.
    state["row"] = _row(message_count=20, api_call_count=10,
                        input_tokens=55_000, output_tokens=7_000, ended_at=NOW)
    monkeypatch.setattr(measure, "_HERMES_ROLLUP_CONTEXT", {"sess-grow": 40_000},
                        raising=False)
    assert measure._collect_hermes_sessions(quiet=True) == 1
    monkeypatch.setattr(measure, "_HERMES_ROLLUP_CONTEXT", {}, raising=False)

    # A dashboard collect that read state.db earlier (partial snapshot) lands late.
    state["row"] = _row()
    assert measure._collect_hermes_sessions(quiet=True) == 0
    rows, daily = _stored(db)
    assert rows == [(55_000, 7_000, 20, 10)], "stale partial snapshot clobbered the rollup"
    assert daily[:2] == (55_000, 7_000)

    # Mixed snapshot (more messages but fewer tokens) is also not trusted.
    state["row"] = _row(message_count=25, api_call_count=10,
                        input_tokens=50_000, output_tokens=7_000)
    measure._collect_hermes_sessions(quiet=True)
    rows, _ = _stored(db)
    assert rows == [(55_000, 7_000, 20, 10)]


def test_concurrent_newer_hermes_snapshot_is_not_overwritten(env):
    db, _state = env
    assert measure._collect_hermes_sessions(quiet=True) == 1
    conn = sqlite3.connect(str(db))
    parsed = measure.hermes_session.normalize_session(
        _row(message_count=10, api_call_count=5, input_tokens=20_000, output_tokens=2_000))
    class RacingConnection:
        def __getattr__(self, name): return getattr(conn, name)
        def execute(self, sql, *args):
            result = conn.execute(sql, *args)
            if sql.startswith("SELECT message_count, input_tokens"):
                old = result.fetchone()
                conn.execute("UPDATE session_log SET message_count=20,input_tokens=55000,output_tokens=7000,api_calls=10 WHERE jsonl_path='hermes:sess-grow'")
                return type("OldRow", (), {"fetchone": lambda self: old})()
            return result
    assert not measure._hermes_refresh_session_totals(RacingConnection(), "hermes:sess-grow", parsed)
    assert conn.execute("SELECT input_tokens,output_tokens,message_count,api_calls FROM session_log").fetchone() == (55_000, 7_000, 20, 10)
    conn.close()


def _tool_call(tool, args):
    return {"function": {"name": tool, "arguments": args}}


def _skill_rows(db):
    with closing(sqlite3.connect(str(db))) as conn:
        return conn.execute("SELECT skill, session_count, invocations FROM skill_daily ORDER BY skill").fetchall()


def test_collect_reports_skill_loads_from_live_state_db(tmp_path, monkeypatch, capsys):
    state_db = tmp_path / "state.db"
    trends_db = tmp_path / "trends.db"
    monkeypatch.setattr(hermes_state, "state_db_path", lambda: state_db)
    monkeypatch.setattr(measure, "TRENDS_DB", trends_db)
    monkeypatch.setattr(measure, "SNAPSHOT_DIR", tmp_path)
    monkeypatch.setattr(measure, "detect_runtime", lambda: "hermes")
    call = _tool_call("skill_view", json.dumps({"name": "notes"}))
    with closing(sqlite3.connect(str(state_db))) as writer:
        writer.execute("CREATE TABLE sessions (id TEXT, model TEXT, started_at REAL, input_tokens INTEGER)")
        writer.execute("INSERT INTO sessions VALUES ('sess-grow', 'gpt-4o', ?, 10000)", (time.time() - 60,))
        writer.execute("CREATE TABLE messages (session_id TEXT, role TEXT, tool_calls TEXT)")
        writer.commit()
        writer.execute("PRAGMA journal_mode=WAL")
        assert measure._collect_hermes_sessions(days=7, quiet=True) == 1
        assert _skill_rows(trends_db) == []
        messages = [
            ("sess-grow", "assistant", json.dumps([call, _tool_call("skill_view", {"name": "notes"})])),
            ("sess-grow", "assistant", json.dumps([
                None, {"function": "invalid"}, _tool_call("skill_view", "invalid"),
                _tool_call("skill_view", {"name": "notes", "file_path": "guide.md"}),
                _tool_call("skill_manage", {"operations": [{"name": "unrelated", "action": "edit"}]}),
            ])),
            ("sess-grow", "assistant", "invalid skill_view JSON"),
            ("sess-grow", "user", json.dumps([call])),
            ("not-collected", "assistant", json.dumps([call])),
        ]
        writer.executemany("INSERT INTO messages VALUES (?, ?, ?)", messages)
        # A second session is visible only in the WAL. Its load is counted once.
        writer.execute("INSERT INTO sessions VALUES ('wal-session', 'gpt-4o', ?, 10000)", (time.time(),))
        writer.execute("INSERT INTO messages VALUES ('wal-session', 'assistant', ?)", (json.dumps([call]),))
        writer.commit()
        assert measure._collect_hermes_sessions(days=7, quiet=True) == 1
        assert _skill_rows(trends_db) == [("notes", 2, 3)]
        assert measure._collect_hermes_sessions(days=7, quiet=True) == 0
        measure.usage_trends(days=7)
        report = capsys.readouterr().out
        assert "No skill invocations" not in report
        assert any("notes" in line and "2 sessions" in line for line in report.splitlines())
        monkeypatch.setattr(measure, "_HERMES_ROLLUP_SKILLS", {"sess-grow": {"notes": 2, "hook-only": 1}}, raising=False)
        measure._collect_hermes_sessions(days=7, quiet=True)
        assert _skill_rows(trends_db) == [("hook-only", 1, 1), ("notes", 2, 3)]
        # An older/missing message view must not erase retained counts.
        writer.execute("DROP TABLE messages")
        writer.commit()
        monkeypatch.setattr(measure, "_HERMES_ROLLUP_SKILLS", {})
        measure._collect_hermes_sessions(days=7, quiet=True)
        assert _skill_rows(trends_db) == [("hook-only", 1, 1), ("notes", 2, 3)]


def test_report_counts_in_window_skill_views_for_pre_window_session(tmp_path, monkeypatch):
    state_db = tmp_path / "state.db"
    trends_db = tmp_path / "trends.db"
    monkeypatch.setattr(hermes_state, "state_db_path", lambda: state_db)
    monkeypatch.setattr(measure, "TRENDS_DB", trends_db)
    monkeypatch.setattr(measure, "SNAPSHOT_DIR", tmp_path)
    monkeypatch.setattr(measure, "detect_runtime", lambda: "hermes")
    now = time.time()
    with closing(sqlite3.connect(str(state_db))) as writer:
        writer.execute("CREATE TABLE sessions (id TEXT, model TEXT, started_at REAL, input_tokens INTEGER)")
        writer.execute("INSERT INTO sessions VALUES ('old', 'gpt-4o', ?, 10000)", (now - 20 * 86400,))
        writer.execute("CREATE TABLE messages (session_id TEXT, role TEXT, tool_calls TEXT, timestamp REAL)")
        for ago, skill in ((19, "outside"), (2, "inside"), (1, "inside")):
            payload = json.dumps([_tool_call("skill_view", {"name": skill})])
            writer.execute("INSERT INTO messages VALUES ('old', 'assistant', ?, ?)", (payload, now - ago * 86400))
        writer.commit()
    measure._collect_hermes_sessions(days=7, quiet=True)
    report = measure._collect_trends_from_db(7)
    assert report is not None and report["skills"]["used"] == {"inside": 1}
    assert report["total_input_tokens"] == 0  # Session totals have no dated token evidence.
    assert _skill_rows(trends_db) == [("inside", 1, 1), ("inside", 1, 1)]
    measure._collect_hermes_sessions(days=7, quiet=True)
    assert measure._collect_trends_from_db(7)["skills"]["used"] == {"inside": 1}
    assert _skill_rows(trends_db) == [("inside", 1, 1), ("inside", 1, 1)]


def _stored_cost(db):
    with closing(sqlite3.connect(str(db))) as conn:
        return conn.execute(
            "SELECT cost_usd, cost_source FROM session_log WHERE jsonl_path = 'hermes:sess-grow'"
        ).fetchall()


def test_collect_persists_hermes_cost_and_refreshes_it(env):
    # PR #379: the Hermes INSERT predates the cost columns, so every Hermes
    # session showed $0 on the dashboard and in before/after savings.
    db, state = env
    state["row"] = _row(estimated_cost_usd=0.42, cost_status="estimated")
    assert measure._collect_hermes_sessions(quiet=True) == 1
    assert _stored_cost(db) == [(0.42, "hermes_estimated")]

    # The session grows; the refreshed row carries the newer cost too.
    state["row"] = _row(message_count=20, api_call_count=10,
                        input_tokens=55_000, output_tokens=7_000, ended_at=NOW,
                        estimated_cost_usd=0.9, cost_status="estimated")
    measure._collect_hermes_sessions(quiet=True)
    assert _stored_cost(db) == [(0.9, "hermes_estimated")]


def test_collect_prices_hermes_session_without_a_hermes_estimate(env):
    db, _state = env
    assert measure._collect_hermes_sessions(quiet=True) == 1
    [(cost, source)] = _stored_cost(db)
    assert source == "to_pricing_fallback"
    assert cost is not None and cost > 0


def test_rows_from_before_the_cost_fix_get_their_cost_backfilled(env):
    """#379 follow-up: a finished session's totals never move again, so a row
    written before the cost columns were persisted must still get its cost."""
    db, state = env
    state["row"] = _row(ended_at=NOW)
    assert measure._collect_hermes_sessions(quiet=True) == 1
    with closing(sqlite3.connect(str(db))) as conn:
        conn.execute("UPDATE session_log SET cost_usd = NULL, cost_source = NULL "
                     "WHERE jsonl_path = 'hermes:sess-grow'")
        conn.commit()
    assert measure._collect_hermes_sessions(quiet=True) == 0
    with closing(sqlite3.connect(str(db))) as conn:
        cost, source = conn.execute("SELECT cost_usd, cost_source FROM session_log "
                                    "WHERE jsonl_path = 'hermes:sess-grow'").fetchone()
    assert cost is not None and cost > 0 and source
