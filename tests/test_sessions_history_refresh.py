"""Collection may publish only evidence it can reconcile with stored history."""
import json
import sqlite3
from contextlib import closing
from importlib import import_module

import pytest

from test_sessions_history_integrity import history
from test_usage_counted_once import SID_A, SID_B, _chunk, _noon, _utc, _write


def _path(m, project, uuid=SID_A):
    return m.CLAUDE_DIR / "projects" / project / (uuid + ".jsonl")


def test_upgrade_observes_concurrent_claims(history, monkeypatch):
    m = history
    first, second = _path(m, "one"), _path(m, "two", SID_B)
    for path in (first, second):
        _write(path, [_chunk(_noon(), req="shared", inp=500)])
    parse = m._parse_session_jsonl
    current = [first]
    monkeypatch.setattr(m, "_find_all_jsonl_files", lambda days: [(current[0], 1, "p")])

    def concurrent_collect(path):
        if current[0] == first:
            current[0] = second
            assert m.collect_sessions(quiet=True) == 1
        return parse(path)

    monkeypatch.setattr(m, "_parse_session_jsonl", concurrent_collect)
    m.collect_sessions(quiet=True)
    current[0] = first
    monkeypatch.setattr(m, "_parse_session_jsonl", parse)
    m.collect_sessions(quiet=True)
    with closing(sqlite3.connect(m.TRENDS_DB)) as db:
        assert db.execute("SELECT count(*),sum(input_tokens),sum(api_calls) FROM session_log "
                          "WHERE platform='claude'").fetchone() == (2, 500, 1)


def test_upgrade_preserves_foreign_uuid(history):
    m = history
    path = _path(m, "current")
    _write(path, [_chunk(_noon(), req=str(i), inp=10) for i in range(4)])
    with closing(sqlite3.connect(m.TRENDS_DB)) as db:
        assert db.execute("INSERT INTO session_log (jsonl_path,date,session_uuid,platform,"
                          "message_count,input_tokens) VALUES ('codex.jsonl','2025-01-01',"
                          "?,'codex',3,900)", (SID_A,)).rowcount == 1
        db.commit()
        assert m.collect_sessions(quiet=True) == 1
        assert db.execute("SELECT platform,input_tokens FROM session_log WHERE session_uuid=? "
                          "ORDER BY platform", (SID_A,)).fetchall() == [('claude', 40), ('codex', 900)]
        assert not db.execute("SELECT 1 FROM session_log_aliases WHERE session_uuid=?", (SID_A,)).fetchone()


def test_existing_uuid_dedup_is_per_runtime(history):
    m = history
    with closing(sqlite3.connect(m.TRENDS_DB)) as db:
        assert db.executemany("INSERT INTO session_log (jsonl_path,date,session_uuid,platform,"
                              "input_tokens) VALUES (?,'2025-01-01',?,?,?)",
                              [("claude.jsonl", SID_A, "claude", 40),
                               ("codex.jsonl", SID_A, "codex", 900)]).rowcount == 2
        assert m._dedupe_session_rows(db) == 0
        assert db.execute("SELECT sum(input_tokens) FROM session_log WHERE session_uuid=?",
                          (SID_A,)).fetchone() == (940,)
        assert db.execute("INSERT INTO session_log (jsonl_path,date,session_uuid,platform,"
                          "input_tokens) VALUES ('other.jsonl','2025-01-01',?,'codex',900)",
                          (SID_A,)).rowcount == 1
        assert m._dedupe_session_rows(db) == 0
        assert db.execute("SELECT count(*) FROM session_log WHERE platform='codex'").fetchone() == (2,)


@pytest.mark.parametrize("rebuild", [False, True])
def test_matching_path_cannot_change_runtime(history, rebuild):
    m = history
    path = _path(m, "foreign")
    _write(path, [_chunk(_noon(), req="claude", inp=1)])
    with closing(sqlite3.connect(m.TRENDS_DB)) as db:
        assert db.execute("INSERT INTO session_log (jsonl_path,date,session_uuid,platform,"
                          "input_tokens) VALUES (?,'2025-01-01',?,'codex',900)",
                          (str(path), SID_A)).rowcount == 1
        db.commit()
        assert m.collect_sessions(quiet=True, rebuild=rebuild) == 0
        assert db.execute("SELECT platform,input_tokens FROM session_log WHERE session_uuid=?",
                          (SID_A,)).fetchone() == ("codex", 900)


