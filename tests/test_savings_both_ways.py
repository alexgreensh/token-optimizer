"""Savings eval: a number that is too low fails here exactly like one that is too high.

The amount for compacting earlier was cut to nothing more than once by a "careful" change,
and every guard stayed green because each one only looked for claiming too much. So the
answer is worked out a second time here, with none of the product's formula: both sessions
are played request by request, both bills are added up, and the saving is the difference.
"""
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills/token-optimizer/scripts"))
import measure  # noqa: E402
from _measure import earlier_compaction as ec  # noqa: E402

T0 = datetime(2026, 12, 28, 9)
OLD, NEW, LEFT = 467_000, 267_000, 60_000
SUMMARY_CHARS = 21_000
# Tokens read back in and extra requests. A session cannot make 0.6 of a request, so whole numbers stand in here;
# the real values are held to docs/METHODOLOGY.md below.
BACK = {"claude-opus-5-5": (5_000, 1), "claude-opus-5-6": (17_000, 2)}
MODELS = sorted(BACK)


def prices(model, hour=False):
    card = ec.limit_units._resolve_card(measure, model, per_request=True, full_input=100_000, as_of=T0)
    return card["input"], card["cache_read"], (card.get("cache_write_1h", card["input"] * 2) if hour else card.get("cache_write", card["input"] * 1.25)), card["output"]


def play(model, growth, requests, pause_before=(), old=OLD, hour=False, cached=0, manual=(), then=None, uneven=False):
    """Turns, compactions we started, other compactions, and the two bills in dollars.

    hour: the one-hour cache. cached: how much of what is left was still cached.
    manual: requests with a compaction by hand before them. then: (request, model) of a switch."""
    turns, events, stops = [], [], []
    bills, sizes = {"new": 0.0, "old": 0.0}, {"new": NEW, "old": NEW}
    limits, grown = {"new": NEW, "old": old}, 0
    owed = {"new": 0, "old": 0}
    clock = T0

    def ours(context, written):
        turns.append(turn(clock, model, context, written, hour))

    def compact(name, size, rate):
        summary = SUMMARY_CHARS / 3 * 1.25
        rebuild = (LEFT - cached + back) * write + cached * read  # what is left, and what is read back in
        again = extra * (LEFT + back) * read
        return size * rate + 8_100 * fresh + 3_200 * write + summary * output + rebuild + again

    ours(NEW, 1)
    for n in range(requests):
        switched = bool(then) and n == then[0]
        model = then[1] if switched else model
        fresh, read, write, output = prices(model, hour)
        back, extra = BACK[model]
        paused = n in pause_before
        clock += timedelta(seconds=(7_200 if hour else 900) if paused else 20)
        rate = write if paused or switched else read
        by_hand = n in manual
        if by_hand:
            stops.append(clock - timedelta(seconds=1))
        for name in ("new", "old"):
            if by_hand:
                bills[name] += sizes[name] * rate  # everything after this is the same for both
                sizes[name], owed[name] = LEFT, 0
                if name == "new":
                    ours(LEFT, LEFT)
            elif sizes[name] >= limits[name]:
                if name == "new":
                    events.append({"stamp": clock - timedelta(seconds=1), "before": sizes[name], "after": LEFT,
                                   "summary_chars": SUMMARY_CHARS, "old_fires_at": old, "boundary_id": f"b{n}"})
                bills[name] += compact(name, sizes[name], rate)
                sizes[name], owed[name] = LEFT, back
                if name == "new":
                    ours(LEFT, LEFT - cached)
                    for _ in range(extra):  # real requests in the transcript, which the larger session never makes
                        clock += timedelta(seconds=1)
                        ours(LEFT + back, back if sizes[name] == LEFT else 1)
            else:
                # The newest text is always written.
                bills[name] += sizes[name] * rate + (0 if paused or switched else grown * (write - rate))
                if name == "new":
                    ours(sizes[name], sizes[name] if paused or switched else max(1, grown))
        grown = growth * (1 + n % 3) if uneven else growth
        for name in ("new", "old"):
            sizes[name] += grown + owed[name]
            owed[name] = 0
    return turns, events, stops, (bills["old"] - bills["new"]) / 1e6


def turn(stamp, model, context, written, hour=False):
    return {"stamp": stamp, "model": model, "context": context, "cache_read": context - written,
            "cache_creation": written, "cache_creation_1h": written if hour else 0}


