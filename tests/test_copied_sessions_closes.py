"""Copies an older version counted come off the stored balance at once, with their own reason."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from test_counted_closes import add, closes, headline, ledger, measure  # noqa: F401
from _measure import structural_dedupe, transcript_backfill

NOW = datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc)
DAY = "2026-10-05"
REASON = "Copies of the same session were counted more than once."


def _book(conn, event_id, sid, call, usd, *, requests, day=DAY):
    transcript_backfill.ensure_schema(conn)
    with conn:
        conn.execute("INSERT OR IGNORE INTO session_log(date, session_uuid, api_calls) VALUES (?, ?, ?)", (day, sid, requests))
        conn.execute("INSERT INTO compression_events(id, timestamp, session_id, session_uuid, feature, original_tokens, "
                     "compressed_tokens, verified, tier, origin, backfill_key) VALUES (?, ?, ?, ?, 'bash_compress', 3000, 1000, 1, "
                     "'measured', 'transcript_backfill', ?)", (event_id, day + "T10:31:00", sid, sid, f"{sid}:{call}"))
    add(conn, f"ce:{event_id}", day, usd, session=sid)
    with conn:
        conn.execute("UPDATE counted_reread SET source='ce' WHERE event_key=?", (f"ce:{event_id}",))


def _refresh(conn, total=None, days=0, **state):
    since = None if total is None else {"install_date": "2026-09-01", "all_in": dict(state, total_usd=total)}
    return closes.refresh(measure, conn, NOW + timedelta(days=days), since_install=since)


@pytest.fixture
def upgraded(ledger, monkeypatch):
    """A history an older version closed with every copy in it: 40 + 30 + 7, all in 170."""
    conn = ledger
    _book(conn, 1, "long", "call1", 40, requests=9)
    _book(conn, 2, "short", "call1", 30, requests=2)
    _book(conn, 3, "other", "call2", 7, requests=2)
    with monkeypatch.context() as old:
        old.setattr(structural_dedupe, "copied_booking_filter", lambda alias, table: "1=1")
        assert _refresh(conn, 170)["usd"] == 77
    with conn:
        conn.execute("DELETE FROM token_optimizer_meta WHERE key='copied_sessions_corrected'")
        for view in ("counted_savings_events", "counted_compression_events"):
            conn.execute(f"DROP VIEW IF EXISTS temp.{view}")
    return conn


def _counted(conn):
    return conn.execute("SELECT day, from_usd, to_usd, reason_code FROM counted_corrections ORDER BY id").fetchall()


def test_the_copy_comes_off_on_the_first_refresh_and_only_once(upgraded):
    result = _refresh(upgraded)
    assert (result["usd"], result["held_days"], result["tokens"]) == (47, 0, 4000)
    assert _counted(upgraded) == [(DAY, 77, 47, "copied_sessions")]
    assert closes.total(upgraded)["last_correction"]["reason"] == REASON
    assert _refresh(upgraded, days=30)["usd"] == 47
    assert len(_counted(upgraded)) == 1


def test_every_other_drop_of_that_day_keeps_its_seven_days(upgraded):
    with upgraded:
        upgraded.execute("UPDATE counted_reread SET oneshot_usd=2 WHERE event_key='ce:3'")
    result = _refresh(upgraded)
    assert (result["usd"], result["held_days"]) == (47, 1)
    assert _refresh(upgraded, days=6)["usd"] == 47
    assert _refresh(upgraded, days=7)["usd"] == 42
    assert [row[3] for row in _counted(upgraded)] == ["copied_sessions", "recount"]


def test_a_copy_whose_kept_booking_does_not_count_waits_like_any_drop(upgraded):
    with upgraded:
        upgraded.execute("UPDATE compression_events SET verified=0 WHERE id=1")
    result = _refresh(upgraded)
    assert (result["usd"], result["held_days"]) == (77, 1)
    assert _counted(upgraded) == []


def test_the_since_install_line_keeps_the_reason_in_its_long_form(upgraded, monkeypatch):
    monkeypatch.setattr(headline, "_today", NOW.date)      # the line names corrections of the last 14 days
    _refresh(upgraded, 140)
    line = headline.build_overall(measure, upgraded)
    assert (line["usd"], line["held_days"], line["last_correction"]["delta_usd"]) == (140, 0, -30)
    assert line["last_correction"]["reason"] == REASON
    assert line["display"]["long"].endswith(REASON) and "lower" not in line["display"]["short"]
    _refresh(upgraded, 140, days=1)
    assert closes.total_overall(upgraded)["usd"] == 140
    assert upgraded.execute("SELECT count(*) FROM overall_corrections").fetchone()[0] == 1


def test_since_install_an_unexplained_rest_is_still_held(upgraded):
    _refresh(upgraded, 125)
    balance = closes.total_overall(upgraded)
    assert (balance["usd"], balance["held_days"]) == (140, 1)
    _refresh(upgraded, 125, days=7)
    assert closes.total_overall(upgraded)["usd"] == 125


def test_a_total_that_rose_meanwhile_is_not_lowered(upgraded):
    _refresh(upgraded, 180)
    balance = closes.total_overall(upgraded)
    assert (balance["usd"], balance["last_correction"]) == (180, None)


def test_a_page_without_the_full_total_leaves_the_correction_waiting(upgraded):
    _refresh(upgraded)
    _refresh(upgraded, 140, days=1)
    balance = closes.total_overall(upgraded)
    assert (balance["usd"], balance["last_correction"]["reason"]) == (140, REASON)


def test_both_reasons_show_when_own_costs_come_off_on_the_same_day(upgraded):
    _refresh(upgraded, 120, costs_counted=True)
    balance = closes.total_overall(upgraded)
    assert (balance["usd"], balance["last_correction"]["delta_usd"]) == (120, -50)
    assert balance["last_correction"]["reason"] == REASON + " Token Optimizer's own cost is now counted in every session."


def test_a_history_without_copies_gets_no_correction(ledger):
    _book(ledger, 1, "one", "call1", 40, requests=9)
    _refresh(ledger, 40)
    _refresh(ledger, 40, days=1)
    assert _counted(ledger) == [] and closes.total_overall(ledger)["last_correction"] is None
    assert json.loads(ledger.execute("SELECT value FROM token_optimizer_meta WHERE key='copied_sessions_corrected'").fetchone()[0]) == {}
