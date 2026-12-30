"""Regression coverage for GPT-5.6 and GPT-6 Astra pricing and model-id normalization."""

import math
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
FLEET_SCRIPTS = REPO / "skills" / "fleet-auditor" / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(FLEET_SCRIPTS))

import archive_result  # noqa: E402
import measure  # noqa: E402
import shared as fleet_shared  # noqa: E402
import fleet  # noqa: E402
from _measure import limit_units  # noqa: E402


@pytest.mark.parametrize(
    ("model_id", "canonical"),
    [
        ("gpt-5.6", "gpt-5.6-sol"),
        ("openrouter/openai/gpt-5.6-sol-2026-07-09", "gpt-5.6-sol"),
        ("GPT-5.6 Sol Pro", "gpt-5.6-sol"),
        ("openai:gpt-5.6-terra-2026-07-09", "gpt-5.6-terra"),
        ("gpt-5.6_luna", "gpt-5.6-luna"),
        ("gpt-5.5-pro", "gpt-5.5-pro"),
        ("gpt-6-astra", "gpt-6-astra"),
        ("openai/gpt-6-astra-2026-09-01", "gpt-6-astra"),
    ],
)
def test_gpt56_normalization_variants(model_id, canonical):
    assert measure._normalize_openai_model_name(model_id) == canonical
    assert fleet_shared.normalize_model_name(model_id) == canonical


def test_gpt56_keeps_the_existing_generic_gpt5_quality_curve():
    assert 'uncalibrated' in measure._quality_curve_for_model("gpt-5.6-sol")[0]
    assert measure._quality_curve_for_model("gpt-5.5")[0] == "openai-gpt-5.5"


@pytest.mark.parametrize("model", ["gpt-6-sol", "gpt-6.2-sol", "openai/gpt-6.1-terra", "gpt-6-luna", "gpt-6.9-unreleased"])
def test_no_gpt6_model_is_scored_on_the_claude_curve(model):
    """#408 was one name of a class: any GPT-6 id missed the Astra check and fell to Claude."""
    import hook_quality_score

    label = measure._quality_curve_for_model(model)[0]
    assert label == hook_quality_score._estimate_quality_with_curve(0.5, model, 400_000)[1]
    assert label.startswith("openai-") and "uncalibrated" in label


def test_gpt6_astra_quality_curve_is_uncalibrated():
    assert 'uncalibrated' in measure._quality_curve_for_model("gpt-6-astra")[0]


@pytest.mark.parametrize(
    "model",
    ["gpt-6-astra", "gpt-6.3-astra", "openai/gpt-6.3-astra", "gpt-6.3-astra-2026-12-01", "codex/gpt-6.3-astra"],
)
def test_gpt6_astra_hook_scorer_dates_every_versioned_id_to_the_astra_curve(model):
    """The hook path and measure must agree: a versioned Astra id is not a Claude."""
    import hook_quality_score

    hook_score, hook_curve = hook_quality_score._estimate_quality_with_curve(0.655, model, 258_400)
    assert hook_curve.startswith("openai-gpt-5.5-proxy-for-astra")
    assert hook_score == hook_quality_score._estimate_quality_with_curve(0.655, "gpt-6-astra", 258_400)[0]
    # measure's own curve selector must agree with the hook, not fall to the
    # Anthropic default curve, for the same versioned ids.
    assert measure._quality_curve_for_model(model) == measure._quality_curve_for_model("gpt-6-astra")


