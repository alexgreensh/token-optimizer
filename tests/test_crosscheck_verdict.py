"""Cross-check verdict: the two work-unit methods must actually agree before
the transformation is headlined.

The session-weight pool measures the transformation through two independent
units of work (API calls and messages). The CLI used to claim the cross-check
"agrees within ~10%" without ever comparing the figures, so a disagreeing
pair could not stop the hero from rendering.

The verdict is now computed once on the pool (crosscheck.agrees /
crosscheck.gap_pct) and every surface reads the same answer. When the two
methods disagree by more than 10% or on sign, the transformation is not
headlined: the payload returns reason="methods_disagree" with
monthly_savings_usd = 0 and both disputed figures preserved on
session_weight_pool; the CLI prints a plain disagreement line; the dashboard
renders a neutral card like net_negative; the weekly full-workload figure
falls back to measured savings.

Run: python3 -m pytest tests/test_crosscheck_verdict.py -v
"""
from _activity_fixtures import stamp_activity
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from test_transformation_card_fix import JUNE_BASELINE, _SCHEMA, measure


def _seed_divergent_units(tmp, heavy_n=200, heavy_inp=20_000_000,
                        light_n=200, light_inp=10_000_000,
                        heavy_calls=40, heavy_msgs=120,
                        light_calls=40, light_msgs=600):
    """Two months where the calls-per-message ratio differs between eras.

    Heavy (anchor) month: `heavy_n` sessions x `heavy_calls` calls x `heavy_msgs`
    messages. Light (current) window: `light_n` sessions x `light_calls` calls x
    `light_msgs` messages. Holding calls constant while messages grow 5x makes
    the per-API-call and per-message transformations land far apart: the
    disagreement the verdict exists to catch.
    """
    snap = Path(tmp)
    snap.mkdir(parents=True, exist_ok=True)
    (snap / "baseline_state.json").write_text(json.dumps(JUNE_BASELINE))
    db = snap / "trends.db"
    if db.exists():
        db.unlink()
    conn = sqlite3.connect(db)
    conn.executescript(_SCHEMA)
    now = datetime.now()
    anchor_month = (now.replace(day=1) - timedelta(days=1)).replace(day=1)
    mu = {"claude-opus-4-8": 1_000_000}
    rows = []
    for _ in range(heavy_n):
        rows.append((anchor_month.strftime("%Y-%m-%d"), heavy_inp, 12.0,
                     heavy_calls, heavy_msgs))
    for _ in range(light_n):
        rows.append((now.strftime("%Y-%m-%d"), light_inp, 12.0,
                     light_calls, light_msgs))
    for i, (date, inp, mins, calls, msgs) in enumerate(rows):
        conn.execute(
            "INSERT INTO session_log (jsonl_path, date, input_tokens, output_tokens, "
            "cache_hit_rate, cache_create_5m_tokens, cache_create_1h_tokens, "
            "model_usage_json, all_model_usage_json, is_sidechain, duration_minutes, "
            "api_calls, message_count) VALUES (?,?,?,?,?,?,?,?,?,0,?,?,?)",
            (f"/s/{tmp}/{i}.jsonl", date, inp, int(inp * 0.01), 0.97,
             int(inp * 0.02), 0, json.dumps(mu), json.dumps(mu), mins,
             calls, msgs),
        )
    stamp_activity(conn)
    conn.commit()
    conn.close()


@pytest.fixture()
def priced(measure, monkeypatch):
    """The verdict under a runtime that prices tokens. Antigravity is credit metered
    and headlines no before/after at all: that is checked first, then the
    verdict runs as Claude so no assertion is skipped."""
    mod, tmp = measure
    if mod.detect_runtime() == "antigravity":
        res = mod._estimate_before_after_savings(days=30)
        assert res["reason"] == "estimated_billing"
        assert res["monthly_savings_usd"] == 0.0
        monkeypatch.setattr(mod, "detect_runtime", lambda: "claude")
    return mod, tmp


# ---------------------------------------------------------- 1. the helper

def test_agrees_within_ten_percent(measure):
    mod, _ = measure
    assert mod._crosscheck_agrees(100.0, 105.0) == (True, 4.8)
    assert mod._crosscheck_agrees(2000.0, 2000.0) == (True, 0.0)
    # Boundary: |a-b| == 10% of max(|a|,|b|) still agrees.
    assert mod._crosscheck_agrees(100.0, 111.11)[0] is True
    # Two negative figures close together agree too.
    assert mod._crosscheck_agrees(-100.0, -105.0)[0] is True


