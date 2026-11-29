"""Runway saved tokens follow the same netting and ownership rules as the savings totals."""
import importlib
import json
import sqlite3
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "skills" / "token-optimizer" / "scripts"
SID = "11111111-2222-3333-4444-555555555555"


@pytest.fixture
def m(monkeypatch, tmp_path):
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    monkeypatch.syspath_prepend(str(SCRIPTS))
    sys.modules.pop("measure", None)
    mod = importlib.import_module("measure")
    conn = mod._init_trends_db()
    day = datetime.now().date().isoformat()
    conn.execute("INSERT INTO session_log(session_uuid,date,daily_usage_json) VALUES(?,?,?)",
                 (SID, day, json.dumps({day: {"sonnet": {"cache_read": 1_000_000}}})))
    conn.commit()
    conn.close()
    monkeypatch.setattr(mod, "_keepwarm_read_meters", lambda now=None: {
        "available": True, "stale": False, "age_s": 60, "ts": time.time(),
        "five_hour_pct": 20.0, "seven_day_pct": 56.0,
        "seven_day_resets_at": time.time() + 3 * 24 * 3600})
    monkeypatch.setattr(mod, "_dashboard_spent_token_basis",
                        lambda conn, days=30: {"tokens": 1_000_000, "basis": "test", "complete": True})
    monkeypatch.setattr(mod, "_runway_routing_lever", lambda days=30: {"state": "estimated", "factor": 1.5})
    monkeypatch.setattr(mod, "_get_merged_savings", lambda days=30, since=None: {
        "total_cost_usd": 0.0, "model_routing": {"realized_cost_usd": 0.0},
        "resume_lean_estimated": None, "verbosity_steer_estimated": None,
        "repriced_to_session_mix": False})
    monkeypatch.setattr(mod, "_counted_window_summary", lambda conn, s, e: {"available": False})
    yield mod
    sys.modules.pop("measure", None)


def _ts(minutes):
    return (datetime.now() - timedelta(minutes=minutes)).isoformat()


def _saved(m, savings=(), compression=()):
    conn = sqlite3.connect(str(m.TRENDS_DB))
    for n, (event_type, tokens) in enumerate(savings):
        conn.execute("INSERT INTO savings_events(timestamp,event_type,tokens_saved,session_id,session_uuid)"
                     " VALUES(?,?,?,?,?)", (_ts(10 + n * 10), event_type, tokens, SID, SID))
    for n, (feature, orig, comp, tier) in enumerate(compression):
        conn.execute("INSERT INTO compression_events(timestamp,session_id,session_uuid,feature,"
                     "original_tokens,compressed_tokens,tier,verified) VALUES(?,?,?,?,?,?,?,1)",
                     (_ts(200 + n * 10), SID, SID, feature, orig, comp, tier))
    conn.commit()
    conn.close()
    return m.runway_snapshot(days=30)["tokens_saved"]


def test_archive_reexpansion_is_netted_and_mirrors_count_once(m):
    saved = _saved(m,
                   savings=[("tool_archive", 100), ("tool_archive_reexpand", 80), ("delta_read", 50)],
                   compression=[("delta_read", 100, 50, "measured")])
    assert saved == 70


def test_reexpansion_can_drive_archive_credit_below_zero(m):
    saved = _saved(m, savings=[("tool_archive", 100), ("tool_archive_reexpand", 300)])
    assert saved == -200


def test_compression_only_features_still_count(m):
    saved = _saved(m, compression=[("bash_compress_git", 1000, 400, "measured"),
                                   ("bash_compress_ls", 500, 100, "opportunity")])
    assert saved == 600


def test_structure_map_mirror_counts_once(m):
    saved = _saved(m, savings=[("structure_map", 40)],
                   compression=[("structure_map", 90, 50, "measured")])
    assert saved == 40


def test_reexpansion_can_exceed_archive_credit(m):
    conn = m._init_trends_db()
    conn.execute("INSERT INTO savings_events(timestamp,event_type,tokens_saved,session_id,session_uuid) VALUES(?,?,?,?,?)", (_ts(10), 'tool_archive', 100, SID, SID))
    conn.execute("INSERT INTO savings_events(timestamp,event_type,tokens_saved,session_id,session_uuid) VALUES(?,?,?,?,?)", (_ts(9), 'tool_archive_reexpand', 300, SID, SID))
    conn.commit()
    assert m._runway_saved_tokens(conn, _ts(60)) == -200
    net = m._net_realized_savings([('tool_archive', 1, 100, 1), ('tool_archive_reexpand', 1, 300, 3)], {})
    assert net[1] == -200 and net[2] == -2
    assert net[0]['tool_archive']['tokens_saved'] == -200
    conn.close()


def test_delta_reread_debit_nets_delta_credit(m):
    # O=2000 and D=150 give +(O-D)=+1850 at the delta. The forced full read
    # reverses exactly that prior credit: 1850 - 1850 = 0. It must not charge
    # O again; only the diff cost remains outside this measured net.
    saved = _saved(m, savings=[("delta_read", 1850), ("delta_read_reread", 1850)])
    assert saved == 0
    net = m._net_realized_savings(
        [("delta_read", 1, 1850, 1.0), ("delta_read_reread", 1, 1850, 1.0)], {})
    assert net[1] == 0
    assert net[0]["delta_read"]["tokens_saved"] == 0
    assert "delta_read_reread" not in net[0]


def test_delta_reread_compression_mirror_nets_once(m):
    # Compression mirror has the same cycle: delta credit 2000-150=1850, then
    # a debit row 0-1850=-1850. Summed feature net is 1850-1850=0, counted once.
    saved = _saved(m, compression=[("delta_read", 2000, 150, "measured"),
                                   ("delta_read_reread", 0, 1850, "measured")])
    assert saved == 0
