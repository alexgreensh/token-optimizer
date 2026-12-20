"""A repeated fetch is credited post-tool for what it no longer puts in context; refetch_credit math stays pinned."""
import json
import sqlite3
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/token-optimizer/scripts"
sys.path.insert(0, str(SCRIPTS))
from test_media_and_live_state_guards import SID, _archive_dir, _hook, _seed_manifest

TOOL, ARGS, KEY = "mcp__somechatty__list_issues", {"q": "big"}, "toolu_fresh"


def _setup(tmp_path, verdict="pointer", pointer_chars=1650, row=True):
    _seed_manifest(tmp_path, TOOL, ARGS, KEY, age_seconds=10)   # tokens_est 5000
    (_archive_dir(tmp_path) / f"{KEY}.json").write_text(json.dumps({"response": "x" * 16500}))
    (_archive_dir(tmp_path) / f"{KEY}_prior.json").write_bytes((_archive_dir(tmp_path) / f"{KEY}.json").read_bytes())
    db = tmp_path / "snap" / "trends.db"
    with sqlite3.connect(db) as conn:
        import archive_verify
        conn.execute(archive_verify._SCHEMA)
        if row:
            conn.execute("INSERT INTO archive_verifications VALUES (?,?,1,?,16500,?,?,?,?,?)",
                         (KEY, SID, TOOL, pointer_chars, str(tmp_path / "none.jsonl"), "2026-11-29T10:00:00",
                          verdict, None))
    return db


DENIAL = []


def _blocked(tmp_path, db, monkeypatch=None):
    """Book a denial through the ledger entry point the old pre-call guard used. No live hook
    denies any more, but rows queued by older installs still drain through this path."""
    import importlib
    archive = importlib.import_module("archive_result")
    denial = "d" * 330                                  # the text the model read instead
    DENIAL[:] = [int(len(denial) / 3.3)]
    saved_dir, saved_db = archive.SNAPSHOT_DIR, archive.TRENDS_DB
    archive.SNAPSHOT_DIR, archive.TRENDS_DB = db.parent, db
    try:
        archive._log_savings_event("tool_archive_refetch_block", 5000, session_id=SID, detail="blocked",
                                   refetch=(KEY, _archive_dir(tmp_path) / f"{KEY}.json", len(denial)))
    finally:
        archive.SNAPSHOT_DIR, archive.TRENDS_DB = saved_dir, saved_db
    with sqlite3.connect(db) as conn:
        try:
            return conn.execute("SELECT tokens_saved FROM savings_events "
                                "WHERE event_type='tool_archive_refetch_block'").fetchall()
        except sqlite3.OperationalError:
            return []


def test_credit_is_the_preview_when_the_replacement_landed(tmp_path):
    db = _setup(tmp_path)
    rows = _blocked(tmp_path, db)
    assert 0 < DENIAL[0] < 500 and rows == [(500 - DENIAL[0] - 288,)]   # 1650 chars / 3.3, less the denial


def test_unjudged_replacement_is_credited_as_the_preview(tmp_path):
    db = _setup(tmp_path, verdict=None)
    rows = _blocked(tmp_path, db)
    assert rows == [(500 - DENIAL[0] - 288,)]


def test_full_credit_when_the_host_ignored_the_replacement(tmp_path):
    db = _setup(tmp_path, verdict="full")
    rows = _blocked(tmp_path, db)
    assert rows == [(5000 - DENIAL[0] - 288,)]               # the manifest's tokens_est, less the denial


def test_without_a_record_the_preview_is_rebuilt(tmp_path):
    db = _setup(tmp_path, row=False)
    import importlib
    tripwire = importlib.import_module("_measure.mcp_archive_tripwire")
    from refetch_fingerprint import expand_command
    body = len(tripwire.structured_preview("x" * 16500)) + len(expand_command(KEY))
    (tokens,), = _blocked(tmp_path, db)
    # preview body plus a footer of under 300 characters (91 tokens), less the denial
    assert int(body / 3.3) - DENIAL[0] - 288 <= tokens <= int(body / 3.3) + 91 - DENIAL[0] - 288


