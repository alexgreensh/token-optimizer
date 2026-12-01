"""Every ledger reader answers the same with leaked Claude rows as without them.

Older versions booked Claude transcripts to other runtimes. Invented rows only.
"""
import json
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _activity_fixtures import stamp_activity  # noqa: E402
import measure  # noqa: E402
from _measure import headline, install_baseline, routing_period, runway_all_in  # noqa: E402

OTHERS = ["opencode", "devin", "hermes", "copilot", "cursor", "antigravity", "grok"]
TODAY = date.today()
OPUS, SONNET = "claude-opus-4-7", "claude-sonnet-4-6"


def _ago(days):
    return (TODAY - timedelta(days=days)).isoformat()


def _fill(rows):
    conn = measure._init_trends_db()
    for path, day, model, tokens, minutes in rows:
        bd = {"fresh_input": tokens, "cache_read": 0, "cache_create": 0, "cache_create_1h": 0,
              "cache_create_5m": 0, "output": 100}
        conn.execute(
            "INSERT INTO session_log (jsonl_path,date,duration_minutes,input_tokens,output_tokens,"
            "message_count,api_calls,cache_hit_rate,skills_json,subagents_json,tool_calls_json,"
            "model_usage_json,all_model_usage_json,model_usage_breakdown_json,stale_waste_tokens,"
            "quality_score,quality_grade) VALUES (?,?,?,?,100,30,3,0,?,?,?,?,?,?,7,80,'B')",
            (path, day, minutes, tokens, json.dumps({model: 1}), json.dumps({model: 2}),
             json.dumps({model: 3}), json.dumps({model: tokens + 100}),
             json.dumps({model: tokens + 100}), json.dumps({model: bd})))
    stamp_activity(conn)
    measure._rebuild_aggregate_tables(conn)
    conn.commit()
    conn.close()


def _own():
    return ([("own:%d" % n, _ago(5), SONNET, 900000, 9) for n in range(3)]
            + [("own:s%d" % n, _ago(4), SONNET, 2000, 0.2) for n in range(3)]
            + [("own:b%d" % n, _ago(200), SONNET, 50000, 9) for n in range(2)])


def _leaked():
    p = "/home/x/.claude/projects/p/%s.jsonl"
    return ([(p % ("a%d" % n), _ago(3), OPUS, 5000000, 9) for n in range(4)]
            + [(p % ("s%d" % n), _ago(3), OPUS, 3000, 0.2) for n in range(4)]
            + [(p % ("b%d" % n), _ago(230), OPUS, 5000000, 9) for n in range(4)])


def _conn(fn):
    def call():
        conn = measure._init_trends_db()
        conn.row_factory = measure.sqlite3.Row
        measure.ensure_activity_view(conn)
        try:
            return fn(conn)
        finally:
            conn.close()
    return call


def _seen(conn):
    """What the period reader adds up, captured through the pricing callback."""
    models = []
    real = measure._routing_class_rates
    measure._routing_class_rates = lambda m: models.append(m) or real(m)
    try:
        routing_period.strongest(conn, measure, 1.0, shares={"opus": 1.0})
    finally:
        measure._routing_class_rates = real
    return sorted(models)


READERS = {
    "routing usage": lambda: measure._routing_usage_by_model(days=30),
    "routing period": _conn(_seen),
    "current mix": lambda: measure._mix_from_session_rows(_ago(30)),
    "daily model mix": lambda: measure._model_mix_shares(days=30),
    "earliest mix": lambda: measure._earliest_model_mix(lookback_days=30),
    "output share": lambda: measure._session_output_fraction(days=30),
    "short sessions": lambda: measure._short_session_pool_savings(_ago(30), 0.95, "anthropic", True),
    "baseline progress": lambda: measure._baseline_progress(),
    "baseline": lambda: install_baseline.compute(),
    "dashboard population": _conn(lambda c: measure._query_dashboard_population_metrics(c, 30)),
    "dashboard spent": _conn(lambda c: measure._dashboard_spent_token_basis(c, days=30)),
    "input traffic": _conn(lambda c: headline.input_traffic(c, _ago(30), TODAY.isoformat())),
    "stale reads": lambda: measure._estimate_stale_reads_reclaimable(days=30),
    "tool calls": lambda: measure._sum_tool_calls(days=30),
    "unused skills": lambda: measure._unused_skill_overhead_tokens(days=30),
    "uncaptured": lambda: measure._estimate_uncaptured_runtime(days=30),
    "runway": _conn(lambda c: runway_all_in.extra_work(measure, c, 30, {})),
}


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.setattr(measure, "CLAUDE_DIR", tmp_path / "claude")
    monkeypatch.setattr(measure, "_BASELINE_MIN_STABLE_SESSIONS", 2)

    def use(name, rows, runtime):
        monkeypatch.setattr(measure, "SNAPSHOT_DIR", tmp_path / name)
        monkeypatch.setattr(measure, "TRENDS_DB", tmp_path / name / "trends.db")
        monkeypatch.setattr(measure, "detect_runtime", lambda: runtime)
        (tmp_path / name).mkdir(exist_ok=True)
        _fill(rows)
    return use


@pytest.mark.parametrize("runtime", OTHERS)
@pytest.mark.parametrize("name", sorted(READERS))
def test_leaked_rows_change_no_figure(ledger, runtime, name):
    ledger("clean", _own(), runtime)
    clean = READERS[name]()
    ledger("dirty", _own() + _leaked(), runtime)
    assert READERS[name]() == clean


@pytest.mark.parametrize("name", ["routing usage", "current mix", "daily model mix", "earliest mix"])
@pytest.mark.parametrize("runtime", ["claude", "codex"])
def test_claude_and_codex_still_count_every_row(ledger, runtime, name):
    ledger("clean", _own(), runtime)
    clean = READERS[name]()
    ledger("dirty", _own() + _leaked(), runtime)
    assert READERS[name]() != clean


@pytest.mark.parametrize("runtime", OTHERS)
def test_the_dashboard_figures_leave_them_out(ledger, monkeypatch, runtime):
    monkeypatch.setattr(measure, "measure_components", lambda *a, **k: {})
    keys = ("session_count", "total_input_tokens", "model_mix", "subagents", "quality_trend", "daily")
    ledger("clean", _own(), runtime)
    clean = _conn(lambda c: measure._query_trends_db(c, 30))()
    ledger("dirty", _own() + _leaked(), runtime)
    dirty = _conn(lambda c: measure._query_trends_db(c, 30))()
    assert {k: dirty.get(k) for k in keys} == {k: clean.get(k) for k in keys}
    assert dirty.get("subagents") and OPUS not in dirty["subagents"]


@pytest.mark.parametrize("runtime", OTHERS)
def test_reading_never_rewrites_the_stored_tables(ledger, runtime):
    """A ledger shared with Claude Code keeps Claude's days."""
    ledger("dirty", _own() + _leaked(), runtime)
    sql = "SELECT * FROM model_daily ORDER BY date, model"
    before = _conn(lambda c: [tuple(r) for r in c.execute(sql)])()
    for name in READERS:
        READERS[name]()
    assert _conn(lambda c: [tuple(r) for r in c.execute(sql)])() == before
