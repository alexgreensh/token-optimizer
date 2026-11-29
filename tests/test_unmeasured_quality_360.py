"""Unmeasured quality must never be stored or averaged as 100 (#360).

When the quality parser cannot measure a session (no context occupancy, the
normal case for Codex transcripts), compute_quality_score returns
grade "?", measured False, and a fallback score (last_measured_score, default
100). session_log stored that fallback, and the daily_stats aggregate averaged
it as a real score: 491 unmeasured sessions read as a perfect 100/day. The
write path now stores NULL, the aggregate excludes grade '?', a guarded
migration repairs rows already stored, and the metrics backfill no longer
re-parses deliberately-unmeasured rows every flush.
"""
from __future__ import annotations

import json
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "skills" / "token-optimizer" / "scripts"
sys.path.insert(0, str(SCRIPTS))

from test_usage_counted_once import _load, _noon, _utc  # noqa: E402


@pytest.fixture(autouse=True)
def _default_runtime_claude(monkeypatch):
    import runtime_env

    runtime_env.detect_runtime.cache_clear()
    monkeypatch.setenv("TOKEN_OPTIMIZER_RUNTIME", "claude")
    yield
    runtime_env.detect_runtime.cache_clear()


@pytest.fixture
def m(tmp_path, monkeypatch):
    return _load(tmp_path, monkeypatch)


def _text_only_transcript(m, sid):
    """A session transcript with no usage/occupancy records: unmeasurable."""
    path = m.CLAUDE_DIR / "projects" / "sample" / (sid + ".jsonl")
    path.parent.mkdir(parents=True, exist_ok=True)
    ts = _utc(_noon(1))
    records = [
        {"type": "user", "timestamp": ts, "message": {"content": "triage the flaky test"}},
        {"type": "assistant", "timestamp": ts,
         "message": {"content": [{"type": "text", "text": "mocked the clock"}]}},
        {"type": "user", "timestamp": ts, "message": {"content": "thanks"}},
    ]
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    return path


def _session_row(m):
    conn = sqlite3.connect(str(m.TRENDS_DB))
    try:
        return conn.execute(
            "SELECT quality_score, quality_grade FROM session_log").fetchall()
    finally:
        conn.close()


def _codex_transcript(codex_home, sid):
    path = (codex_home / "sessions" / "2026" / "11" / "29" /
            ("rollout-2026-11-29T12-00-00-" + sid + ".jsonl"))
    path.parent.mkdir(parents=True, exist_ok=True)
    ts = _utc(_noon(1))
    usage = {
        "input_tokens": 1000, "cached_input_tokens": 0,
        "output_tokens": 100, "reasoning_output_tokens": 0,
        "total_tokens": 1100,
    }
    records = [
        {"type": "session_meta", "timestamp": ts,
         "payload": {"id": sid, "cli_version": "0.0.0"}},
        {"timestamp": ts, "payload": {"type": "user_message", "message": "fix the flaky test"}},
        {"timestamp": ts, "payload": {"type": "agent_message", "message": "fixed", "model": "gpt-5"}},
        {"timestamp": ts, "payload": {"type": "token_count", "info": {
            "total_token_usage": usage, "last_token_usage": usage,
            "model_context_window": 272000,
        }}},
    ]
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    return path


def _antigravity_raw_session():
    start = time.time() - 600
    model = "gemini-3.5-flash"
    return {
        "conversation_id": "ag-unmeasured",
        "surface": "antigravity",
        "title": "Fix the parser",
        "workspace": "/home/u/proj",
        "input_tokens": 1000,
        "output_tokens": 500,
        "cache_read_tokens": 2000,
        "thinking_tokens": 50,
        "user_input_count": 3,
        "tool_call_count": 2,
        "generations": [{
            "input_tokens": 1000, "output_tokens": 500,
            "cache_read_tokens": 2000, "model_display_name": model,
        }],
        "model_display_name": model,
        "last_max_context": 1000000,
        "start_time": start,
        "end_time": start + 500,
    }


def test_shared_unmeasured_quality_score_is_unknown(m):
    quality = m.score_session_quality({})
    assert quality["measured"] is False
    assert quality["grade"] == "?"
    assert quality["score"] is None


def test_unmeasured_session_stores_null_score(m):
    sid = "cccccccc-2222-4333-8444-555555555560"
    _text_only_transcript(m, sid)
    m.collect_sessions(days=120, quiet=True)
    rows = _session_row(m)
    assert len(rows) == 1
    assert rows[0][0] is None, "unmeasured session stored a fallback score"
    assert rows[0][1] == "?"


