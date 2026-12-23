"""An archived result is judged after its whole session was read, not after a day.

The end of one transcript misses a subagent's own file, a result a long session has
pushed out of the last 16 MB, and every row older than the proof table.
"""
import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/token-optimizer/scripts"))
import archive_verify
from test_savings_evidence_labels import m, SID  # noqa: F401

TOOL = "mcp__demo__dump"
SHORT = "p" * 300
FULL = "x" * 8000


def _when(days):
    return datetime.now() - timedelta(days=days)


def _row(m, ident, transcript, days=3, session=SID, verdict=None):
    """One booked archive saving with an open proof."""
    stamp = _when(days).isoformat()
    with sqlite3.connect(m.TRENDS_DB) as db:
        db.execute(archive_verify._SCHEMA)
        event = db.execute(
            "INSERT INTO savings_events(timestamp,event_type,session_id,session_uuid,tokens_saved,cost_saved_usd,detail) "
            "VALUES (?,'tool_archive',?,?,2000,0.01,?)",
            (stamp, session, session, f"replaced {TOOL} (8,000 chars -> 300 chars)")).lastrowid
        if ident:
            db.execute("INSERT INTO archive_verifications VALUES (?,?,?,?,8000,300,?,?,?,NULL)",
                       (ident, session, event, TOOL, str(transcript), stamp, verdict))
    return event


def _lines(ident, content, days=3, seconds=1):
    stamp = (_when(days) + timedelta(seconds=seconds)).astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return "".join(json.dumps(row) + "\n" for row in (
        {"type": "assistant", "timestamp": stamp, "message": {"content": [
            {"type": "tool_use", "id": ident, "name": TOOL, "input": {}}]}},
        {"type": "user", "timestamp": stamp, "message": {"content": [
            {"type": "tool_result", "tool_use_id": ident, "content": [{"type": "text", "text": content}]}]}}))


def _log(m, path, session=SID):
    with sqlite3.connect(m.TRENDS_DB) as db:
        db.execute("INSERT INTO session_log(jsonl_path,date,session_uuid) VALUES (?,?,?)",
                   (str(path), _when(3).date().isoformat(), session))


def _an_hour_later(m, db):
    from _measure import archive_proof
    archive_proof._searched.clear()
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='token_optimizer_meta'").fetchone():
        db.execute("DELETE FROM token_optimizer_meta WHERE key='archive_proof_pass'")
        db.commit()


def _in(m, name, call):
    """call() inside the outermost report, collect or worker of that name."""
    from _measure import report_work
    assert callable(getattr(m, name))

    def operation():
        return call()
    operation.__name__ = name
    return report_work.guarded(operation)()


def _search(m, **kw):
    from _measure import archive_proof
    with sqlite3.connect(m.TRENDS_DB) as db:
        _an_hour_later(m, db)
        archive_proof.search(db, **kw)
        return dict(db.execute("SELECT tool_use_id, verdict FROM archive_verifications"))


def _build(m):
    """The 30 days as a page build sees them, and every verdict that build itself has settled."""
    summary = _in(m, "generate_standalone_dashboard", lambda: m._get_savings_summary(days=30))
    with sqlite3.connect(m.TRENDS_DB) as db:
        return summary, dict(db.execute("SELECT tool_use_id, verdict FROM archive_verifications"))


def _counted(m):
    return _build(m)[0]["by_category"].get("tool_archive", {}).get("tokens_saved", 0)


def test_a_result_in_a_subagents_own_file_counts(m, tmp_path):
    main = tmp_path / "s.jsonl"
    main.write_text("{}\n")
    agent = tmp_path / "s" / "subagents" / "workflows" / "agent-a1.jsonl"
    agent.parent.mkdir(parents=True)
    agent.write_text(_lines("toolu_a", SHORT))
    _row(m, "toolu_a", main)
    assert _counted(m) == 2000
    assert _search(m) == {"toolu_a": "pointer"}


