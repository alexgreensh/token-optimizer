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
    assert _counts() == {"savings_events": 1, "compression_events": 1, "counted_reread": 1, "session_log": 0}


@pytest.mark.parametrize("runtime", ["claude", "codex"])
def test_a_rebuild_without_transcripts_changes_nothing(ledger, runtime):
    ledger.setattr(measure, "detect_runtime", lambda: runtime)
    ledger.setattr(measure, "_find_all_jsonl_files", lambda days=None: [])
    measure.collect_sessions(days=30, quiet=True, rebuild=True)
    assert _counts() == {"savings_events": 1, "compression_events": 1, "counted_reread": 1, "session_log": 1}


def test_a_hermes_rebuild_keeps_recorded_savings(ledger, tmp_path):
    # Exercise the real reader against an isolated, absent Hermes store.
    ledger.setattr(hermes_state, "state_db_path", lambda: tmp_path / "state.db")
    measure._collect_hermes_sessions(days=30, quiet=True, rebuild=True)
    assert _counts() == {"savings_events": 1, "compression_events": 1, "counted_reread": 1, "session_log": 0}