def test_disagrees_on_size(measure):
    mod, _ = measure
    agrees, gap = mod._crosscheck_agrees(100.0, 500.0)
    assert agrees is False
    assert gap == pytest.approx(80.0)


def test_disagrees_on_sign(measure):
    mod, _ = measure
    agrees, gap = mod._crosscheck_agrees(1000.0, -9000.0)
    assert agrees is False
    assert gap == pytest.approx(111.1)
    assert mod._crosscheck_agrees(-50.0, 50.0)[0] is False
    assert mod._crosscheck_agrees(0.0, 500.0)[0] is False


def test_zero_and_missing_inputs(measure):
    mod, _ = measure
    assert mod._crosscheck_agrees(0.0, 0.0) == (True, 0.0)
    assert mod._crosscheck_agrees(0.0, -0.0) == (True, 0.0)
    assert mod._crosscheck_agrees(None, 5.0) == (False, None)
    assert mod._crosscheck_agrees(5.0, None) == (False, None)
    assert mod._crosscheck_agrees(float("nan"), 5.0) == (False, None)
    assert mod._crosscheck_agrees(float("inf"), 5.0) == (False, None)
    assert mod._crosscheck_agrees("12.5", 12.0) == (True, 4.0)


def test_verdict_recomputes_ignoring_stored_flag(measure):
    """A stored `agrees` flag is payload for JSON consumers only. Decision
    paths must recompute from the raw figures: a stale or hand-edited flag
    can lie in either direction."""
    mod, _ = measure
    # No second method means nothing corroborates a direction (finding 10).
    assert mod._crosscheck_verdict(None) is False
    assert mod._crosscheck_verdict({}) is False
    assert mod._crosscheck_verdict({"transformation_usd": 100.0}) is False
    # Stale TRUE flag over disagreeing numbers -> disagree.
    assert mod._crosscheck_verdict(
        {"transformation_usd": 1000.0,
         "crosscheck": {"transformation_usd": -9000.0,
                        "agrees": True}}) is False
    # Stale FALSE flag over agreeing numbers -> agree.
    assert mod._crosscheck_verdict(
        {"transformation_usd": 100.0,
         "crosscheck": {"transformation_usd": 105.0,
                        "agrees": False}}) is True
    # Missing primary figure cannot agree.
    assert mod._crosscheck_verdict(
        {"crosscheck": {"transformation_usd": 5.0,
                        "agrees": True}}) is False


# ------------------------------------------- 2. verdict stored on the payload

def test_pool_payload_carries_the_verdict(priced):
    """crosscheck.agrees / crosscheck.gap_pct must ride on every payload so all
    surfaces read the same answer instead of comparing (or not) themselves."""
    mod, tmp = priced
    _seed_divergent_units(tmp, light_msgs=120)  # proportional: agrees
    res = mod._estimate_before_after_savings(days=30)
    cross = (res.get("session_weight_pool") or {}).get("crosscheck")
    assert cross is not None
    assert cross["agrees"] is True
    assert isinstance(cross["gap_pct"], float)
    assert cross["gap_pct"] <= 10.0


# ------------------------------------------------ 3. methods_disagree state

def test_divergent_units_suppress_the_headline(priced):
    """Oct 30 rule (62944086), restored: two units on opposite sides of zero, or more
    than 10% of the larger apart, headline nothing, whichever unit leads; both figures
    stay available for display."""
    mod, tmp = priced
    _seed_divergent_units(tmp)  # 5x messages per call in the current era
    res = mod._estimate_before_after_savings(days=30)
    pool = res.get("session_weight_pool")
    assert pool is not None, "session-weight pool did not engage"
    # Messages lead (20M/120 -> 10M/600 tokens per message), per call 20M/40 -> 10M/40:
    # both positive and far more than 10% apart.
    assert pool["work_unit"] == "message" and pool["crosscheck"]["unit"] == "api_call"
    assert pool["crosscheck"]["agrees"] is False
    assert res.get("reason") == "methods_disagree"
    assert res.get("transformation_state") == "methods_disagree"
    assert res.get("monthly_savings_usd") == 0.0
    assert pool["transformation_usd"] > 0
    assert pool["crosscheck"]["transformation_usd"] != pytest.approx(
        pool["transformation_usd"], rel=0.1)
    assert res.get("main_transformation_usd", 0) > 0
    assert res.get("actual_monthly_usd", 0) > 0


