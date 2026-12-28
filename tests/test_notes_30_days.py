"""After an update every transcript is read once more for Token Optimizer's own notes.

A page build used to stop after 20 seconds, oldest sessions first, so the 30-day
number stayed unfinished for days. Synthetic sessions only.
"""
import contextlib
import os
import sqlite3
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/token-optimizer/scripts"))
from _measure import archive_proof, booked_correction, report_work, selfheal_guard, session_effect as se  # noqa: E402
from test_savings_evidence_labels import m  # noqa: F401,E402
from test_session_effect import _assistant, _db, _inject, _line, _write  # noqa: E402

PAGE, WORKER = "generate_standalone_dashboard", archive_proof.WORKER
DAY = 24 * 3600


class Now(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 10, 31, 12)


@pytest.fixture
def history(tmp_path, monkeypatch):
    """Two sessions of the last 30 days and three older ones, in the store oldest first."""
    db = _db(tmp_path)
    for name, day in (("old1", "2026-07-01"), ("old2", "2026-07-02"), ("old3", "2026-07-03"),
                      ("new1", "2026-10-20"), ("new2", "2026-10-21")):
        path = _write(tmp_path / (name + ".jsonl"), [_inject("[Token Optimizer] hi", day=day), _assistant(name, day)])
        stamp = datetime.fromisoformat(day).timestamp()
        os.utime(path, (stamp, stamp))
        usage = '{"%s": {"opus": {"fresh_input": 0, "cache_create": 0, "cache_read": 100, "output": 0}}}' % day
        db.execute("INSERT INTO session_log VALUES (?,?,100,?,NULL,0)", (name, str(path), usage))
    db.commit()
    db.close()
    store = tmp_path / "trends.db"
    monkeypatch.setattr(se._compat, "facade", lambda: SimpleNamespace(
        detect_runtime=lambda: "claude", TRENDS_DB=store, datetime=Now, timedelta=timedelta,
        _init_trends_db=lambda: sqlite3.connect(store)))
    real, scan, read = se.compute, se.scan_transcript, []
    monkeypatch.setattr(se, "compute", lambda conn, start, end, scan_budget_s, **kw: real(
        conn, start, end, scan_budget_s=scan_budget_s))
    monkeypatch.setattr(se, "scan_transcript", lambda path: (read.append(Path(path).stem), scan(path))[1])
    return SimpleNamespace(read=read, store=store, size=(tmp_path / "old1.jsonl").stat().st_size, folder=tmp_path)


@contextlib.contextmanager
def build(name):
    token = report_work._active.set(SimpleNamespace(name=name, deadline=float("inf")))
    try:
        yield
    finally:
        report_work._active.reset(token)


def left(since=None):
    return se.summary(30, since=since)["overhead"]["pending_sessions"]


INSTALL = "2026-06-01"


@pytest.mark.parametrize("name", sorted(archive_proof.REPORTS))
def test_a_page_build_is_not_stopped_by_the_clock(history, monkeypatch, name):
    monkeypatch.setattr(se, "DEFAULT_SCAN_BUDGET_S", -1.0)
    with build(name):
        assert (left(), left(INSTALL)) == (0, 0)


@pytest.mark.parametrize("name", [WORKER, "_live_savings_payload", "_get_merged_savings", "collect_sessions", None])
def test_everything_else_keeps_the_short_time_limit(history, monkeypatch, name):
    monkeypatch.setattr(se, "DEFAULT_SCAN_BUDGET_S", -1.0)
    with build(name) if name else contextlib.nullcontext():
        assert left() == 2
    assert history.read == []


def test_the_last_30_days_come_first_and_the_rest_goes_to_the_older_ones(history, monkeypatch):
    monkeypatch.setattr(se, "BUILD_BYTES", 3 * history.size)
    with build(PAGE):
        assert (left(), left(INSTALL)) == (0, 2)
    assert history.read == ["new2", "new1", "old3"]
    with build(PAGE):  # the next build has a limit of its own
        assert (left(), left(INSTALL)) == (0, 0)
    assert history.read[3:] == ["old2", "old1"]