@pytest.mark.parametrize("model", ["gpt-6-astra", "gpt-6.3-astra", "openai/gpt-6.3-astra"])
def test_gpt6_astra_versioned_id_gets_the_astra_codex_window(monkeypatch, model):
    """The Codex window branch must recognize versioned Astra ids, not just the bare one."""
    from _measure import audit

    # Hermetic: a leftover env override or CLI flag would answer before the
    # Codex model branch this test is about.
    for var in ("CLAUDE_CODE_DISABLE_1M_CONTEXT", "TOKEN_OPTIMIZER_CONTEXT_SIZE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(measure, "_cli_context_size", None, raising=False)
    monkeypatch.setattr(measure, "detect_runtime", lambda: "codex")
    monkeypatch.setattr(measure, "_latest_codex_logged_context_window", lambda: (None, None))
    monkeypatch.setattr(measure, "_codex_config_int", lambda _key: None)
    monkeypatch.setattr(measure, "_codex_config_model", lambda: model)
    monkeypatch.setattr(measure, "_context_window_cache", None, raising=False)
    window, reason = audit.detect_context_window()
    assert window >= 1_000_000, (window, reason)


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("gpt-5.6-sol", 2.0875),
        ("gpt-5.6-terra", 0.8350),
        ("gpt-5.6-luna", 0.0835),
    ],
)
def test_gpt56_base_cost_includes_cached_and_cache_write_tokens(model, expected):
    cost = measure._get_model_cost(
        model,
        input_tokens=50_000,
        output_tokens=50_000,
        cache_read=50_000,
        cache_create=50_000,
    )
    assert math.isclose(cost, expected)


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("gpt-5.6-sol", 68.50),
        ("gpt-5.6-terra", 27.40),
        ("gpt-5.6-luna", 2.74),
    ],
)
def test_gpt56_long_context_cost_uses_documented_multiplier(model, expected):
    cost = measure._get_model_cost(
        model,
        input_tokens=1_000_000,
        output_tokens=1_000_000,
        cache_read=1_000_000,
        cache_create=1_000_000,
    )
    assert math.isclose(cost, expected)


@pytest.mark.parametrize(
    ("model", "rate"),
    [
        ("openrouter/openai/gpt-5.6-sol-2026-07-09", 5.0),
        ("GPT-5.6 Terra", 2.0),
        ("gpt-5.6_luna", 0.20),
        ("gpt-5.6", 5.0),
    ],
)
def test_hook_savings_uses_gpt56_canonical_input_rates(monkeypatch, model, rate):
    for env_key in (
        "TOKEN_OPTIMIZER_COST_PER_MTOK",
        "CLAUDE_MODEL",
        "ANTHROPIC_MODEL",
        "CODEX_MODEL",
        "OPENAI_MODEL",
        "MODEL",
    ):
        monkeypatch.delenv(env_key, raising=False)
    monkeypatch.setenv("CODEX_MODEL", model)
    assert archive_result._estimate_savings_cost_per_mtok() == rate


@pytest.mark.parametrize(
    ("model", "input_rate", "cache_read_rate", "cache_write_rate", "output_rate"),
    [
        ("gpt-5.6-sol", 5.0, 0.50, 6.25, 30.0),
        ("gpt-5.6-terra", 2.0, 0.20, 2.50, 12.0),
        ("gpt-5.6-luna", 0.20, 0.02, 0.25, 1.20),
    ],
)
def test_fleet_uses_gpt56_canonical_rates(model, input_rate, cache_read_rate, cache_write_rate, output_rate):
    rates = fleet.DEFAULT_PRICING[model]
    assert math.isclose(rates["input"] * 1e6, input_rate)
    assert math.isclose(rates["cache_read"] * 1e6, cache_read_rate)
    assert math.isclose(rates["cache_write"] * 1e6, cache_write_rate)
    assert math.isclose(rates["output"] * 1e6, output_rate)


# Sol cost 4/20 from 2026-08-21 until 2026-11-30 and 5/30 on every other day.
SOL_DAYS = [("2026-07-10", 5.0, 30.0, 10.0, 45.0), ("2026-08-20", 5.0, 30.0, 10.0, 45.0),
            ("2026-08-21", 4.0, 20.0, 8.0, 30.0), ("2026-11-22", 4.0, 20.0, 8.0, 30.0),
            ("2026-11-30", 4.0, 20.0, 8.0, 30.0), ("2026-12-01", 5.0, 30.0, 10.0, 45.0)]