def test_foreign_alias_cannot_hide_returning_session(history):
    m = history
    path = _path(m, "returning")
    _write(path, [_chunk(_noon(), req="claude", inp=100)])
    with closing(sqlite3.connect(m.TRENDS_DB)) as db:
        assert db.execute("INSERT INTO session_log (jsonl_path,date,session_uuid,platform,"
                          "input_tokens) VALUES ('codex.jsonl','2025-01-01',?,'codex',900)",
                          (SID_A,)).rowcount == 1
        assert db.execute("INSERT INTO session_log_aliases VALUES (?,?,?)",
                          (str(path), SID_A, m.datetime.now().isoformat())).rowcount == 1
        db.commit()
        assert m.collect_sessions(quiet=True) == 1
        assert db.execute("SELECT platform,input_tokens FROM session_log WHERE session_uuid=? "
                          "ORDER BY platform", (SID_A,)).fetchall() == [("claude", 100), ("codex", 900)]
        assert not db.execute("SELECT 1 FROM session_log_aliases WHERE jsonl_path=?", (str(path),)).fetchone()


def test_foreign_uuid_cannot_revive_orphan_claims(history):
    m = history
    path = _path(m, "resumed", SID_B)
    _write(path, [_chunk(_noon(), req="once", inp=500)])
    with closing(sqlite3.connect(m.TRENDS_DB)) as db:
        assert db.execute("INSERT INTO session_log (jsonl_path,date,session_uuid,platform,"
                          "input_tokens) VALUES ('codex.jsonl','2025-01-01',?,'codex',900)",
                          (SID_A,)).rowcount == 1
        m._claim_requests(db, SID_A, {"once": {"inp": 500}}, strict=True)
        db.commit()
        assert db.execute("SELECT inp FROM usage_request_claims WHERE owner_hash=?",
                          (m._stable_hash63(SID_A),)).fetchone() == (500,)
        assert m.collect_sessions(quiet=True) == 1
        assert db.execute("SELECT input_tokens,api_calls FROM session_log WHERE session_uuid=?",
                          (SID_B,)).fetchone() == (500, 1)


@pytest.mark.parametrize("rebuild", [False, True])
def test_truncated_claude_preserves_legacy_usage(history, rebuild):
    m = history
    path = _path(m, "truncated")
    _write(path, [_chunk(_noon(), req="broken", inp=900)])
    path.write_text(path.read_text()[:-20])
    with closing(sqlite3.connect(m.TRENDS_DB)) as db:
        assert db.execute("INSERT INTO session_log (jsonl_path,date,session_uuid,platform,"
                          "input_tokens,daily_usage_json,usage_parser_version) "
                          "VALUES (?,'2025-01-01',?,'claude',900,?,1)",
                          (str(path), SID_A, '{"2025-01-01":{"model":{"fresh_input":900}}}')).rowcount == 1
        db.commit()
        query = "SELECT input_tokens,daily_usage_json,usage_parser_version FROM session_log WHERE session_uuid=?"
        before = db.execute(query, (SID_A,)).fetchone()
        m.collect_sessions(quiet=True, rebuild=rebuild)
        assert db.execute(query, (SID_A,)).fetchone() == before


def test_partial_scan_cannot_settle_missing_daily_evidence(history):
    m = history
    path = _path(m, "truncated")
    _write(path, [_chunk(_noon(), req="broken", inp=900)])
    path.write_text(path.read_text()[:-20])
    with closing(sqlite3.connect(m.TRENDS_DB)) as db:
        assert db.execute("INSERT INTO session_log (jsonl_path,date,session_uuid,platform,"
                          "input_tokens,usage_parser_version) VALUES (?,'2025-01-01',?,'claude',900,1)",
                          (str(path), SID_A)).rowcount == 1
        db.commit()
        m.collect_sessions(quiet=True)
        assert db.execute("SELECT date,daily_usage_json FROM session_log WHERE session_uuid=?",
                          (SID_A,)).fetchone() == ("2025-01-01", None)
        _write(path, [_chunk(_noon(), req="complete", inp=901)])
        assert m.collect_sessions(quiet=True) == 1
        assert db.execute("SELECT input_tokens,usage_parser_version FROM session_log WHERE session_uuid=?",
                          (SID_A,)).fetchone() == (901, m._USAGE_PARSER_VERSION)