def test_the_hook_notes_the_file_a_subagent_writes_to(tmp_path):
    import os
    import subprocess
    main = tmp_path / "s.jsonl"
    env = dict(os.environ, HOME=str(tmp_path / "home"), CLAUDE_CONFIG_DIR=str(tmp_path / "home/.claude"),
               TOKEN_OPTIMIZER_SNAPSHOT_DIR=str(tmp_path / "snap"), TOKEN_OPTIMIZER_RUNTIME="claude")
    payload = {"tool_name": TOOL, "session_id": SID, "tool_use_id": "toolu_a", "tool_input": {}, "agent_id": "a1",
               "tool_response": "payload\n" * 1024, "transcript_path": str(main)}
    script = Path(archive_verify.__file__).with_name("archive_result.py")
    subprocess.run([sys.executable, str(script)], input=json.dumps(payload), text=True, env=env, timeout=60, check=True)
    with sqlite3.connect(tmp_path / "snap" / "trends.db") as db:
        assert db.execute("SELECT transcript_path FROM archive_verifications").fetchone() == (
            str(tmp_path / "s" / "subagents" / "agent-a1.jsonl"),)


def test_a_result_before_the_last_16_megabytes_counts(m, tmp_path, monkeypatch):
    monkeypatch.setattr(archive_verify, "TAIL_BYTES", 4096)
    main = tmp_path / "s.jsonl"
    main.write_text(_lines("toolu_a", SHORT) + json.dumps({"pad": "y" * 9000}) + "\n{}\n")
    _row(m, "toolu_a", main)
    archive_verify.verify(m.TRENDS_DB, SID, worker=True)
    with sqlite3.connect(m.TRENDS_DB) as db:  # the tail does not hold it, and that decides nothing
        assert db.execute("SELECT verdict FROM archive_verifications").fetchone() == (None,)
    assert _counted(m) == 2000


def test_every_session_gets_its_turn(m, tmp_path):
    for i in range(12):
        path = tmp_path / f"s{i}.jsonl"
        path.write_text(_lines(f"toolu_{i}", SHORT))
        _row(m, f"toolu_{i}", path, session=f"{SID[:-2]}{i:02d}")
    assert set(_search(m).values()) == {"pointer"}


def test_a_result_that_arrived_in_full_never_counts(m, tmp_path):
    main = tmp_path / "s.jsonl"
    main.write_text(_lines("toolu_a", FULL))
    _row(m, "toolu_a", main)
    _row(m, None, main)
    _log(m, main)
    summary, verdicts = _build(m)
    assert set(verdicts.values()) == {"full", "absent"}
    assert "tool_archive" not in summary["by_category"]


def test_a_missing_transcript_stays_out_and_is_settled(m, tmp_path):
    _row(m, "toolu_a", tmp_path / "gone.jsonl")
    _row(m, None, None)
    summary, verdicts = _build(m)
    assert len(verdicts) == 2 and set(verdicts.values()) == {"gone"}
    assert "tool_archive" not in summary["by_category"] and summary["archive_open_sessions"] == 0


def test_a_row_the_old_day_limit_gave_up_on_is_looked_at_once_more(m, tmp_path):
    from _measure import archive_proof
    main = tmp_path / "s.jsonl"
    main.write_text(_lines("toolu_a", SHORT))
    _row(m, "toolu_a", main, verdict="unknown")
    _row(m, "toolu_b", main, verdict="unknown")
    assert _search(m) == {"toolu_a": "pointer", "toolu_b": "absent"}
    with sqlite3.connect(m.TRENDS_DB) as db:
        assert archive_proof._open(db) == {}


def test_a_young_row_waits_for_its_running_session(m, tmp_path):
    main = tmp_path / "s.jsonl"
    main.write_text("{}\n")
    _row(m, "toolu_a", main, days=.5)
    assert _search(m) == {"toolu_a": None}
    _an_hour_later(m, sqlite3.connect(m.TRENDS_DB))
    summary, verdicts = _build(m)
    assert verdicts == {"toolu_a": None} and summary["archive_open_sessions"] == 0


def test_rows_older_than_the_proof_table_need_the_same_proof(m, tmp_path):
    main = tmp_path / "s.jsonl"
    # Two bookings of one size, one short result: it proves one of them.
    main.write_text(_lines("toolu_a", SHORT, days=60) + _lines("toolu_other", "z" * 299, days=60))
    _log(m, main)
    first, second = _row(m, None, None, days=60), _row(m, None, None, days=60)
    assert _search(m) == {"toolu_a": "pointer", f"event:{second}": "absent"}
    with sqlite3.connect(m.TRENDS_DB) as db:
        m._ensure_counted_views(db)
        assert db.execute("SELECT id FROM counted_savings_events").fetchall() == [(first,)]
    assert _search(m) == {"toolu_a": "pointer", f"event:{second}": "absent"}


