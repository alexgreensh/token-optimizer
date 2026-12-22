"""A subagent file whose parent transcript was cleaned up is not counted a second time,
and no stored session row is ever removed for it."""
import json
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta

import pytest

from test_sessions_history_integrity import history  # noqa: F401  isolated home and database
from test_usage_counted_once import SID_A, SID_B, _chunk, _noon, _write

START = _noon()


def _reply(minute, req, inp):
    record = dict(_chunk(START + timedelta(minutes=minute), req=req, inp=inp, out=10), isSidechain=True)
    record["message"]["content"] = [{"type": "tool_use", "id": f"toolu_{minute}", "name": "Skill", "input": {"skill": "demo"}}]
    return record


def _parent(m, sid=SID_A):
    path = m.CLAUDE_DIR / "projects" / "repo" / f"{sid}.jsonl"
    _write(path, [_chunk(START, req=f"parent-{sid[:4]}", inp=1000, out=10)])
    return path


def _child(m, records):
    path = m.CLAUDE_DIR / "projects" / "repo" / SID_A / "subagents" / "agent-one.jsonl"
    _write(path, records)
    return path


def _collect(m, rebuild=False):
    m._parse_session_jsonl_cache.clear()
    m.collect_sessions(quiet=True, rebuild=rebuild)


def _rows(m):
    """Everything stored about Claude sessions, but the session name: every update fills in a missing one."""
    with closing(sqlite3.connect(m.TRENDS_DB)) as db:
        columns = [r[1] for r in db.execute("PRAGMA table_info(session_log)") if r[1] != "session_uuid"]
        return db.execute(f"SELECT {','.join(columns)} FROM session_log WHERE platform='claude' ORDER BY id").fetchall()


def _total(m):
    """(sessions, input tokens, skill uses)"""
    with closing(sqlite3.connect(m.TRENDS_DB)) as db:
        rows = db.execute("SELECT input_tokens,skills_json FROM session_log WHERE platform='claude'").fetchall()
    return len(rows), sum(r[0] for r in rows), sum(sum(json.loads(r[1]).values()) for r in rows)


@pytest.mark.parametrize("rebuild", [False, True])
@pytest.mark.parametrize("old_version", [False, True])
@pytest.mark.parametrize("req", ["child", None], ids=["request-ids", "no-ids"])
def test_counted_before_its_parent_disappeared(history, rebuild, old_version, req):  # noqa: F811
    m = history
    parent = _parent(m)
    _child(m, [_reply(1, req, 300)])
    _collect(m)
    assert _total(m) == (1, 1300, 1)
    if old_version:                         # what v5.13.88 leaves behind: no request claims, no file index
        with closing(sqlite3.connect(m.TRENDS_DB)) as db, db:
            db.execute("DELETE FROM usage_request_claims")
            db.execute("DELETE FROM report_sources")
            db.execute("UPDATE session_log SET usage_parser_version=NULL WHERE platform='claude'")
    parent.unlink()
    _parent(m, SID_B)                       # another session, so a rebuild has something to publish
    _collect(m, rebuild)
    assert _total(m) == (2, 2300, 1)
    _collect(m, rebuild)
    assert _total(m) == (2, 2300, 1)


def test_never_counted_is_not_dropped(history):  # noqa: F811
    _child(history, [_reply(1, "child", 300)])
    _collect(history)
    assert _total(history) == (1, 300, 1)


def test_a_reply_written_after_the_parent_was_counted_still_counts(history):  # noqa: F811
    m = history
    parent = _parent(m)
    child = _child(m, [_reply(1, "child", 300)])
    _collect(m)
    parent.unlink()
    _write(child, [_reply(1, "child", 300), _reply(9, "later", 70)])
    later = datetime.now().timestamp() + 60
    os.utime(child, (later, later))
    _collect(m)
    assert _total(m)[:2] == (2, 1370)


def test_a_row_the_file_already_has_stays_as_it_is(history):  # noqa: F811
    m = history
    child = _child(m, [_reply(1, "child", 300)])
    _collect(m)
    with closing(sqlite3.connect(m.TRENDS_DB)) as db, db:
        columns = [r[1] for r in db.execute("PRAGMA table_info(session_log)") if r[1] not in ("id", "session_uuid")]
        db.execute(f"INSERT INTO session_log ({','.join(columns)},session_uuid) SELECT "
                   + ",".join("?" if c == "jsonl_path" else c for c in columns)
                   + ",? FROM session_log WHERE platform='claude'", (str(child.parent.parent) + ".jsonl", SID_A))
    before = _rows(m)
    _collect(m)
    assert len(before) == 2 and _rows(m) == before
