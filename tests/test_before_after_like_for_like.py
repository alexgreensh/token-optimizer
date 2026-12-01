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
    # Claude-transcript fixtures: pin the runtime so a TO_TEST_RUNTIME matrix run
    # does not point the collector at Codex/Antigravity homes.
    monkeypatch.setenv("TOKEN_OPTIMIZER_RUNTIME", "claude")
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
    # The before month must end up wholly outside the 30-day "now" window, whatever
    # today is. The 1st of last month is exactly 30 days ago on Dec 1 (Nov has 30
    # days), so the before rows were counted as "now": 120 + 120 + 1 = 241, not 121.
    anchor_month = (now.replace(day=1) - timedelta(days=1)).replace(day=1)
    if anchor_month.date() >= (now - timedelta(days=30)).date():
        anchor_month = (anchor_month - timedelta(days=1)).replace(day=1)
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
    parent-only. This fixture makes them differ and proves the parent row uses the
    combined map (the default legacy query still leaves separate sidechain rows out).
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


def test_after_opus_counts_current_opus_generation_ids(measure):
    """claude-opus-5-5 is Opus even though the raw mix key is generation-specific."""
    res = _result(measure)
    assert res["after_mix_label"].endswith("claude-opus-5-5")
    assert res["after_opus"] == pytest.approx(1.0)


def test_legacy_pretool_anchor_borrows_ledger_model_classes(measure):
    """A pinned anchor without model_classes must not bypass reference pricing."""
    mod, tmp = measure
    _seed_model_months(tmp, "claude-opus-4-8", "claude-opus-5-5")
    snap = Path(tmp)
    baseline = json.loads((snap / "baseline_state.json").read_text())
    conn = sqlite3.connect(snap / "trends.db")
    day = conn.execute(
        "SELECT MIN(date) FROM session_log WHERE date < ?",
        (datetime.now().strftime("%Y-%m-%d"),)).fetchone()[0]
    conn.close()
    baseline["window"] = {"start": day, "end": day, "sessions_used": 120,
                          "sessions_total": 120, "elapsed": True}
    (snap / "baseline_state.json").write_text(json.dumps(baseline))

    conn = sqlite3.connect(snap / "trends.db")
    mod.ensure_activity_view(conn)
    fresh = mod._price_parent_window(conn, "AND date BETWEEN ? AND ?", (day, day), None)
    conn.close()
    legacy_metrics = {key: value for key, value in fresh.items() if key != "model_classes"}
    (snap / "workload_anchor_pretool.json").write_text(json.dumps({
        "status": "pinned", "activity_basis": 1, "window": [day, day],
        "rates": mod._WEIGHT_POOL_FLAT_RATES, "metrics": legacy_metrics,
        "label": f"your pre-install baseline ({day} to {day})"}))

    res = mod._estimate_before_after_savings(days=30)
    pool = res["session_weight_pool"]
    assert pool["price_basis"] == "current_model_reference"
    assert pool["before_price_coverage"] == pytest.approx(1.0)


def test_weight_pool_includes_parser_netted_sidechain_rows_once(measure):
    """Standalone delegated rows count when claim netting makes them disjoint."""
    mod, tmp = measure
    _seed_model_months(tmp, "claude-opus-4-8", "claude-opus-5-5")
    conn = sqlite3.connect(Path(tmp) / "trends.db")
    cols = {row[1] for row in conn.execute("PRAGMA table_info(session_log)")}
    if "usage_parser_version" not in cols:
        conn.execute("ALTER TABLE session_log ADD COLUMN usage_parser_version INTEGER")
    day = datetime.now().strftime("%Y-%m-%d")
    model = "claude-haiku-4-5-20251001"
    conn.execute(
        "INSERT INTO session_log (jsonl_path, date, input_tokens, output_tokens, "
        "cache_hit_rate, cache_create_5m_tokens, cache_create_1h_tokens, "
        "model_usage_json, all_model_usage_json, is_sidechain, duration_minutes, "
        "api_calls, message_count, usage_parser_version) VALUES (?,?,?,?,?,?,?,?,?,1,?,?,?,?)",
        (f"/s/{tmp}/sidechain.jsonl", day, 100_000, 1_000, 0.97, 2_000, 0,
         json.dumps({model: 100_000}), json.dumps({model: 100_000}), 8.0, 10, 30,
         mod._USAGE_PARSER_VERSION))
    stamp_activity(conn)
    conn.commit()
    conn.close()

    res = mod._estimate_before_after_savings(days=30)
    pool = res["session_weight_pool"]
    assert pool["sidechain_sessions"] == 1
    assert pool["sessions"] == 121
    assert pool["now_units"] > 2400  # 120 parent rows x 20 calls + 10 delegated calls


