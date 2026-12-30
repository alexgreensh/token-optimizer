"""Dated list-price steps: usage is priced at the card in force on its own date.

Google's page lists gemini-4-argon and gemini-4-carbon at 2/10/0.1 "through
November 30, 2026" and 4/20/0.2 "starting December 1, 2026". Both existed before
the step, so November usage must not be repriced when the new table ships.
"""
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "skills" / "token-optimizer" / "scripts"))
sys.path.insert(0, str(REPO / "scripts"))

import measure  # noqa: E402
import refresh_prices  # noqa: E402

MODELS = ["gemini-4-argon", "gemini-4-carbon"]
SIDES = [("2026-11-30", 2.0, 10.0, 0.1), ("2026-12-01", 4.0, 20.0, 0.2)]
PAYLOADS = ["skills", "plugins/token-optimizer/skills", "cowork/token-optimizer/skills"]


@pytest.mark.parametrize("model", MODELS)
@pytest.mark.parametrize("day,inp,out,cr", SIDES)
def test_usage_is_priced_at_the_card_in_force_that_day(model, day, inp, out, cr):
    # 100K tokens per class: 100_000 / 1e6 * rate, one class at a time.
    cost = lambda *a: measure._get_model_cost(model, *a, as_of=day)  # noqa: E731
    assert cost(100_000, 0) == pytest.approx(0.1 * inp)
    assert cost(0, 100_000) == pytest.approx(0.1 * out)
    assert cost(0, 0, 100_000) == pytest.approx(0.1 * cr)


@pytest.mark.parametrize("day,inp,out,cr", SIDES)
def test_an_alias_is_dated_like_the_model_it_names(day, inp, out, cr):
    # The route prefix resolves to gemini-4-argon before the dated card is looked up.
    assert measure._get_model_cost("google/gemini-4-argon", 1_000_000, 0, as_of=day) == pytest.approx(inp)


def test_a_dated_model_with_a_long_context_card_dates_that_card_too():
    """Otherwise long prompts of that model would skip its price step unnoticed."""
    doc = json.loads((REPO / "skills/token-optimizer/pricing/prices.json").read_text(encoding="utf-8"))
    assert doc["dated"] == refresh_prices.DATED_CARDS
    for section, cards in doc.items():
        if "long_context" in section:
            for key in set(cards) & set(doc["dated"]):
                assert all(step.get("long_context") for step in doc["dated"][key]), (section, key)


@pytest.mark.parametrize("model", MODELS)
def test_undated_lookup_uses_the_clock(model, monkeypatch):
    monkeypatch.setenv("TOKEN_OPTIMIZER_PRICING_AS_OF", "2026-11-30")
    assert measure._get_model_cost(model, 1_000_000, 0) == pytest.approx(2.0)
    monkeypatch.setenv("TOKEN_OPTIMIZER_PRICING_AS_OF", "2026-12-01")
    assert measure._get_model_cost(model, 1_000_000, 0) == pytest.approx(4.0)


def test_day_by_day_breakdown_prices_both_sides_of_the_step():
    mb = {"gemini-4-argon": {"fresh_input": 100_000, "output": 10_000}}
    # Nov 30: 0.1*2 + 0.01*10 = 0.30. Dec 1: 0.1*4 + 0.01*20 = 0.60.
    assert measure._cost_from_model_breakdown(mb, as_of="2026-11-30") == pytest.approx(0.30)
    assert measure._cost_from_model_breakdown(mb, as_of="2026-12-01") == pytest.approx(0.60)


@pytest.mark.parametrize("model", MODELS)
@pytest.mark.parametrize("payload", PAYLOADS)
@pytest.mark.parametrize("day,inp,out,cr", SIDES)
def test_fleet_and_every_payload_agree(payload, model, day, inp, out, cr):
    # A subprocess per payload: each copy must load its own modules, and none may
    # leak into this process's sys.modules.
    code = ("import fleet, sys\n"
            "for t in ((100000, 0, 0), (0, 100000, 0), (0, 0, 100000)):\n"
            "    tokens = fleet.TokenBreakdown(input=t[0], output=t[1], cache_read=t[2], cache_write=0)\n"
            "    print(fleet.calculate_cost(tokens, sys.argv[1], as_of=sys.argv[2]))\n")
    scripts = REPO / payload / "fleet-auditor" / "scripts"
    res = subprocess.run([sys.executable, "-c", code, model, day], cwd=str(scripts), text=True,
                         capture_output=True, timeout=60)
    assert res.returncode == 0, res.stderr
    costs = [float(line) for line in res.stdout.split()]
    # 0.1 MTok of one class at a time.
    assert costs == [pytest.approx(0.1 * inp), pytest.approx(0.1 * out), pytest.approx(0.1 * cr)]


def test_every_mirror_carries_the_same_dated_cards():
    docs = [json.loads((REPO / p / "token-optimizer" / "pricing" / "prices.json").read_text(encoding="utf-8"))
            for p in PAYLOADS]
    assert all(d["dated"] == refresh_prices.DATED_CARDS for d in docs)
    for engine in ("openclaw", "opencode"):
        text = (REPO / engine / "src" / "prices.generated.ts").read_text(encoding="utf-8")
        for model in MODELS:
            assert text.count(f'"{model}": [{{ before: "2026-12-01"') == 1, (engine, model)


def test_a_session_spanning_the_step_is_priced_day_by_day():
    usage = {"gemini-4-argon": {"fresh_input": 100_000, "output": 10_000, "cache_read": 0, "cache_create": 0}}
    row = {"date": "2026-11-30", "input_tokens": 200_000, "output_tokens": 20_000, "cache_hit_rate": 0,
           "cache_create_1h_tokens": 0, "cache_create_5m_tokens": 0, "model_usage_json": json.dumps({"gemini-4-argon": 1}),
           "model_usage_breakdown_json": "{}",
           "daily_usage_json": json.dumps({"2026-11-30": usage, "2026-12-01": usage})}
    priced = measure._price_session_row(row, "anthropic")
    # Nov 30: 0.30. Dec 1: 0.60. Total 0.90 (all at the new card it would be 1.20).
    assert [s[:2] for s in priced["slices"]] == [["2026-11-30", pytest.approx(0.30)], ["2026-12-01", pytest.approx(0.60)]]
    assert priced["total_cost"] == pytest.approx(0.90)
    models, _, parts = measure._session_cost_components(priced, row, "anthropic")
    # Components split the same dollars: input 0.2+0.4, output 0.1+0.2, sum 0.90.
    assert parts["input"] == pytest.approx(0.60) and parts["output"] == pytest.approx(0.30)
    assert models[0]["cost_usd"] == pytest.approx(0.90)
