"""An unstamped baseline needs proof, and a replaced one is never lost.

Every figure here is invented.
"""
import json
import os
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"))
import measure  # noqa: E402
from _measure import install_baseline, own_price_card as card  # noqa: E402

N = 40


@pytest.fixture
def snap(tmp_path, monkeypatch):
    monkeypatch.setattr(measure, "SNAPSHOT_DIR", tmp_path)
    monkeypatch.setattr(measure, "TRENDS_DB", tmp_path / "trends.db")
    monkeypatch.setattr(measure, "RUNTIME_DIR", tmp_path / "home")
    monkeypatch.setattr(measure, "_SESSION_WEIGHT_MIN_ANCHOR_SESSIONS", 1)
    monkeypatch.setattr(measure, "_init_trends_db", lambda: sqlite3.connect(str(tmp_path / "trends.db")))
    return tmp_path


def _ledger(snap, n=N, tokens=100, path="hermes:s%d"):
    conn = sqlite3.connect(str(snap / "trends.db"))
    conn.execute("CREATE TABLE session_log (id INTEGER PRIMARY KEY, jsonl_path TEXT, date TEXT, input_tokens INTEGER, "
                 "output_tokens INTEGER, cache_create_5m_tokens INTEGER, cache_create_1h_tokens INTEGER, "
                 "cache_hit_rate REAL, is_sidechain INTEGER, api_calls INTEGER, message_count INTEGER, "
                 "model_usage_json TEXT, all_model_usage_json TEXT, daily_usage_json TEXT, "
                 "usage_parser_version INTEGER, model_usage_breakdown_json TEXT, daily_calls_json TEXT, "
                 "daily_metrics_json TEXT, last_activity_day TEXT)")
    for i in range(n):
        conn.execute("INSERT INTO session_log (jsonl_path,date,input_tokens,output_tokens,cache_create_5m_tokens,"
                     "cache_create_1h_tokens,cache_hit_rate,is_sidechain,api_calls,message_count,model_usage_json,"
                     "daily_usage_json,daily_calls_json) VALUES (?,?,?,20,0,0,0,0,1,1,?,?,?)",
                     (path % i, "2031-01-10", tokens, json.dumps({"sonnet": tokens + 20}),
                      json.dumps({"2031-01-10": {"sonnet": {"fresh_input": tokens, "cache_read": 0,
                                                            "cache_create": 0, "output": 20}}}),
                      json.dumps({"2031-01-10": 1})))
    conn.commit()
    conn.close()


def _state(fresh=100, **extra):
    return dict({"version": measure._BASELINE_VERSION, "activity_basis": 1,
                 "typical_session": {"fresh_input": fresh, "cache_write": 0, "cache_read": 0, "output": 20},
                 "window": {"start": "2031-01-01", "end": "2031-01-30", "sessions_total": N}}, **extra)


def _anchor(tokens):
    metrics = dict(card._blank(), sessions=N, usd=1.0, tokens=N * (tokens + 20.0), api_calls=N, messages=N,
                   flat_usd=N * (tokens * measure._WEIGHT_POOL_FLAT_RATES["input"]
                                 + 20 * measure._WEIGHT_POOL_FLAT_RATES["output"]) / 1e6)
    return {"month": "2031-01", "metrics": metrics, "rates": measure._WEIGHT_POOL_FLAT_RATES, "activity_basis": 1}


def _as(monkeypatch, runtime):
    monkeypatch.setattr(measure, "detect_runtime", lambda: runtime)


# ------------------------------------------------------------------ H5: owner

def test_rows_prove_an_honest_unstamped_baseline(snap, monkeypatch):
    _as(monkeypatch, "hermes")
    _ledger(snap)
    assert card.owner_ok(measure, _state())
    assert card.owner_ok(measure, _anchor(100))


def test_a_rounded_or_slightly_recounted_baseline_is_still_proven(snap, monkeypatch):
    _as(monkeypatch, "hermes")
    _ledger(snap)
    assert card.owner_ok(measure, _state(101))


@pytest.mark.parametrize("runtime", ["hermes", "copilot", "cursor"])
def test_no_ledger_proves_nothing(snap, monkeypatch, runtime):
    _as(monkeypatch, runtime)
    assert not card.owner_ok(measure, _state())
    assert not card.owner_ok(measure, _anchor(100))


def test_an_empty_ledger_proves_nothing(snap, monkeypatch):
    _as(monkeypatch, "hermes")
    _ledger(snap, n=0)
    assert not card.owner_ok(measure, _state())
    assert not card.owner_ok(measure, _anchor(100))


@pytest.mark.parametrize("native", [True, False])
def test_the_same_count_with_other_spending_proves_nothing(snap, monkeypatch, native):
    _as(monkeypatch, "hermes")
    _ledger(snap)
    if not native:
        conn = sqlite3.connect(str(snap / "trends.db"))
        conn.execute("INSERT INTO session_log (jsonl_path) VALUES ('/u/.claude/projects/p/s.jsonl')")
        conn.commit()
        conn.close()
    assert not card.owner_ok(measure, _state(900))
    assert not card.owner_ok(measure, _anchor(900))


def test_too_few_rows_prove_nothing(snap, monkeypatch):
    _as(monkeypatch, "hermes")
    _ledger(snap, n=N - 1)
    assert not card.owner_ok(measure, _state())


@pytest.mark.parametrize("runtime", ["claude", "codex"])
def test_claude_and_codex_keep_the_unstamped_file_in_their_own_folder(snap, monkeypatch, runtime):
    """Every baseline up to 5.13.85 is unstamped, and the rows behind it age out."""
    _as(monkeypatch, runtime)
    assert card.owner_ok(measure, _state())
    _ledger(snap, n=3, path="/u/.claude/projects/p/s%d.jsonl")
    assert card.owner_ok(measure, _state()) and card.owner_ok(measure, _anchor(100))


@pytest.mark.parametrize("runtime", ["claude", "codex"])
def test_claude_and_codex_refuse_a_baseline_their_own_rows_contradict(snap, monkeypatch, runtime):
    _as(monkeypatch, runtime)
    _ledger(snap, path="/u/.claude/projects/p/s%d.jsonl")
    assert card.owner_ok(measure, _state(130))
    assert not card.owner_ok(measure, _state(900))
    assert not card.owner_ok(measure, _state(5))


@pytest.mark.parametrize("runtime", ["claude", "codex"])
def test_an_adopted_unstamped_baseline_needs_its_own_home_or_its_rows(snap, monkeypatch, runtime):
    _as(monkeypatch, runtime)
    inside = str(snap / "home" / "plugins" / "x" / "baseline_state.json")
    assert card.owner_ok(measure, _state(adopted_from=inside))
    outside = _state(adopted_from=str(snap / "home-of-another" / "baseline_state.json"))
    assert not card.owner_ok(measure, outside)
    _ledger(snap, path="/u/.claude/projects/p/s%d.jsonl")
    assert card.owner_ok(measure, outside)


