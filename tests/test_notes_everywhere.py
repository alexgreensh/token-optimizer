"""Our own notes cost money in every session whose savings are counted.

Delegated sessions (is_sidechain, started by another program) and subagent files
earned savings while the notes in them were free, and a deleted transcript took
its cost out of the total while its savings stayed. Synthetic sessions only.
"""
import json
import os
import shutil
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/token-optimizer/scripts"))
from _measure import session_effect as se  # noqa: E402
from test_session_effect import END, START, _assistant, _counted, _db, _inject, _line, _session, _write  # noqa: E402

NOTE = next(text for text in ("[Token Optimizer] " + "x" * n for n in range(500)) if se._tokens(text) == 100)


@pytest.fixture
def db(tmp_path):
    conn = _db(tmp_path)
    yield conn
    conn.close()


def _agent(main, name, lines):
    path = main.with_suffix("") / "subagents" / (name + ".jsonl")
    path.parent.mkdir(parents=True, exist_ok=True)
    return _write(path, lines)


def _notes(db, **kw):
    out = se.compute(db, START, END, **{"scan_budget_s": None, **kw})["overhead"]
    return out["injected_tokens"], out["reread_tokens"], out["pending_sessions"]


def test_a_delegated_session_pays_for_its_notes(tmp_path, db):
    main = _write(tmp_path / "job.jsonl", [_inject(NOTE), _assistant("a"), _assistant("b"), _assistant("c")])
    _session(db, "job", main, 900, 1000, side=1)
    assert _notes(db) == (100, 200, 0)


def test_a_delegated_session_without_dated_traffic_pays_when_it_saved(tmp_path, db):
    for name in ("counted", "logged"):
        _session(db, name, _write(tmp_path / (name + ".jsonl"), [_inject(NOTE), _assistant(name)]), 900, 0, side=1)
    _counted(db, "counted", 50, 50)
    db.execute("INSERT INTO savings_events VALUES ('2026-10-05T10:00:00','logged')")
    assert _notes(db) == (200, 0, 0)


@pytest.mark.parametrize("side", [0, 1])
@pytest.mark.parametrize("name", ["agent-1", "workflows/run/agent-1"])
def test_subagent_files_pay_for_their_notes(tmp_path, db, side, name):
    main = _write(tmp_path / "main.jsonl", [_inject(NOTE), _assistant("a"), _assistant("b")])
    _agent(main, name, [_inject(NOTE), _assistant("s1"), _assistant("s2"), _assistant("s3")])
    _session(db, "main", main, 900, 1000, side=side)
    assert _notes(db) == (200, 300, 0)


def test_a_note_in_a_subagent_counts_on_its_own_day(tmp_path, db):
    main = _write(tmp_path / "main.jsonl", [_assistant("a")])
    _agent(main, "agent-1", [_inject(NOTE, day="2026-09-30"), _assistant("s1", "2026-09-30"), _assistant("s2")])
    _session(db, "main", main, 900, 1000)
    assert _notes(db) == (0, 100, 0)


def test_the_request_a_fork_repeats_is_billed_once(tmp_path, db):
    # The real form: a fork starts with the parent's request that called it, then its own notes.
    called = _assistant("call")
    main = _write(tmp_path / "main.jsonl", [_inject(NOTE), _assistant("a"), called, _assistant("b")])
    for name in ("agent-1", "agent-2"):
        _agent(main, name, [called, _inject(NOTE), _assistant(name + "x"), _assistant(name + "y")])
    _session(db, "main", main, 900, 1000)
    assert _notes(db) == (300, 200 + 2 * 100, 0)


def test_a_repeat_after_a_note_would_be_billed_again(tmp_path, db):
    # The limit of the rule above. No fork does this today (33 of 33, December 2026); one that
    # does needs the parent's request ids, and bench/forks_check.py is what tells us.
    called = _assistant("call")
    main = _write(tmp_path / "main.jsonl", [_inject(NOTE), _assistant("a"), called])
    _agent(main, "agent-1", [_inject(NOTE), called, _assistant("x")])
    _session(db, "main", main, 900, 1000)
    assert _notes(db) == (200, 200, 0)


