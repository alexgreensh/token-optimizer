"""A frozen baseline belongs to the runtime that wrote it.

Every figure here is invented. A ledger an older version shared with Claude Code
must not pick another runtime's window, and a baseline file copied between
runtimes must not be read, rebuilt over, or unlinked as if it were this one's.
"""
import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"))
import measure  # noqa: E402
from _measure import install_baseline, own_price_card as card  # noqa: E402

CLAUDE_ROW = "/home/someone/.claude/projects/-demo/0000-aaaa.jsonl"
HERMES_ROW = "hermes:demo-session-1"


def _ledger(path, *paths):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE session_log (id INTEGER PRIMARY KEY, jsonl_path TEXT)")
    conn.executemany("INSERT INTO session_log(jsonl_path) VALUES (?)", [(p,) for p in paths])
    conn.commit()
    conn.close()


@pytest.fixture
def snap(tmp_path, monkeypatch):
    monkeypatch.setattr(measure, "SNAPSHOT_DIR", tmp_path)
    monkeypatch.setattr(measure, "TRENDS_DB", tmp_path / "trends.db")
    monkeypatch.setattr(measure, "_SESSION_WEIGHT_MIN_ANCHOR_SESSIONS", 1)
    return tmp_path


def _anchor(runtime=None, **extra):
    metrics = dict(card._blank(), sessions=9, usd=1.0, tokens=9.0, flat_usd=1.0, api_calls=9, messages=9)
    data = {"month": "2031-01", "metrics": metrics, "rates": measure._WEIGHT_POOL_FLAT_RATES,
            "activity_basis": 1, **extra}
    if runtime:
        data["runtime"] = runtime
    return data


@pytest.mark.parametrize("runtime,other", [("claude", "codex"), ("codex", "claude"), ("claude", "hermes")])
def test_monthly_anchor_of_another_runtime_is_not_read_or_lost(snap, monkeypatch, runtime, other):
    monkeypatch.setattr(measure, "detect_runtime", lambda: runtime)
    path = snap / "workload_anchor.json"
    path.write_text(json.dumps(_anchor(other)))
    assert measure._stable_workload_anchor(None, "2031-02") == (None, "2031-02")
    before = dict(card._blank(), sessions=9, usd=2.0, tokens=9.0, flat_usd=2.0, api_calls=9, messages=9)
    measure._stable_workload_anchor(before, "2031-02")
    assert json.loads(path.read_text())["runtime"] == runtime
    assert json.loads((snap / ("workload_anchor.%s.json" % other)).read_text())["runtime"] == other


@pytest.mark.parametrize("runtime", ["claude", "codex"])
def test_own_or_established_monthly_anchor_is_kept(snap, monkeypatch, runtime):
    monkeypatch.setattr(measure, "detect_runtime", lambda: runtime)
    for stamp in (runtime, None):
        (snap / "workload_anchor.json").write_text(json.dumps(_anchor(stamp)))
        assert measure._stable_workload_anchor(None, "2031-02")[1] == "2031-01"


def test_unstamped_hermes_anchor_is_refused_only_beside_foreign_rows(snap, monkeypatch):
    monkeypatch.setattr(measure, "detect_runtime", lambda: "hermes")
    opened, connect = [], measure._connect_trends_db
    monkeypatch.setattr(measure, "_connect_trends_db", lambda: opened.append(connect()) or opened[-1])
    (snap / "workload_anchor.json").write_text(json.dumps(_anchor()))
    _ledger(snap / "trends.db", HERMES_ROW, CLAUDE_ROW)
    assert measure._stable_workload_anchor(None, "2031-02") == (None, "2031-02")
    # Windows cannot replace a ledger a failed migration left open.
    assert opened
    for conn in opened:
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")
    for name in ("trends.db", "trends.db-wal", "trends.db-shm"):
        (snap / name).unlink(missing_ok=True)
    _ledger(snap / "trends.db", HERMES_ROW)  # its own rows alone prove nothing against it
    assert card.owner(measure, _anchor()) == "unrecorded"
    assert measure._stable_workload_anchor(None, "2031-02")[1] == "2031-01"


