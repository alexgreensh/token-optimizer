"""Gemini and Codex logs can name a model with its reasoning effort ("gemini-4-neon-high").

It costs what the model costs. The exact name is looked up first, because real names can end
like an effort: gpt-5.1-codex-max has its own card.
"""
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
FLEET = REPO / "skills" / "fleet-auditor" / "scripts"
for path in (SCRIPTS, FLEET):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import attachment_guard  # noqa: E402
import fleet  # noqa: E402
import measure as m  # noqa: E402
import task_boundary_guard  # noqa: E402

ENDINGS = ["minimal", "low", "medium", "high", "xhigh", "max"]
GEMINI, OPENAI = "gemini-4-neon", "gpt-6.3-astra"
TOKENS = (1_000_000, 200_000)


def cost(model, tokens=TOKENS):
    return m._get_model_cost(model, *tokens)


@pytest.mark.parametrize("ending", ENDINGS)
@pytest.mark.parametrize("model", [GEMINI, OPENAI, "google/" + GEMINI, OPENAI + "-2026-12-01"])
def test_a_name_with_an_effort_ending_costs_what_the_model_costs(model, ending):
    name = f"{model}-{ending}"
    assert m._is_priced_model(name), name
    assert cost(name) == cost(model) > 0


@pytest.mark.parametrize("ending", ENDINGS)
@pytest.mark.parametrize("guard", [attachment_guard, task_boundary_guard], ids=lambda g: g.__name__)
def test_the_hooks_find_the_same_card(guard, ending):
    card = guard._resolve_model_card(OPENAI)
    assert card and guard._resolve_model_card(f"{OPENAI}-{ending}") == card
    assert guard._resolve_model_card(f"{OPENAI}-2026-12-01-{ending}") == card


@pytest.mark.parametrize("ending", ENDINGS)
@pytest.mark.parametrize("model", [GEMINI, OPENAI])
def test_the_fleet_report_uses_the_same_card(model, ending):
    assert fleet._pricing_key(f"{model}-{ending}") == model


@pytest.mark.parametrize("table, base", [("GEMINI_MODEL_PRICING", GEMINI), ("OPENAI_MODEL_PRICING", OPENAI)])
def test_a_name_with_its_own_card_keeps_its_own_price(monkeypatch, table, base):
    cards = dict(getattr(m, table))
    cards[base + "-high"] = {field: rate * 3 for field, rate in cards[base].items()}
    monkeypatch.setattr(m, table, cards)
    short = (100_000, 20_000)  # below the long-context price, which the made-up card does not have
    assert cost(base + "-high", short) == pytest.approx(3 * cost(base, short))
    assert cost(base + "-low", short) == cost(base, short)


def test_codex_max_is_a_model_and_not_an_effort():
    own = "gpt-5.1-codex-max"
    assert m._normalize_openai_model_name(own) == own
    assert m._normalize_openai_model_name(own + "-high") == own
    # No card of its own: unknown, never the price of the smaller codex model.
    assert "gpt-5.2-codex-max" not in m.OPENAI_MODEL_PRICING and "gpt-5.2-codex" in m.OPENAI_MODEL_PRICING
    assert m._normalize_openai_model_name("gpt-5.2-codex-max") is None
    assert attachment_guard._resolve_model_card("gpt-5.2-codex-max") is None
    assert task_boundary_guard._resolve_model_card("gpt-5.2-codex-max") is None


@pytest.mark.parametrize("name", ["gemini-4-neon-turbo", "gemini-99-neon-high", "gpt-99-high", "high", "-high"])
def test_an_unknown_model_stays_without_a_price(name):
    assert not m._is_priced_model(name)


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed")
def test_openclaw_prices_the_same_names():
    names = [f"{model}-{ending}" for model in (GEMINI, OPENAI) for ending in ENDINGS] + ["gpt-5.1-codex-max"]
    js = "const p = require(process.argv[1]); console.log(JSON.stringify(JSON.parse(process.argv[2]).map(n => p.pricedPrefixKey(n))))"
    out = subprocess.run(["node", "-e", js, str(REPO / "openclaw" / "dist" / "pricing.js"), json.dumps(names)],
                         capture_output=True, text=True, check=True).stdout
    assert json.loads(out) == [GEMINI] * 6 + [OPENAI] * 6 + ["gpt-5.1-codex-max"]
