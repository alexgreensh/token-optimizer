"""A session counted while it is still open is brought up to date by the next count.

Synthetic data only. The first count used to be final, so a loss that came later was dropped.
"""
from __future__ import annotations

from datetime import timedelta
import json

from test_tool_loading import CORE, MODEL, NOW, conn, facade, measure, receipt, reply, shape, tool, write  # noqa: F401

from _measure import booked_rows, lever_materialize, lever_savings, skill_listing_savings, tool_loading

OPEN = "11111111-1111-4111-8111-111111111111"
WHOLE = "22222222-2222-4222-8222-222222222222"
ROW = ("SELECT id, timestamp, tokens_saved, cost_saved_usd, detail FROM savings_events "
       "WHERE event_type = 'tool_schema_deferral' AND session_uuid = ?")


def requests(rows):
    return [dict(r, requestId="req_" + r["message"]["id"]) if r["type"] == "assistant" else r for r in rows]


def count(facade, conn, home, sid, rows):  # noqa: F811
    path = write(home, sid, rows)
    receipt(facade, sid, ["Workflow"])
    lever_materialize.enqueue_session(facade.SNAPSHOT_DIR, session_uuid=sid, transcript_path=path, project="-tmp-proj")
    stats = lever_materialize.drain_queue(facade, conn)
    assert stats["applied"] == 1, stats
    return conn.execute(ROW, (sid,)).fetchall()


def session(tag=""):
    warm = requests([shape(CORE, ["Workflow"])] + [
        reply(f"{tag}m{i}", NOW + timedelta(seconds=i), cr=20000) for i in range(10)])
    # Another model each time: its cache may have held the whole list, so writing ours is charged in full.
    cold = requests([reply(f"{tag}c{i}", NOW + timedelta(seconds=100 + i), w1=20000, model=("claude-opus-4-6", MODEL)[i % 2])
                     for i in range(5)])
    return warm, cold


def remember(conn):  # noqa: F811
    tool_loading.remember(conn, "earlier", {
        "front": {"Workflow": [3050, len(tool("Workflow")["description"])]}, "started": 1.0, "used": {}}, {})
    conn.commit()


def test_a_loss_after_the_first_count_reaches_the_row(facade, conn, tmp_path):  # noqa: F811
    remember(conn)
    warm, cold = session()
    first = count(facade, conn, tmp_path, OPEN, warm)
    assert len(first) == 1 and first[0][3] > 0
    after = count(facade, conn, tmp_path, OPEN, warm + cold)
    other_warm, other_cold = session("w")
    truth = count(facade, conn, tmp_path, WHOLE, other_warm + other_cold)
    assert len(after) == 1 and after[0][0] == first[0][0], "the same row, not a second one"
    assert after[0][3] < 0
    assert after[0][2:4] == truth[0][2:4], "two counts end where one count of the whole session ends"
    assert json.loads(after[0][4])["requests"] == 15
    assert after[0][1] == first[0][1], "the timestamp finds the row in savings_voids"


def test_a_replay_and_a_shorter_transcript_change_nothing(facade, conn, tmp_path):  # noqa: F811
    remember(conn)
    warm, cold = session()
    whole = count(facade, conn, tmp_path, OPEN, warm + cold)
    facts = tool_loading.materialize(facade, conn, session_uuid=OPEN, transcript=write(tmp_path, OPEN, warm + cold))
    assert facts["inserted"] == 0 and conn.execute(ROW, (OPEN,)).fetchall() == whole
    assert count(facade, conn, tmp_path, OPEN, warm) == whole


def book(conn, usd, requests=None, *, key="k", sid=OPEN, kind="cache_ttl_policy_estimated", **extra):  # noqa: F811
    detail = {"tier": "estimated"} if requests is None else {"tier": "estimated", "requests": requests}
    lever_savings.ensure_schema(conn)
    return booked_rows.book(
        conn, timestamp="2026-12-01T10:00:00", event_type=kind, tokens_saved=1, cost_saved_usd=usd,
        session_id=sid, session_uuid=sid, detail=detail, model="m", idempotency_key=key, origin="test", **extra)


def value(conn, key="k"):  # noqa: F811
    return conn.execute("SELECT cost_saved_usd FROM savings_events WHERE backfill_key = ?", (key,)).fetchone()[0]


def test_only_a_fuller_count_of_the_same_session_moves_a_row(conn):  # noqa: F811
    assert book(conn, 1.0, 5) == booked_rows.INSERTED
    assert book(conn, 9.0, 5) == booked_rows.SAME
    assert book(conn, 9.0, 4) == booked_rows.SAME
    assert book(conn, 9.0) == booked_rows.SAME
    assert book(conn, 9.0, 8, sid=WHOLE) == booked_rows.SAME
    assert book(conn, 9.0, 8, kind="other") == booked_rows.SAME
    assert book(conn, 9.0, 8, frozen=True) == booked_rows.SAME
    assert value(conn) == 1.0
    assert book(conn, -2.0, 6) == booked_rows.GREW
    assert value(conn) == -2.0


def test_a_reversed_listing_row_stays_reversed(facade, conn):  # noqa: F811
    lever_savings.ensure_schema(conn)
    key = f"lever:skill_listing:obs:{OPEN}"

    def listing(usd, n):
        return skill_listing_savings._insert_verified(
            conn, timestamp="2026-12-01T10:00:00", event_type=skill_listing_savings.EVENT_OBSERVED,
            tokens_saved=10, cost_saved_usd=usd, session_id=OPEN, session_uuid=OPEN,
            detail={"tier": "measured", "requests": n}, model="m", idempotency_key=key)

    assert listing(1.0, 3) == booked_rows.INSERTED
    assert listing(2.0, 6) == booked_rows.GREW
    assert skill_listing_savings.record_reversal(conn, original_key=key)["inserted"] == 1
    assert listing(5.0, 9) == booked_rows.SAME
    assert conn.execute("SELECT SUM(cost_saved_usd) FROM savings_events").fetchone()[0] == 0


def test_the_restore_note_is_shown_but_not_added(facade):  # noqa: F811
    """The longer note it is compared with was never sent, so nobody was spared paying for it."""
    base = {"total_cost_usd": 0.0}
    row = {"events": 1, "cost_saved_usd": 0.105}
    with_row = facade._action_savings_components(dict(base, postcompact_restore_savings=row))
    assert with_row["total_usd"] == facade._action_savings_components(base)["total_usd"]
    assert "postcompact_restore_savings" not in with_row["estimates_usd"]
    reread = facade._action_savings_components(dict(base, postcompact_reread_savings=row))
    assert reread["estimates_usd"]["postcompact_reread_savings"] == 0.105
