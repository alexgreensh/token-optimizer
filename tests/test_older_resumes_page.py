"""The page build finds the resumes logged by 5.11.4 to 5.13.0, on every installation that updates.

Collecting gives its few files to the rows logged today, and the one-time catch-up was
already done, so an update charged the older notes and never found what they had saved.
Synthetic history only.
"""
import json
import os
import sqlite3
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_booked_correction import at, book, db, measure, session, sid  # noqa: F401 (measure is a fixture)
from test_booked_correction_page import PAGE, build
from _measure import archive_proof, lean_resume_receivers as lr, limit_units, report_work, run_memo, savings_story, selfheal_guard

OLDER = "lean resume vs --resume cold rewrite"
DAYS = 10


def resume(m, old, new, days=DAYS, detail=OLDER):
    """Session `old` ends, `new` goes on from its note, and the row is booked as those versions did."""
    path = session(m, old, days)
    path.write_text(path.read_text().replace("30000", "90000"))
    path = session(m, new, days - 0.01)
    note = {"type": "attachment", "timestamp": at(days - 0.01).isoformat(), "attachment": {
        "type": "hook_additional_context", "content": [
            "[Token Optimizer] Cold-resume-lean reconstruction (session %s, 2026-01-01): " % sid(old)[:8] + "context " * 50]}}
    path.write_text(json.dumps(note) + "\n" + path.read_text())
    then = at(days - 0.01, 200).timestamp()
    os.utime(path, (then, then))
    m._init_trends_db().close()
    return book(m, "resume_lean", old, days - 0.01, 7000000, 9.0, detail)


@pytest.fixture
def updated(measure):  # noqa: F811
    """Everything was collected and caught up long ago; the older rows were never searched for."""
    row = resume(measure, 1, 2)
    for n in range(11, 21):
        session(measure, n, DAYS)
    with db(measure) as conn:
        conn.execute("UPDATE savings_events SET event_type='set aside'")
    measure.collect_sessions(days=30, quiet=True)
    with db(measure) as conn:
        conn.execute("UPDATE savings_events SET event_type='resume_lean' WHERE event_type='set aside'")
        assert conn.execute("SELECT COUNT(*) FROM session_log").fetchone()[0] == 12
    measure.row = row
    return measure


def total(m, name=PAGE):
    with build(m, name):
        return m._get_merged_savings(days=30)


def resumes(summary):
    return (summary.get("resume_lean_verified") or {}).get("cost_saved_usd", 0)


def waiting(m, since=""):
    with db(m) as conn:
        return lr.open_sessions(conn, since)


def reads(monkeypatch):
    """The transcripts the search opens."""
    opened, real = [], open
    monkeypatch.setattr(lr, "open", lambda path, *a, **k: (opened.append(Path(path).stem), real(path, *a, **k))[1], raising=False)
    return opened


def test_one_page_build_books_them_together_with_what_their_notes_cost(updated):
    summary = total(updated)
    assert resumes(summary) > 0
    assert summary["session_effect"]["overhead"]["usd"] > 0
    assert summary["archive_open_sessions"] == 0
    assert savings_story.costs_pending(summary)["proofs_pending"] is False


def test_collecting_alone_leaves_them_to_the_page(updated):
    """Twelve files wait for a row logged today, and a collecting pass has eight."""
    book(updated, "resume_lean", 11, DAYS, 1000, 0.0, "lean resume")
    updated.collect_sessions(days=30, quiet=True)
    with db(updated) as conn:
        assert updated.row not in lr.resolved(conn)
    assert resumes(total(updated)) > 0


def test_until_then_the_total_is_not_shown_as_finished(updated, monkeypatch):
    assert waiting(updated) == 12
    with monkeypatch.context() as stopped:
        stopped.setattr(lr, "for_report", lambda *a: None)
        summary = total(updated)
    assert summary["archive_open_sessions"] == 12 and resumes(summary) == 0
    assert savings_story.costs_pending(summary)["costs_pending"] is True
    assert waiting(updated, at(DAYS - 2).replace(tzinfo=None).isoformat()) == 0  # a window without them is complete
    assert total(updated)["archive_open_sessions"] == waiting(updated) == 0


def test_a_stopped_build_goes_on_where_it_was(updated, monkeypatch):
    opened, real = reads(monkeypatch), lr._stat_matches

    def stop(*proof):
        if len(opened) == 5:
            raise KeyboardInterrupt
        return real(*proof)
    with monkeypatch.context() as stopped:
        stopped.setattr(lr, "_stat_matches", stop)
        with pytest.raises(KeyboardInterrupt):
            total(updated)
    assert waiting(updated) == 8
    first = set(opened[:4])
    del opened[:]
    assert resumes(total(updated)) > 0
    assert len(opened) == 8 and not first & set(opened)


def test_the_ledger_is_free_while_the_search_rests(updated, monkeypatch):
    real, tried = lr._search, []

    def checkpoint():
        other = sqlite3.connect(str(updated.TRENDS_DB), timeout=0)
        other.execute("BEGIN IMMEDIATE")
        other.rollback()
        other.close()
        tried.append(1)

    def search(*args, **kw):
        with monkeypatch.context() as patch:
            patch.setattr(report_work, "checkpoint", checkpoint)
            return real(*args, **kw)
    monkeypatch.setattr(lr, "_search", search)
    assert resumes(total(updated)) > 0 and len(tried) == 12