@pytest.mark.parametrize("seconds", [1, 40, 120])  # 40: the same minute, still too late
def test_an_older_row_needs_its_result_at_the_same_time(m, tmp_path, monkeypatch, seconds):
    fixed = datetime.now().replace(second=5)
    monkeypatch.setitem(globals(), "_when", lambda days: fixed - timedelta(days=days))
    main = tmp_path / "s.jsonl"
    main.write_text(_lines("toolu_a", SHORT, days=60, seconds=seconds))
    _log(m, main)
    _row(m, None, None, days=60)
    assert ("pointer" in _search(m).values()) is (seconds == 1)


def test_an_older_row_cannot_use_a_result_that_has_its_own_row(m, tmp_path):
    main = tmp_path / "s.jsonl"
    main.write_text(_lines("toolu_a", SHORT, days=60))
    _log(m, main)
    _row(m, "toolu_a", main, days=60, verdict="pointer")
    event = _row(m, None, None, days=60)
    assert _search(m) == {"toolu_a": "pointer", f"event:{event}": "absent"}


def test_one_read_per_file_and_one_build_never_reads_everything(m, tmp_path, monkeypatch):
    from _measure import archive_proof, savings_story, transcript_stream
    for i in range(3):
        path = tmp_path / f"s{i}.jsonl"
        path.write_text(_lines(f"toolu_{i}", SHORT, days=3 + i) + _lines(f"toolu_{i}b", SHORT, days=3 + i))
        for ident in (f"toolu_{i}", f"toolu_{i}b"):
            _row(m, ident, path, days=3 + i, session=f"{SID[:-1]}{i}")
    read, real = [], transcript_stream._raw_binary_lines
    monkeypatch.setattr(transcript_stream, "_raw_binary_lines", lambda f: read.append(Path(f.name).name) or real(f))
    monkeypatch.setattr(archive_proof.search, "__defaults__", (1, False))
    assert _search(m) == {"toolu_0": "pointer", "toolu_0b": "pointer", "toolu_1": None, "toolu_1b": None,
                          "toolu_2": None, "toolu_2b": None}
    assert read == ["s0.jsonl"]
    with sqlite3.connect(m.TRENDS_DB) as db:
        assert archive_proof.open_sessions(db) == 2
        assert archive_proof.open_sessions(db, _when(4.5).isoformat()) == 1
    action = m._action_savings_components({"session_effect": {"available": True}, "archive_open_sessions": 2}, {})
    assert action["costs_pending"] and not action["costs_counted"]
    assert savings_story.so_far(action) == (
        ", so far\n  i  Still checking older sessions (2 sessions left). This total can still go up or down.")
    monkeypatch.setattr(archive_proof.search, "__defaults__", (1, False))
    assert set(_search(m, everything=True).values()) == {"pointer"}
    assert sorted(read) == ["s0.jsonl", "s1.jsonl", "s2.jsonl"]


def test_open_rows_reach_the_page(m, tmp_path, monkeypatch):
    from _measure import archive_proof
    from test_savings_story_fold_basis import base, story
    _row(m, "toolu_a", tmp_path / "s.jsonl")
    monkeypatch.setattr(archive_proof, "search", lambda *a, **k: None)
    assert m._get_merged_savings(days=30)["archive_open_sessions"] == 1
    s = base()
    s["overall_headline"] = {"usd": 74.55, "since": "2025-11-01"}
    s["action_savings"].update(costs_pending=True, costs_pending_sessions=1, proofs_pending=True)
    html = story({"runtime": "claude", "savings": s})
    assert "Still checking older sessions (1 session left). These totals can still go up or down." in html


def test_never_in_a_hook_and_an_unreadable_file_stays_open(m, tmp_path, monkeypatch):
    from _measure import archive_proof
    main = tmp_path / "s.jsonl"
    main.write_text(_lines("toolu_a", SHORT))
    _row(m, "toolu_a", main)
    with monkeypatch.context() as hook:
        hook.setenv("TOKEN_OPTIMIZER_HOOK_STARTED_WALL", "1")
        assert _search(m) == {"toolu_a": None}
    with monkeypatch.context() as broken:
        def fail(*_args):
            raise PermissionError
        broken.setattr(archive_proof, "_search", fail)
        assert _search(m) == {"toolu_a": None}
    assert _search(m) == {"toolu_a": "pointer"}