def test_failed_rebuild_keeps_baseline(history, monkeypatch):
    m = history
    anchor = m.SNAPSHOT_DIR / "workload_anchor.json"
    frozen = b'{"runtime":"grok","month":"2025-01","cost":23}'
    anchor.write_bytes(frozen)
    monkeypatch.setattr(m, "detect_runtime", lambda: "grok")
    monkeypatch.setattr(m, "runtime_opted_out", lambda runtime: False)
    with closing(sqlite3.connect(m.TRENDS_DB)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        assert m.collect_sessions(rebuild=True, quiet=True) == 0
        assert anchor.read_bytes() == frozen


def test_upgrade_rejects_incomplete_codex(history, monkeypatch):
    m = history
    path = _path(m, "partial")
    _write(path, [_chunk(_noon(), req="partial", inp=1)])
    parsed = dict(m._parse_session_jsonl(path), runtime="codex", incomplete=True)
    parsed.pop("request_usage")
    monkeypatch.setattr(m, "detect_runtime", lambda: "codex")
    monkeypatch.setattr(m, "_find_all_jsonl_files", lambda days: [(path, 1, "p")])
    monkeypatch.setattr(m, "_parse_session_jsonl", lambda p: parsed)
    with closing(sqlite3.connect(m.TRENDS_DB)) as db:
        assert db.execute("INSERT INTO session_log (jsonl_path,date,session_uuid,platform,"
                          "input_tokens,usage_parser_version) VALUES (?,'2025-01-01',?,'codex',900,1)",
                          (str(path), SID_A)).rowcount == 1
        db.commit()
        m.collect_sessions(quiet=True)
        assert db.execute("SELECT input_tokens,usage_parser_version FROM session_log "
                          "WHERE session_uuid=?", (SID_A,)).fetchone() == (900, 1)


def test_small_codex_truncation_is_incomplete(history, tmp_path):
    path = tmp_path / ("rollout-" + SID_A + ".jsonl")
    record = {"type": "event_msg", "timestamp": _utc(_noon()),
              "payload": {"type": "user_message", "message": "hello"}}
    path.write_text(json.dumps(record) + '\n{"type":"event_msg"')
    parsed = history.codex_session.parse_session_jsonl(path)
    assert parsed["incomplete"]
    path.write_text(json.dumps(record) + "\n")
    assert not history.codex_session.parse_session_jsonl(path)["incomplete"]


@pytest.mark.parametrize("rebuild", [True, False])
def test_losing_copy_contributes_unique_requests(history, rebuild):
    m = history
    original, copy = _path(m, "original"), _path(m, "copy")
    prompt = {"type": "user", "timestamp": _utc(_noon(2)), "message": {"content": "hi"}}
    _write(original, [prompt] * 8 + [_chunk(_noon(2), req="old", inp=500)])
    assert m.collect_sessions(rebuild=True, quiet=True) == 1
    with closing(sqlite3.connect(m.TRENDS_DB)) as db:
        assert db.execute("SELECT message_count,input_tokens FROM session_log WHERE session_uuid=?",
                          (SID_A,)).fetchone() == (10, 500)
    original.rename(original.with_suffix(".rotated"))
    _write(copy, [_chunk(_noon(), req="new", inp=200)])
    _write(_path(m, "other", SID_B), [_chunk(_noon(), req="other", inp=80)])
    with closing(sqlite3.connect(m.TRENDS_DB)) as db:
        for force in (rebuild, False, True):
            m.collect_sessions(rebuild=force, quiet=True)
            assert db.execute("SELECT sum(input_tokens),sum(api_calls) FROM session_log "
                              "WHERE platform='claude'").fetchone() == (780, 3)
            winner = db.execute("SELECT jsonl_path,message_count,daily_usage_json FROM session_log "
                                "WHERE session_uuid=?", (SID_A,)).fetchone()
            assert winner[:2] == (str(original), 10)
            assert sorted(sum(model["fresh_input"] for model in models.values())
                          for models in json.loads(winner[2]).values()) == [200, 500]
            assert db.execute("SELECT sum(inp),sum(calls) FROM usage_request_claims "
                              "WHERE owner_hash=?", (m._stable_hash63(SID_A),)).fetchone() == (700, 2)
            assert m._is_file_collected(db, copy, check_mtime=True)


def test_copy_growth_survives_original_return(history):
    m = history
    original, copy = _path(m, "original"), _path(m, "copy")
    prompt = {"type": "user", "timestamp": _utc(_noon(2)), "message": {"content": "hi"}}
    _write(original, [prompt] * 8 + [_chunk(_noon(2), req="old", inp=500, out=50)])
    assert m.collect_sessions(rebuild=True, quiet=True) == 1
    rotated = original.rename(original.with_suffix(".rotated"))
    _write(copy, [_chunk(_noon(), req="old", inp=500, out=100),
                  _chunk(_noon(), req="new", inp=200, out=25)])
    with closing(sqlite3.connect(m.TRENDS_DB)) as db:
        for returning in (False, True):
            if returning:
                rotated.rename(original)
                m._SESSION_DIR_INDEX.clear()
            assert m.collect_sessions(rebuild=True, quiet=True) == 1
            assert db.execute("SELECT input_tokens,output_tokens,api_calls FROM session_log "
                              "WHERE session_uuid=?", (SID_A,)).fetchall() == [(700, 125, 2)]
            assert db.execute("SELECT sum(inp),sum(out),sum(calls) FROM usage_request_claims "
                              "WHERE owner_hash=?", (m._stable_hash63(SID_A),)).fetchone() == (700, 125, 2)


def test_legacy_winner_without_claims_cannot_prove_copy_is_new(history):
    m = history
    original, copy = _path(m, "original"), _path(m, "copy")
    _write(copy, [_chunk(_noon(), req="old", inp=500)])
    with closing(sqlite3.connect(m.TRENDS_DB)) as db:
        assert db.execute("INSERT INTO session_log (jsonl_path,date,session_uuid,platform,"
                          "message_count,input_tokens) VALUES (?,'2025-01-01',?,'claude',10,500)",
                          (str(original), SID_A)).rowcount == 1
        db.commit()
        m.collect_sessions(rebuild=True, quiet=True)
        assert db.execute("SELECT input_tokens FROM session_log WHERE session_uuid=?",
                          (SID_A,)).fetchone() == (500,)
        assert not m._is_file_collected(db, copy, check_mtime=True)


def _adapter(m, monkeypatch, runtime):
    monkeypatch.setattr(m, "detect_runtime", lambda: runtime)
    monkeypatch.setattr(m, "runtime_opted_out", lambda runtime: False)
    monkeypatch.setattr(m, "_write_" + runtime + "_restore_context", lambda *a, **kw: None)
    return import_module(runtime + "_state")


@pytest.mark.parametrize("rebuild", [True, False])
def test_cursor_estimate_cannot_replace_measured_tokens(history, monkeypatch, rebuild):
    m = history
    state = _adapter(m, monkeypatch, "cursor")
    ts = _noon().timestamp()
    tally = {"conversation_id": "chat", "turns": 3, "first_ts": ts, "updated_at": ts, "final": True}
    tokens = {"chat": {"input_tokens": 900, "output_tokens": 80}}
    monkeypatch.setattr(state, "find_tallies", lambda home: [tally])
    monkeypatch.setattr(state, "read_tally", lambda row: row)
    monkeypatch.setattr(state, "idle_finalise", lambda row: row)
    monkeypatch.setattr(state, "read_state_vscdb_tokens", lambda *a, **kw: tokens)
    monkeypatch.setattr(state, "transcript_estimate", lambda *a: 125)
    assert m.collect_sessions(quiet=True, rebuild=True) == 1
    with closing(sqlite3.connect(m.TRENDS_DB)) as db:
        query = "SELECT input_tokens,output_tokens FROM session_log WHERE jsonl_path='cursor:chat'"
        assert db.execute(query).fetchone() == (900, 80)
        tokens.clear()
        tally["final"] = rebuild
        m.collect_sessions(quiet=True, rebuild=rebuild)
        assert db.execute(query).fetchone() == (900, 80)


@pytest.mark.parametrize("rebuild", [True, False])
def test_copilot_keeps_charge_without_premium_data(history, monkeypatch, rebuild):
    m = history
    state = _adapter(m, monkeypatch, "copilot")
    monkeypatch.setenv("TOKEN_OPTIMIZER_COPILOT_PREMIUM_RATE", "0.04")
    ts = _noon().timestamp()
    raw = {"session_id": "paid", "complete": rebuild, "start_time": ts, "end_time": ts,
           "total_premium_requests": 5, "models": {"gpt-4o": {"input_tokens": 900, "output_tokens": 80}}}
    monkeypatch.setattr(state, "read_all_sessions", lambda: [raw])
    monkeypatch.setattr(import_module("copilot_vscode"), "read_sessions", lambda: [])
    assert m.collect_sessions(quiet=True, rebuild=True) == 1
    with closing(sqlite3.connect(m.TRENDS_DB)) as db:
        query = "SELECT cost_usd,cost_source FROM session_log WHERE jsonl_path='copilot:paid'"
        assert db.execute(query).fetchone() == (0.20, "copilot_premium_requests")
        del raw["total_premium_requests"]
        raw["complete"] = True
        m.collect_sessions(quiet=True, rebuild=rebuild)
        assert db.execute(query).fetchone() == (0.20, "copilot_premium_requests")
        raw["total_premium_requests"] = 0
        assert m.collect_sessions(quiet=True, rebuild=True) == 1
        assert db.execute(query).fetchone() == (0.0, "copilot_premium_requests")


def test_utc_cutoff_on_legacy_python(history, monkeypatch):
    m = history

    class LegacyDatetime(m.datetime):
        @classmethod
        def fromisoformat(cls, raw):
            if raw.endswith("Z"):
                raise ValueError("unsupported UTC suffix")
            return super().fromisoformat(raw)

    monkeypatch.setattr(m, "datetime", LegacyDatetime)
    old = _noon(120)
    activity = m._adapter_activity_ts({"last_ts": _utc(old)})
    assert activity is not None and activity.timestamp() == old.timestamp()


def test_collection_has_no_initializer_or_mutation_wait(history, monkeypatch):
    from _measure import history_migration, upgrade_drain_control

    m = history
    observed = []
    connect = m._connect_trends_db

    def observe():
        conn = connect()
        observed.append(conn.execute("PRAGMA busy_timeout").fetchone()[0])
        return conn

    monkeypatch.setattr(m, "_connect_trends_db", observe)
    with closing(history_migration.open_history(m, True, False)) as conn:
        assert observed == [0]
        trace = []
        conn.set_trace_callback(trace.append)
        with closing(sqlite3.connect(m.TRENDS_DB)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            assert upgrade_drain_control.session_write(
                conn, "UPDATE session_log SET input_tokens=0", ()) is None
        assert sum(sql.startswith("UPDATE session_log") for sql in trace) == 1
        assert "PRAGMA busy_timeout=50" not in trace
    with closing(connect()) as other:
        assert other.execute("PRAGMA busy_timeout").fetchone() == (5000,)


def test_nested_collection_opens_never_restore_long_timeout(history, monkeypatch):
    m = history
    observed = []
    connect = m._connect_trends_db

    def observe():
        conn = connect()
        observed.append(conn.execute("PRAGMA busy_timeout").fetchone()[0])
        return conn

    monkeypatch.setattr(m, "_connect_trends_db", observe)
    _write(_path(m, "collect"), [_chunk(_noon(), req="r1")])
    assert m.collect_sessions(quiet=True) == 1
    assert observed and set(observed) == {0}