def test_disagreement_takes_precedence_over_net_negative(measure):
    """Opposite directions are a disagreement, never a regression claim: the
    verdict is decided before net_negative, and both signed figures stay.

    Same price per token in both eras (same model, same shape), 200 sessions each:
      anchor 10M tokens, 40 calls, 120 messages; now 20M, 120 calls, 120 messages.
      per message: 10M/120 -> 20M/120 tokens, at 120 messages now the counterfactual
        is 10M, half of actual: transformation = -actual/2 (negative).
      per call: 10M/40 = 250K -> 20M/120 = 166.7K; counterfactual 250K x 120 = 30M,
        1.5x actual: transformation = +actual/2 (positive). The units disagree.
    """
    mod, tmp = measure
    _seed_divergent_units(tmp, heavy_inp=10_000_000, light_inp=20_000_000,
                          light_calls=120, light_msgs=120)
    res = mod._estimate_before_after_savings(days=30)
    assert res.get("monthly_savings_usd") == 0.0
    if mod.detect_runtime() == "antigravity":
        # Antigravity never prices a before/after (no billed usage): that reason comes first.
        assert res.get("reason") == "estimated_billing"
        return
    assert res.get("reason") == "methods_disagree"
    assert res.get("transformation_state") == "methods_disagree"
    assert "net_shortfall_usd" not in res
    pool = res["session_weight_pool"]
    actual = pool["actual_usd"]
    assert pool["transformation_usd"] == pytest.approx(-actual / 2, rel=0.01)
    assert pool["crosscheck"]["transformation_usd"] == pytest.approx(actual / 2, rel=0.01)
    assert pool["crosscheck"]["agrees"] is False


def test_missing_second_method_headlines_nothing(measure):
    """Messages recorded but no messages in the current era for the second unit
    (or calls with no dated evidence): one covered method is not a verdict."""
    mod, tmp = measure
    _seed_divergent_units(tmp, light_msgs=0)  # calls lead; no message cross-check
    res = mod._estimate_before_after_savings(days=30)
    if mod.detect_runtime() == "antigravity":
        assert res.get("reason") == "estimated_billing"
        return
    pool = res.get("session_weight_pool")
    assert pool is not None and pool["work_unit"] == "api_call"
    assert pool["crosscheck"] is None
    assert res.get("reason") == "insufficient_coverage"
    assert res.get("transformation_state") == "insufficient_coverage"
    assert res.get("monthly_savings_usd") == 0.0
    assert pool["transformation_usd"] > 0  # the evidence stays visible


def test_incomplete_messages_cannot_supply_the_crosscheck(measure):
    """Calls lead because messages are incomplete in the current era; the same
    incomplete message counts must not then corroborate the call figure."""
    mod, tmp = measure
    _seed_divergent_units(tmp, light_msgs=120)  # proportional: would agree
    conn = sqlite3.connect(Path(tmp) / "trends.db")
    today = datetime.now().strftime("%Y-%m-%d")
    conn.execute("UPDATE session_log SET message_count=0 WHERE date=? AND rowid % 2 = 0",
                 (today,))
    stamp_activity(conn)
    conn.commit()
    conn.close()
    res = mod._estimate_before_after_savings(days=30)
    if mod.detect_runtime() == "antigravity":
        assert res.get("reason") == "estimated_billing"
        return
    pool = res.get("session_weight_pool")
    assert pool is not None and pool["work_unit"] == "api_call"
    assert pool["crosscheck"] is None
    assert res.get("reason") == "insufficient_coverage"
    assert res.get("monthly_savings_usd") == 0.0


def test_legacy_path_without_work_unit_pool_headlines_nothing(measure, monkeypatch):
    """No work-unit pool at all: the per-session legacy arms have no second method."""
    mod, tmp = measure
    _seed_divergent_units(tmp, light_msgs=120)
    monkeypatch.setattr(mod, "_session_weight_pool_savings", lambda *a, **kw: None)
    res = mod._estimate_before_after_savings(days=30)
    if mod.detect_runtime() == "antigravity":
        assert res.get("reason") == "estimated_billing"
        return
    assert res.get("session_weight_pool") is None
    assert res.get("reason") == "insufficient_coverage"
    assert res.get("monthly_savings_usd") == 0.0
    assert res.get("transformation_pct") == 0.0


