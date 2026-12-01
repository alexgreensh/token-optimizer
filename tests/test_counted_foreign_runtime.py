"""A ledger owned by another runtime must not hold Claude transcript savings.

The pre-ledger marker backfill reads Claude Code's transcripts. It used to run
under every runtime, so a Codex ledger booked Claude's repeat reads.
"""
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from test_counted_closes import add, ledger, closes, headline, measure  # noqa: F401

NOW = datetime(2026, 11, 29, 10, 0, tzinfo=timezone.utc)


def _bad_ledger(ledger, monkeypatch, tmp_path):
    """A Codex ledger that already closed Claude marker rows."""
    monkeypatch.setattr(measure, "detect_runtime", lambda: "claude")
    monkeypatch.setattr(measure, "CLAUDE_DIR", tmp_path / "claude")
    add(ledger, "mk:a:0", "2025-02-03", 4.0, 60.0)   # only Claude rows that day
    add(ledger, "mk:b:0", "2025-02-17", 1.0, 10.0)   # mixed day
    closes.refresh(measure, ledger, NOW)
    # The runtime's own row: a later credit of 3 + 2 = 5 on the mixed day.
    add(ledger, "ce:901", "2025-02-17", 3.0, 2.0)
    with ledger:
        ledger.execute("UPDATE counted_reread SET source='ce' WHERE event_key='ce:901'")
    monkeypatch.setattr(measure, "_counted_candidate_events", lambda conn: [("ce:901",)])
    closes.refresh(measure, ledger, NOW)
    # 4+60 on 02-03; 1+10 from Claude plus 3+2 of its own on 02-17.
    assert dict(ledger.execute("SELECT day, usd FROM counted_day_close")) == {
        "2025-02-03": 64.0, "2025-02-17": 16.0}


def test_backfill_writes_nothing_under_another_runtime(ledger, monkeypatch, tmp_path):
    projects = tmp_path / "claude" / "projects" / "-p"
    projects.mkdir(parents=True)
    seen = []
    monkeypatch.setattr(measure, "CLAUDE_DIR", tmp_path / "claude")
    monkeypatch.setattr(measure, "detect_runtime", lambda: "codex")
    monkeypatch.setattr(measure, "_counted_stored_rows", lambda conn: seen.append(1) or {})
    stats = measure._counted_marker_backfill(ledger, quiet=True)
    assert stats == {"files_scanned": 0, "rows_written": 0, "done": True}
    assert not seen, "the Claude ledger era must not be opened at all"


def test_stored_claude_rows_leave_the_codex_totals(ledger, monkeypatch):
    add(ledger, "mk:a:0", "2025-02-03", 4.0, 60.0)
    monkeypatch.setattr(measure, "detect_runtime", lambda: "codex")
    assert closes.per_day(measure, ledger) == {}
    assert measure._counted_cumulative_summary()["total_usd"] == 0
    assert ledger.execute("SELECT COUNT(*) FROM counted_reread").fetchone()[0] == 1, "nothing is deleted"


def test_locked_days_are_corrected_once_and_recorded(ledger, monkeypatch, tmp_path):
    _bad_ledger(ledger, monkeypatch, tmp_path)
    monkeypatch.setattr(measure, "detect_runtime", lambda: "codex")
    result = closes.refresh(measure, ledger, NOW + timedelta(hours=1))
    # 02-03 had only Claude rows: 64 - 64 = 0. 02-17: 16 - 11 = 5 stays.
    assert dict(ledger.execute("SELECT day, usd FROM counted_day_close")) == {
        "2025-02-03": 0.0, "2025-02-17": 5.0}
    assert result["usd"] == 5 and result["held_days"] == 0 and result["corrections_written"] == 2
    # Both days held tokens + reread_tokens: 2000 + 120000 and 2000 + 20000 of
    # Claude's. What is left is the runtime's own 2000 + 2 x 2000 = 6000.
    assert result["tokens"] == 6000
    rows = ledger.execute("SELECT day, from_usd, to_usd, reason_code FROM counted_corrections ORDER BY day").fetchall()
    assert rows == [("2025-02-03", 64.0, 0.0, "foreign_runtime"), ("2025-02-17", 16.0, 5.0, "foreign_runtime")]
    # 02-03 is empty now, so the subtotal starts at the runtime's own first day.
    assert result["since"] == "2025-02-17"
    again = closes.refresh(measure, ledger, NOW + timedelta(days=30))
    assert again["usd"] == 5 and again["corrections_written"] == 0