@pytest.mark.parametrize("second", ["main", "other"])
def test_a_file_named_by_two_rows_is_billed_once(tmp_path, db, second):
    main = _write(tmp_path / "main.jsonl", [_inject(NOTE), _assistant("a"), _assistant("b")])
    _session(db, "main", main, 900, 1000)
    _session(db, second, main, 900, 1000, side=1)
    assert _notes(db, scan_budget_s=-1.0) == (0, 0, 1)
    assert _notes(db) == (100, 100, 0)


def test_a_session_is_open_while_one_of_its_files_is_unread(tmp_path, db, monkeypatch):
    main = _write(tmp_path / "main.jsonl", [_inject(NOTE), _assistant("a")])
    agents = [_agent(main, "agent-%d" % n, [_inject(NOTE), _assistant("s%d" % n)]) for n in (1, 2)]
    job = _write(tmp_path / "job.jsonl", [_inject(NOTE), _assistant("j")])
    _session(db, "main", main, 900, 1000)
    _session(db, "job", job, 900, 1000, side=1)
    for age, path in enumerate([main, agents[0], agents[1], job]):  # the latest first
        os.utime(path, (1_790_000_000 - age, 1_790_000_000 - age))
    assert _notes(db, scan_budget_s=-1.0) == (0, 0, 2)
    size = main.stat().st_size + agents[0].stat().st_size
    build = type("Build", (), {"notes_read": 0})()
    monkeypatch.setattr(se, "_report_build", lambda: build)
    monkeypatch.setattr(se, "BUILD_BYTES", size)
    assert _notes(db) == (200, 0, 2)
    build.notes_read = 0
    assert _notes(db) == (400, 0, 0)


def test_fetch_backs_in_a_subagent_of_a_delegated_session_cost_money(tmp_path, db):
    main = _write(tmp_path / "job.jsonl", [_assistant("a")])
    fetch = _line({"type": "assistant", "requestId": "s1", "timestamp": "2026-10-05T10:00:00Z", "message": {
        "id": "ms1", "content": [{"type": "tool_use", "id": "t1", "name": "Bash",
                                  "input": {"command": "python3 measure.py expand abc"}}]}})
    _agent(main, "agent-1", [fetch, _assistant("s2"), _assistant("s3")])
    _session(db, "job", main, 900, 1000, side=1)
    out = se.compute(db, START, END, scan_budget_s=None)["overhead"]
    assert out["expand_tokens"] > 0 and out["expand_reread_tokens"] == out["expand_tokens"]


def test_coverage_share_and_typical_session_stay_without_delegated_work(tmp_path, db):
    main = _write(tmp_path / "main.jsonl", [_inject(NOTE), _assistant("a"), _assistant("b")])
    _session(db, "main", main, 900, 1000)
    _counted(db, "main", 300, 300)

    def answer():
        out = se.compute(db, START, END, scan_budget_s=None, price=lambda models: 1.0)
        return {key: out[key] for key in ("coverage", "fleet", "per_session")}, out["overhead"]["injected_tokens"]
    before, notes = answer()
    assert before["fleet"]["token_share_net"] < before["fleet"]["token_share"]
    _session(db, "job", _write(tmp_path / "job.jsonl", [_inject(NOTE), _assistant("j")]), 900, 1000, side=1)
    _agent(main, "agent-1", [_inject(NOTE), _assistant("s1"), _assistant("s2")])
    assert (answer(), notes) == ((before, 300), 100)


@pytest.fixture
def deleted(tmp_path, db):
    """A scanned session with a subagent file; the caller takes the files away."""
    main = _write(tmp_path / "main.jsonl", [_inject(NOTE), _assistant("a"), _assistant("b")])
    _agent(main, "agent-1", [_inject(NOTE), _assistant("s1"), _assistant("s2")])
    _session(db, "main", main, 900, 1000)
    assert _notes(db) == (200, 200, 0)
    return main


