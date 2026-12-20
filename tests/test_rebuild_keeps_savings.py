"""`collect --rebuild` re-derives sessions. Savings recorded by hooks cannot be re-derived, so they stay."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"))
import hermes_state  # noqa: E402
import measure  # noqa: E402

EVENTS = ("savings_events", "compression_events", "counted_reread")


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    for name, value in (("SNAPSHOT_DIR", tmp_path), ("TRENDS_DB", tmp_path / "trends.db"),
                        ("CLAUDE_DIR", tmp_path / "claude")):
        monkeypatch.setattr(measure, name, value)
    conn = measure._init_trends_db()
    conn.execute("PRAGMA user_version = 3")
    conn.execute("INSERT INTO session_log (jsonl_path, date, input_tokens) VALUES ('/x/s.jsonl', '2031-01-01', 5)")
    conn.execute("INSERT INTO savings_events (timestamp, event_type, tokens_saved, cost_saved_usd) "
                 "VALUES ('2031-01-01T00:00:00', 'tool_archive', 1000, 0.5)")
    conn.execute("INSERT INTO compression_events (timestamp, feature, original_tokens, compressed_tokens) "
                 "VALUES ('2031-01-01T00:00:00', 'bash_compress', 900, 100)")
    conn.execute("INSERT INTO counted_reread (event_key, source, session_uuid, event_ts, tokens) "
                 "VALUES ('se:1', 'se', 'u', 1.0, 1000)")
    conn.commit()
    conn.close()
    return monkeypatch


def _counts():
    conn = measure._init_trends_db()
    out = {t: conn.execute("SELECT COUNT(*) FROM " + t).fetchone()[0] for t in EVENTS + ("session_log",)}
    conn.close()
    return out


@pytest.mark.parametrize("runtime", ["claude", "codex"])
def test_a_rebuild_keeps_recorded_savings(ledger, tmp_path, runtime):
    ledger.setattr(measure, "detect_runtime", lambda: runtime)
    transcript = tmp_path / "t.jsonl"
    transcript.write_text("")
    ledger.setattr(measure, "_find_all_jsonl_files", lambda days=None: [(transcript, 1.0, "p")])
    ledger.setattr(measure, "_parse_session_jsonl", lambda path: None)
    measure.collect_sessions(days=30, quiet=True, rebuild=True)
    assert _counts() == {"savings_events": 1, "compression_events": 1, "counted_reread": 1, "session_log": 1}
    assert _session_paths() == ["/x/s.jsonl"], "an empty transcript cannot replace a stored session"


@pytest.mark.parametrize("runtime", ["claude", "codex"])
def test_a_rebuild_without_transcripts_changes_nothing(ledger, runtime):
    ledger.setattr(measure, "detect_runtime", lambda: runtime)
    ledger.setattr(measure, "_find_all_jsonl_files", lambda days=None: [])
    measure.collect_sessions(days=30, quiet=True, rebuild=True)
    assert _counts() == {"savings_events": 1, "compression_events": 1, "counted_reread": 1, "session_log": 1}


def test_a_hermes_rebuild_without_a_store_changes_nothing(ledger, tmp_path):
    # Exercise the real reader against an isolated, absent Hermes store. A
    # rebuild with nothing to rebuild from must not wipe stored history.
    ledger.setattr(hermes_state, "state_db_path", lambda home=None: tmp_path / "state.db")
    measure._collect_hermes_sessions(days=30, quiet=True, rebuild=True)
    assert _counts() == {"savings_events": 1, "compression_events": 1, "counted_reread": 1, "session_log": 1}


def test_a_hermes_rebuild_keeps_recorded_savings(ledger, tmp_path):
    ledger.setattr(hermes_state, "state_db_path", lambda home=None: tmp_path / "state.db")
    row = {"id": "h1", "model": "gpt-4o", "started_at": 1.9e9, "ended_at": None, "message_count": 2,
           "api_call_count": 1, "input_tokens": 10, "output_tokens": 5, "cache_read_tokens": 0,
           "cache_write_tokens": 0, "cost_status": "unknown"}
    ledger.setattr(hermes_state, "recent_sessions", lambda days=30, max_rows=2000: [dict(row)])
    measure._collect_hermes_sessions(days=30, quiet=True, rebuild=True)
    counts = _counts()
    assert [counts[t] for t in EVENTS] == [1, 1, 1]
    conn = measure._init_trends_db()
    paths = [r[0] for r in conn.execute("SELECT jsonl_path FROM session_log")]
    conn.close()
    assert sorted(paths) == ["/x/s.jsonl", "hermes:h1"], "Hermes must preserve other runtimes' history"


def _hermes_row(sid):
    return {"id": sid, "model": "gpt-4o", "started_at": 1.9e9, "ended_at": None, "message_count": 2,
            "api_call_count": 1, "input_tokens": 10, "output_tokens": 5, "cache_read_tokens": 0,
            "cache_write_tokens": 0, "cost_status": "unknown"}


def _session_paths():
    conn = measure._init_trends_db()
    try:
        return sorted(r[0] for r in conn.execute("SELECT jsonl_path FROM session_log"))
    finally:
        conn.close()


def test_a_hermes_rebuild_that_fails_part_way_keeps_the_old_history(ledger, tmp_path):
    """The wipe and the re-insert are one transaction: a crash on session 3 of 5
    must not leave session_log empty."""
    ledger.setattr(hermes_state, "state_db_path", lambda home=None: tmp_path / "state.db")
    ledger.setattr(hermes_state, "recent_sessions",
                   lambda days=30, max_rows=2000: [_hermes_row(f"h{i}") for i in range(5)])
    real = measure._store_adapter_activity
    calls = {"n": 0}

    def flaky(conn, key, parsed):
        calls["n"] += 1
        if calls["n"] == 3:
            raise RuntimeError("simulated failure part-way through the rebuild")
        return real(conn, key, parsed)

    ledger.setattr(measure, "_store_adapter_activity", flaky)
    with pytest.raises(RuntimeError):
        measure._collect_hermes_sessions(days=30, quiet=True, rebuild=True)
    assert _session_paths() == ["/x/s.jsonl"], "a failed rebuild wiped the stored history"


def test_a_hermes_rebuild_with_no_usable_rows_keeps_the_old_history(ledger, tmp_path):
    ledger.setattr(hermes_state, "state_db_path", lambda home=None: tmp_path / "state.db")
    ledger.setattr(hermes_state, "recent_sessions",
                   lambda days=30, max_rows=2000: [_hermes_row(None)])
    measure._collect_hermes_sessions(days=30, quiet=True, rebuild=True)
    assert _session_paths() == ["/x/s.jsonl"]
