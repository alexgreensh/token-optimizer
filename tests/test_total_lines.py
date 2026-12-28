"""What may stand in the total: every saving once, no guess beside a counted one (5.13.89)."""
import json
import sqlite3
from datetime import datetime

from test_quality_filter_audit import _big_session, _seed_db, measure, stamp_activity  # noqa: F401

NOW = datetime.now().isoformat()


def _saved(tmp, *rows):
    """A ledger's booked savings: (event type, tokens, dollars, session, detail)."""
    with sqlite3.connect(f"{tmp}/trends.db") as conn:
        conn.execute("DROP TABLE compression_events")  # the seeded one is a stub, the product makes its own
        conn.executemany(
            "INSERT INTO savings_events (timestamp, event_type, tokens_saved, cost_saved_usd, session_id, "
            "session_uuid, detail, model) VALUES (?,?,?,?,?,?,?,'claude-opus-4-8')",
            [(NOW, kind, tokens, usd, sid, sid, json.dumps(detail or {})) for kind, tokens, usd, sid, detail in rows])
    conn.close()


def _total_of(mod, summary):
    return mod._action_savings_components(summary, {"available": True, "reread_usd": 0})["total_usd"]


def _total(mod):
    return _total_of(mod, mod._get_merged_savings(days=30))


def test_started_subagents_add_nothing_to_the_total(measure):  # noqa: F811
    """Their savings are booked like any other. A share of the average per subagent counted them twice."""
    totals = {}
    for helpers in (0, 50):
        mod, tmp = measure
        _seed_db(tmp, [_big_session(subagents_json={"general-purpose": helpers}) for _ in range(4)])
        _saved(tmp, ("structure_map", 400_000, 2.0, "s1", None))
        summary = mod._get_merged_savings(days=30)
        assert summary["total_tokens"] == 400_000
        totals[helpers] = _total(mod)
    assert totals[50] == totals[0]


def test_searches_nobody_saw_avoided_add_nothing_to_the_total(measure):  # noqa: F811
    """Fewer reads in sessions we answered are no proof that we saved the others' reads."""
    totals = {}
    for reads in (0, 10):
        mod, tmp = measure
        _seed_db(tmp, [_big_session() for _ in range(8)])
        with sqlite3.connect(f"{tmp}/trends.db") as conn:
            conn.execute("UPDATE session_log SET daily_usage_json = NULL, "
                         "tool_calls_json = CASE WHEN rowid > 4 THEN ? ELSE '{}' END",
                         (json.dumps({"Read": reads}),))
            stamp_activity(conn)
        conn.close()
        _saved(tmp, *[("tool_archive", 100_000, 1.0, str(n), None) for n in range(4)])
        totals[reads] = _total(mod)
    assert totals[10] == totals[0]


def test_a_summary_from_an_older_version_brings_no_guess_back(measure):  # noqa: F811
    mod, _tmp = measure
    old = {"total_cost_usd": 5.0, "uncaptured_runtime": {"cost_saved_usd": 700.0},
           "retrieval_serve": {"cost_saved_usd": 900.0, "served_sessions": 3}}
    assert _total_of(mod, old) == 5.0
