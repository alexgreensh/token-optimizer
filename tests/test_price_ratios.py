"""Cache reads cost 0.1x, 0.05x or 0.025x of input, depending on the model: read its card, never a constant."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from test_keepwarm_arm_dedup import m  # noqa: F401  isolated measure facade fixture

SCRIPTS = Path(__file__).resolve().parent.parent / "skills" / "token-optimizer" / "scripts"
PRICES = json.loads((SCRIPTS.parent / "pricing" / "prices.json").read_text(encoding="utf-8"))
READS = [("claude-opus-5", 0.1), ("claude-opus-5-5", 0.05), ("claude-opus-5-6", 0.05), ("claude-sonnet-5-6", 0.05),
         ("claude-fable-5-2", 0.025), ("claude-haiku-5-5", 0.1)]
HOUR = 3600.0


def dollars(model, prompt):
    """Input price per million tokens. Haiku 5.5 is five times dearer above 100,000 tokens of prompt."""
    return {"claude-opus-5": 5.0, "claude-opus-5-5": 4.0, "claude-opus-5-6": 4.0, "claude-sonnet-5-6": 2.0,
            "claude-fable-5-2": 8.0, "claude-haiku-5-5": 0.5 if prompt > 100_000 else 0.1}[model]


def turn(model, at, read=0, write=0, **more):
    return dict({"model": model, "timestamp": "2026-12-01T%02d:%02d:00Z" % (at // 60, at % 60), "cache_read": read,
                 "cache_creation": write, "cache_creation_1h": write, "input_tokens": 10}, **more)


# ---------------------------------------------------------------- the keep-warm watchdog and its bookings

@pytest.mark.parametrize("model, price, read", [
    ("claude-opus-5-6", 4.0, 0.2), ("claude-sonnet-5-6", 2.0, 0.1), ("claude-fable-5-2", 8.0, 0.2),
    ("claude-opus-5", 5.0, 0.5), ("claude-haiku-5-5", 0.5, 0.05)])
def test_a_ping_and_the_reload_it_spares_use_the_models_own_card(m, model, price, read):  # noqa: F811
    from _measure import savings_story
    facade, _ = m
    assert facade._keepwarm_ping_cost_est(200_000, model) == pytest.approx((210_000 * read + 1000 * price) / 1e6)
    record = {"model": model, "prefix_proxy": 200_000, "ttl_kind": "1h"}
    assert savings_story.keepwarm_reload_value(facade, record) == pytest.approx(200_000 * (2 * price - read) / 1e6)


def test_ledger_and_savings_rows_keep_the_family_label(m):  # noqa: F811
    assert m[0]._keepwarm_model_norm("claude-opus-5-6") == "opus"


# ---------------------------------------------------------------- the standalone modules

@pytest.mark.parametrize("model, read", READS)
def test_a_cache_break_and_a_ping_are_priced_per_model(model, read):
    import cache_ttl_policy as policy
    broken = policy.detect_runtime_cache_breaks([turn(model, 0, write=100_000), turn(model, 5, write=100_000)])
    assert broken["wasted_reference_units"] == pytest.approx(
        100_000 * (2 - read) * dollars(model, 100_010))
    cold = policy._aggregate_session_metrics(
        [{"turns": [turn(model, 0, write=200_000), turn(model, 90, write=200_000)]}], is_subagent_filter=False)
    price = dollars(model, 200_010)
    assert cold["cold_rebuild_gt_60m_units"] == pytest.approx(200_000 * (2 - read) * price)
    assert cold["cold_gt_60m_ping_units"] == pytest.approx((200_000 * read + 1000 + 64 * 5) * price)


@pytest.mark.parametrize("model, five_minutes_wins", [("claude-opus-5", True), ("claude-opus-5-6", False)])
def test_the_lifetime_break_even_depends_on_the_card(model, five_minutes_wins):
    """64 of 100 tokens read back after a pause: worth it at 0.1x reads, a loss at 0.05x."""
    import cache_ttl_policy as policy
    turns = [turn(model, 0, write=100_000), turn(model, 30, read=64_000)]
    metrics = policy._aggregate_session_metrics([{"turns": turns}], is_subagent_filter=False)
    controls = {"main_ttl": "1h", "main_source": "host_default", "runtime": "claude", "settings_state": "ok"}
    lever = policy._evaluate_main_lever(controls, metrics)[0]
    assert (lever["net_5m_downgrade_units"] > 0) is five_minutes_wins
    assert (lever["observed_ratio"] < lever["break_even_ratio"]) is five_minutes_wins


@pytest.mark.parametrize("model, read", READS)
def test_a_cohort_remembers_the_price_of_its_reads(tmp_path, model, read):
    import cache_ttl_cohorts as cohorts
    cohorts.record_segment_observation(
        tmp_path, session_id="s", segment_index=0, cohort="bounded_automated_job", chosen_ttl="5m", segment_end_ts=0.0,
        discounted_writes=100_000, extra_lost_reads=50_000, at_risk_context=0, paused_5_60=True, model=model, now=2 * HOUR)
    entry = cohorts.load_state(tmp_path)[0]["cohorts"]["bounded_automated_job"]
    assert entry["mature_5m_net_units"] == pytest.approx(
        (100_000 * 0.75 - 50_000 * (1.25 - read)) * dollars(model, 0))


# Speed's example: 1M cheap writes saved on Haiku and 600K reads lost on Opus. In tokens that
# looks like a win of 30,000. In money it is $0.075 won and $2.88 lost.
MIXED = 1_000_000 * 0.75 * 0.1 - 600_000 * (1.25 - 0.05) * 4.0


def test_a_cohort_of_mixed_models_is_added_up_in_money(tmp_path):
    import cache_ttl_cohorts as cohorts
    for sid, model, writes, lost in (("a", "claude-haiku-5-5", 1_000_000, 0), ("b", "claude-opus-5-6", 0, 600_000)):
        cohorts.record_segment_observation(
            tmp_path, session_id=sid, segment_index=0, cohort="bounded_automated_job", chosen_ttl="5m", segment_end_ts=0.0,
            discounted_writes=writes, extra_lost_reads=lost, at_risk_context=0, paused_5_60=True, model=model, now=2 * HOUR)
    entry = cohorts.load_state(tmp_path)[0]["cohorts"]["bounded_automated_job"]
    assert entry["mature_5m_net_units"] == pytest.approx(MIXED) and MIXED < -2_800_000


def test_the_lifetime_advice_adds_mixed_models_up_in_money():
    import cache_ttl_policy as policy
    cheap = [{"turns": [turn("claude-haiku-5-5", 0, write=50_000)]} for _ in range(20)]
    dear = {"turns": [turn("claude-opus-5-6", 0, read=600_000, write=1), turn("claude-opus-5-6", 30, read=600_000)]}
    metrics = policy._aggregate_session_metrics(cheap + [dear], is_subagent_filter=False)
    controls = {"main_ttl": "1h", "main_source": "host_default", "runtime": "claude", "settings_state": "ok"}
    assert policy._evaluate_main_lever(controls, metrics)[0]["net_5m_downgrade_units"] == pytest.approx(MIXED, abs=10)


# ---------------------------------------------------------------- Haiku 5.5 has a second card above 100,000 tokens

@pytest.mark.parametrize("prompt, price", [(99_000, 0.1), (100_000, 0.1), (101_000, 0.5)])
def test_a_long_haiku_prompt_is_priced_at_its_own_card(m, prompt, price):  # noqa: F811
    import cache_ttl_policy as policy
    import mcp_cache_stability as mcs
    import price_ratios
    from _measure import keepwarm_economics, savings_story
    haiku = "claude-haiku-5-5"
    card = price_ratios.prices(haiku, prompt)
    assert (card.fresh, card.read, card.write_1h) == pytest.approx((price, price / 10, price * 2))
    assert keepwarm_economics.token_prices(m[0], haiku, prompt) == pytest.approx((price / 1e6, price / 1e7))
    record = {"model": haiku, "prefix_proxy": prompt, "ttl_kind": "1h"}
    assert savings_story.keepwarm_reload_value(m[0], record) == pytest.approx(prompt * price * 1.9 / 1e6)
    assert mcs._default_price_usd(haiku, prompt, 0, 0) == pytest.approx(mcs._facade_price_fn(m[0])(haiku, prompt, 0, 0))
    turns = [turn(haiku, 0, write=prompt - 10), turn(haiku, 5, write=prompt - 10)]
    assert policy.detect_runtime_cache_breaks(turns)["wasted_reference_units"] == pytest.approx((prompt - 10) * price * 1.9)


@pytest.mark.parametrize("prefix, price", [(98_000, 0.1), (101_000, 0.5)])
def test_a_ping_counts_its_whole_prompt(m, prefix, price):  # noqa: F811
    cost = m[0]._keepwarm_ping_cost_est(prefix, "claude-haiku-5-5")
    assert cost == pytest.approx((prefix * 1.05 * price / 10 + 1000 * price) / 1e6)


def test_a_model_with_one_card_costs_the_same_at_any_length():
    import price_ratios
    assert price_ratios.prices("claude-opus-5-6", 900_000) == price_ratios.prices("claude-opus-5-6", 1_000)


@pytest.mark.parametrize("model", [r[0] for r in READS])
def test_the_mcp_fallback_price_equals_the_real_one(m, model):  # noqa: F811
    import mcp_cache_stability as mcs
    assert mcs._default_price_usd(model, 100_000, 100_000, 0) == pytest.approx(
        mcs._facade_price_fn(m[0])(model, 100_000, 100_000, 0))


@pytest.mark.parametrize("model, read", READS)
def test_the_mcp_ping_value_uses_the_card(model, read):
    import mcp_cache_stability as mcs
    same = {"tool_order_digest": "t", "instr_order_digest": "i", "other_slots_digest": "o"}
    rows = [dict(same, session_id=str(i), model=model, first_ts=i * 1.5 * HOUR, last_ts=i * 1.5 * HOUR,
                 first_cr=0, first_cw=100_000, last_ttl_s=HOUR) for i in range(40)]
    got = mcs.evaluate_base_prefix_keepwarm(rows, enabled=True, now=1e6)
    assert got["expected_ev_ratio"] == pytest.approx(
        got["p_shrunk"] * 100_000 * got["calibrated_overlap"] * (2 - read) / (100_000 * read + 1000 + 320), rel=0.01)


# ---------------------------------------------------------------- the lookup itself

IDS = ["claude-" + k.replace("_", "-") for k in PRICES["anthropic"] if k != "sonnet_legacy"] + [
    "claude-opus-5-6[1m]", "us.anthropic.claude-opus-5-6-v1:0", "claude-opus-4-20250514", "claude-haiku-4-5@20251001",
    "claude-3-5-haiku-20241022", "claude-opus-5-9", "claude-sonnet-9", "opus", "sonnet"]


@pytest.mark.parametrize("model", IDS)
def test_the_light_lookup_agrees_with_the_price_engine(m, model):  # noqa: F811
    import price_ratios
    from _measure import limit_units
    full = limit_units.model_card_ratios(m[0], model)
    light = price_ratios.ratios(model)
    assert (light.read, light.write_5m, light.write_1h, light.output) == pytest.approx(
        (full["cache_read"], full["cache_write_5m"], full["cache_write_1h"], full["output"]))


@pytest.mark.parametrize("model", [None, "", "unknown", "<synthetic>", 7])
def test_an_unknown_model_gets_the_standard_ratios(model):
    import price_ratios
    assert price_ratios.ratios(model) == (0.1, 1.25, 2.0, 5.0)


def test_every_claude_card_states_its_cache_prices():
    """So the 0.1x in `card.get("cache_read", 0.1 * input)` can never be what a known model is billed at."""
    for table in ("anthropic", "anthropic_long_context"):
        for key, card in (PRICES.get(table) or {}).items():
            assert {"input", "output", "cache_read", "cache_write", "cache_write_1h"} <= set(card), key


def test_no_new_module_carries_its_own_read_ratio():
    fallback_for_a_card = {"postcompact_savings.py", "postcompact_reread_savings.py", "lever_savings.py"}
    own = {p.name for p in SCRIPTS.rglob("*.py")
           if re.search(r"^_?MULT_READ\b.*=\s*0\.", p.read_text(encoding="utf-8", errors="replace"), re.M)}
    assert own <= fallback_for_a_card


def test_the_cache_break_finding_speaks_in_dollars(monkeypatch):
    """The wasted figure is in millionths of a dollar. It was printed as "780,000 reference units"."""
    from detectors import cache_instability
    monkeypatch.delenv("FORCE_PROMPT_CACHING_5M", raising=False)
    model = "claude-opus-5-6"
    big, = cache_instability._scan_runtime_cache_breaks([turn(model, 0, write=100_000), turn(model, 5, write=100_000)])
    assert "(~$0.78 wasted)" in big["evidence"]
    small, = cache_instability._scan_runtime_cache_breaks(
        [turn("claude-haiku-5-5", 0, write=5_000), turn("claude-haiku-5-5", 5, write=5_000)])
    assert "(under $0.01 wasted)" in small["evidence"]
    assert "reference units" not in big["evidence"] + small["evidence"]
    assert "0.1x" not in big["suggestion"]  # a read is 0.05x here
