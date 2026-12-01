"""The headline note covers a whole correction batch, not its last day."""
from datetime import timedelta

import pytest

from test_counted_closes import add, ledger, closes, headline, measure  # noqa: F401
from test_counted_foreign_runtime import NOW, _bad_ledger


def test_one_batch_shares_a_stamp_and_the_note_sums_it(ledger, monkeypatch, tmp_path):
    _bad_ledger(ledger, monkeypatch, tmp_path)
    monkeypatch.setattr(measure, "detect_runtime", lambda: "codex")
    closes.refresh(measure, ledger, NOW + timedelta(hours=1))
    stamps = ledger.execute("SELECT DISTINCT applied_at FROM counted_corrections").fetchall()
    assert len(stamps) == 1
    # 64 -> 0 and 16 -> 5: 64 + 11 = 75 came off. The last day alone is 11.
    assert closes.total(ledger)["last_correction"]["delta_usd"] == pytest.approx(-75)
    assert len(closes.corrections(ledger, NOW + timedelta(days=1))) == 2, "the list keeps each day"


def test_a_later_batch_and_another_reason_are_not_mixed_in(ledger, monkeypatch, tmp_path):
    _bad_ledger(ledger, monkeypatch, tmp_path)
    for day, stamp, before, after, code in (
            ("2026-03-01", "2026-11-01T00:00:00+00:00", 9, 0, "recount"),
            ("2026-03-02", "2026-11-02T00:00:00+00:00", 5, 0, "recount"),
            ("2026-03-03", "2026-11-02T00:00:00+00:00", 3, 1, "repricing"),
            ("2026-03-04", "2026-11-02T00:00:00+00:00", 8, 4, "repricing")):
        closes._write_correction(ledger, "counted", day, stamp, before, after, (code, "x"))
    # Newest stamp, newest row's reason: (1 - 3) + (4 - 8) = -6.
    assert closes.total(ledger)["last_correction"]["delta_usd"] == pytest.approx(-6)