@pytest.mark.parametrize("model", ["gpt-5.6-sol", "gpt-5.6", "openrouter/openai/gpt-5.6-sol-2026-07-09"])
@pytest.mark.parametrize("day,inp,out,long_inp,long_out", SOL_DAYS)
def test_sol_usage_keeps_the_price_of_its_own_day(model, day, inp, out, long_inp, long_out):
    cost = lambda i, o: measure._get_model_cost(model, i, o, as_of=day)  # noqa: E731
    assert math.isclose(cost(100_000, 0), 0.1 * inp)
    assert math.isclose(cost(0, 100_000), 0.1 * out)
    # 1M input tokens is over the 272K line, so the long-prompt card of that day applies.
    assert math.isclose(cost(1_000_000, 0), long_inp)
    assert math.isclose(cost(1_000_000, 1_000_000) - cost(1_000_000, 0), long_out)


@pytest.mark.parametrize("day,inp,out,long_inp,long_out", SOL_DAYS)
def test_every_sol_reader_uses_the_same_day(day, inp, out, long_inp, long_out):
    tier = measure.PRICING_TIERS["anthropic"]
    for prompt, want_in, want_out in ((1_000, inp, out), (1_000_000, long_inp, long_out)):
        card = measure._counted_exact_card("gpt-5.6-sol", tier, prompt, day)
        assert (card["input"], card["output"]) == (want_in, want_out)
        card = limit_units._resolve_card(measure, "gpt-5.6-sol", per_request=True, full_input=prompt, as_of=day)
        assert (card["input"], card["output"]) == (want_in, want_out)
    tokens = fleet.TokenBreakdown(input=100_000, output=100_000, cache_read=0, cache_write=0)
    for model in ("gpt-5.6-sol", "gpt-5.6"):
        assert math.isclose(fleet.calculate_cost(tokens, model, as_of=day), 0.1 * (inp + out))


def test_sol_usage_with_no_day_takes_the_cheaper_card_for_short_and_long_prompts():
    assert math.isclose(measure._get_model_cost("gpt-5.6-sol", 100_000, 0, as_of=""), 0.4)
    assert math.isclose(measure._get_model_cost("gpt-5.6-sol", 1_000_000, 0, as_of=""), 8.0)


def test_gpt6_astra_pricing_is_registered():
    rates = measure.OPENAI_MODEL_PRICING["gpt-6-astra"]
    assert rates["input"] == 10.0
    assert rates["cache_read"] == 1.0
    assert rates["cache_write"] == 12.50
    assert rates["output"] == 50.0
    lc = measure.OPENAI_LONG_CONTEXT_PRICING["gpt-6-astra"]
    assert lc["input"] == 20.0
    assert lc["cache_read"] == 2.0
    assert lc["cache_write"] == 25.0
    assert lc["output"] == 75.0
    assert fleet.DEFAULT_PRICING["gpt-6-astra"]["input"] * 1e6 == 10.0
    assert archive_result._HOOK_INPUT_COST_PER_MTOK["gpt-6-astra"] == 10.0


# GPT-6.3 Astra, from OpenAI's price page (2026-12-22). Without a card every Codex session on it cost $0.
GPT63 = {"gpt-6.3-astra", "gpt-6.3-astra-healthcare", "gpt-6.3-astra-law"}


def test_gpt_6_3_astra_has_its_own_short_and_long_card():
    import json
    from pathlib import Path
    doc = json.loads((Path(__file__).resolve().parents[1] / "skills/token-optimizer/pricing/prices.json").read_text())
    short = {"input": 8.0, "output": 40.0, "cache_read": 0.4, "cache_write": 10.0}
    long = {"input": 16.0, "output": 60.0, "cache_read": 0.8, "cache_write": 20.0}
    assert {k: v for k, v in doc["openai"].items() if k.startswith("gpt-6.3-astra")} == dict.fromkeys(GPT63, short)
    assert {k: v for k, v in doc["openai_long_context"].items() if k.startswith("gpt-6.3-astra")} == dict.fromkeys(GPT63, long)
