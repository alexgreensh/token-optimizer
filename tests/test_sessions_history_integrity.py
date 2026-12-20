"""Collecting a runtime must preserve history it cannot reconstruct."""
import json
import sqlite3
from contextlib import closing
from importlib import import_module

import pytest

from test_usage_counted_once import _chunk, _load, _noon, _utc, _write


@pytest.fixture
def history(tmp_path, monkeypatch):
    m = _load(tmp_path, monkeypatch)
    monkeypatch.setenv("TOKEN_OPTIMIZER_UPGRADE_DRAIN", "1")
    with closing(m._init_trends_db()) as db, db:
        db.execute("PRAGMA user_version = 3")
        usage = {"2025-01-02": {"gpt-4o": {"fresh_input": 701}}}
        db.execute("INSERT INTO session_log (jsonl_path,date,input_tokens,platform,session_uuid,"
                   "daily_usage_json,skills_json,subagents_json) "
                   "VALUES ('hermes:old','2025-01-02',701,'hermes','old',?,?,?)",
                   (json.dumps(usage), '{"skill":2}', '{"agent":1}'))
        db.execute("INSERT INTO session_log_aliases VALUES ('old-copy.jsonl','old','2025-01-02')")
        db.execute("INSERT INTO usage_request_claims (request_hash,owner_hash,inp) VALUES (43,56,701)")
        db.execute("INSERT INTO savings_events (timestamp,event_type,tokens_saved,cost_saved_usd) "
                   "VALUES ('2025-01-02T12:00:00','tool_archive',523,0.03)")
        db.execute("INSERT INTO compression_events (timestamp,feature,original_tokens,compressed_tokens) "
                   "VALUES ('2025-01-02T12:00:00','bash_compress',834,311)")
        db.execute("INSERT INTO counted_reread (event_key,source,session_uuid,event_ts,tokens) "
                   "VALUES ('se:1','se','old',1.0,523)")
        m._rebuild_aggregate_tables(db)
    return m


def snapshot(db):
    return {table: db.execute("SELECT * FROM " + table + " ORDER BY 1,2").fetchall()
            for table in ("session_log", "daily_stats", "model_daily", "skill_daily",
                          "subagent_daily", "savings_events", "compression_events", "counted_reread",
                          "session_log_aliases", "usage_request_claims")}


def test_streaming_migration_preserves_original_events_and_unavailable_sessions(history):
    with closing(sqlite3.connect(history.TRENDS_DB)) as db:
        db.execute("PRAGMA user_version = 2")
        before = snapshot(db)
        history._migrate_streaming_dedup(db, quiet=True)
        assert snapshot(db) == before
        assert db.execute("PRAGMA user_version").fetchone() == (3,)


def test_interrupted_rebuild_keeps_original_history(history, monkeypatch, tmp_path):
    with closing(sqlite3.connect(history.TRENDS_DB)) as db:
        before = snapshot(db)

    def interrupt(path):
        raise KeyboardInterrupt()

    monkeypatch.setattr(history, "_find_all_jsonl_files", lambda days: [(tmp_path / "s.jsonl", 1, "p")])
    monkeypatch.setattr(history, "_parse_session_jsonl", interrupt)
    with pytest.raises(KeyboardInterrupt):
        history.collect_sessions(rebuild=True, quiet=True)
    with closing(sqlite3.connect(history.TRENDS_DB, timeout=0)) as db:
        db.execute("BEGIN IMMEDIATE")
        assert snapshot(db) == before


@pytest.mark.parametrize("version", [1, 2, 3, 4])
def test_upgrade_with_no_files_preserves_every_row(history, monkeypatch, version):
    monkeypatch.setattr(history, "_find_all_jsonl_files", lambda days: [])
    with closing(sqlite3.connect(history.TRENDS_DB)) as db:
        db.execute(f"PRAGMA user_version={version}")
        before = snapshot(db)
        assert all(before.values())
        assert history.collect_sessions(quiet=True) == 0
        assert db.execute("PRAGMA user_version").fetchone() == (max(3, version),)
        assert snapshot(db) == before


def _transcript(m, stem, tokens):
    path = m.CLAUDE_DIR / "projects" / "p" / (stem + ".jsonl")
    _write(path, [_chunk(_noon(), req=stem, inp=tokens)])
    return path


