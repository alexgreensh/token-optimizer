"""Like-for-like before/after transformation pricing.

The transformation is a volume/efficiency comparison, not a vendor price index:
one current reference card per model family prices both eras, so moving from an
older Opus generation to a newer Opus generation cannot masquerade as a Token
Optimizer loss or saving, while real routing between families still counts.
"""
import importlib.util
import json
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from _activity_fixtures import stamp_activity
from helpers.measure_split import exec_source_module, isolated_measure
from test_transformation_card_fix import JUNE_BASELINE, _SCHEMA


@pytest.fixture
def measure(tmp_path, monkeypatch):
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(tmp_path))
    scripts_dir = str(Path(__file__).parent.parent / "skills" / "token-optimizer" / "scripts")
    sys.path.insert(0, scripts_dir)
    sys.modules.pop("measure", None)
    spec = importlib.util.spec_from_file_location(
        "measure", Path(scripts_dir) / "measure.py")
    mod = importlib.util.module_from_spec(spec)
    exec_source_module(mod)
    sys.modules["measure"] = mod
    # Keep this card isolated to the main work pool; delegated-work accounting is
    # asserted through the payload disclosure below.
    monkeypatch.setattr(mod, "_subagent_pool_savings", lambda **kw: {"actual_usd": 0.0, "counterfactual_usd": 0.0, "transformation_usd": 0.0, "premium_delegation_usd": 0.0, "sessions": 0, "by_model": {}})
    yield mod, tmp_path
    sys.path.remove(scripts_dir)
    sys.modules.pop("measure", None)