def _delete(main):
    main.unlink()
    shutil.rmtree(main.with_suffix(""))


def test_a_deleted_transcript_keeps_its_cost(deleted, db):
    billed = db.execute("SELECT days_json FROM to_session_evidence ORDER BY jsonl_path").fetchall()
    _delete(deleted)
    assert _notes(db) == (200, 200, 0)
    assert db.execute("SELECT days_json FROM to_session_evidence ORDER BY jsonl_path").fetchall() == billed


@pytest.mark.parametrize("counts,fetch", [([100, 300], 0), ([100, 300, 40, 80], 1)])
@pytest.mark.parametrize("version", [4, 5])
def test_a_scan_in_an_older_format_costs_the_average_rates(deleted, db, version, counts, fetch):
    _counted(db, "main", 1000, 1000, usd=0.02)  # 10 dollars per million tokens, first read and again
    _delete(deleted)
    db.execute("UPDATE to_session_evidence SET scanner_version=?, days_json=?",
               (version, json.dumps({"2026-10-05": counts, "2026-09-01": [9, 9]})))
    out = se.compute(db, START, END, scan_budget_s=None)["overhead"]
    assert (out["injected_tokens"], out["reread_tokens"], out["pending_sessions"]) == (200, 600, 0)
    assert out["usd"] == pytest.approx(800 * 10 / 1e6)
    assert out["expand_usd"] == pytest.approx(fetch * 240 * 10 / 1e6)


def test_an_older_scan_of_a_file_that_is_there_is_not_used(deleted, db):
    db.execute("UPDATE to_session_evidence SET scanner_version=4, days_json=?", (json.dumps({"2026-10-05": [7, 7]}),))
    assert _notes(db, scan_budget_s=-1.0) == (0, 0, 1)
    assert _notes(db) == (200, 200, 0)


def test_a_deleted_transcript_without_a_scan_is_unknown_not_pending(deleted, db):
    _delete(deleted)
    db.execute("DELETE FROM to_session_evidence")
    out = se.compute(db, START, END, scan_budget_s=None)
    assert (out["overhead"]["injected_tokens"], out["overhead"]["pending_sessions"]) == (0, 0)
    assert out["coverage"]["unknown_sessions"] == 1


def _no_stat(monkeypatch, path, error):
    real = os.stat

    def stat(name, *args, **kw):
        if str(name) == str(path):
            raise error
        return real(name, *args, **kw)
    monkeypatch.setattr(se.os, "stat", stat)


@pytest.mark.parametrize("error,still_open", [(OSError(5, "drive gone"), 1), (PermissionError(13, "not yours"), 0)])
def test_a_transcript_without_an_answer_keeps_its_cost(deleted, db, monkeypatch, error, still_open):
    _no_stat(monkeypatch, deleted, error)
    assert _notes(db) == (200, 200, still_open)
    db.execute("DELETE FROM to_session_evidence")
    assert _notes(db) == (100, 100, still_open)  # the subagent file is there


@pytest.mark.parametrize("days,still_open", [(2.9, 1), (3.1, 0)])
@pytest.mark.parametrize("stored", [True, False])
def test_a_transcript_that_does_not_open_waits_three_days(deleted, db, monkeypatch, days, still_open, stored):
    with deleted.open("a") as handle:
        handle.write(_assistant("c") + "\n")
    os.utime(deleted, (time.time() - days * 86400,) * 2)
    if not stored:
        db.execute("DELETE FROM to_session_evidence")
    scan = se.scan_transcript
    monkeypatch.setattr(se, "scan_transcript", lambda path: None if path == str(deleted) else scan(path))
    assert _notes(db) == ((200, 200, still_open) if stored else (100, 100, still_open))
    monkeypatch.undo()
    assert _notes(db) == (200, 300, 0)