def test_the_last_30_days_come_first_whoever_asks_first(history, monkeypatch):
    monkeypatch.setattr(se, "BUILD_BYTES", 2 * history.size)
    with build(PAGE):
        assert left(INSTALL) == 3
        assert left() == 0
    assert history.read == ["new2", "new1"]


def test_a_stopped_build_keeps_every_finished_session(history, monkeypatch):
    scan = se.scan_transcript

    def stopped(path):
        if Path(path).stem == "old3":
            raise KeyboardInterrupt
        return scan(path)
    monkeypatch.setattr(se, "scan_transcript", stopped)
    with build(PAGE), pytest.raises(KeyboardInterrupt):
        left(INSTALL)
    with contextlib.closing(sqlite3.connect(history.store)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM to_session_evidence").fetchone()[0] == 2


def test_a_session_larger_than_the_whole_limit_is_read(history, monkeypatch):
    path = history.folder / "new1.jsonl"
    before = path.stat()
    with path.open("a") as handle:
        handle.write(_line({"type": "progress", "data": "x" * 50 * history.size}) + "\n")
    os.utime(path, (before.st_mtime, before.st_mtime))
    monkeypatch.setattr(se, "BUILD_BYTES", 2 * history.size)
    with build(PAGE):
        assert left() == 0


class Host:
    """What hand_over needs of the program, and how often it started a build."""
    def __init__(self, folder, answer=True):
        self.SNAPSHOT_DIR, self.answer, self.forced = folder, answer, []

    def _spawn_detached_dashboard_selfheal(self, force=None):
        self.forced.append(force)
        return self.answer


def test_a_worker_that_leaves_sessions_over_starts_the_background_build(tmp_path):
    host = Host(tmp_path)
    assert not selfheal_guard.hand_over(host, 0, now=0) and host.forced == []
    assert selfheal_guard.hand_over(host, 9, now=0)
    assert host.forced == [True]  # without force the page of a moment ago would do


def test_the_background_build_is_started_again_only_when_the_last_one_helped(tmp_path):
    host, start = Host(tmp_path), 1_000_000
    assert selfheal_guard.hand_over(host, 9, now=start)
    for at in range(start + 60, start + DAY, 3600):
        assert not selfheal_guard.hand_over(host, 9, now=at)
        assert not selfheal_guard.hand_over(host, 10, now=at)
    assert not selfheal_guard.hand_over(host, 4, now=start + 600)
    assert selfheal_guard.hand_over(host, 4, now=start + 1000)
    assert not selfheal_guard.hand_over(host, 4, now=start + 9000)
    assert selfheal_guard.hand_over(host, 4, now=start + 1000 + DAY)
    assert len(host.forced) == 3


def test_a_refused_start_is_not_remembered(tmp_path):
    assert not selfheal_guard.hand_over(Host(tmp_path, answer=None), 9, now=50)
    assert selfheal_guard.hand_over(Host(tmp_path), 9, now=60)


@pytest.mark.parametrize("notes,corrected,started", [(3, True, 1), (0, True, 0), (0, False, 1), (None, False, 0)])
def test_the_session_end_worker_hands_over_after_it_let_go_of_the_lock(m, monkeypatch, notes, corrected, started):  # noqa: F811
    free = []

    def spawn(**kw):
        with report_work.single_flight(m.SNAPSHOT_DIR) as held:
            free.append(held)
        return True
    monkeypatch.setattr(m, "collect_sessions", lambda **kw: 0)
    monkeypatch.setattr(m, "generate_standalone_dashboard", lambda **kw: monkeypatch.setattr(se, "_left_30_days", notes))
    monkeypatch.setattr(m, "_spawn_detached_dashboard_selfheal", spawn)
    m._init_trends_db().close()
    if corrected:
        assert booked_correction.run_once(m)["done"] is True  # the page does this
    m._run_session_end_flush_worker(["--trigger", "end"], budget_seconds=60)
    assert free == [True] * started
