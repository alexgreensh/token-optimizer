"""A row of another runtime is never judged against Claude Code's transcripts."""
import sqlite3
from datetime import timedelta
from types import SimpleNamespace

import pytest

from test_compression_fixture_void import WHEN, _collect, _counts, _row, _transcript, m  # noqa: F401


def _foreign(mod, monkeypatch, tmp_path, runtime="codex"):
    monkeypatch.setattr(mod, "detect_runtime", lambda: runtime)
    monkeypatch.setattr(mod, "CLAUDE_DIR", tmp_path / "claude")


def _pass(mod, monkeypatch):
    from _measure import archive_void_evidence, lean_resume_receivers, transcript_backfill
    monkeypatch.setattr(transcript_backfill, "run", lambda *a, **k: {})
    monkeypatch.setattr(archive_void_evidence, "collect", lambda *a, **k: {})
    monkeypatch.setattr(lean_resume_receivers, "collect", lambda *a, **k: {})
    conn = mod._init_trends_db()
    try:
        return transcript_backfill.collect_pass(conn, mod, "full", {})
    finally:
        conn.close()


@pytest.mark.parametrize("runtime,verdicts,counted", [
    ("codex", 0, 1), ("antigravity", 0, 1), ("claude", 1, 0)])
def test_fixture_verdicts_only_for_a_claude_ledger(m, monkeypatch, tmp_path, runtime, verdicts, counted):
    mod, _ = m
    _foreign(mod, monkeypatch, tmp_path, runtime)
    _transcript(tmp_path / "claude" / "projects", WHEN - timedelta(hours=2), WHEN + timedelta(hours=2), bash=("ls", WHEN))
    monkeypatch.setattr(mod, "_counted_event_utc", lambda ts: WHEN)
    conn = mod._init_trends_db(); _row(conn); conn.close()
    _pass(mod, monkeypatch)
    conn = mod._init_trends_db()
    has = conn.execute("SELECT count(*) FROM sqlite_master WHERE name='compression_fixture_verdicts'").fetchone()[0]
    got = conn.execute("SELECT count(*) FROM compression_fixture_verdicts").fetchone()[0] if has else 0
    conn.close()
    assert got == verdicts
    assert _counts(mod) == (counted, 1)


def test_a_verdict_an_earlier_version_stored_is_ignored(m, monkeypatch, tmp_path):
    mod, projects = m
    _transcript(projects, WHEN - timedelta(hours=2), WHEN + timedelta(hours=2), bash=("ls", WHEN))
    conn = mod._init_trends_db(); _row(conn); conn.close()
    assert _collect(mod, projects)["fixture"] == 1
    _foreign(mod, monkeypatch, tmp_path)
    assert _counts(mod) == (1, 1), "the verdict came from another tool's transcripts"
    _foreign(mod, monkeypatch, tmp_path, "claude")
    assert _counts(mod) == (0, 1)


def test_rows_without_a_session_are_not_matched_to_claude_transcripts(monkeypatch, tmp_path):
    import measure as mod
    from _measure import counted_orphans
    _foreign(mod, monkeypatch, tmp_path)
    monkeypatch.setattr(mod, "TRENDS_DB", tmp_path / "codex" / "trends.db")
    projects = tmp_path / "claude" / "projects" / "-p"
    agents = projects / "s1" / "subagents"
    agents.mkdir(parents=True)
    (projects / "s1.jsonl").write_text("{}\n")
    (agents / "agent-a123.jsonl").write_text("{}\n")
    monkeypatch.setattr(counted_orphans.fixture_context, "allowed_path", lambda path: True)
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE compression_events (id INTEGER, session_id TEXT)")
    conn.execute("INSERT INTO compression_events VALUES (1, 'a123')")
    event = ("ce:1", None, "2026-08-28T09:00:00", 1000, 0.0, "unknown")
    own = ("ce:2", "sid-2", "2026-08-28T09:00:00", 500, 0.0, "unknown")
    groups, direct = counted_orphans.group_events(mod, conn, [event, own])
    assert direct == {}
    assert groups == {None: [("ce:1", "2026-08-28T09:00:00", 1000, 0.0, "unknown")],
                      "sid-2": [("ce:2", "2026-08-28T09:00:00", 500, 0.0, "unknown")]}
    _foreign(mod, monkeypatch, tmp_path, "claude")
    groups, direct = counted_orphans.group_events(mod, conn, [event])
    assert set(groups) == {"s1"} and set(direct) == {"ce:1"}


def test_claude_compactions_do_not_weigh_another_runtimes_resume(monkeypatch, tmp_path):
    from _measure import compaction_survival as cs
    seen = []
    monkeypatch.setattr(cs, "history", lambda projects, floor, cache: seen.append(projects) or [("t", 1)])
    facade = SimpleNamespace(CLAUDE_DIR=tmp_path / "claude", TRENDS_DB=tmp_path / "codex" / "trends.db",
                             detect_runtime=lambda: "codex")
    assert cs.user_history(facade, None) == [] and not seen
    facade.detect_runtime = lambda: "claude"
    assert cs.user_history(facade, None) == [("t", 1)]


@pytest.mark.parametrize("runtime", ["codex", "cursor", "grok", "copilot", "opencode"])
def test_session_baselines_are_claude_only(monkeypatch, tmp_path, runtime):
    import measure as mod
    seen = []
    monkeypatch.setattr(mod, "find_projects_dir", lambda *a, **k: seen.append(1))
    monkeypatch.setattr(mod, "detect_runtime", lambda: runtime)
    assert mod.get_session_baselines(5) == [] and not seen
    monkeypatch.setattr(mod, "detect_runtime", lambda: "claude")
    mod.get_session_baselines(5)
    assert seen


@pytest.mark.parametrize("runtime,expected", [("claude", 1), ("cursor", 0), ("antigravity", 0), ("hermes", 0), ("grok", 0)])
def test_large_transcripts_counts_only_the_runtimes_own_files(monkeypatch, tmp_path, runtime, expected):
    import large_transcripts
    import runtime_env
    monkeypatch.setattr(runtime_env, "detect_runtime", lambda: runtime)
    path = tmp_path / "projects" / "p" / "big.jsonl"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"x" * 50)
    assert large_transcripts.count(tmp_path, 30, limit=10) == {"unscanned_large_sessions": expected}


@pytest.mark.parametrize("runtime", ["grok", "copilot", "opencode"])
def test_empty_trends_do_not_fall_back_to_claude_transcripts(monkeypatch, runtime):
    import measure as mod
    seen = []
    monkeypatch.setattr(mod, "_find_all_jsonl_files", lambda days=None: seen.append(1) or [])
    monkeypatch.setattr(mod, "detect_runtime", lambda: runtime)
    assert mod._collect_trends_from_jsonl(30) is None and not seen
