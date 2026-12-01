"""A dated card is chosen by each request's UTC billing day, never by the clock.

Invented figures on the bundled gemini-4-argon cards: input 2.00/MTok through
2026-11-30 UTC, 4.00/MTok from 2026-12-01 UTC. 100K input tokens cost 0.20 on
the old card and 0.40 on the new one.
"""
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "skills" / "token-optimizer" / "scripts"))

import measure  # noqa: E402
import hermes_session  # noqa: E402
from _measure import dated_cards  # noqa: E402

ARGON = "gemini-4-argon"
OLD, NEW = 0.20, 0.40  # 100K input tokens on each card


def _epoch(stamp):
    return datetime.fromisoformat(stamp).timestamp()


@pytest.fixture(autouse=True)
def _clock_after_the_step(monkeypatch):
    # The clock sits on the new card, so a request that falls back to "today" shows up.
    monkeypatch.setenv("TOKEN_OPTIMIZER_PRICING_AS_OF", "2026-12-05")


@pytest.mark.parametrize("stamp,usd", [
    ("2026-11-30T23:30:00-02:00", NEW),   # already 2026-12-01 in UTC
    ("2026-12-01T01:30:00+03:00", OLD),   # still 2026-11-30 in UTC
    ("2026-11-30T23:59:59Z", OLD),
    ("2026-12-01T00:00:00Z", NEW),
    ("2026-11-30T23:30:00", OLD),         # no offset: read as UTC
    (_epoch("2026-12-01T00:30:00+00:00"), NEW),
    (_epoch("2026-11-30T23:30:00+00:00"), OLD),
    (datetime(2026, 12, 1, 1, 0, tzinfo=timezone.utc).astimezone(timezone.utc), NEW),
])
def test_a_request_is_priced_on_its_utc_billing_day(stamp, usd):
    assert measure._get_model_cost(ARGON, 100_000, 0, as_of=stamp) == pytest.approx(usd)


@pytest.mark.parametrize("stamp", ["", "not a day", float("nan"), -1])
def test_historical_usage_with_no_usable_day_takes_the_cheaper_card(stamp):
    assert measure._get_model_cost(ARGON, 100_000, 0, as_of=stamp) == pytest.approx(OLD)


def test_as_of_none_still_reads_the_clock():
    assert measure._get_model_cost(ARGON, 100_000, 0) == pytest.approx(NEW)


def test_one_undated_request_is_not_priced_at_today():
    parts = [(ARGON, {"inp": 100_000, "out": 0, "cr": 0, "cc": 0, "cc_1h": 0, "cc_5m": 0})]
    assert measure._price_usage_parts(parts, per_request=True, as_of=None) == pytest.approx(OLD)
    assert dated_cards.request_basis(measure, parts, None) == dated_cards.UNKNOWN_DAY_BASIS
    assert dated_cards.request_basis(measure, parts, "2026-12-01T00:00:00Z") is None


@pytest.mark.parametrize("model", ["claude-sonnet-4-6", "claude-opus-4-7", "gpt-5.5", "gpt-5.4-mini"])
@pytest.mark.parametrize("stamp", ["2026-11-30T23:30:00-02:00", "2026-12-01T00:00:00Z", "2026-06-01"])
def test_no_claude_or_gpt_figure_moves(model, stamp):
    clock = measure._get_model_cost(model, 123_456, 7_890, 50_000, 10_000)
    assert measure._get_model_cost(model, 123_456, 7_890, 50_000, 10_000, as_of=stamp) == clock


def _transcript(tmp_path, stamp):
    rec = {"type": "assistant", "requestId": "req-1", "message": {
        "id": "msg-1", "model": ARGON, "role": "assistant", "content": [{"type": "text", "text": "ok"}],
        "usage": {"input_tokens": 100_000, "output_tokens": 0}}}
    if stamp is not None:
        rec["timestamp"] = stamp
    path = tmp_path / "s.jsonl"
    path.write_text(json.dumps(rec) + "\n", encoding="utf-8")
    return str(path)


def test_a_transcript_turn_is_priced_on_its_utc_day_and_says_when_it_has_none(tmp_path, monkeypatch):
    # A Claude-shaped transcript: the Claude parser, under every test runtime.
    monkeypatch.setattr(measure, "_use_codex_session_adapter", lambda _path: False)
    [turn] = measure.parse_session_turns(_transcript(tmp_path, "2026-11-30T23:30:00-02:00"))
    assert turn["cost_usd"] == pytest.approx(NEW) and "price_basis" not in turn
    [turn] = measure.parse_session_turns(_transcript(tmp_path, None))
    assert turn["cost_usd"] == pytest.approx(OLD)
    assert turn["price_basis"] == dated_cards.UNKNOWN_DAY_BASIS


def _antigravity(first, last):
    reqs = [{"fresh_input": 100_000, "cache_read": 0, "output": 0}] * 2
    return {"cost_source": "antigravity_list_price_estimate", "first_ts": first, "last_ts": last,
            "model_usage_breakdown": {ARGON: {"fresh_input": 200_000, "cache_read": 0, "cache_create": 0,
                                              "output": 0, "requests": reqs}}}


def test_antigravity_session_on_one_utc_day_is_priced_on_that_day():
    session = _antigravity("2026-11-30T23:30:00-02:00", "2026-12-01T05:00:00+00:00")
    measure._price_antigravity_session(session)
    assert session["cost_usd"] == pytest.approx(2 * NEW) and "price_basis" not in session


def test_antigravity_session_across_the_step_is_not_priced_at_its_start():
    # Its generations carry no time, so 0.60 cannot be known: the cheaper card,
    # with the range disclosed, never 0.40 presented as exact.
    session = _antigravity("2026-11-30T20:00:00+00:00", "2026-12-01T04:00:00+00:00")
    measure._price_antigravity_session(session)
    assert session["cost_usd"] == pytest.approx(2 * OLD)
    assert "2026-11-30 and 2026-12-01" in session["price_basis"] and "0.8000" in session["price_basis"]


def _hermes(start, end):
    return hermes_session.normalize_session({
        "id": "h-1", "model": ARGON, "input_tokens": 200_000, "output_tokens": 0, "message_count": 2,
        "estimated_cost_usd": None, "cost_status": "unknown", "started_at": start, "ended_at": end})


def test_hermes_fallback_prices_a_session_on_its_utc_day():
    parsed = _hermes(_epoch("2026-12-01T00:10:00+00:00"), _epoch("2026-12-01T03:00:00+00:00"))
    assert parsed["cost_usd"] == pytest.approx(2 * NEW) and "price_basis" not in parsed


def test_hermes_fallback_across_the_step_discloses_the_range():
    parsed = _hermes(_epoch("2026-11-30T22:00:00+00:00"), _epoch("2026-12-01T02:00:00+00:00"))
    assert parsed["cost_usd"] == pytest.approx(2 * OLD)
    assert "spans a price step" in parsed["price_basis"]


def test_hermes_fallback_without_any_time_takes_the_cheaper_card_and_says_so():
    parsed = _hermes(None, None)
    assert parsed["cost_usd"] == pytest.approx(2 * OLD)
    assert parsed["price_basis"] == dated_cards.UNKNOWN_DAY_BASIS
