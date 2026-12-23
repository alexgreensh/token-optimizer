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