def _seed_model_months(tmp, before_model, after_model, before_factor=1.0, after_factor=1.0,
                       calls_equal=True):
    """Two complete months, identical token shape apart from model and a factor.

    before_factor/after_factor scale input-side volume per call. stamp_activity
    derives cache-write/read/output proportions from the inserted columns, so the
    whole token vector scales together.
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
    rows = []
    for i in range(120):
        rows.append((anchor_month.strftime("%Y-%m-%d"), int(100_000 * before_factor), before_model, 20))
    for i in range(120):
        rows.append((now.strftime("%Y-%m-%d"), int(100_000 * after_factor), after_model, 20))
    for i, (date, inp, model, calls) in enumerate(rows):
        mu = {model: inp}
        conn.execute(
            "INSERT INTO session_log (jsonl_path, date, input_tokens, output_tokens, "
            "cache_hit_rate, cache_create_5m_tokens, cache_create_1h_tokens, "
            "model_usage_json, all_model_usage_json, is_sidechain, duration_minutes, "
            "api_calls, message_count) VALUES (?,?,?,?,?,?,?,?,?,0,?,?,?)",
            (f"/s/{tmp}/{i}.jsonl", date, inp, int(inp * 0.01), 0.97,
             int(inp * 0.02), 0, json.dumps(mu), json.dumps(mu), 12.0,
             calls, calls * 3),
        )
    stamp_activity(conn)
    conn.commit()
    conn.close()


def _result(measure, before_model="claude-opus-4-8", after_model="claude-opus-5-5", after_factor=1.0):
    mod, tmp = measure
    _seed_model_months(tmp, before_model, after_model, after_factor=after_factor)
    return mod._estimate_before_after_savings(days=30)


@pytest.mark.parametrize("before_model,after_model", [
    ("claude-opus-4-8", "claude-opus-5-5"),
    ("claude-sonnet-4-6", "claude-sonnet-5-5"),
])
def test_generation_upgrade_is_not_a_transformation_loss(measure, before_model, after_model):
    """A newer generation inside one family with identical work must stay neutral.

    Both ids resolve to the SAME current-family reference card. Sonnet is the sharp
    case: exact-generation pricing would invent a saving because its cache-read
    rate fell disproportionately, not because Token Optimizer removed work.
    """
    res = _result(measure, before_model=before_model, after_model=after_model)
    pool = res["session_weight_pool"]
    assert pool["price_basis"] == "current_model_reference"
    assert abs(pool["transformation_usd"]) < 0.01


def test_family_routing_saving_still_counts_like_for_like(measure):
    """Opus -> Sonnet at unchanged volume is a real routing saving, not drift."""
    res = _result(measure, after_model="claude-sonnet-5-5")
    pool = res["session_weight_pool"]
    assert pool["price_basis"] == "current_model_reference"
    assert pool["counterfactual_usd"] > pool["actual_usd"] * 1.5
    assert res["transformation_state"] in {"ok", "methods_disagree"}


def test_heavier_current_volume_still_falls_back_to_net_negative(measure):
    """The like-for-like card must not become a hiding place for real regression."""
    res = _result(measure, after_model="claude-opus-5-5", after_factor=1.35)
    assert res["transformation_state"] == "net_negative"
    assert res["monthly_savings_usd"] == 0.0


def test_weight_pool_counts_delegated_usage_once_from_combined_activity(measure):
    """The subagent window is not additive: parent rows already carry delegated work.

    daily_usage_json is the combined parent+delegated map; parent_daily_usage_json is
    parent-only. This fixture makes them differ and proves the pool uses the combined
    map while is_sidechain rows remain excluded.
    """
    mod, tmp = measure
    _seed_model_months(tmp, "claude-opus-4-8", "claude-opus-5-5")
    conn = sqlite3.connect(Path(tmp) / "trends.db")
    day = datetime.now().strftime("%Y-%m-%d")
    rowid, raw = conn.execute(
        "SELECT rowid, daily_usage_json FROM session_log WHERE date=? LIMIT 1", (day,)).fetchone()
    combined = json.loads(raw)
    parts = combined[day]["claude-opus-5-5"]
    combined[day]["claude-haiku-4-5-20251001"] = {
        "fresh_input": 50_000, "cache_read": 0, "cache_create": 0,
        "cache_create_1h": 0, "cache_create_5m": 0, "output": 0,
    }
    conn.execute("UPDATE session_log SET daily_usage_json=? WHERE rowid=?",
                 (json.dumps(combined), rowid))
    conn.commit()
    priced = mod._price_parent_window(conn, "AND date >= ?", (day,), "anthropic")
    conn.close()
    assert priced["model_classes"]["haiku"]["fresh_input"] == pytest.approx(50_000)


def test_subagent_delta_is_not_added_twice_and_payload_says_why(measure):
    res = _result(measure)
    accounting = res.get("subagent_accounting")
    assert accounting is not None
    assert accounting["included_in_session_weight_pool"] is True
    assert "double" in accounting["reason"].lower()
    assert res["subagent_transformation_usd"] == 0.0


def test_cost_per_message_comparison_discloses_same_prices_different_unit(measure):
    res = _result(measure)
    comparison = res.get("cost_per_message_comparison")
    assert comparison is not None
    assert comparison["same_price_basis"] is True
    assert comparison["trend_price_basis"] == "current_model_reference"
    assert comparison["transformation_price_basis"] == "current_model_reference"
    assert "message" in comparison["difference_reason"].lower()
    assert "api call" in comparison["difference_reason"].lower()


@pytest.mark.parametrize("runtime,model", [
    ("codex", "gpt-5-codex"),
    ("antigravity", "gemini-3-pro"),
])
def test_like_for_like_reference_card_covers_runtime_models(tmp_path, runtime, model):
    """TOKEN_OPTIMIZER_RUNTIME=codex/antigravity both price their own exact cards."""
    _seed_model_months(tmp_path, model, model)
    with isolated_measure(env={
            "TOKEN_OPTIMIZER_RUNTIME": runtime,
            "TOKEN_OPTIMIZER_SNAPSHOT_DIR": str(tmp_path)}) as mod:
        assert mod.detect_runtime() == runtime
        from _measure import like_for_like
        key = like_for_like.model_key(mod, model)
        valued = like_for_like.value_model_classes(mod, {key: {
            "fresh_input": 1_000_000.0, "cache_read": 0.0, "cache_create_5m": 0.0,
            "cache_create_1h": 0.0, "output": 0.0, "unsplit": 0.0,
        }})
        assert valued is not None
        assert valued["usd"] > 0
        assert valued["coverage"] == 1.0
        res = mod._estimate_before_after_savings(days=30)
        if runtime == "antigravity":
            # Credit-metered runtime: the honest behavior is still no token-priced
            # transformation, now with an explicit billing reason.
            assert res["reason"] == "estimated_billing"
        else:
            assert res["session_weight_pool"]["price_basis"] == "current_model_reference"


def test_cache_create_total_is_not_double_counted_with_ttl_split(measure):
    mod, _tmp = measure
    from _measure import like_for_like
    classes = like_for_like.empty_classes()
    like_for_like.add_parts(classes, {
        "cache_create": 100, "cache_create_1h": 25, "cache_create_5m": 25})
    assert classes["cache_create_1h"] == 25
    assert classes["cache_create_5m"] == 75
    assert classes["cache_create_1h"] + classes["cache_create_5m"] == 100