def test_methods_disagree_keeps_estimated_pools_superseded(priced):
    """Parity with the net_negative early return: the estimated-volume pools
    must still be superseded (zeroed + labelled) on the disagree path."""
    mod, tmp = priced
    _seed_divergent_units(tmp)
    res = mod._estimate_before_after_savings(days=30, estimated_pools={
        "uncaptured_runtime": {"cost_saved_usd": 120.0},
        "behavioral_loops": {"cost_saved_usd": 45.0},
    })
    assert res.get("reason") == "methods_disagree"
    for name, pool in (res.get("estimated_volume_pools") or {}).items():
        assert pool["transformation_usd"] == 0.0, \
            f"pool {name} leaked a nonzero transformation on the disagree path"
        assert pool.get("superseded_by") == "session_weight"


def test_agreeing_units_still_headline(priced):
    """The agree path is unchanged: proportional units -> ok headline with the
    verdict stored for display."""
    mod, tmp = priced
    _seed_divergent_units(tmp, light_msgs=120)
    res = mod._estimate_before_after_savings(days=30)
    pool = res.get("session_weight_pool")
    assert pool is not None
    assert pool["crosscheck"]["agrees"] is True
    assert res.get("reason") != "methods_disagree"
    assert res.get("monthly_savings_usd") > 0
    assert res.get("transformation_state") == "ok"


# ----------------------------------------- 4. weekly full-workload fallback

def test_weekly_full_value_falls_back_when_methods_disagree(measure, monkeypatch):
    """The weekly card reads the same pool: a disagreeing cross-check drops the
    whole-workload figure so the card falls back to measured savings."""
    mod, _ = measure
    monkeypatch.setattr(mod, "detect_runtime", lambda: "claude")
    now = datetime(2026, 9, 5, tzinfo=timezone.utc).timestamp()
    pool = dict(transformation_usd=1000.0, actual_usd=30000.0,
                counterfactual_usd=31000.0, now_units=10,
                anchor_month="2026-06",
                crosscheck={"unit": "message",
                            "transformation_usd": -9000.0,
                            "agrees": False, "gap_pct": 1000.0})
    monkeypatch.setattr(mod, "_session_weight_pool_savings",
                        lambda *a, **kw: pool)
    assert mod._weekly_full_savings(resets_at=now + 3 * 86400, now=now) is None
    # The same when messages lead: no unit is exempt from the rule.
    pool["work_unit"] = "message"
    pool["crosscheck"]["unit"] = "api_call"
    assert mod._weekly_full_savings(resets_at=now + 3 * 86400, now=now) is None


def test_weekly_full_value_passes_when_methods_agree(measure, monkeypatch):
    mod, _ = measure
    monkeypatch.setattr(mod, "detect_runtime", lambda: "claude")
    now = datetime(2026, 9, 5, tzinfo=timezone.utc).timestamp()
    pool = dict(transformation_usd=50.0, actual_usd=100.0,
                counterfactual_usd=150.0, now_units=10,
                anchor_month="2026-06",
                crosscheck={"unit": "message", "transformation_usd": 52.0,
                            "agrees": True, "gap_pct": 3.8})
    monkeypatch.setattr(mod, "_session_weight_pool_savings",
                        lambda *a, **kw: pool)
    value = mod._weekly_full_savings(resets_at=now + 3 * 86400, now=now)
    assert value is not None
    assert value["saved_usd"] == pytest.approx(50.0)


def test_weekly_full_value_needs_a_second_method(measure, monkeypatch):
    """The weekly figure shares the rule: no cross-check, no whole-workload value."""
    mod, _ = measure
    monkeypatch.setattr(mod, "detect_runtime", lambda: "claude")
    now = datetime(2026, 9, 5, tzinfo=timezone.utc).timestamp()
    pool = dict(transformation_usd=50.0, actual_usd=100.0,
                counterfactual_usd=150.0, now_units=10,
                anchor_month="2026-06", crosscheck=None)
    monkeypatch.setattr(mod, "_session_weight_pool_savings",
                        lambda *a, **kw: pool)
    assert mod._weekly_full_savings(resets_at=now + 3 * 86400, now=now) is None


