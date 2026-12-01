"""An impossible clock names no day, and a missing end of a span stays unknown.

Invented stamps; "argon" steps on 2026-12-01 in the shipped price table.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"))
import measure  # noqa: E402
from _measure import dated_cards  # noqa: E402
from test_dated_request_day import ARGON, NEW, OLD  # noqa: E402

STEP = "2026-12-01"
DAY = {"before": lambda d: d < STEP}


@pytest.mark.parametrize("stamp", [
    "2026-12-01T24:00", "2026-12-01T24:00:00", "2026-12-01 10:60", "2026-12-01T10:00:61", "2026-12-01T10:00:00.",
    "2026-12-01T", "2026-12-01x", "2026-12-01 noon", "2026-12-01T10:00:00 ", "2026-12-011"])
def test_an_impossible_clock_names_no_day(stamp):
    assert dated_cards.utc_day(stamp) is None and dated_cards.day_of(stamp) is None
    assert measure._get_model_cost(ARGON, 100_000, 0, as_of=stamp) == pytest.approx(OLD)


@pytest.mark.parametrize("stamp", [
    "2026-12-01", "2026-12-01T23", "2026-12-01T23:59", "2026-12-01 23:59:59", "2026-12-01T10:00:00.123456",
    "2026-12-01t10:00:00,5"])
def test_a_real_clock_with_no_offset_still_names_its_day(stamp):
    assert dated_cards.utc_day(stamp) == dated_cards.day_of(stamp) == STEP
    assert measure._get_model_cost(ARGON, 100_000, 0, as_of=stamp) == pytest.approx(NEW)


def _span(first, last, clock="2026-12-20"):
    def price(day):
        return OLD if day < STEP else NEW
    real = dated_cards._now_day if hasattr(dated_cards, "_now_day") else None
    dated_cards._now_day = lambda: clock
    try:
        return dated_cards.span_cost(measure, [ARGON], first, last, price)
    finally:
        if real:
            dated_cards._now_day = real


@pytest.mark.parametrize("first,last", [
    ("2026-11-20T10:00:00Z", None),                # started before the step, end unknown
    (None, "2026-12-05T10:00:00Z"),                # ended after it, start unknown
    ("2026-12-01T24:00", "2026-12-05T10:00:00Z"),  # an impossible start is a missing start
    ("2026-11-20T10:00:00Z", "2026-12-05T25:00")])
def test_a_missing_end_that_could_cross_the_step_takes_the_cheaper_card_and_the_range(first, last):
    usd, basis = _span(first, last)
    assert usd == pytest.approx(OLD)
    assert "unknown" in basis and "up to %.4f USD" % NEW in basis


@pytest.mark.parametrize("first,last,want", [
    ("2026-12-02T10:00:00Z", None, NEW),   # nothing after it can be on the older card
    (None, "2026-11-20T10:00:00Z", OLD)])  # nothing before it can be on the newer one
def test_a_missing_end_that_cannot_cross_the_step_is_still_exact(first, last, want):
    assert _span(first, last) == (pytest.approx(want), None)


def test_a_session_still_open_before_a_coming_step_is_exact():
    assert _span("2026-11-20T10:00:00Z", None, clock="2026-11-25") == (pytest.approx(OLD), None)


def test_both_ends_known_and_neither_known_are_unchanged():
    assert _span("2026-12-02T10:00:00Z", "2026-12-03T10:00:00Z") == (pytest.approx(NEW), None)
    assert _span(None, None) == (pytest.approx(OLD), dated_cards.UNKNOWN_DAY_BASIS)
    usd, basis = _span("2026-11-30T10:00:00Z", "2026-12-01T10:00:00Z")
    assert usd == pytest.approx(OLD) and "spans a price step" in basis
