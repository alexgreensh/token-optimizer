"""With no usable day, the cheaper dated card is the one the request's own mix is cheapest on.

Invented step on gemini-4-argon (current card 4/20/0.2 per MTok): before the step
1/40/0.1, cheaper on input, dearer on output. An output-only request must take
the current card (20/MTok), not the one with the lower input rate (40/MTok).
Where only a card comes back (no mix), the floor card holds every rate and every
prompt-rate gap at or below each card, so no saving priced on it can grow.
No Claude or GPT model has a dated step, so none of their figures can move.
"""
import importlib
import itertools
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
ARGON = "gemini-4-argon"
OLD = {"input": 1.0, "output": 40.0, "cache_read": 0.1}
MIXES = [(1_000_000, 0, 0, 0), (0, 1_000_000, 0, 0), (0, 0, 1_000_000, 0), (300_000, 50_000, 600_000, 0), (10, 9_000, 0, 0)]


@pytest.fixture
def m(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    for key, value in (("HOME", home), ("CLAUDE_CONFIG_DIR", home / ".claude"), ("CODEX_HOME", home / ".codex"),
                       ("TOKEN_OPTIMIZER_PLUGIN_DATA", tmp_path / "data"), ("TOKEN_OPTIMIZER_SNAPSHOT_DIR", tmp_path / "snap")):
        monkeypatch.setenv(key, str(value))
    monkeypatch.setenv("TOKEN_OPTIMIZER_RUNTIME", "claude")
    monkeypatch.delenv("TOKEN_OPTIMIZER_PRICING_AS_OF", raising=False)
    monkeypatch.syspath_prepend(str(SCRIPTS))
    saved = sys.modules.pop("measure", None)
    mod = importlib.import_module("measure")
    yield mod
    sys.modules.pop("measure", None)
    if saved is not None:
        sys.modules["measure"] = saved


@pytest.fixture
def dc(monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    return importlib.import_module("_measure.dated_cards")


def cost(card, mix):
    i, o, cr, cw = mix
    return (i * card["input"] + o * card["output"] + cr * card["cache_read"] + cw * card.get("cache_write", 0)) / 1e6


@pytest.mark.parametrize("mix", MIXES)
@pytest.mark.parametrize("when", [None, "", "garbage", "2026-02-30"])
def test_unknown_day_takes_the_card_cheapest_for_the_mix(m, monkeypatch, mix, when):
    from _measure import dated_cards
    monkeypatch.setattr(m, "DATED_PRICES", {ARGON: [{"before": "2026-12-01", "card": OLD}]})
    current = m.GEMINI_MODEL_PRICING[ARGON]
    want = min(cost(OLD, mix), cost(current, mix))
    as_of = dated_cards.pricing_day(m, ARGON, when)
    assert as_of == dated_cards.UNDATED
    assert m._get_model_cost(ARGON, *mix, as_of=as_of) == pytest.approx(want, abs=1e-12)


def test_the_output_rate_probe_is_not_chosen_by_input(m, monkeypatch):
    monkeypatch.setattr(m, "DATED_PRICES", {ARGON: [{"before": "2026-12-01", "card": OLD}]})
    assert m._model_output_rate_per_mtok(ARGON) == pytest.approx(20.0)
    assert m._model_rate_per_mtok(ARGON) == pytest.approx(1.0)


CARDS = [
    {"input": 1.0, "output": 40.0, "cache_read": 0.1},
    {"input": 4.0, "output": 20.0, "cache_read": 0.2},
    {"input": 2.0, "output": 10.0, "cache_read": 1.5},
    {"input": 3.0, "output": 30.0, "cache_read": 0.3, "cache_write": 3.75},
]


@pytest.mark.parametrize("cards", [list(c) for n in (2, 3) for c in itertools.combinations(CARDS, n)])
def test_the_floor_card_never_lets_a_saving_grow(dc, cards):
    floor = dc.floor_card(cards)
    for card in cards:
        for f in floor:
            assert floor[f] <= card[f] + 1e-12
        for f, g in itertools.permutations([k for k in floor if k != "output"], 2):
            if floor[f] > floor[g]:
                assert floor[f] - floor[g] <= card[f] - card[g] + 1e-12


def test_a_uniform_cut_returns_the_real_cheaper_card(dc):
    dear = {"input": 4.0, "output": 20.0, "cache_read": 0.2}
    cheap = {"input": 2.0, "output": 10.0, "cache_read": 0.1}
    assert dc.floor_card([dear, cheap]) is cheap


def test_the_cache_discount_rates_hold_the_gap(m, monkeypatch):
    monkeypatch.setattr(m, "DATED_PRICES", {ARGON: [{"before": "2026-12-01", "card": CARDS[2]}]})
    full, cached = m._input_and_cached_read_rates(ARGON, None)
    current = m.GEMINI_MODEL_PRICING[ARGON]
    assert full - cached <= min(current["input"] - current["cache_read"], 2.0 - 1.5) + 1e-12
    assert full <= 2.0 and cached <= 0.2


def test_no_claude_or_gpt_figure_moves(m):
    from _measure import dated_cards
    priced = [k for k in m.DATED_PRICES if not k.startswith("gemini-")]
    assert sorted(priced) == ["gpt-5.6", "gpt-5.6-sol"]
    models = (["claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5", "claude-fable-5-2"]
              + [k for k in m.OPENAI_MODEL_PRICING if k.startswith("gpt-") and k not in priced][:40])
    for model in models:
        assert dated_cards.steps(m, model) == ()
        assert dated_cards.pricing_day(m, model, None) is None
        for mix in MIXES:
            base = m._get_model_cost(model, *mix)
            for as_of in (dated_cards.UNDATED, "garbage", "2026-11-30T23:30:00-0200", "2025-01-01"):
                assert round(m._get_model_cost(model, *mix, as_of=as_of), 2) == round(base, 2), (model, mix, as_of)
                assert m._get_model_cost(model, *mix, as_of=as_of) == base


def _node(script):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    out = subprocess.run([node, "-e", script, str(REPO / "openclaw" / "dist")], capture_output=True, text=True,
                         timeout=60, check=True)
    return json.loads(out.stdout)


def test_openclaw_takes_the_card_cheapest_for_the_mix():
    got = _node(
        "const dir = process.argv[1];"
        "const g = require(dir + '/prices.generated.js');"
        "g.GENERATED_DATED_PRICING['gemini-4-argon'][0].card = {input: 1/1e6, output: 40/1e6, cacheRead: 0.1/1e6, cacheWrite: 0};"
        "const p = require(dir + '/pricing.js'); const e = require(dir + '/event-pricing.js');"
        "const t = (i, o) => ({input: i, output: o, cacheRead: 0, cacheWrite: 0});"
        "const c = (tok, asOf) => p.calculateCost(tok, 'gemini-4-argon', '/nonexistent-openclaw', undefined, asOf);"
        "console.log(JSON.stringify({out: c(t(0, 1e6), null), inp: c(t(1e6, 0), null), dayOut: c(t(0, 1e6), '2026-11-30T23:30:00-0200'),"
        " floor: p.datedCard('gemini-4-argon', null),"
        " opusModel: [p.calculateCost(t(1e6, 1e6), 'claude-opus-5-5', '/nonexistent-openclaw', undefined, null),"
        "             p.calculateCost(t(1e6, 1e6), 'claude-opus-5-5', '/nonexistent-openclaw')]}));")
    assert got["out"] == pytest.approx(20.0)  # current card: output 20, not the step's 40
    assert got["inp"] == pytest.approx(1.0)
    assert got["dayOut"] == pytest.approx(20.0)  # 2026-12-01 UTC: current card
    assert got["floor"]["input"] * 1e6 == pytest.approx(1.0) and got["floor"]["output"] * 1e6 == pytest.approx(20.0)
    assert got["opusModel"][0] == got["opusModel"][1]