def test_weekly_full_value_dates_the_compared_days(measure, monkeypatch):
    """A baseline covering the start of the week leaves fewer compared days: the
    result names its own comparison start, separate from the subscription week."""
    mod, _ = measure
    monkeypatch.setattr(mod, "detect_runtime", lambda: "claude")
    now = datetime(2026, 9, 5, 12, tzinfo=timezone.utc).timestamp()
    pool = dict(transformation_usd=50.0, actual_usd=100.0,
                counterfactual_usd=150.0, now_units=10,
                anchor_month="2026-06", compared_from="2026-09-04",
                crosscheck={"unit": "message", "transformation_usd": 52.0})
    monkeypatch.setattr(mod, "_session_weight_pool_savings",
                        lambda *a, **kw: pool)
    resets = now + 3 * 86400
    value = mod._weekly_full_savings(resets_at=resets, now=now)
    assert value is not None
    week_start = datetime.fromtimestamp(resets, timezone.utc) - timedelta(days=7)
    assert value["start"] == week_start.isoformat()
    assert value["resets_at"] == resets
    compared = datetime.fromisoformat(value["compared_start"])
    assert compared == datetime.fromisoformat("2026-09-04").astimezone()
    assert compared > week_start
    assert value["compared_end"] == value["end"]


def test_weekly_counterfactual_never_reaches_the_dashboard(measure, monkeypatch):
    """Finding 13 guard: the weekly card never carries the whole-workload object,
    so the counted floor cannot be labelled as the before/after result."""
    mod, _ = measure
    full = {"saved_usd": 20.0, "start": "2026-09-01T00:00:00+00:00", "compared_start": "2026-09-01T00:00:00+00:00"}
    monkeypatch.setattr(mod, "_weekly_full_savings", lambda **kw: full)
    monkeypatch.setattr(mod, "_keepwarm_read_meters", lambda now=None: {
        "available": True, "stale": False, "age_s": 60, "five_hour_pct": 10.0,
        "seven_day_pct": 30.0, "seven_day_resets_at": None})
    res = mod.runway_snapshot(days=7) or {}
    assert res.get("weekly_full_value") is None
    assert all(w.get("full_value") is None for w in res.get("windows") or [])


# ------------------------------------------------------- 5. CLI rendering

def _cli_summary(before_after):
    return {
        "total_tokens": 120_000,
        "total_cost_usd": 12.34,
        "total_events": 5,
        "by_category": {},
        "daily_avg_usd": 0.41,
        "period_days": 30,
        "before_after": before_after,
    }


def test_cli_prints_the_real_crosscheck_figure_when_agreeing(
        measure, monkeypatch, capsys):
    """Agree path: the line stays, prints the actual cross-check figure on its
    real unit, and only claims agreement because the verdict says so."""
    mod, _ = measure
    monkeypatch.setattr(mod, "_install_date", lambda: "2026-01-01")
    ba = {
        "monthly_savings_usd": 1200.0,
        "actual_monthly_usd": 30000.0,
        "counterfactual_monthly_usd": 31200.0,
        "session_weight_pool": {
            "anchor_month": "2026-06", "work_unit": "api_call",
            "now_units": 150000, "before_cost_per_unit": 0.22,
            "after_cost_per_unit": 0.21,
            "transformation_usd": 1200.0,
            "price_mix_drift_usd": 0.0,
            "crosscheck": {"unit": "message",
                           "transformation_usd": 1150.0,
                           "agrees": True, "gap_pct": 4.2},
        },
        "breakdown": [], "breakdown_caveat": "",
    }
    monkeypatch.setattr(mod, "_get_merged_savings",
                        lambda days=30: _cli_summary(ba))
    mod.savings_report(days=30)
    out = capsys.readouterr().out
    assert "YOUR TRANSFORMATION: ~$1,200 over 30 days" in out
    assert "Cross-check on messages: $1,150 this period" in out
    assert "agrees" in out
    assert "does not agree" not in out


def test_cli_never_claims_agreement_without_verdict(measure, monkeypatch,
                                                    capsys):
    """A disagreeing cross-check must never print 'agrees within ~10%'."""
    mod, _ = measure
    monkeypatch.setattr(mod, "_install_date", lambda: "2026-01-01")
    ba = {
        "monthly_savings_usd": 1200.0,
        "actual_monthly_usd": 30000.0,
        "counterfactual_monthly_usd": 31200.0,
        "session_weight_pool": {
            "anchor_month": "2026-06", "work_unit": "api_call",
            "now_units": 150000, "before_cost_per_unit": 0.22,
            "after_cost_per_unit": 0.21,
            "transformation_usd": 1200.0,
            "price_mix_drift_usd": 0.0,
            "crosscheck": {"unit": "message",
                           "transformation_usd": -8400.0,
                           "agrees": False, "gap_pct": 114.3},
        },
        "breakdown": [], "breakdown_caveat": "",
    }
    monkeypatch.setattr(mod, "_get_merged_savings",
                        lambda days=30: _cli_summary(ba))
    mod.savings_report(days=30)
    out = capsys.readouterr().out
    assert "agrees within ~10%" not in out
    assert "does not agree" in out