def test_rebuild_refreshes_unchanged_file_and_preserves_missing_and_foreign_rows(history):
    m = history
    path = _transcript(m, "one", 100)
    other = _transcript(m, "two", 200)
    assert m.collect_sessions(quiet=True, rebuild=True) == 2
    other.rename(other.with_suffix(".rotated"))
    with closing(m._init_trends_db()) as db:
        assert db.execute("UPDATE session_log SET input_tokens=99 WHERE jsonl_path=?", (str(path),)).rowcount == 1
        db.commit()
        before = snapshot(db)
        assert m.collect_sessions(quiet=True, rebuild=True) == 1
        after = snapshot(db)
        assert [row[1] for row in after["session_log"]] == [row[1] for row in before["session_log"]]
        assert dict(db.execute("SELECT jsonl_path,input_tokens FROM session_log")) == {
            "hermes:old": 701, str(path): 100, str(other): 200}
        assert db.execute("SELECT SUM(total_input) FROM daily_stats").fetchone() == (1001,)
        for name in before.keys() - {"session_log"}:
            assert after[name] == before[name]


def test_aggregate_failure_rolls_back_sessions_claims_and_version(history, monkeypatch):
    m = history
    _transcript(m, "first", 100)
    _transcript(m, "second", 200)
    with closing(sqlite3.connect(m.TRENDS_DB)) as db:
        db.execute("PRAGMA user_version=2")
        before = snapshot(db)

    def fail_after_rows(conn):
        assert conn.execute("SELECT COUNT(*) FROM session_log").fetchone() == (3,)
        conn.execute("DELETE FROM daily_stats")
        with closing(sqlite3.connect(m.TRENDS_DB)) as reader:
            assert snapshot(reader) == before
        raise KeyboardInterrupt()

    monkeypatch.setattr(m, "_rebuild_aggregate_tables", fail_after_rows)
    with pytest.raises(KeyboardInterrupt):
        m.collect_sessions(rebuild=True, quiet=True)
    with closing(sqlite3.connect(m.TRENDS_DB, timeout=0)) as db:
        db.execute("BEGIN IMMEDIATE")
        assert snapshot(db) == before
        assert db.execute("PRAGMA user_version").fetchone() == (2,)


def test_rebuild_rolls_back_when_a_claim_cannot_be_written(history):
    m = history
    _transcript(m, "needs-a-claim", 100)
    with closing(sqlite3.connect(m.TRENDS_DB)) as db:
        db.execute("CREATE TRIGGER reject_claim BEFORE INSERT ON usage_request_claims "
                   "BEGIN SELECT RAISE(IGNORE); END")
        before = snapshot(db)
        with pytest.raises(sqlite3.IntegrityError, match="incomplete request claims"):
            m.collect_sessions(rebuild=True, quiet=True)
        assert snapshot(db) == before


def test_upgrade_reparses_available_legacy_rows_and_preserves_events(history):
    m = history
    path = _transcript(m, "legacy", 100)
    with closing(sqlite3.connect(m.TRENDS_DB)) as db:
        # Compare the same columns before and after the ordinary collect pass.
        m._transcript_backfill.ensure_schema(db)
        db.execute("PRAGMA user_version=2")
        db.execute("INSERT INTO session_log (jsonl_path,date,collected_at,input_tokens,platform) "
                   "VALUES (?,?,?,9,'claude')",
                   (str(path), _noon().date().isoformat(), m.datetime.now().isoformat()))
        db.commit()
        assert m._is_file_collected(db, path, check_mtime=True)
        before = snapshot(db)
        assert m.collect_sessions(quiet=True) == 1
        assert db.execute("PRAGMA user_version").fetchone() == (3,)
        assert db.execute("SELECT input_tokens,usage_parser_version FROM session_log WHERE jsonl_path=?",
                          (str(path),)).fetchone() == (100, m._USAGE_PARSER_VERSION)
        after = snapshot(db)
        for table in ("savings_events", "compression_events", "counted_reread"):
            assert after[table] == before[table]


def test_codex_rebuild_rejects_partial_scan_and_keeps_claude_session(history, monkeypatch):
    m = history
    path = _transcript(m, "claude", 100)
    assert m.collect_sessions(rebuild=True, quiet=True) == 1
    codex = path.with_name("codex.jsonl")
    parsed = dict(m._parse_session_jsonl(path), runtime="codex")
    parsed.pop("request_usage")
    monkeypatch.setattr(m, "detect_runtime", lambda: "codex")
    monkeypatch.setattr(m, "_find_all_jsonl_files", lambda days: [(codex, 1, "p")])
    monkeypatch.setattr(m, "_parse_session_jsonl", lambda p: parsed)
    assert m.collect_sessions(rebuild=True, quiet=True) == 1
    with closing(m._init_trends_db()) as db:
        assert dict(db.execute("SELECT jsonl_path,platform FROM session_log")) == {
            str(path): "claude", str(codex): "codex", "hermes:old": "hermes"}
        before = snapshot(db)
        parsed.update(incomplete=True, total_input_tokens=1)
        assert m.collect_sessions(rebuild=True, quiet=True) == 0
        assert snapshot(db) == before


