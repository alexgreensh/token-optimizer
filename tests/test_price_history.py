"""A routine price refresh may never reprice usage already recorded.

Invented figures on the bundled gemini-4-argon card (4.00/MTok input now,
2.00 before 2026-12-01): a later move to 4.40 is only 10%, under the 2x guard,
yet would turn a recorded 0.40 request into 0.44 unless the old card is kept.
"""
import copy
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))
import refresh_prices  # noqa: E402

OLD = json.loads((REPO / "skills/token-optimizer/pricing/prices.json").read_text(encoding="utf-8"))
ARGON = "gemini-4-argon"
TODAY = "2026-12-01"  # pinned, so a step dated 2027-01-01 stays in the future


def alarms(new, today=TODAY):
    return refresh_prices.history_alarms(OLD, new, today)


def moved(step=None):
    new = copy.deepcopy(OLD)
    new["gemini"][ARGON]["input"] = 4.4
    if step:
        new["dated"][ARGON].append(step)
    return new


def test_a_small_undated_change_of_a_current_card_goes_to_review():
    new = moved()
    assert refresh_prices.guard(OLD, new) == []  # under the 2x valve
    assert any(a.startswith(f"gemini.{ARGON}: current card changed") for a in alarms(new))


def test_keeping_the_old_card_with_its_effective_day_ships():
    step = {"before": "2027-01-01", "card": copy.deepcopy(OLD["gemini"][ARGON])}
    assert alarms(moved(step)) == []


def test_a_new_step_must_carry_the_card_that_was_current():
    wrong = {"before": "2027-01-01", "card": {"input": 4.4, "output": 20.0, "cache_read": 0.2}}
    assert alarms(moved(wrong))


@pytest.mark.parametrize("bend", [
    lambda d: d["dated"][ARGON][0]["card"].update(input=2.2),
    lambda d: d["dated"][ARGON][0].update(before="2026-12-02"),
    lambda d: d["dated"].pop(ARGON),
], ids=["card", "boundary", "removed"])
def test_shipped_history_is_immutable(bend):
    new = copy.deepcopy(OLD)
    bend(new)
    assert any(a.startswith(f"dated.{ARGON}") for a in alarms(new))


def test_unchanged_tables_and_a_new_model_raise_nothing():
    assert alarms(copy.deepcopy(OLD)) == []
    new = copy.deepcopy(OLD)
    new["gemini"]["gemini-new-model"] = {"input": 1.0, "output": 2.0, "cache_read": 0.1}
    assert alarms(new) == []


def test_a_new_step_without_a_change_of_the_current_card_goes_to_review():
    # Even one carrying the current card: it records no change, and a later edit of it could reprice.
    new = copy.deepcopy(OLD)
    new["dated"]["gemini-4-neon"] = [{"before": "2027-02-01", "card": dict(OLD["gemini"]["gemini-4-neon"])}]
    assert any(a.startswith("dated.gemini-4-neon: new step") for a in alarms(new))
    other = copy.deepcopy(OLD)
    other["dated"]["gemini-4-neon"] = [{"before": "2027-02-01", "card": {"input": 9.0, "output": 9.0, "cache_read": 0.9}}]
    assert any(a.startswith("dated.gemini-4-neon: new step") for a in alarms(other))


@pytest.mark.parametrize("before", ["2026-11-15", TODAY, "2026-12-01T00:00", 20270101, None])
def test_a_new_step_dated_today_or_earlier_goes_to_review(before):
    # A recorded request on a day before the step would move from the card it was priced on.
    step = {"before": before, "card": copy.deepcopy(OLD["gemini"][ARGON])}
    found = alarms(moved(step))
    assert any(a.startswith(f"dated.{ARGON}: new step") for a in found)
    assert any(a.startswith(f"gemini.{ARGON}: current card changed") for a in found)


def test_a_new_step_must_come_after_the_shipped_steps():
    assert OLD["dated"][ARGON][-1]["before"] == "2026-12-01"
    late = {"before": "2027-01-01", "card": copy.deepcopy(OLD["gemini"][ARGON])}
    assert alarms(moved(late), today="2026-10-01") == []
    early = {"before": "2026-11-01", "card": copy.deepcopy(OLD["gemini"][ARGON])}
    assert any("not after the shipped steps" in a for a in alarms(moved(early), today="2026-10-01"))


def test_the_clock_decides_today_when_none_is_given():
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    step = {"before": now, "card": copy.deepcopy(OLD["gemini"][ARGON])}
    assert refresh_prices.history_alarms(OLD, moved(step))


@pytest.mark.parametrize("section", ["anthropic", "anthropic_long_context", "gemini_long_context"])
def test_a_card_with_no_dated_support_always_goes_to_review(section):
    new = copy.deepcopy(OLD)
    key = next(iter(new[section]))
    new[section][key]["output"] = new[section][key]["output"] * 1.05
    assert alarms(new)


def test_the_refresh_exits_for_review_on_a_history_change(tmp_path, monkeypatch):
    current = tmp_path / "prices.json"
    current.write_text(json.dumps(OLD), encoding="utf-8")
    feed, page = tmp_path / "feed.json", tmp_path / "page.md"
    feed.write_text("{}", encoding="utf-8")
    page.write_text("", encoding="utf-8")
    monkeypatch.setattr(refresh_prices, "PRICES_JSON", current)
    monkeypatch.setattr(refresh_prices, "build", lambda *_a: (moved(), []))
    monkeypatch.setattr(refresh_prices, "validate", lambda _doc: [])
    rc = refresh_prices.main(["--litellm-file", str(feed), "--anthropic-file", str(page), "--dry-run"])
    assert rc == 3
    assert json.loads(current.read_text(encoding="utf-8")) == OLD