CASES = {
    "one compaction, long work after it": dict(growth=1_000, requests=150),
    "a short end": dict(growth=3_000, requests=6),
    "much new text in every request": dict(growth=9_000, requests=60),
    "savings compound over several compactions": dict(growth=4_000, requests=170),
    "a pause while the smaller session is open": dict(growth=2_000, requests=60, pause_before=(30,)),
    "a pause right before our compaction": dict(growth=4_000, requests=90, pause_before=(51, 52, 53)),
    "an old window just above ours": dict(growth=4_000, requests=170, old=275_000),
    "the one-hour cache": dict(growth=4_000, requests=170, hour=True, pause_before=(30,)),
    "part of what is left was still cached": dict(growth=4_000, requests=170, cached=20_000),
    "a compaction by hand": dict(growth=2_000, requests=60, manual=(40,)),
    "a compaction by hand after a pause": dict(growth=2_000, requests=60, manual=(40,), pause_before=(40,)),
    "another model from one request to the next": dict(growth=2_000, requests=60, then=(30, "other")),
    "uneven growth": dict(growth=2_500, requests=170, uneven=True),
}


@pytest.mark.parametrize("model", MODELS)
@pytest.mark.parametrize("case", CASES)
def test_the_amount_is_the_difference_between_the_two_bills(case, model, monkeypatch):
    monkeypatch.setattr(ec, "READ_BACK", BACK)
    setup = dict(CASES[case])
    if "then" in setup:
        setup["then"] = (setup["then"][0], next(name for name in MODELS if name != model))
    turns, events, stops, truth = play(model, **setup)
    booked = sum(row["cost_saved_usd"] for row in ec.replay(measure, turns, events, stops).values())
    assert events
    assert booked == pytest.approx(truth, rel=0.01, abs=0.005), f"{'too low' if booked < truth else 'too high'}: {booked:.3f} for {truth:.3f}"


def test_every_charge_is_the_measured_value():
    """R18: a charge against a saving is a measured value with its evidence, never a worst case."""
    doc = (ROOT / "docs/METHODOLOGY.md").read_text(encoding="utf-8")
    table = doc.split("#### Measured charges", 1)[1].split("\n#", 1)[0]
    rows = [[cell.strip() for cell in line.strip("|").split("|")] for line in table.splitlines() if line.startswith("| `")]
    evidence = {row[0].strip("`"): row for row in rows}
    code = {f"READ_BACK {model}": f"{tokens:,} tokens, {extra} extra" for model, (tokens, extra) in ec.READ_BACK.items()}
    code.update(SUMMARY_FACTOR=str(ec.SUMMARY_FACTOR), SUMMARY_CALL="{:,} uncached, {:,} written".format(*ec.SUMMARY_CALL))
    assert {name: row[1] for name, row in evidence.items()} == code
    for name, row in evidence.items():
        assert re.search(r"\d{2,}", row[2]) and re.search(r"20\d\d-\d\d", row[3]), f"{name}: no sample or no date"


def test_an_unlisted_model_takes_the_largest_measured_value():
    assert ec._read_back("claude-next") == max(ec.READ_BACK.values())


sys.path.insert(0, str(ROOT / "scripts"))
from check_savings_drop import problems  # noqa: E402

GOOD = {"lines": {"compacting": 300.0, "tools": 50.0}, "total": 350.0}


@pytest.mark.parametrize("after,says", [
    ({"lines": {"compacting": 300.0, "tools": 50.0}, "total": 350.0}, None),
    ({"lines": {"compacting": 330.0, "tools": 49.5}, "total": 379.5}, None),
    ({"lines": {"compacting": 250.0, "tools": 50.0}, "total": 300.0}, "compacting: fell"),
    ({"lines": {"compacting": 350.0}, "total": 350.0}, "tools: fell"),
    ({"lines": {"compacting": -20.0, "tools": 50.0}, "total": 30.0}, "became a loss"),
    ({"lines": {"compacting": -60.0, "tools": 50.0}, "total": -10.0}, "would show $0"),
])
def test_a_release_whose_savings_fell_is_stopped(after, says):
    found = problems(GOOD, after)
    assert (found == []) if says is None else any(says in line for line in found), found


def test_a_line_that_eats_the_others_is_stopped_without_an_older_version():
    """The same formula on newer data: nothing fell between versions, and the page still shows $0."""
    same = {"lines": {"compacting": -190.0, "tools": 80.0}, "total": -110.0}
    assert any("eats at least half" in line for line in problems(same, same))


def test_a_named_cause_lets_that_line_through_and_no_other():
    after = {"lines": {"compacting": 200.0, "tools": 10.0}, "total": 210.0}
    left = problems(GOOD, after, {"compacting": "measured again", "total": "measured again"})
    assert left == ["tools: fell from $50.00 to $10.00"]