@pytest.mark.parametrize("runtime,other", [("claude", "codex"), ("codex", "claude")])
def test_pinned_preinstall_anchor_needs_its_owner(snap, monkeypatch, runtime, other):
    monkeypatch.setattr(measure, "detect_runtime", lambda: runtime)
    monkeypatch.setattr(measure, "_pretool_window", lambda: None)
    path = snap / measure._PRETOOL_ANCHOR_FILE
    path.write_text(json.dumps(_anchor(other, status="pinned")))
    assert measure._pinned_workload_anchor() is None
    path.write_text(json.dumps(_anchor(runtime, status="pinned")))
    assert measure._pinned_workload_anchor()


def test_preinstall_anchor_build_is_stamped_and_parks_a_foreign_one(snap, monkeypatch):
    monkeypatch.setattr(measure, "detect_runtime", lambda: "claude")
    monkeypatch.setattr(measure, "_pretool_window", lambda: ("2031-01-01", "2031-01-31"))
    monkeypatch.setattr(card, "_walk", lambda *a, **k: True)
    path = snap / measure._PRETOOL_ANCHOR_FILE
    path.write_text(json.dumps(_anchor("codex", status="pinned", window=["2031-01-01", "2031-01-31"])))
    measure._pretool_anchor_step(0.0, tier="standard")
    assert json.loads(path.read_text())["runtime"] == "claude"
    assert json.loads(path.with_name(path.stem + ".codex.json").read_text())["runtime"] == "codex"


@pytest.mark.parametrize("stamp", ["claude", "hermes", None])
def test_empty_rebuild_keeps_each_runtimes_anchor(snap, monkeypatch, stamp):
    monkeypatch.setattr(measure, "detect_runtime", lambda: "hermes")
    monkeypatch.setattr(measure, "_use_hermes_session_adapter", lambda: True)
    monkeypatch.setattr(measure, "_collect_hermes_sessions", lambda **k: 0)
    path = snap / "workload_anchor.json"
    path.write_text(json.dumps(_anchor(stamp)))
    frozen = path.read_bytes()
    assert measure.collect_sessions(rebuild=True) == 0
    assert path.read_bytes() == frozen


def _state(runtime=None):
    data = {"version": measure._BASELINE_VERSION, "activity_basis": 1, "typical_session": {"fresh_input": 1},
            "window": {"start": "2031-01-01", "end": "2031-01-30"}}
    if runtime:
        data["runtime"] = runtime
    return data


@pytest.mark.parametrize("runtime,other", [("claude", "codex"), ("hermes", "claude")])
def test_saved_install_baseline_needs_its_owner(snap, monkeypatch, runtime, other):
    monkeypatch.setattr(measure, "detect_runtime", lambda: runtime)
    monkeypatch.setattr(measure, "_compute_baseline_state", lambda: None)
    monkeypatch.setattr(measure, "_adopt_orphaned_baseline", lambda: _state(other))
    (snap / "baseline_state.json").write_text(json.dumps(_state(other)))
    assert measure._get_baseline_state() is None
    assert measure._pretool_window() is None
    assert not install_baseline.has_install_anchor(measure)
    (snap / "baseline_state.json").write_text(json.dumps(_state(runtime)))
    assert measure._get_baseline_state() == _state(runtime)
    assert measure._pretool_window() == ("2031-01-01", "2031-01-30")


