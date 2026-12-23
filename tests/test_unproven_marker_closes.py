"""Marker rows of early versions prove no shorter text. They come off the stored balance once, with their own reason."""
from datetime import datetime, timedelta, timezone

import pytest

from test_copied_sessions_closes import REASON as COPIES, _book
from test_counted_closes import add, closes, ledger, measure  # noqa: F401
from _measure import structural_dedupe

NOW = datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc)
DAY, LATER = "2026-05-06", "2026-05-20"    # the ledger counts its own rows from May 2026 on
REASON = "Some results from early versions were counted without proof that they were shortened."
OWN = closes.selected_rows


def _with_markers(facade, conn):
    """What an older version selected: the marker rows count too."""
    rows, stored, *rest = OWN(facade, conn)
    have = {id(row) for row in rows}
    return ([*rows, *(row for row in stored.values() if row["source"] == "mk" and id(row) not in have)], stored, *rest)


def _marker(conn, key, day, usd, basis="estimated_marker"):
    add(conn, key, day, usd, session="early")
    with conn:
        conn.execute("UPDATE counted_reread SET source='mk', "
                     "pricing_detail=json_set(pricing_detail, '$.magnitude_basis', ?) WHERE event_key=?", (basis, key))


def _refresh(conn, total=None, days=0):
    since = None if total is None else {"install_date": "2026-03-03", "all_in": {"total_usd": total}}
    return closes.refresh(measure, conn, NOW + timedelta(days=days), since_install=since)


def _forget(conn, *keys):
    with conn:
        conn.executemany("DELETE FROM token_optimizer_meta WHERE key=?", [(key,) for key in keys])


@pytest.fixture
def upgraded(ledger, monkeypatch, tmp_path):
    """An older version closed 40 + 15 of markers and 7 of its own. The copies correction has already run."""
    transcript = tmp_path / "early.jsonl"
    transcript.write_text("{}\n")
    _book(ledger, 3, "other", "call2", 7, requests=2, day=DAY)
    with ledger:
        ledger.execute("INSERT INTO session_log(date, session_uuid, jsonl_path) VALUES (?, 'early', ?)", (DAY, str(transcript)))
    _marker(ledger, "mk:early:1", DAY, 40)
    _marker(ledger, "mk:early:2", LATER, 15)
    with monkeypatch.context() as old:
        old.setattr(closes, "selected_rows", _with_markers)
        assert _refresh(ledger, 170)["usd"] == 62
    _forget(ledger, "unproven_markers_corrected")
    return ledger


def _counted(conn):
    return conn.execute("SELECT day, from_usd, to_usd, reason_code FROM counted_corrections ORDER BY day, id").fetchall()


def test_they_come_off_once_also_after_the_copies_correction(upgraded):
    assert upgraded.execute("SELECT 1 FROM token_optimizer_meta WHERE key='copied_sessions_corrected'").fetchone()
    result = _refresh(upgraded)
    assert (result["usd"], result["held_days"]) == (7, 0)
    assert _counted(upgraded) == [(DAY, 47, 7, "unproven_markers"), (LATER, 15, 0, "unproven_markers")]
    correction = closes.total(upgraded)["last_correction"]
    assert (correction["reason"], correction["delta_usd"]) == (REASON, -55)
    assert _refresh(upgraded, days=30)["usd"] == 7
    assert len(_counted(upgraded)) == 2


def test_every_other_drop_of_that_day_keeps_its_seven_days(upgraded):
    with upgraded:
        upgraded.execute("UPDATE counted_reread SET oneshot_usd=2 WHERE event_key='ce:3'")
    result = _refresh(upgraded)
    assert (result["usd"], result["held_days"]) == (7, 1)
    assert _refresh(upgraded, days=6)["usd"] == 7
    assert _refresh(upgraded, days=7)["usd"] == 2


def test_since_install_falls_by_exactly_them_although_session_files_are_gone(upgraded, tmp_path):
    (tmp_path / "early.jsonl").unlink()
    _refresh(upgraded, 100)
    balance = closes.total_overall(upgraded)
    assert (balance["usd"], balance["last_correction"]["delta_usd"]) == (115, -55)
    assert balance["last_correction"]["reason"] == REASON
    _refresh(upgraded, 100, days=8)
    assert closes.total_overall(upgraded)["usd"] == 115
    assert upgraded.execute("SELECT count(*) FROM overall_corrections").fetchone()[0] == 1


def test_an_update_from_far_back_takes_copies_and_markers_off_together(ledger, monkeypatch):
    _book(ledger, 1, "long", "call1", 40, requests=9)
    _book(ledger, 2, "short", "call1", 30, requests=2)
    _marker(ledger, "mk:early:1", DAY, 15)
    with monkeypatch.context() as old:
        old.setattr(closes, "selected_rows", _with_markers)
        old.setattr(structural_dedupe, "copied_booking_filter", lambda alias, table: "1=1")
        assert _refresh(ledger, 170)["usd"] == 85
    _forget(ledger, "copied_sessions_corrected", "unproven_markers_corrected")
    for view in ("counted_savings_events", "counted_compression_events"):
        ledger.execute(f"DROP VIEW IF EXISTS temp.{view}")
    assert _refresh(ledger, 125)["usd"] == 40
    balance = closes.total_overall(ledger)
    assert (balance["usd"], balance["last_correction"]["delta_usd"]) == (125, -45)
    assert balance["last_correction"]["reason"] == f"{COPIES} {REASON}"


def test_a_balance_that_never_held_them_is_not_lowered(ledger):
    _book(ledger, 3, "other", "call2", 7, requests=2, day=DAY)
    _marker(ledger, "mk:early:1", DAY, 40)
    assert _refresh(ledger, 107)["usd"] == 7
    _refresh(ledger, 100, days=1)                      # an ordinary drop, held like any other
    balance = closes.total_overall(ledger)
    assert (balance["usd"], balance["held_days"], balance["last_correction"]) == (107, 1, None)
    assert _counted(ledger) == []


def test_a_marker_claude_received_stays(upgraded):
    _marker(upgraded, "mk:early:result_pointer:0", DAY, 4, basis="result_pointer")
    assert _refresh(upgraded)["usd"] == 11
    assert closes.total(upgraded)["last_correction"]["delta_usd"] == -51


def test_another_tools_ledger_loses_them_only_once(upgraded, monkeypatch, tmp_path):
    monkeypatch.setattr(measure, "CLAUDE_DIR", tmp_path / "claude")
    monkeypatch.setattr(measure, "detect_runtime", lambda: "codex")
    with upgraded:
        upgraded.execute("UPDATE counted_reread SET oneshot_usd=2 WHERE event_key='ce:3'")
    result = _refresh(upgraded)
    assert (result["usd"], result["held_days"]) == (7, 1)
    assert {row[3] for row in _counted(upgraded)} == {"foreign_runtime"}