def test_scan_does_not_hold_writer_or_overwrite_newer_data(history, monkeypatch):
    m = history
    _transcript(m, "first", 100)
    _transcript(m, "second", 200)
    parse = m._parse_session_jsonl
    seen = set()

    def concurrent_write(path):
        seen.add(path)
        if len(seen) == 2:
            with closing(sqlite3.connect(m.TRENDS_DB, timeout=0)) as db, db:
                assert db.execute("UPDATE session_log SET topic='concurrent'").rowcount == 1
        return parse(path)

    monkeypatch.setattr(m, "_parse_session_jsonl", concurrent_write)
    assert m.collect_sessions(rebuild=True, quiet=True) == 0
    with closing(sqlite3.connect(m.TRENDS_DB)) as db:
        assert db.execute("SELECT topic FROM session_log").fetchall() == [("concurrent",)]


def _adapter_input(m, monkeypatch, runtime, records):
    state = import_module(runtime + "_state")
    normalizer = import_module(runtime + "_session")
    monkeypatch.setattr(m, "detect_runtime", lambda: runtime)
    monkeypatch.setattr(m, "runtime_opted_out", lambda runtime: False)
    monkeypatch.setattr(normalizer, "normalize_session", lambda row: row)
    if runtime == "cursor":
        monkeypatch.setattr(state, "find_tallies", lambda home: records)
        monkeypatch.setattr(state, "read_tally", lambda row: row)
        monkeypatch.setattr(state, "idle_finalise", lambda row: row)
        monkeypatch.setattr(state, "read_state_vscdb_tokens", lambda *a, **kw: {})
        monkeypatch.setattr(state, "transcript_estimate", lambda *a: None)
    else:
        monkeypatch.setattr(state, "read_all_sessions", lambda: iter(records))
    if runtime == "copilot":
        monkeypatch.setattr(import_module("copilot_vscode"), "read_sessions", lambda: [])
    if runtime == "antigravity":
        monkeypatch.setattr(import_module("runtime_env"), "antigravity_home", lambda: m.SNAPSHOT_DIR)
        config = m.SNAPSHOT_DIR / "token-optimizer" / "config.json"
        config.parent.mkdir()
        config.write_text('{"antigravity_consent":true}')
    if runtime != "grok":
        monkeypatch.setattr(m, "_write_" + runtime + "_restore_context", lambda *a, **kw: None)


def _record(runtime, slug, tokens, age=1):
    ts = _utc(_noon(age))
    return {"slug": slug, "conversation_id": slug, "dedup_key": runtime + ":" + slug,
            "first_ts": ts, "last_ts": ts, "duration_minutes": 0, "message_count": 1,
            "total_input_tokens": tokens, "total_output_tokens": 1, "cache_hit_rate": 0,
            "model_usage_breakdown": {"gpt-4o": {"fresh_input": tokens, "output": 1}}}


@pytest.mark.parametrize("runtime", ["copilot", "cursor", "grok", "antigravity"])
def test_adapter_rebuild_only_replaces_covered_rows(history, monkeypatch, runtime):
    m = history
    rows = [_record(runtime, "live", 30), _record(runtime, "missing", 40),
            _record(runtime, "cold", 50, age=120), _record(runtime, "partial", 60)]
    _adapter_input(m, monkeypatch, runtime, rows)
    assert m.collect_sessions(days=180, quiet=True, rebuild=True) == 4
    rows.clear()
    assert m.collect_sessions(days=30, quiet=True, rebuild=True) == 0
    rows.extend([_record(runtime, "live", 100), _record(runtime, "cold", 10, age=120),
                 dict(_record(runtime, "partial", 2), incomplete=True)])
    assert m.collect_sessions(days=30, quiet=True, rebuild=True) == 1
    with closing(sqlite3.connect(m.TRENDS_DB)) as db:
        assert dict(db.execute("SELECT jsonl_path,input_tokens FROM session_log")) == {
            "hermes:old": 701, runtime + ":live": 100, runtime + ":cold": 50,
            runtime + ":missing": 40, runtime + ":partial": 60}
        assert db.execute("SELECT SUM(total_input) FROM daily_stats").fetchone() == (951,)


def test_grok_failure_after_first_record_preserves_prior_rows_and_totals(history, monkeypatch):
    m = history
    rows = [_record("grok", "s1", 10)]
    _adapter_input(m, monkeypatch, "grok", rows)
    assert m.collect_sessions(quiet=True, rebuild=True) == 1
    with closing(m._init_trends_db()) as db:
        before = snapshot(db)

    def fail_after_one():
        yield _record("grok", "s1", 20)
        raise OSError("interrupted scan")

    monkeypatch.setattr(import_module("grok_state"), "read_all_sessions", fail_after_one)
    assert m.collect_sessions(quiet=True, rebuild=True) == 0
    with closing(sqlite3.connect(m.TRENDS_DB)) as db:
        assert snapshot(db) == before