def test_credit_never_exceeds_the_archived_size(tmp_path):
    db = _setup(tmp_path, pointer_chars=33000)         # 10000 tokens > 5000
    rows = _blocked(tmp_path, db)
    assert rows == [(5000 - DENIAL[0] - 288,)]


def test_a_preview_no_larger_than_the_denial_books_nothing(tmp_path):
    # The denial (reason and recovery command) is as large as the short preview it displaced.
    db = _setup(tmp_path, pointer_chars=120)
    assert _blocked(tmp_path, db) == [] and DENIAL[0] > int(120 / 3.3)


def _events(db):
    with sqlite3.connect(db) as conn:
        return conn.execute("SELECT event_type, tokens_saved FROM savings_events ORDER BY rowid").fetchall()


def _call(tmp_path, tid, body):
    """The call is never denied; archive_result decides what the model reads."""
    pre = _hook("refetch_guard.py", {"hook_event_name": "PreToolUse", "session_id": SID,
                                     "tool_name": TOOL, "tool_input": ARGS, "tool_use_id": tid}, tmp_path)
    assert "permissionDecision" not in json.loads(pre)["hookSpecificOutput"]
    out = _hook("archive_result.py", {"hook_event_name": "PostToolUse", "session_id": SID, "tool_name": TOOL,
                                      "tool_input": ARGS, "tool_use_id": tid, "tool_response": body}, tmp_path)
    return json.loads(out)["hookSpecificOutput"]["updatedMCPToolOutput"] if out.strip() else ""


def test_a_repeat_is_credited_on_the_post_side_with_no_denial_rows(tmp_path):
    first, second = _call(tmp_path, "t1", "x" * 16500), _call(tmp_path, "t2", "x" * 16500)
    assert second.startswith("[Same result as the previous identical call") and len(second) < len(first)
    events = _events(tmp_path / "snap" / "trends.db")
    assert [e for e, _ in events] == ["tool_archive", "tool_archive"]
    (_, one), (_, two) = events
    # The repeat saves what the first saved plus the preview it no longer resends, never more than the body.
    assert 0 < one < two < int(16500 / 3.3)


def test_a_changed_answer_earns_no_repeat_credit(tmp_path):
    _call(tmp_path, "t1", "x" * 16500)
    # A changed answer marks the tool live: the host's own output goes through untouched, uncredited.
    assert _call(tmp_path, "t2", "x" * 16499 + "y") == ""
    assert [e for e, _ in _events(tmp_path / "snap" / "trends.db")] == ["tool_archive"]


def test_credit_is_net_of_the_denial_and_floored_at_zero(tmp_path, monkeypatch):
    import archive_verify
    from _measure import refetch_credit
    monkeypatch.setattr(archive_verify, "verify", lambda *a, **k: None)
    db = _setup(tmp_path, pointer_chars=1611)           # 488 tokens less 288 for recovery
    assert refetch_credit.credit(str(db), SID, KEY, None, 5000, 3.3, 330) == 100
    assert refetch_credit.credit(str(db), SID, KEY, None, 5000, 3.3, 990) == 0


@pytest.mark.parametrize("folder", ["a#b", "a b", "a%20b", pytest.param("a?b", marks=pytest.mark.skipif(
    sys.platform == "win32", reason="Windows forbids ? in a folder name"))])
def test_record_is_read_from_a_path_sqlite_would_parse_as_a_uri(tmp_path, monkeypatch, folder):
    import archive_verify
    from _measure import refetch_credit
    monkeypatch.setattr(archive_verify, "verify", lambda *a, **k: None)
    db = tmp_path / folder / "trends.db"
    db.parent.mkdir()
    with sqlite3.connect(db) as conn:
        conn.execute(archive_verify._SCHEMA)
        conn.execute("INSERT INTO archive_verifications VALUES (?,?,1,?,16500,?,?,?,?,?)",
                     (KEY, SID, TOOL, 1650, "none", "2026-11-29T10:00:00", "full", None))
    assert refetch_credit._recorded(str(db), SID, KEY) == (1650, "full")