def test_one_bad_row_or_file_does_not_hold_up_the_sessions_behind_it(m, tmp_path, monkeypatch):
    from _measure import archive_proof
    big, locked = tmp_path / "s.jsonl", tmp_path / "locked.jsonl"
    big.write_text(_lines("toolu_a", SHORT))
    locked.write_text("{}\n")
    _row(m, "toolu_a", big)
    _row(m, "toolu_l", locked, days=2, session="locked")
    broken = _row(m, None, None, days=2, session="broken")
    with sqlite3.connect(m.TRENDS_DB) as db:
        db.execute("UPDATE savings_events SET timestamp=? WHERE id=?",
                   (_when(2).date().isoformat() + "Tbroken", broken))  # sorts first
    real = archive_proof._search

    def read(files, *rows):
        if files == [locked]:
            raise PermissionError
        return real(files, *rows)
    monkeypatch.setattr(archive_proof, "_search", read)
    monkeypatch.setattr(archive_proof.search, "__defaults__", (1, False))
    assert _search(m) == {"toolu_a": "pointer", "toolu_l": None}


def test_one_build_searches_once_however_many_totals_it_asks_for(m, tmp_path, monkeypatch):
    from _measure import archive_proof
    for i in range(3):
        path = tmp_path / f"s{i}.jsonl"
        path.write_text(_lines(f"toolu_{i}", SHORT, days=3 + i))
        _row(m, f"toolu_{i}", path, days=3 + i, session=f"{SID[:-1]}{i}")
    read, real = [], archive_proof._search
    monkeypatch.setattr(archive_proof, "_search", lambda files, *rows: read.append(files[0].name) or real(files, *rows))
    monkeypatch.setattr(archive_proof.search, "__defaults__", (1, False))

    def build():
        return _in(m, "generate_standalone_dashboard", totals)

    def totals():
        with sqlite3.connect(m.TRENDS_DB) as db:
            m._update_counted_cumulative(db)
        pages = [m._get_merged_savings(days=30), m._get_merged_savings(days=7), m._get_merged_savings(days=30)]
        m._savings_since_install()
        return [page["archive_open_sessions"] for page in pages]
    assert build() == [2, 2, 2] and read == ["s0.jsonl"]
    clock, later = archive_proof.time.time, [archive_proof.LEFT_SECONDS + 1]
    monkeypatch.setattr(archive_proof.time, "time", lambda: clock() + later[0])
    assert build() == [2, 2, 2] and read == ["s0.jsonl"]  # a build that takes long
    archive_proof._searched.clear()  # the next process
    assert build() == [1, 1, 1] and read == ["s0.jsonl", "s1.jsonl"]
    later[0] += archive_proof.PASS_SECONDS + 1  # the same process, a server
    assert build() == [0, 0, 0] and len(read) == 3


def test_only_a_report_build_searches_in_full(m, tmp_path, monkeypatch):
    from _measure import archive_proof
    calls = []
    monkeypatch.setattr(archive_proof, "search", lambda conn, limit=archive_proof.PASS_BYTES, **kw: calls.append((limit, kw)))

    def totals():
        with sqlite3.connect(m.TRENDS_DB) as db:
            m._update_counted_cumulative(db)
        m._get_savings_summary(days=30)
    assert "collect_sessions" not in archive_proof.REPORTS
    for name in ("collect_sessions", "_get_merged_savings", "_live_savings_payload"):
        _in(m, name, totals)
    m._get_savings_summary(days=30)  # no report work at all: nothing would rest
    m._get_merged_savings(days=30)
    assert calls == []
    _in(m, archive_proof.WORKER, totals)
    assert {limit for limit, _kw in calls} == {archive_proof.SHORT_BYTES}
    calls.clear()
    for name in sorted(archive_proof.REPORTS):
        _in(m, name, totals)
    assert {limit for limit, _kw in calls} == {archive_proof.PASS_BYTES}


def test_the_collect_pass_searches_only_in_the_drain(m, monkeypatch):
    from _measure import archive_proof, transcript_backfill
    calls = []
    monkeypatch.setattr(archive_proof, "search", lambda conn, **kw: calls.append(kw))
    with sqlite3.connect(m.TRENDS_DB) as db:
        for drain in (None, "inline"):
            transcript_backfill.collect_pass(db, m, drain, {"counted_seconds": 1})
        assert calls == []
        transcript_backfill.collect_pass(db, m, "full", {})
    assert calls == [{"everything": True}]