def test_claude_ledger_is_untouched(ledger, monkeypatch, tmp_path):
    _bad_ledger(ledger, monkeypatch, tmp_path)
    result = closes.refresh(measure, ledger, NOW + timedelta(hours=1))
    assert result["usd"] == 80 and result["corrections_written"] == 0


def test_a_claude_owned_database_is_never_corrected_by_another_runtime(ledger, monkeypatch, tmp_path):
    """TOKEN_OPTIMIZER_RUNTIME can be set while the database is still Claude's."""
    _bad_ledger(ledger, monkeypatch, tmp_path)
    monkeypatch.setattr(measure, "detect_runtime", lambda: "codex")
    monkeypatch.setattr(measure, "CLAUDE_DIR", tmp_path)   # now holds trends.db
    result = closes.refresh(measure, ledger, NOW + timedelta(hours=1))
    assert result["usd"] == 80 and result["corrections_written"] == 0


def test_a_day_whose_rows_retention_removed_is_left_as_closed(ledger, monkeypatch, tmp_path):
    """No row says whose savings the day holds, so it is not guessed at."""
    _bad_ledger(ledger, monkeypatch, tmp_path)
    monkeypatch.setattr(measure, "detect_runtime", lambda: "codex")
    monkeypatch.setattr(measure, "_TRENDS_RETENTION_DAYS", 30)
    with ledger:
        # A Claude session id, which another runtime's session_log never has.
        ledger.execute("UPDATE counted_reread SET session_uuid='claude-sid' WHERE source='mk'")
    measure._prune_trends_db()
    assert ledger.execute("SELECT COUNT(*) FROM counted_reread WHERE source='mk'").fetchone()[0] == 0
    closes.refresh(measure, ledger, NOW + timedelta(hours=1))
    assert dict(ledger.execute("SELECT day, usd FROM counted_day_close"))["2025-02-03"] == 64.0
    assert ledger.execute("SELECT COUNT(*) FROM counted_corrections WHERE day='2025-02-03'").fetchone()[0] == 0


def test_a_closed_day_of_unpriced_foreign_rows_loses_its_tokens(ledger, monkeypatch, tmp_path):
    """Both dollar amounts are zero, so only the token balance changes; it is still recorded."""
    monkeypatch.setattr(measure, "detect_runtime", lambda: "claude")
    monkeypatch.setattr(measure, "CLAUDE_DIR", tmp_path / "claude")
    add(ledger, "mk:u:0", "2025-03-05", 0.0, 0.0)   # an unpriced Claude marker row
    closes.refresh(measure, ledger, NOW)
    closed = dict((d, (u, t)) for d, u, t in ledger.execute("SELECT day, usd, tokens FROM counted_day_close"))
    assert closed.get("2025-03-05") == (0.0, 2000)
    monkeypatch.setattr(measure, "detect_runtime", lambda: "codex")
    result = closes.refresh(measure, ledger, NOW + timedelta(hours=1))
    assert ledger.execute("SELECT usd, tokens FROM counted_day_close WHERE day='2025-03-05'").fetchone() == (0.0, 0)
    assert ledger.execute("SELECT from_usd, to_usd, reason_code FROM counted_corrections WHERE day='2025-03-05'"
                          ).fetchall() == [(0.0, 0.0, "foreign_runtime")]
    assert result["tokens"] == 0 and result["corrections_written"] == 1