def test_subagent_delta_is_not_added_twice_and_payload_says_why(measure, monkeypatch):
    mod, _tmp = measure
    monkeypatch.setattr(mod, "_subagent_pool_savings", lambda **kw: {
        "actual_usd": 100.0, "counterfactual_usd": 250.0, "transformation_usd": 150.0,
        "premium_delegation_usd": 0.0, "sessions": 4, "by_model": {}})
    res = _result(measure)
    accounting = res.get("subagent_accounting")
    assert accounting is not None
    assert accounting["included_in_session_weight_pool"] is True
    assert accounting["counted_when_to_caused"] is True
    assert accounting["separate_delta_added"] is False
    assert accounting["diagnostic_transformation_usd"] == pytest.approx(150.0)
    assert "double" in accounting["reason"].lower()
    # Zero is the additive contribution, not a claim that the diagnostic delta is zero.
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


@pytest.mark.parametrize("runtime,before_model,after_model", [
    ("codex", "gpt-5-codex", "gpt-5.4"),
    ("codex", "gpt-5.1-codex-max", "gpt-5.4"),
    ("codex", "o1", "o3"),
    ("antigravity", "gemini-2.5-pro", "gemini-3-pro"),
])
def test_non_claude_generation_upgrade_is_neutral(tmp_path, runtime, before_model, after_model):
    """Foreign generation movement is neutral at identical volume, never net_negative."""
    _seed_model_months(tmp_path, before_model, after_model)
    with isolated_measure(env={
            "TOKEN_OPTIMIZER_RUNTIME": runtime,
            "TOKEN_OPTIMIZER_SNAPSHOT_DIR": str(tmp_path)}) as mod:
        assert mod.detect_runtime() == runtime
        from _measure import like_for_like
        before_key = like_for_like.model_key(mod, before_model)
        after_key = like_for_like.model_key(mod, after_model)
        assert before_key == after_key
        valued = like_for_like.value_model_classes(mod, {before_key: {
            "fresh_input": 1_000_000.0, "cache_read": 0.0, "cache_create_5m": 0.0,
            "cache_create_1h": 0.0, "output": 0.0, "unsplit": 0.0,
        }})
        assert valued is not None
        assert valued["usd"] > 0
        assert valued["coverage"] == 1.0

        cutoff = (datetime.now() - timedelta(days=30)).strftime("%Y-%m-%d")
        pool = mod._session_weight_pool_savings(cutoff, days=30)
        assert pool is not None
        assert pool["price_basis"] == "current_model_reference"
        assert abs(pool["transformation_usd"]) < 0.01

        res = mod._estimate_before_after_savings(days=30)
        if runtime == "antigravity":
            # Credit-metered runtime: the honest behavior is still no token-priced
            # transformation, now with an explicit billing reason.
            assert res["reason"] == "estimated_billing"
        else:
            assert res["transformation_state"] == "flat"
            assert res["reason"] != "net_negative"


def test_antigravity_transformation_reason_is_estimated_billing(tmp_path):
    _seed_model_months(tmp_path, "gemini-3-pro", "gemini-3-pro")
    with isolated_measure(env={
            "TOKEN_OPTIMIZER_RUNTIME": "antigravity",
            "TOKEN_OPTIMIZER_SNAPSHOT_DIR": str(tmp_path)}) as mod:
        assert mod.detect_runtime() == "antigravity"
        assert mod._estimate_before_after_savings(days=30)["reason"] == "estimated_billing"


def test_cache_create_total_is_not_double_counted_with_ttl_split(measure):
    mod, _tmp = measure
    from _measure import like_for_like
    classes = like_for_like.empty_classes()
    like_for_like.add_parts(classes, {
        "cache_create": 100, "cache_create_1h": 25, "cache_create_5m": 25})
    assert classes["cache_create_1h"] == 25
    assert classes["cache_create_5m"] == 75
    assert classes["cache_create_1h"] + classes["cache_create_5m"] == 100


def test_model_families_keep_tiers_apart_and_generations_together():
    from _measure import model_families as mf
    same = [("gpt-5.1-codex-max", "gpt-5.4"), ("o1", "o3"), ("o1-pro", "o3-pro"),
            ("o3-mini", "o4-mini"), ("gpt-4o", "gpt-5"), ("gpt-4-1106-preview", "gpt-4-turbo")]
    apart = [("gpt-5.4", "gpt-5.4-mini"), ("gpt-3.5-turbo", "gpt-4-turbo"), ("o3", "o3-pro")]
    for a, b in same:
        assert mf.openai_family(a)[0] == mf.openai_family(b)[0], (a, b)
    for a, b in apart:
        assert mf.openai_family(a)[0] != mf.openai_family(b)[0], (a, b)
    # The omni multimodal tier is priced about 2x standard flash: moving between
    # them is routing, not a generation step.
    assert mf.gemini_family("gemini-omni-1.1-flash")[0] != mf.gemini_family("gemini-3.8-flash")[0]
    assert mf.gemini_family("gemini-3-pro")[0] != mf.gemini_family("gemini-3-flash")[0]