def test_unestablished_legacy_baseline_is_rebuilt_and_kept_aside(snap, monkeypatch):
    monkeypatch.setattr(measure, "detect_runtime", lambda: "hermes")
    _ledger(snap / "trends.db", HERMES_ROW, CLAUDE_ROW)
    fresh = dict(_state("hermes"), window={"start": "2031-02-01", "end": "2031-02-28", "elapsed": True})
    monkeypatch.setattr(measure, "_compute_baseline_state", lambda: dict(fresh))
    (snap / "baseline_state.json").write_text(json.dumps(_state()))
    assert measure._get_baseline_state()["window"]["start"] == "2031-02-01"
    assert json.loads((snap / ("baseline_state.v%s.json" % measure._BASELINE_VERSION)).read_text()) == _state()


def test_baseline_window_ignores_another_runtimes_rows(tmp_path, monkeypatch):
    """60 early Claude sessions would meet the threshold; the Hermes window starts later."""
    db = tmp_path / "trends.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE session_activity (date TEXT, id TEXT, input_tokens INTEGER, output_tokens INTEGER, "
                 "cache_create_5m_tokens INTEGER, cache_create_1h_tokens INTEGER, cache_hit_rate REAL, "
                 "is_sidechain INTEGER, jsonl_path TEXT, model_usage_json TEXT, all_model_usage_json TEXT)")
    conn.execute("CREATE TABLE model_daily (date TEXT, model TEXT, total_tokens INTEGER)")
    start = datetime(2031, 1, 1)
    for i in range(60):
        day = (start + timedelta(days=i // 2)).date().isoformat()
        conn.execute("INSERT INTO session_activity VALUES (?,?,900,90,0,0,0,0,?,?,NULL)",
                     (day, "c%d" % i, "/u/.claude/projects/-p/c%d.jsonl" % i, json.dumps({"opus": 990})))
        conn.execute("INSERT INTO model_daily VALUES (?, 'opus', 990)", (day,))
    for i in range(60):
        day = (start + timedelta(days=60 + i // 2)).date().isoformat()
        conn.execute("INSERT INTO session_activity VALUES (?,?,100,20,0,0,0,0,?,?,NULL)",
                     (day, "h%d" % i, "hermes:h%d" % i, json.dumps({"sonnet": 120})))
    conn.commit()
    conn.close()
    f = SimpleNamespace(_init_trends_db=lambda: sqlite3.connect(db), ensure_activity_view=lambda c: None,
                        detect_runtime=lambda: "hermes",
                        _BASELINE_ONBOARDING_DAYS=0, _BASELINE_EARLY_WINDOW_DAYS=30,
                        _BASELINE_MIN_STABLE_SESSIONS=30, _BASELINE_VERSION=5, _BASELINE_WINSOR_PCT=.99,
                        _winsorized_mean_session=lambda rows: ([sum(r[0] for r in rows) / len(rows), 0, 0, 0],
                                                               len(rows), len(rows)),
                        _normalize_model_name=lambda x: x, _routing_class_rates=lambda x: {"input": 1},
                        _safe_json_dict=lambda s: json.loads(s) if s else {},
                        _pretool_baseline_mix=lambda: {}, SNAPSHOT_DIR=tmp_path, sqlite3=sqlite3)
    monkeypatch.setattr(install_baseline._compat, "facade", lambda: f)
    monkeypatch.setattr(install_baseline.baseline_provenance, "install_evidence", lambda _: {})
    baseline = install_baseline.compute()
    assert baseline["window"]["start"] == "2031-03-02"
    assert baseline["typical_session"]["fresh_input"] == 100
    assert baseline["model_shares"] == {"sonnet": 1.0}
    assert baseline["runtime"] == "hermes"


@pytest.mark.skipif(os.name == "nt", reason="links need a privilege on Windows")
def test_parking_a_copy_never_writes_through_a_dangling_link(tmp_path):
    path, target = tmp_path / "baseline.json", tmp_path / "elsewhere.json"
    path.write_text(json.dumps({"runtime": "codex"}), encoding="utf-8")
    (tmp_path / "baseline.codex.json").symlink_to(target)
    card.park_foreign(SimpleNamespace(json=json, detect_runtime=lambda: "claude"), path)
    assert not target.exists()