def test_codex_collect_sessions_stores_null_score(m, monkeypatch):
    import runtime_env

    sid = "eeeeeeee-2222-4333-8444-555555555561"
    codex_home = Path.home() / "codex-unmeasured-quality"
    codex_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("TOKEN_OPTIMIZER_RUNTIME", "codex")
    runtime_env.detect_runtime.cache_clear()
    _codex_transcript(codex_home, sid)
    assert m.detect_runtime() == "codex"
    assert m.codex_session.codex_home() == codex_home.resolve()
    assert m.codex_session.find_all_jsonl_files(days=120)

    m.collect_sessions(days=120, quiet=True)

    conn = sqlite3.connect(str(m.TRENDS_DB))
    try:
        row = conn.execute(
            "SELECT quality_score, quality_grade, platform FROM session_log").fetchone()
    finally:
        conn.close()
    assert row == (None, "?", "codex")


def test_antigravity_normalized_session_has_null_quality(m):
    import antigravity_session

    parsed = antigravity_session.normalize_session(_antigravity_raw_session())
    assert parsed["quality"]["measured"] is False
    assert parsed["quality_score"] is None
    assert parsed["quality_grade"] == "?"


def test_antigravity_collector_insert_stores_null_quality(m, monkeypatch, tmp_path):
    import antigravity_state
    import runtime_env

    gemini_home = tmp_path / "gemini"
    config_dir = gemini_home / "token-optimizer"
    config_dir.mkdir(parents=True)
    (config_dir / "config.json").write_text(
        json.dumps({"antigravity_consent": True}), encoding="utf-8")
    monkeypatch.setattr(runtime_env, "antigravity_home", lambda: gemini_home)
    monkeypatch.setattr(
        antigravity_state, "read_all_sessions",
        lambda *args, **kwargs: [_antigravity_raw_session()])
    monkeypatch.setenv("TOKEN_OPTIMIZER_RUNTIME", "antigravity")
    runtime_env.detect_runtime.cache_clear()

    assert m._collect_antigravity_sessions(days=90, quiet=True) == 1

    conn = sqlite3.connect(str(m.TRENDS_DB))
    try:
        row = conn.execute(
            "SELECT quality_score, quality_grade, platform FROM session_log").fetchone()
    finally:
        conn.close()
    assert row == (None, "?", "antigravity")


def test_daily_average_excludes_unmeasured(m):
    conn = m._init_trends_db()
    try:
        day = _noon(1).date().isoformat()
        usage = json.dumps({day: {"claude-opus-4-8": {"fresh_input": 10, "output": 10}}})
        for i, (score, grade) in enumerate(((77.3, "B"), (100.0, "?"), (100.0, "?"))):
            conn.execute(
                "INSERT INTO session_log (jsonl_path, date, project, duration_minutes,"
                " input_tokens, output_tokens, message_count, cache_hit_rate,"
                " collected_at, quality_score, quality_grade, daily_usage_json)"
                " VALUES (?, ?, 'p', 1, 10, 10, 2, 0, ?, ?, ?, ?)",
                (f"/t/{i}.jsonl", day, datetime.now().isoformat(), score, grade, usage))
        conn.commit()
        m.ensure_activity_schema(conn)
        m._rebuild_aggregate_tables(conn)
        avg, worst = conn.execute(
            "SELECT avg_quality_score, worst_grade FROM daily_stats WHERE date = ?",
            (day,)).fetchone()
        assert avg == 77.3, "the two phantom 100s leaked into the daily average"
        assert worst == "B"
    finally:
        conn.close()


def test_migration_repairs_phantom_scores(m):
    conn = m._init_trends_db()
    try:
        day = _noon(1).date().isoformat()
        usage = json.dumps({day: {"claude-opus-4-8": {"fresh_input": 10, "output": 10}}})
        conn.execute(
            "INSERT INTO session_log (jsonl_path, date, project, duration_minutes,"
            " input_tokens, output_tokens, message_count, cache_hit_rate,"
            " collected_at, quality_score, quality_grade, daily_usage_json)"
            " VALUES ('/t/old.jsonl', ?, 'p', 1, 10, 10, 2, 0, ?, 100.0, '?', ?)",
            (day, datetime.now().isoformat(), usage))
        conn.execute(
            "INSERT INTO session_log (jsonl_path, date, project, duration_minutes,"
            " input_tokens, output_tokens, message_count, cache_hit_rate,"
            " collected_at, quality_score, quality_grade, daily_usage_json)"
            " VALUES ('/t/measured.jsonl', ?, 'p', 1, 10, 10, 2, 0, ?, 77.3, 'B', ?)",
            (day, datetime.now().isoformat(), usage))
        conn.commit()
        # Seed the phantoms as if they predate the upgrade: the first init
        # above already recorded the migration marker, so reset it.
        conn.execute(
            "DELETE FROM schema_migrations WHERE name='unmeasured_quality_null_v1'")
        conn.commit()
    finally:
        conn.close()
    # The next DB init runs the guarded one-time repair.
    conn = m._init_trends_db()
    try:
        rows = dict(conn.execute(
            "SELECT jsonl_path, quality_score FROM session_log").fetchall())
        assert rows["/t/old.jsonl"] is None, "phantom 100 survived the migration"
        assert rows["/t/measured.jsonl"] == 77.3, "migration touched a measured row"
        avg = conn.execute(
            "SELECT avg_quality_score FROM daily_stats WHERE date = ?", (day,)).fetchone()
        assert avg == (77.3,), "migration left the stale 100.0 in daily_stats"
        assert conn.execute(
            "SELECT 1 FROM schema_migrations WHERE name='unmeasured_quality_null_v1'"
        ).fetchone()
    finally:
        conn.close()