def test_cli_methods_disagree_branch_shows_both_figures(
        measure, monkeypatch, capsys):
    mod, _ = measure
    monkeypatch.setattr(mod, "_install_date", lambda: "2026-01-01")
    ba = {
        "monthly_savings_usd": 0.0,
        "reason": "methods_disagree",
        "transformation_state": "methods_disagree",
        "session_weight_pool": {
            "work_unit": "api_call", "transformation_usd": 1200.0,
            "crosscheck": {"unit": "message",
                           "transformation_usd": -8400.0,
                           "agrees": False, "gap_pct": 114.3},
        },
    }
    monkeypatch.setattr(mod, "_get_merged_savings",
                        lambda days=30: _cli_summary(ba))
    mod.savings_report(days=30)
    out = capsys.readouterr().out
    assert "not headlined this period" in out
    assert "$1,200" in out
    assert "($1,200 vs $0 this period)" in out
    assert "YOUR TRANSFORMATION: ~$1,200" not in out  # no hero claim
    assert "agrees within ~10%" not in out


def test_cli_insufficient_coverage_is_neutral_and_keeps_evidence(
        measure, monkeypatch, capsys):
    mod, _ = measure
    monkeypatch.setattr(mod, "_install_date", lambda: "2026-01-01")
    ba = {
        "monthly_savings_usd": 0.0,
        "reason": "insufficient_coverage",
        "transformation_state": "insufficient_coverage",
        "actual_monthly_usd": 120.0, "counterfactual_monthly_usd": 100.0,
        "session_weight_pool": {"work_unit": "message", "transformation_usd": -20.0,
                                "crosscheck": None},
    }
    monkeypatch.setattr(mod, "_get_merged_savings",
                        lambda days=30: _cli_summary(ba))
    mod.savings_report(days=30)
    out = capsys.readouterr().out
    assert "not headlined this period" in out
    assert "$0 this period (est. $120 now vs" in out and "-$" not in out
    assert "carries more context" not in out
    assert "carries less" not in out


# -------------------------------------------------- 6. dashboard rendering

def test_dashboard_methods_disagree_suppresses_the_hero():
    """Disagreeing transformation estimates must not replace action savings."""
    from test_savings_render import fixture, render
    s = fixture()
    s["before_after"] = {
        "monthly_savings_usd": 0,
        "reason": "methods_disagree",
        "transformation_state": "methods_disagree",
        "session_weight_pool": {
            "work_unit": "api_call", "transformation_usd": 1200.0,
            "crosscheck": {"unit": "message",
                           "transformation_usd": -8400.0,
                           "agrees": False, "gap_pct": 114.3},
        },
    }
    html = render(s)
    assert "savings-transformation" not in html, \
        "the transformation hero must not render on methods_disagree"
    assert "savings-actions" in html
    assert "-$8,400" not in html


def test_dashboard_agreeing_payload_keeps_action_savings():
    from test_savings_render import fixture, render
    s = fixture()
    s["before_after"]["session_weight_pool"]["crosscheck"] = {
        "unit": "message", "transformation_usd": 1950.0,
        "agrees": True, "gap_pct": 2.5}
    html = render(s)
    assert "savings-transformation" not in html
    assert "savings-actions" in html


def test_flat_band_reads_near_zero_methods_as_no_change():
    import importlib, sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "skills" / "token-optimizer" / "scripts"))
    m = importlib.import_module("measure")
    pool = {"transformation_usd": 54.73, "crosscheck": {"transformation_usd": -704.65}}
    assert m._crosscheck_flat(pool, 27_820.04) is True
    big = {"transformation_usd": 1_500.0, "crosscheck": {"transformation_usd": 1_400.0}}
    assert m._crosscheck_flat(big, 27_820.04) is False
    split = {"transformation_usd": 54.73, "crosscheck": {"transformation_usd": -3_000.0}}
    assert m._crosscheck_flat(split, 27_820.04) is False
    assert m._crosscheck_flat(pool, 0) is False
