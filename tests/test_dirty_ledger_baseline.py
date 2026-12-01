"""A frozen baseline never comes from Claude rows booked to another runtime.

A baseline is dropped only when the ledger proves it counted such rows: its window
holds them, and the runtime's own sessions there are fewer than it counted.
Invented rows only.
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
from _measure import install_baseline  # noqa: E402

OTHERS = ["opencode", "devin", "hermes", "copilot", "cursor", "antigravity", "grok"]
START = date.today() - timedelta(days=200)
WINDOW = (START + timedelta(days=measure._BASELINE_ONBOARDING_DAYS + 1)).isoformat()


def _add(prefix, count, tokens, day=WINDOW, model="claude-sonnet-4-6"):
    conn = measure._init_trends_db()
    for n in range(count):
        conn.execute("INSERT INTO session_log (jsonl_path,date,input_tokens,output_tokens,api_calls,message_count,"
                     "cache_hit_rate,model_usage_json) VALUES (?,?,?,10,1,30,0,?)",
                     (prefix % n, day, tokens, json.dumps({model: tokens + 10})))
    stamp_activity(conn)
    conn.commit()
    conn.close()


def _own(count=40):
    _add("own:first%d", 1, 1000, START.isoformat())
    _add("own:%d", count, 1000)


def _leaked(count=40):
    _add("/home/x/.claude/projects/p/first%d.jsonl", 1, 900000, START.isoformat())
    _add("/home/x/.claude/projects/p/%d.jsonl", count, 900000, model="claude-opus-4-7")


@pytest.fixture
def frozen(tmp_path, monkeypatch):
    monkeypatch.setattr(measure, "SNAPSHOT_DIR", tmp_path)
    monkeypatch.setattr(measure, "TRENDS_DB", tmp_path / "trends.db")
    monkeypatch.setattr(measure, "CLAUDE_DIR", tmp_path / "claude")
    monkeypatch.setattr(measure, "_baseline_adoption_candidates", lambda: [])
    return tmp_path / "baseline_state.json"


def _as(monkeypatch, runtime):
    monkeypatch.setattr(measure, "detect_runtime", lambda: runtime)


def _freeze_as_before(monkeypatch, frozen):
    """What the shipped version froze: every row counted, as Claude Code still does."""
    _as(monkeypatch, "claude")
    state = install_baseline.get()
    assert state["window"]["sessions_total"] >= 30
    state.pop("runtime")  # shipped versions froze without a stamp
    frozen.write_text(json.dumps(state, indent=2))
    return frozen.read_text()


@pytest.mark.parametrize("runtime", OTHERS)
def test_a_new_baseline_counts_own_sessions_only(frozen, monkeypatch, runtime):
    _own()
    _leaked()
    _as(monkeypatch, runtime)
    state = install_baseline.get()
    assert state["window"]["sessions_total"] == 40
    assert state["typical_session"]["fresh_input"] == 1000
    assert "opus" not in state["model_shares"]


@pytest.mark.parametrize("runtime", OTHERS)
def test_leaked_rows_alone_freeze_nothing(frozen, monkeypatch, runtime):
    _leaked()
    _as(monkeypatch, runtime)
    assert not install_baseline.get() and not frozen.exists()


@pytest.mark.parametrize("runtime", OTHERS)
def test_a_baseline_already_frozen_dirty_is_replaced_and_kept_aside(frozen, monkeypatch, runtime):
    _own()
    _leaked()
    dirty = _freeze_as_before(monkeypatch, frozen)
    _as(monkeypatch, runtime)
    assert install_baseline.get()["typical_session"]["fresh_input"] == 1000
    assert json.loads(frozen.read_text())["window"]["sessions_total"] == 40
    assert frozen.with_name("baseline_state.leaked.json").read_text() == dirty


@pytest.mark.parametrize("runtime", OTHERS)
@pytest.mark.parametrize("rebuild", [True, False])
def test_collecting_drops_it_before_a_rebuild_removes_the_proof(frozen, monkeypatch, runtime, rebuild):
    _own()
    _leaked()
    _freeze_as_before(monkeypatch, frozen)
    _as(monkeypatch, runtime)
    measure.collect_sessions(days=30, quiet=True, rebuild=rebuild)
    assert frozen.with_name("baseline_state.leaked.json").exists()
    if frozen.exists():  # an ordinary collect may freeze the clean one at once
        assert json.loads(frozen.read_text())["window"]["sessions_total"] == 40


@pytest.mark.parametrize("runtime", OTHERS)
def test_a_clean_baseline_never_moves(frozen, monkeypatch, runtime):
    _own()
    clean = _freeze_as_before(monkeypatch, frozen)
    _leaked()  # leaked after it was frozen
    _as(monkeypatch, runtime)
    install_baseline.get()
    measure.collect_sessions(days=30, quiet=True)
    assert frozen.read_text() == clean
    assert not frozen.with_name("baseline_state.leaked.json").exists()


@pytest.mark.parametrize("runtime", OTHERS)
def test_leaked_rows_outside_its_window_leave_it_alone(frozen, monkeypatch, runtime):
    _own()
    _add("/home/x/.claude/projects/p/%d.jsonl", 40, 900000, date.today().isoformat())
    clean = _freeze_as_before(monkeypatch, frozen)
    _as(monkeypatch, runtime)
    install_baseline.get()
    assert frozen.read_text() == clean


@pytest.mark.parametrize("runtime", ["claude", "codex"])
def test_claude_and_codex_keep_theirs(frozen, monkeypatch, runtime):
    _own()
    _leaked()
    saved = _freeze_as_before(monkeypatch, frozen)
    _as(monkeypatch, runtime)
    install_baseline.get()
    assert frozen.read_text() == saved


@pytest.mark.parametrize("runtime,adopts", [(r, False) for r in OTHERS] + [("claude", True), ("codex", True)])
def test_another_tools_baseline_is_not_adopted(frozen, monkeypatch, runtime, adopts):
    # Plugin data folders sit in the runtime's home (plugin_env._PLUGIN_DATA_BASE).
    monkeypatch.setattr(measure, "RUNTIME_DIR", frozen.parent)
    found = {"activity_basis": 1, "adopted_from": str(frozen.parent / "plugins" / "x" / "baseline_state.json")}
    monkeypatch.setattr(measure, "_adopt_orphaned_baseline", lambda: dict(found))
    _as(monkeypatch, runtime)
    assert bool(install_baseline.get()) is adopts


@pytest.mark.parametrize("runtime", OTHERS)
def test_its_own_legacy_baseline_is_adopted_only_when_its_rows_reproduce_it(frozen, monkeypatch, runtime):
    monkeypatch.setattr(measure, "RUNTIME_DIR", frozen.parent)
    found = {"activity_basis": 1,
             "adopted_from": str(frozen.parent / "_backups" / "token-optimizer" / "baseline_state.json")}
    monkeypatch.setattr(measure, "_adopt_orphaned_baseline", lambda: dict(found))
    _as(monkeypatch, runtime)
    assert install_baseline.get() is None
    monkeypatch.setattr(install_baseline.own_price_card, "_rows_say", lambda f, s: True)
    assert install_baseline.get() == found
