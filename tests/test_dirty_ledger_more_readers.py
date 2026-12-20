"""The readers the first dirty-ledger test could not show failing, and the last ones gated.

Same rule: outside Claude Code and Codex a ledger with leaked Claude rows answers as one
without them. Invented rows only.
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
from _measure import apply_safe, baseline_provenance, limit_units, own_price_card, run_memo, runway_all_in, structural_value  # noqa: E402

OTHERS = ["opencode", "devin", "hermes", "copilot", "cursor", "antigravity", "grok"]
OPUS, SONNET = "claude-opus-4-7", "claude-sonnet-4-6"


def _ago(days):
    return (date.today() - timedelta(days=days)).isoformat()


def _add(conn, path, model, waste=10, reads=5, agents=1, day=None, skill="used-here", calls=3, undated=False):
    bd = {"fresh_input": 1000, "cache_read": 0, "cache_create": 0, "cache_create_1h": 0,
          "cache_create_5m": 0, "output": 100}
    conn.execute(
        "INSERT INTO session_log (jsonl_path,date,duration_minutes,input_tokens,output_tokens,message_count,"
        "api_calls,cache_hit_rate,skills_json,subagents_json,tool_calls_json,model_usage_json,all_model_usage_json,"
        "model_usage_breakdown_json,stale_waste_tokens,daily_usage_json,daily_metrics_json) "
        "VALUES (?,?,9,1000,100,30,?,0,?,?,?,?,?,?,?,?,?)",
        (path, day or _ago(3), calls, json.dumps({skill: 2}), json.dumps({"agent": agents}),
         json.dumps({"Read": reads}), json.dumps({model: 1100}), json.dumps({model: 1100}),
         json.dumps({model: bd}), waste, "not json" if undated else None,
         json.dumps({_ago(3): {"tool_calls": {"mcp__%s__x" % skill: 1}}})))


def _event(conn, sid):
    conn.execute("INSERT INTO savings_events(timestamp, event_type, session_id, tokens_saved) "
                 "VALUES (?, 'checkpoint_restore', ?, 0)", (_ago(3) + "T10:00:00", sid))


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    claude = tmp_path / "claude"
    monkeypatch.setattr(measure, "CLAUDE_DIR", claude)
    monkeypatch.setattr(measure, "_CONTAMINATION_COHORT_MIN", 2)
    monkeypatch.setattr(measure, "_window_input_rate_per_mtok", lambda *a, **k: 5.0)
    monkeypatch.setattr(measure, "_cached_measure_components", lambda *a, **k: {
        "skills": {"names": ["used-here", "used-by-claude"], "count": 2, "tokens": 200}})
    monkeypatch.setattr(measure, "_counted_cumulative_summary", lambda *a, **k: {})
    monkeypatch.setattr(measure, "_apply_counted_oneshot_pricing", lambda *a, **k: None)
    monkeypatch.setattr(measure, "_action_savings_components", lambda *a, **k: {"total_usd": 1.0, "routing_usd": 0.0})
    for name in ("CLAUDE_MODEL", "ANTHROPIC_MODEL"):
        monkeypatch.delenv(name, raising=False)

    def use(name, runtime, leaked):
        home = tmp_path / name
        home.mkdir()
        monkeypatch.setattr(measure, "SNAPSHOT_DIR", home)
        monkeypatch.setattr(measure, "TRENDS_DB", home / "trends.db")
        monkeypatch.setattr(measure, "detect_runtime", lambda: runtime)
        measure._RESOLVED_MODEL_CACHE.clear()
        conn = measure._init_trends_db()
        for n in range(6):
            _add(conn, "own:%d" % n, SONNET, day=_ago(3))
            if n < 3:
                _event(conn, "own:%d" % n)
        if leaked:
            folder = claude / "projects" / "p"
            folder.mkdir(parents=True, exist_ok=True)
            for n in range(6):
                path = folder / ("leaked%d.jsonl" % n)
                path.write_text("{}\n")
                _add(conn, str(path), OPUS, 5000, 50, 9, _ago(2) if n else _ago(300), "used-by-claude",
                     undated=(n == 5))
        stamp_activity(conn)
        conn.execute("UPDATE session_log SET daily_usage_json=NULL WHERE jsonl_path LIKE '%leaked4.jsonl'")
        conn.execute("UPDATE session_log SET daily_calls_json=NULL WHERE jsonl_path LIKE '%leaked3.jsonl'")
        measure._rebuild_aggregate_tables(conn)
        conn.commit()
        return conn
    return use


def _apply_safe_used(monkeypatch):
    """What the plan takes as used: the skills and tools it read from the ledger."""
    seen = {}

    class Stop(Exception):
        pass

    def live(facade, cutoff):
        frame = sys._getframe(1)
        seen.update(used=sorted(frame.f_locals["used"]), tools=sorted(frame.f_locals["tools"]))
        raise Stop
    monkeypatch.setattr(apply_safe, "_live_usage", live)
    monkeypatch.setattr(apply_safe.prefix_cost, "_ledger_activity", lambda *a: {})
    monkeypatch.setattr(measure, "measure_components", lambda *a, **k: {})
    monkeypatch.setattr(measure, "_collect_management_data", lambda *a, **k: {})
    # A real cleanup plan refuses adapter profiles before reading any rows.
    # Exercise that refusal separately, then isolate the ledger read from
    # settings discovery just as we isolate it from live usage above.
    measure.CLAUDE_DIR.mkdir(exist_ok=True)
    with pytest.raises(ValueError):
        apply_safe.build_plan(measure)
    with monkeypatch.context() as config:
        config.setattr(apply_safe.targets, "snapshot", lambda facade: ({}, {}))
        with pytest.raises(Stop):
            apply_safe.build_plan(measure)
    assert seen == {"used": ["used-here"], "tools": ["mcp__used-here__x"]}
    return seen


def _pending(conn, mp):
    return measure._routing_pending_sessions(days=30)


READERS = {
    # gated in count-13, not shown to fail there
    "runway": lambda c, mp: runway_all_in.extra_work(measure, c, 30, {}),
    "unused skills": lambda c, mp: measure._unused_skill_overhead_tokens(days=30),
    "uncaptured": lambda c, mp: measure._estimate_uncaptured_runtime(
        days=30, compression={"total_tokens": 60000}, savings={}),
    "limit units": lambda c, mp: limit_units.plan_limits_summary(measure, c, 30),
    "apply-safe": lambda c, mp: _apply_safe_used(mp),
    "pending count": _pending,
    "current model": lambda c, mp: measure._resolve_session_model(),
    # gated now
    "handover": lambda c, mp: measure._estimate_handover_rerun_savings(days=20),
    "retrieval": lambda c, mp: measure._estimate_retrieval_serve_savings(days=20),
    "earliest day": lambda c, mp: baseline_provenance._earliest_session_day(measure),
    "call coverage": lambda c, mp: structural_value.call_coverage(c, _ago(30)),
    "activity coverage": lambda c, mp: run_memo.activity_coverage(measure, c),
}


@pytest.mark.parametrize("runtime", OTHERS)
@pytest.mark.parametrize("name", list(READERS))
def test_leaked_rows_change_no_figure(ledger, monkeypatch, runtime, name):
    conn = ledger("clean", runtime, False)
    clean = READERS[name](conn, monkeypatch)
    conn.close()
    conn = ledger("dirty", runtime, True)
    dirty = READERS[name](conn, monkeypatch)
    conn.close()
    assert dirty == clean


@pytest.mark.parametrize("runtime", ["claude", "codex"])
@pytest.mark.parametrize("name", ["handover", "retrieval", "earliest day", "call coverage", "activity coverage"])
def test_claude_and_codex_still_count_every_row(ledger, monkeypatch, runtime, name):
    conn = ledger("clean", runtime, False)
    clean = READERS[name](conn, monkeypatch)
    conn.close()
    conn = ledger("dirty", runtime, True)
    dirty = READERS[name](conn, monkeypatch)
    conn.close()
    assert dirty != clean


@pytest.fixture
def run():
    run_memo.end()
    run_memo.begin(["savings"])
    yield
    run_memo.end()


def test_the_daily_totals_are_added_up_once_per_ledger_state(ledger, run):
    conn = ledger("dirty", "opencode", True)
    read = []
    conn.set_trace_callback(lambda s: read.append(s) if "FROM session_activity" in s else None)
    first = own_price_card.own_table(measure, conn, "skill_daily")
    added = len(read)
    assert added and own_price_card.own_table(measure, conn, "skill_daily") == first
    assert len(read) == added
    assert own_price_card.own_table(measure, conn, "model_daily") != first
    _add(conn, "own:late", SONNET, skill="late-skill")
    stamp_activity(conn)
    assert "late-skill" in own_price_card.own_table(measure, conn, "skill_daily")   # uncommitted work is read fresh
    conn.commit()
    assert "late-skill" in own_price_card.own_table(measure, conn, "skill_daily")   # and so is a new commit
    conn.close()


def test_the_memo_does_not_cross_runtimes(ledger, run, monkeypatch):
    conn = ledger("dirty", "opencode", True)
    assert own_price_card.own_table(measure, conn, "skill_daily") != "skill_daily"
    monkeypatch.setattr(measure, "detect_runtime", lambda: "claude")
    assert own_price_card.own_table(measure, conn, "skill_daily") == "skill_daily"
    conn.close()


def test_each_ledger_has_its_own_answer(ledger, run):
    dirty = ledger("dirty", "opencode", True)
    assert own_price_card.own_table(measure, dirty, "skill_daily") != "skill_daily"
    clean = ledger("clean", "opencode", False)
    assert own_price_card.own_table(measure, clean, "skill_daily") == "skill_daily"
    dirty.close()
    clean.close()