@pytest.mark.parametrize("name", [None, archive_proof.WORKER, "collect_sessions"])
def test_hooks_session_ends_and_collecting_never_search(updated, monkeypatch, name):
    monkeypatch.setattr(report_work, "building", lambda: name)
    monkeypatch.setattr(lr, "_search", lambda *a, **k: pytest.fail("searched"))
    with db(updated) as conn:
        limit_units.reconcile_pending(updated, conn)
    assert waiting(updated) == 12


def test_a_hook_never_searches_even_when_it_builds_a_report(updated, monkeypatch):
    monkeypatch.setenv("TOKEN_OPTIMIZER_HOOK_STARTED_WALL", "1")
    monkeypatch.setattr(lr, "_search", lambda *a, **k: pytest.fail("searched"))
    total(updated)


def test_a_file_that_grows_vanishes_or_cannot_be_read_keeps_nothing_open(updated, monkeypatch):
    files = {n: Path(updated.CLAUDE_DIR) / "projects" / "-w" / (sid(n) + ".jsonl") for n in (11, 12, 13)}
    files[11].unlink()
    real, opened = open, []

    def reading(path, *args, **kw):
        opened.append(str(path))
        if str(path) == str(files[12]):
            raise PermissionError(path)
        if str(path) == str(files[13]):
            with files[13].open("a") as more:
                more.write("{}\n")
        return real(path, *args, **kw)
    monkeypatch.setattr(lr, "open", reading, raising=False)
    summary = total(updated)
    assert str(files[12]) in opened and str(files[13]) in opened
    assert summary["archive_open_sessions"] == waiting(updated) == 0
    with files[13].open("a") as more:
        more.write("{}\n")
    monkeypatch.setattr(lr, "_search", lambda *a, **k: pytest.fail("searched again"))
    assert total(updated)["archive_open_sessions"] == waiting(updated) == 0


def test_the_background_build_is_started_for_them_and_then_no_more(updated, monkeypatch):
    counted = []
    monkeypatch.setattr(selfheal_guard, "hand_over", lambda facade, left: counted.append(left))
    monkeypatch.setattr(report_work, "after_release", lambda callback: callback())
    monkeypatch.setattr("_measure.session_effect.take_left", lambda: 0)
    monkeypatch.setattr(updated, "_open_trends_db_readonly", lambda timeout=1.0: db(updated))
    selfheal_guard.after_page(updated)
    total(updated)
    selfheal_guard.after_page(updated)
    assert counted[0] - counted[1] >= 12 and counted[1] == 0


def test_without_an_older_row_nothing_is_open_and_no_file_is_looked_at(updated, monkeypatch):
    with db(updated) as conn:
        conn.execute("UPDATE savings_events SET detail='lean resume'")
    for name in ("_search", "_session_rows", "_stat_matches"):
        monkeypatch.setattr(lr, name, lambda *a, **k: pytest.fail("looked at the transcripts"))
    with db(updated) as conn, build(updated, PAGE):
        assert lr.open_sessions(conn) == 0 and lr.for_report(updated, conn) is None


def test_a_person_who_waits_is_not_held_and_the_rest_stays_open(updated, monkeypatch):
    now = [0.0]

    def monotonic():
        now[0] += 1
        return now[0]
    monkeypatch.setattr(lr, "time", SimpleNamespace(monotonic=monotonic, time=lr.time.time))
    with db(updated) as conn, build(updated, PAGE):
        report_work.current().brisk = True
        lr.for_report(updated, conn)
        assert 0 < lr.open_sessions(conn) < 12
        report_work.current().brisk = False
        lr.for_report(updated, conn)
        assert lr.open_sessions(conn) == 0


def test_a_build_looks_again_only_after_a_day(updated, monkeypatch):
    total(updated)
    opened, now = reads(monkeypatch), lr.time.time()
    session(updated, 30, DAYS)
    with db(updated) as conn:
        conn.execute("INSERT INTO session_log (jsonl_path,date,session_uuid) VALUES (?,?,?)", (
            str(Path(updated.CLAUDE_DIR) / "projects" / "-w" / (sid(30) + ".jsonl")), str((at(DAYS) - timedelta(days=1)).date()), sid(30)))
    for later, expected in ((3600, []), (90000, [sid(30)])):
        with monkeypatch.context() as patch:
            patch.setattr(lr, "time", SimpleNamespace(monotonic=lr.time.monotonic, time=lambda: now + later))
            with db(updated) as conn, build(updated, PAGE):
                lr.for_report(updated, conn)
        assert opened == expected


def test_the_same_build_uses_what_it_has_just_found(updated):
    """The links were asked for a moment before the search, in the same report command."""
    run_memo.begin(["dashboard"])
    try:
        run_memo.for_a_minute("lean_links", "None", dict)
        assert resumes(total(updated)) > 0
    finally:
        run_memo.end()