def test_a_workers_short_pass_does_not_hold_up_the_next_report(m, tmp_path):
    from _measure import archive_proof
    for i in range(3):
        path = tmp_path / f"s{i}.jsonl"
        path.write_text(_lines(f"toolu_{i}", SHORT, days=3 + i))
        _row(m, f"toolu_{i}", path, days=3 + i, session=f"{SID[:-1]}{i}")
    left = []
    with sqlite3.connect(m.TRENDS_DB) as db:
        for limit in (1, 1, archive_proof.PASS_BYTES):
            archive_proof._searched.clear()  # each in a process of its own
            archive_proof.search(db, limit=limit)
            left.append(archive_proof.open_sessions(db))
    assert left == [2, 2, 0]


def test_with_nothing_left_the_next_pass_waits_an_hour(m, tmp_path, monkeypatch):
    from _measure import archive_proof
    clock, later = archive_proof.time.time, [0]
    monkeypatch.setattr(archive_proof.time, "time", lambda: clock() + later[0])
    path = tmp_path / "s.jsonl"
    path.write_text(_lines("toolu_a", SHORT))
    with sqlite3.connect(m.TRENDS_DB) as db:
        archive_proof.search(db)
        _row(m, "toolu_a", path)
        for seconds, left in ((archive_proof.LEFT_SECONDS + 1, 1), (archive_proof.PASS_SECONDS + 1, 0)):
            later[0] = seconds
            archive_proof._searched.clear()
            archive_proof.search(db)
            assert len(archive_proof._open(db)) == left


def test_the_full_pass_does_not_wait_for_the_last_one(m, tmp_path):
    from _measure import archive_proof
    path = tmp_path / "s.jsonl"
    path.write_text(_lines("toolu_a", SHORT))
    with sqlite3.connect(m.TRENDS_DB) as db:
        archive_proof.search(db)
        _row(m, "toolu_a", path)
        archive_proof.search(db)
        assert len(archive_proof._open(db)) == 1
        archive_proof.search(db, everything=True)
        assert archive_proof._open(db) == {}


def test_a_pass_stopped_half_way_leaves_the_rest_pending(m, tmp_path, monkeypatch):
    from _measure import archive_proof
    for i in range(3):
        path = tmp_path / f"s{i}.jsonl"
        path.write_text(_lines(f"toolu_{i}", SHORT, days=3 + i))
        _row(m, f"toolu_{i}", path, days=3 + i, session=f"{SID[:-1]}{i}")
    turns = iter((None, KeyboardInterrupt))

    def checkpoint():
        stop = next(turns, None)
        if stop:
            raise stop
    monkeypatch.setattr(archive_proof.report_work, "checkpoint", checkpoint)
    monkeypatch.setattr(archive_proof, "_search", lambda *_: ({}, []))
    with sqlite3.connect(m.TRENDS_DB) as db:
        with pytest.raises(KeyboardInterrupt):
            archive_proof.search(db)
        assert archive_proof.open_sessions(db) == 2
        assert archive_proof._read(db, archive_proof._PASS)["left"] is True  # so the next one comes in ten minutes


