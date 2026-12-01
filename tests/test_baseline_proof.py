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


def _ledger(snap, n=N, tokens=100, path="hermes:s%d", day="2031-01-10", output=20):
    conn = sqlite3.connect(str(snap / "trends.db"))
    conn.execute("CREATE TABLE IF NOT EXISTS session_log (id INTEGER PRIMARY KEY, jsonl_path TEXT, date TEXT, input_tokens INTEGER, "
                 "output_tokens INTEGER, cache_create_5m_tokens INTEGER, cache_create_1h_tokens INTEGER, "
                 "cache_hit_rate REAL, is_sidechain INTEGER, api_calls INTEGER, message_count INTEGER, "
                 "model_usage_json TEXT, all_model_usage_json TEXT, daily_usage_json TEXT, "
                 "usage_parser_version INTEGER, model_usage_breakdown_json TEXT, daily_calls_json TEXT, "
                 "daily_metrics_json TEXT, last_activity_day TEXT)")
    for i in range(n):
        conn.execute("INSERT INTO session_log (jsonl_path,date,input_tokens,output_tokens,cache_create_5m_tokens,"
                     "cache_create_1h_tokens,cache_hit_rate,is_sidechain,api_calls,message_count,model_usage_json,"
                     "daily_usage_json,daily_calls_json) VALUES (?,?,?,?,0,0,0,0,1,1,?,?,?)",
                     (path % i, day, tokens, output, json.dumps({"sonnet": tokens + output}),
                      json.dumps({day: {"sonnet": {"fresh_input": tokens, "cache_read": 0,
                                                   "cache_create": 0, "output": output}}}),
                      json.dumps({day: 1})))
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
def test_without_a_ledger_it_is_shown_and_labelled(snap, monkeypatch, runtime):
    _as(monkeypatch, runtime)
    assert card.owner(measure, _state()) == card.owner(measure, _anchor(100)) == "unrecorded"
    assert card.owner_ok(measure, _state()) and card.owner_ok(measure, _anchor(100))


@pytest.mark.parametrize("n", [0, N - 1])
def test_pruned_rows_leave_it_shown_and_labelled(snap, monkeypatch, n):
    _as(monkeypatch, "hermes")
    _ledger(snap, n=n)
    assert card.owner(measure, _state()) == card.owner(measure, _anchor(100)) == "unrecorded"


def test_the_same_count_with_other_spending_is_labelled_not_proven(snap, monkeypatch):
    _as(monkeypatch, "hermes")
    _ledger(snap)
    assert card.owner(measure, _state(900)) == card.owner(measure, _anchor(900)) == "unrecorded"


def _claude_rows(snap, n, day="2031-01-10"):
    _ledger(snap, n, 9000, "/u/.claude/projects/p/c%d.jsonl", day)


@pytest.mark.parametrize("runtime", ["hermes", "copilot", "cursor"])
@pytest.mark.parametrize("own,claude,day,foreign", [
    (N - 1, 1, "2031-01-10", True),     # only with the Claude row do the rows reach its count
    (0, N, "2031-01-10", True),
    (N, 5, "2031-01-10", False),        # its own sessions alone make up the count
    (N - 5, 2, "2031-01-10", False),    # no mix of the rows left reaches it: no proof
    (N - 1, 5, "2031-03-10", False)])   # Claude rows outside its window
def test_only_rows_that_prove_it_counted_claude_work_refuse_it(snap, monkeypatch, runtime, own, claude, day, foreign):
    _as(monkeypatch, runtime)
    _ledger(snap, n=own)
    _claude_rows(snap, claude, day)
    for state in (_state(900), _anchor(900)):
        assert card.owner_ok(measure, state) is not foreign
    (snap / "workload_anchor.json").write_text(json.dumps(_anchor(900)))
    (snap / "baseline_state.json").write_text(json.dumps(_state(900)))
    assert (measure._stable_workload_anchor(None, "2031-02")[0] is None) is foreign
    assert install_baseline.has_install_anchor(measure) is not foreign
    assert (measure._pretool_window() is None) is foreign


