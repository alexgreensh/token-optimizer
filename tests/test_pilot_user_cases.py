"""What each kind of pilot user sees: real pre-install baseline, short baseline,
nearly no messages, no baseline."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"))

from test_crosscheck_verdict import _seed_divergent_units, measure  # noqa: F401
from _measure import capacity_gain, own_price_card, pilot_report


@pytest.fixture(params=["claude", "codex", "antigravity"])
def rt(request, measure, monkeypatch):
    monkeypatch.setenv("TOKEN_OPTIMIZER_RUNTIME", request.param)
    return measure


def _pool(rt, **kw):
    mod, tmp = rt
    _seed_divergent_units(tmp, **kw)
    cutoff = (mod.datetime.now() - mod.timedelta(days=30)).strftime("%Y-%m-%d")
    return mod._session_weight_pool_savings(cutoff, days=30, tier="anthropic")


def test_nearly_no_messages_falls_back_to_calls(rt):
    # 200 sessions, 0 messages in the baseline: messages cannot carry a comparison.
    pool = _pool(rt, heavy_msgs=0)
    assert pool["work_unit"] == "api_call"


def test_one_message_per_session_is_the_floor(rt):
    # 1 x 200 messages >= 200 sessions in both eras. Own test: the anchor is frozen once seeded.
    assert _pool(rt, heavy_msgs=1, light_msgs=1)["work_unit"] == "message"


def test_messages_never_inflate_when_mostly_missing():
    arm = {"messages": 99, "sessions": 100, "tokens": 1000.0, "unmessaged_tokens": 0.0}
    assert not own_price_card.messages_complete(arm)
    assert own_price_card.messages_complete(dict(arm, messages=100))
    # 60 of 1,000 tokens (6%) on message-less days is past the 5% allowance; 50 is not.
    assert not own_price_card.messages_complete(dict(arm, messages=100, unmessaged_tokens=60.0))
    assert own_price_card.messages_complete(dict(arm, messages=100, unmessaged_tokens=50.0))


def test_short_baseline_has_no_whole_population_comparison(rt):
    # 99 baseline sessions, one under the 100 the comparison needs.
    assert _pool(rt, heavy_n=99) is None


def test_disclosed_units_carry_their_own_capacity(rt):
    # Anchor 20M/session, 40 calls; now 10M, 40 calls: per call the cost halves, +100%.
    # Per message 20M/120 -> 10M/600, a tenth: +900%.
    pool = _pool(rt)
    assert pool["work_unit"] == "message"
    others = {o["unit"]: o["capacity_pct"] for o in pool["other_units"]}
    assert others["api_call"] == pytest.approx(100.0, abs=0.5)


def test_real_baseline_text_names_the_period_and_the_disagreeing_unit():
    ba = {"transformation_state": "ok", "actual_monthly_usd": 100.0, "counterfactual_monthly_usd": 110.0,
          "baseline_provenance": {"coverage": "pre_install"},
          "session_weight_pool": {"work_unit": "message", "other_units": [
              {"unit": "api_call", "capacity_pct": -40.0}, {"unit": "output_token", "capacity_pct": 10.4}]}}
    pct, basis = pilot_report._capacity(ba)
    units = pilot_report.unit_disclosure(ba)
    # -40% differs in sign; +10.4 against +10 is 4% apart, inside the 10% band.
    assert units["other_units"] == [{"unit": "api_call", "capacity_pct": -40}]
    line = pilot_report.render({"capacity_pct": pct, "capacity_basis": basis, "capacity_units": units})[1]
    assert line.startswith("Capacity, last 30 days: +10% more work from the same budget, per message, vs your 30 days before install")
    assert "(same comparison: no gain per API call)" in line


def test_no_baseline_shows_the_itemized_figure_or_nothing():
    assert capacity_gain.compute({"before_after": {}}) is None
    assert pilot_report.render({})[1] == "Capacity since install: not measured yet"