def test_a_row_that_turns_a_day_old_between_two_builds_hides_nothing(m, tmp_path, monkeypatch):
    from _measure import archive_proof
    _row(m, "toolu_a", tmp_path / "s.jsonl", days=0.9)
    with sqlite3.connect(m.TRENDS_DB) as db:
        assert archive_proof.open_sessions(db) == 0
        archive_proof.search(db)
        monkeypatch.setattr(archive_verify, "EXPIRE_SECONDS", archive_verify.EXPIRE_SECONDS // 2)  # half a day passes
        assert len(archive_proof._open(db)) == 1  # the next pass takes it
        assert archive_proof.open_sessions(db) == 0
    assert _search(m) == {"toolu_a": "gone"}


def test_a_file_unreadable_on_three_days_ends_uncounted(m, tmp_path, monkeypatch):
    from _measure import archive_proof
    for name in ("s", "t"):
        (tmp_path / f"{name}.jsonl").write_text(_lines(f"toolu_{name}", SHORT))
        _log(m, tmp_path / f"{name}.jsonl", session=name)
    _row(m, "toolu_s", tmp_path / "s.jsonl", session="s")
    old = _row(m, None, None, session="s")
    _row(m, "toolu_t", tmp_path / "t.jsonl", session="t")
    real, today = archive_proof._search, [0]
    monkeypatch.setattr(archive_proof, "_search", lambda files, *rows: open(tmp_path / "none" / "none"))

    class Day(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(days=today[0])
    monkeypatch.setattr(archive_proof, "datetime", Day)
    for day, tries in ((0, 1), (0, 1), (1, 2)):  # twice on one day is one try
        today[0] = day
        assert _search(m) == {"toolu_s": None, "toolu_t": None}
        with sqlite3.connect(m.TRENDS_DB) as db:
            assert {len(days) for days in archive_proof._read(db, archive_proof._FAILED).values()} == {tries}
            assert archive_proof.open_sessions(db) == 2
    today[0] = 2
    monkeypatch.setattr(archive_proof, "_search", lambda files, *rows: real(files, *rows) if files[0].name == "t.jsonl"
                        else open(tmp_path / "none" / "none"))
    assert _search(m) == {"toolu_s": "unreadable", f"event:{old}": "unreadable", "toolu_t": "pointer"}
    with sqlite3.connect(m.TRENDS_DB) as db:
        assert archive_proof.open_sessions(db) == 0 and archive_proof._read(db, archive_proof._FAILED) == {}
        m._ensure_counted_views(db)
        assert db.execute("SELECT COUNT(*) FROM counted_savings_events").fetchone() == (1,)


def test_a_line_is_looked_at_once_however_many_rows_are_open(m, tmp_path, monkeypatch):
    from _measure import archive_proof, transcript_stream
    path, looks = tmp_path / "s.jsonl", []

    class Line(bytes):
        def __contains__(self, part):
            looks.append(part)
            return bytes.__contains__(self, part)
    real = transcript_stream._raw_binary_lines
    monkeypatch.setattr(transcript_stream, "_raw_binary_lines", lambda handle: map(Line, real(handle)))
    path.write_text(_lines("toolu_x", "y" * 200, days=9) * 20 + _lines("toolu_7", SHORT))

    def count(rows):
        looks.clear()
        called = [(_when(3).isoformat(), f"toolu_{i}", 8000, 300, str(path), i) for i in range(rows)]
        older = [((_when(3) - timedelta(minutes=i)).isoformat(), i, f"{TOOL}{i}", 8000, 300, "", SID) for i in range(rows)]
        assert archive_proof._search([path], called, older)[0] == {"toolu_7": (300, False)}
        return len(looks)
    assert count(400) == count(8)


def test_an_old_check_does_not_hide_a_host_that_stopped_replacing(m, tmp_path):
    main = tmp_path / "s.jsonl"
    main.write_text(_lines("toolu_a", SHORT))
    _row(m, "toolu_a", main)
    with sqlite3.connect(m.TRENDS_DB) as db:
        now = datetime.now().isoformat()
        db.executemany("INSERT INTO archive_verifications VALUES (?,?,NULL,?,8000,300,NULL,?,'full',?)",
                       [(f"new{i}", SID, TOOL, now, now) for i in range(3)])
    assert _search(m)["toolu_a"] == "pointer"
    with sqlite3.connect(m.TRENDS_DB) as db:
        assert archive_verify.health(db)["status"] == "warning"


def _codex_log(m, monkeypatch, path, shown, last, session=SID):
    """A finished Codex log: results of these sizes at these days ago, and its last line."""
    from _measure import archive_void_codex

    def line(days, payload):
        return json.dumps({"timestamp": _when(days).astimezone(timezone.utc).isoformat(), "payload": payload}) + "\n"
    path.write_text("".join(line(days, {"type": "function_call_output", "output": "p" * size}) for days, size in shown)
                    + line(last, {"type": "token_count"}))
    known = getattr(_codex_log, "known", None) or {}
    known[session] = [path]
    monkeypatch.setattr(_codex_log, "known", known, raising=False)
    monkeypatch.setattr(archive_void_codex, "rollout_index", lambda: known)


def test_codex_rows_are_judged_one_by_one(m, tmp_path, monkeypatch):
    shown, full = _row(m, None, None, days=4), _row(m, None, None, days=3)
    called = _row(m, "toolu_c", None, days=3.5)
    end, silent = _row(m, None, None, days=2), _row(m, None, None, days=1.5)  # the log ends right after ``end``
    _codex_log(m, monkeypatch, tmp_path / "rollout.jsonl", [(4, 300), (3.5, 300), (3, 8000), (2, 300)], last=2)
    summary, verdicts = _build(m)
    assert called and verdicts == {f"event:{shown}": "pointer", f"event:{full}": "absent", "toolu_c": "pointer",
                                   f"event:{end}": "pointer", f"event:{silent}": "absent"}
    assert summary["by_category"]["tool_archive"]["tokens_saved"] == 6000


def test_a_codex_log_that_cannot_be_read_decides_nothing(m, tmp_path, monkeypatch):
    from _measure import archive_proof, archive_void_codex
    event = _row(m, None, None)
    path = tmp_path / "rollout.jsonl.zst"
    _codex_log(m, monkeypatch, path, [(3, 300)], last=2)  # not compressed at all: broken
    monkeypatch.setattr(archive_void_codex, "_unpacked", lambda _path: open(tmp_path / "none"))
    summary, verdicts = _build(m)
    assert verdicts == {} and summary["archive_open_sessions"] == 1
    with sqlite3.connect(m.TRENDS_DB) as db:
        assert len(archive_proof._read(db, archive_proof._FAILED)[SID]) == 1
    monkeypatch.setattr(archive_void_codex, "_unpacked", lambda path: open(path, "rb"))  # readable again
    assert _search(m) == {f"event:{event}": "pointer"}


def test_without_a_tool_to_unpack_a_codex_log_nothing_waits(m, tmp_path, monkeypatch):
    from _measure import archive_proof, archive_void_codex
    event = _row(m, None, None)
    _codex_log(m, monkeypatch, tmp_path / "rollout.jsonl.zst", [(3, 300)], last=2)
    for name in ("compression", "zstandard"):
        monkeypatch.setitem(sys.modules, name, None)
    monkeypatch.setattr(archive_void_codex.shutil, "which", lambda _name: None)
    summary, verdicts = _build(m)
    assert verdicts == {f"event:{event}": "unreadable"} and summary["archive_open_sessions"] == 0
    assert "tool_archive" not in summary["by_category"]
    with sqlite3.connect(m.TRENDS_DB) as db:
        assert archive_proof._read(db, archive_proof._FAILED) == {}


def test_codex_logs_use_up_a_pass_too(m, tmp_path, monkeypatch):
    for i in range(2):
        _row(m, f"toolu_{i}", None, days=3 + i, session=f"{SID[:-1]}{i}")
        _codex_log(m, monkeypatch, tmp_path / f"{i}.jsonl", [(3 + i, 300)], last=2, session=f"{SID[:-1]}{i}")
    assert _search(m, limit=1) == {"toolu_0": "pointer", "toolu_1": None}


FETCH = {"type": "tool_use", "id": "f", "name": "Bash", "input": {"command": "python3 measure.py expand toolu_a"}}
READ = {"type": "tool_use", "id": "r", "name": "Read", "input": {"file_path": "a.py"}}


@pytest.mark.parametrize("calls,feature,charged", [
    ([FETCH], "tool_archive", 50000), ([FETCH, READ], "tool_archive", 0),
    ([FETCH, dict(FETCH, id="g")], "tool_archive", 50000),
    ([READ], "refetch_denial", 50000), ([READ, dict(READ, id="s")], "refetch_denial", 0)])
def test_only_a_request_made_for_the_fetch_is_an_extra_one(m, tmp_path, calls, feature, charged):
    path, now = tmp_path / "s.jsonl", datetime.now()
    with sqlite3.connect(m.TRENDS_DB) as db:
        db.execute("INSERT INTO savings_events(timestamp,event_type,session_id,session_uuid,tokens_saved,detail) "
                   "VALUES (?,'expand_round_trip',?,?,0,?)",
                   (now.isoformat(), SID, SID, f"toolu_a ({feature}) round_trip_unknown"))
    _log(m, path)

    def request(seconds, ident, content):  # one line per call, as Claude Code writes them
        return "".join(json.dumps({
            "timestamp": (now + timedelta(seconds=seconds + i / 10)).isoformat(), "requestId": ident,
            "type": "assistant", "message": {"model": "claude-sonnet-4-6", "content": [block],
                                             "usage": {"cache_read_input_tokens": 50000}}}) + "\n"
            for i, block in enumerate(content))
    path.write_text(request(-5, "asks", calls) + request(5, "next", [{"type": "text", "text": "ok"}]))
    for _ in range(2):
        summary = m._get_savings_summary(days=1)
        assert (summary["expand_round_trip_tokens"], summary["round_trip_unknown"]) == (charged, 0)