def test_a_foreign_stamp_is_refused_whatever_the_rows_say(snap, monkeypatch):
    _as(monkeypatch, "hermes")
    _ledger(snap)
    assert not card.owner_ok(measure, _state(runtime="claude"))


@pytest.mark.parametrize("anchor", [True, False])
def test_the_fold_says_the_owner_is_not_recorded(snap, monkeypatch, anchor):
    from _measure import baseline_provenance
    _as(monkeypatch, "hermes")
    (snap / "workload_anchor.json").write_text(json.dumps(_anchor(100)))
    pool = {"anchor_month": "2031-01", "work_unit": "message"} if anchor else None
    state = _state(runtime="hermes") if anchor else _state()
    prov = baseline_provenance.transformation(measure, state, pool)
    assert prov["owner_note"] == card.OWNER_NOTE
    assert "older version, owner not recorded" in prov["note"]


@pytest.mark.parametrize("anchor", [True, False])
def test_the_fold_says_nothing_about_a_known_owner(snap, monkeypatch, anchor):
    from _measure import baseline_provenance
    _as(monkeypatch, "hermes")
    (snap / "workload_anchor.json").write_text(json.dumps(dict(_anchor(100), runtime="hermes")))
    pool = {"anchor_month": "2031-01", "work_unit": "message"} if anchor else None
    prov = baseline_provenance.transformation(measure, _state(runtime="hermes"), pool)
    assert "owner_note" not in prov and "not recorded." not in prov["note"].replace("install date is not on record", "")


@pytest.mark.parametrize("runtime", ["claude", "codex"])
def test_claude_and_codex_keep_the_unstamped_file_in_their_own_folder(snap, monkeypatch, runtime):
    """Every baseline up to 5.13.85 is unstamped, and the rows behind it age out."""
    _as(monkeypatch, runtime)
    assert card.owner_ok(measure, _state())
    _ledger(snap, n=3, path="/u/.claude/projects/p/s%d.jsonl")
    assert card.owner_ok(measure, _state()) and card.owner_ok(measure, _anchor(100))


@pytest.mark.parametrize("runtime", ["claude", "codex"])
def test_claude_and_codex_label_a_baseline_their_own_rows_contradict(snap, monkeypatch, runtime):
    _as(monkeypatch, runtime)
    _ledger(snap, path="/u/.claude/projects/p/s%d.jsonl")
    assert card.owner(measure, _state(130)) is True
    assert card.owner(measure, _state(900)) == card.owner(measure, _state(5)) == "unrecorded"


@pytest.mark.parametrize("runtime", ["claude", "codex"])
def test_why_a_factor_of_two_cannot_refuse(snap, monkeypatch, runtime):
    """The honest baseline of 40 sessions; a later backfill adds 80 short ones to its window."""
    _as(monkeypatch, runtime)
    _ledger(snap, path="/u/.claude/projects/p/s%d.jsonl")
    assert card.owner(measure, _state()) is True
    _ledger(snap, 2 * N, 4, "/u/.claude/projects/p/late%d.jsonl", output=1)
    assert card._rows_say(measure, _state()) == "differs"
    assert card.owner_ok(measure, _state())


@pytest.mark.parametrize("runtime", ["claude", "codex"])
def test_an_adopted_unstamped_baseline_from_elsewhere_is_labelled(snap, monkeypatch, runtime):
    _as(monkeypatch, runtime)
    inside = str(snap / "home" / "plugins" / "x" / "baseline_state.json")
    assert card.owner_ok(measure, _state(adopted_from=inside))
    outside = _state(adopted_from=str(snap / "home-of-another" / "baseline_state.json"))
    assert card.owner(measure, outside) == "unrecorded"
    _ledger(snap, path="/u/.claude/projects/p/s%d.jsonl")
    assert card.owner(measure, outside) is True

