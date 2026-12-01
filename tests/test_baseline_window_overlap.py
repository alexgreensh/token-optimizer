"""The baseline and the current window never share a day."""
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"))

from _measure import baseline_provenance as bp, pilot_report  # noqa: E402

F = SimpleNamespace(datetime=datetime, timedelta=timedelta)


# cutoff = today - 30 days, computed by hand on a calendar.
@pytest.mark.parametrize("today,label,cutoff,first", [
    ("2026-12-01", "2026-11", "2026-11-01", "2026-12-01"),   # Nov has 30 days: Nov 1 is in the window
    ("2026-12-02", "2026-11", "2026-11-02", "2026-12-01"),   # 2nd: Nov 2..30 still overlap
    ("2026-12-15", "2026-11", "2026-11-15", "2026-12-01"),
    ("2026-12-30", "2026-11", "2026-11-30", "2026-12-01"),   # one shared day, Nov 30
    ("2026-12-31", "2026-11", "2026-12-01", None),           # window opens the day after
    ("2026-03-01", "2026-02", "2026-01-30", "2026-03-01"),   # Feb 2026 has 28 days
    ("2026-03-30", "2026-02", "2026-02-28", "2026-03-01"),
    ("2026-03-31", "2026-02", "2026-03-01", None),
    ("2028-03-30", "2028-02", "2028-02-29", "2028-03-01"),   # leap: Feb 29 is the shared day
    ("2028-03-31", "2028-02", "2028-03-01", None),
    ("2026-01-10", "2025-12", "2025-12-11", "2026-01-01"),   # year boundary
    ("2026-12-01", "2026-06", "2026-11-01", None),
    ("2026-12-01", "your pre-install baseline (2026-10-05 to 2026-11-03)", "2026-11-01", "2026-11-04"),
    ("2026-12-01", "baseline (2026-10-01 to 2026-10-31)", "2026-11-01", None),
    ("2026-12-01", "", "2026-11-01", None),
])
def test_current_window_starts_after_the_baseline(today, label, cutoff, first):
    assert (datetime.fromisoformat(today) - timedelta(days=30)).strftime("%Y-%m-%d") == cutoff
    assert bp.start_after_baseline(F, label, cutoff) == first


def test_weekly_window_is_clipped_or_dropped():
    end = datetime(2026, 12, 3, 12, tzinfo=timezone.utc)
    start = end - timedelta(days=7)
    clipped = bp.clip_window(F, (start, end), "2026-12-01")
    assert clipped[0] == datetime(2026, 12, 1).astimezone() and clipped[1] == end
    assert bp.clip_window(F, (start, end), None) == (start, end)
    assert bp.clip_window(F, (start, end), "2026-12-09") is None


@pytest.mark.parametrize("saved,days,compared", [(10.0, 10, 2), (70.0, 7, 2), (70.0, 7, 6)])
def test_a_clipped_window_shows_no_itemized_share(monkeypatch, saved, days, compared):
    # The saving covers `days`, the spend only `compared`, and nobody dated the saving. $70 in 7 days
    # against $100 over 2 of them: all inside gives 70/170, +70%; none inside gives 0%; an even spread
    # gives 20/120, +20%. Three different answers, so none is shown.
    start = (datetime.now() - timedelta(days=compared - 1)).strftime("%Y-%m-%d")
    monkeypatch.setattr(pilot_report, "_window_split", lambda d: {"saved_usd": saved})
    data = {"before_after": {"actual_monthly_usd": 100.0, "session_weight_pool": {"compared_from": start}}}
    assert pilot_report._capacity_alt(data, days) is None


def test_an_unreadable_compared_day_shows_no_itemized_share(monkeypatch):
    monkeypatch.setattr(pilot_report, "_window_split", lambda d: {"saved_usd": 10.0})
    data = {"before_after": {"actual_monthly_usd": 100.0, "session_weight_pool": {"compared_from": "soon"}}}
    assert pilot_report._capacity_alt(data, 10) is None


def test_seven_day_share_is_not_scaled_to_a_month(monkeypatch):
    # $7 saved and $70 spent in the same 7 days: share 7/77, +10%. Scaling the
    # saving by 30/7 would report 30/100, +43%.
    monkeypatch.setattr(pilot_report, "_window_split", lambda d: {"saved_usd": 7.0})
    data = {"before_after": {"actual_monthly_usd": 70.0, "session_weight_pool": {}}}
    assert pilot_report._capacity_alt(data, 7)["capacity_pct"] == 10


def test_baseline_ending_before_a_short_window_does_not_inflate_the_saving(monkeypatch):
    # compared_from 20 days back lies before a 7-day window: the actual covers
    # all 7 days, so the saving stays 7 (20/7 would make it 20, +29%).
    start = (datetime.now() - timedelta(days=19)).strftime("%Y-%m-%d")
    monkeypatch.setattr(pilot_report, "_window_split", lambda d: {"saved_usd": 7.0})
    data = {"before_after": {"actual_monthly_usd": 70.0,
                             "session_weight_pool": {"compared_from": start}}}
    assert pilot_report._capacity_alt(data, 7)["capacity_pct"] == 10