def test_backfill_does_not_reparse_unmeasured_rows(m, monkeypatch, tmp_path):
    conn = m._init_trends_db()
    try:
        day = _noon(1).date().isoformat()
        # Real files, so the backfill's os.path.exists guard lets the parse
        # through whenever a row is actually selected.
        unmeasured_f = tmp_path / "unmeasured.jsonl"
        unmeasured_f.write_text("", encoding="utf-8")
        gap_f = tmp_path / "gap.jsonl"
        gap_f.write_text("", encoding="utf-8")
        # A converged unmeasured row: TTL scanned, gaps filled, NULL score by design.
        conn.execute(
            "INSERT INTO session_log (jsonl_path, date, project, duration_minutes,"
            " input_tokens, output_tokens, message_count, cache_hit_rate,"
            " cache_create_1h_tokens, cache_create_5m_tokens, cache_ttl_scanned,"
            " avg_call_gap_seconds, max_call_gap_seconds, p95_call_gap_seconds,"
            " collected_at, quality_score, quality_grade)"
            " VALUES (?, ?, 'p', 1, 10, 10, 2, 0,"
            " 0, 0, 1, 1.0, 1.0, 1.0, ?, NULL, '?')",
            (str(unmeasured_f), day, datetime.now().isoformat()))
        # A measured row missing its quality score: a real gap to backfill.
        conn.execute(
            "INSERT INTO session_log (jsonl_path, date, project, duration_minutes,"
            " input_tokens, output_tokens, message_count, cache_hit_rate,"
            " cache_create_1h_tokens, cache_create_5m_tokens, cache_ttl_scanned,"
            " avg_call_gap_seconds, max_call_gap_seconds, p95_call_gap_seconds,"
            " collected_at, quality_score, quality_grade)"
            " VALUES (?, ?, 'p', 1, 10, 10, 2, 0,"
            " 0, 0, 1, 1.0, 1.0, 1.0, ?, NULL, 'B')",
            (str(gap_f), day, datetime.now().isoformat()))
        conn.commit()
        parsed_calls = []
        monkeypatch.setattr(m, "_parse_session_jsonl",
                            lambda p: parsed_calls.append(p) or None)
        m._backfill_session_metrics(conn, days=30, limit=50)
        assert parsed_calls == [str(gap_f)], (
            "backfill must skip the converged unmeasured row and still pick the real gap")
    finally:
        conn.close()


def _usage_only_transcripts(m, count=6):
    """Sessions with usage records (validate_impact keeps them) but no
    context-occupancy data, so quality is unmeasured - the common Codex case
    and what minimal Claude transcripts parse to."""
    from test_usage_counted_once import _chunk
    for i in range(count):
        sid = "dddddddd-2222-4333-8444-55555555556%d" % i
        path = m.CLAUDE_DIR / "projects" / "sample" / (sid + ".jsonl")
        path.parent.mkdir(parents=True, exist_ok=True)
        when = _noon(10 - i)
        records = [
            {"type": "user", "timestamp": _utc(when),
             "message": {"content": "do thing %d" % i}},
            _chunk(when, req="req-%d" % i, inp=2000, out=300),
        ]
        path.write_text("\n".join(json.dumps(r) for r in records) + "\n",
                        encoding="utf-8")


def test_validate_impact_all_unmeasured_window_json(m):
    """Regression for the reviewer-found crash: _delta did (a - b) with both
    avg_quality None -> TypeError. Unmeasured windows must yield None deltas,
    not a crash and not a phantom 0/100 comparison."""
    _usage_only_transcripts(m)
    result = m.validate_impact(strategy="halves", days=120, as_json=True)
    assert result["before_summary"]["avg_quality"] is None
    assert result["after_summary"]["avg_quality"] is None
    assert result["deltas"]["quality_pct"] is None
    # The other metrics stay numeric and still drive the verdict.
    assert isinstance(result["deltas"]["tokens_pct"], (int, float))
    assert result["verdict"] in ("improved", "regressed", "no_change")


def test_validate_impact_all_unmeasured_window_text(m, capsys):
    """The text render formatted None with {:>10.1f} -> TypeError. It now
    prints n/a for unmeasured quality."""
    _usage_only_transcripts(m)
    m.validate_impact(strategy="halves", days=120, as_json=False)
    out = capsys.readouterr().out
    assert "Avg quality score" in out
    assert "n/a" in out
