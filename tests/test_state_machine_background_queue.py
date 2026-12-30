import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/token-optimizer/scripts"))

import hook_bg_queue as queue


def test_malformed_payload_does_not_block_following_savings_job(tmp_path):
    with patch.object(queue, "_consent_allows", return_value=True):
        queue.publish_job(
            tmp_path, "savings_event", ["invalid payload"], event_id="bad", spawn_worker=False
        )
        queue.publish_job(
            tmp_path, "savings_event", {"tokens_saved": 10}, event_id="good", spawn_worker=False
        )
        assert queue.drain_queue(tmp_path) == 1

    directory = tmp_path / "session-store" / ".bg-queue"
    assert (directory / "bad.failed").exists()
    assert not list(directory.glob("*.pending"))
    with sqlite3.connect(tmp_path / "trends.db") as conn:
        assert conn.execute("SELECT id FROM bg_job_receipts").fetchall() == [("good",)]
        assert conn.execute("SELECT tokens_saved FROM savings_events").fetchall() == [(10,)]


def test_receipt_database_busy_during_setup_keeps_job_for_retry(tmp_path):
    queue.publish_job(
        tmp_path, "savings_event", {"tokens_saved": 10}, event_id="retry", spawn_worker=False
    )
    db = tmp_path / "trends.db"
    conn = sqlite3.connect(db)
    try:
        conn.execute("BEGIN EXCLUSIVE")
        with patch.object(queue, "_consent_allows", return_value=True):
            assert queue.drain_queue(tmp_path) == 0
    finally:
        conn.close()

    with patch.object(queue, "_consent_allows", return_value=True):
        assert queue.drain_queue(tmp_path) == 1
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT id FROM bg_job_receipts").fetchall() == [("retry",)]
        assert conn.execute("SELECT tokens_saved FROM savings_events").fetchall() == [(10,)]


# --- A job that cannot finish --------------------------------------------- #

@pytest.fixture
def jobs(tmp_path, monkeypatch):
    """Put named jobs in the queue; each kind behaves as its name says."""
    qdir = queue._queue_dir(tmp_path)
    qdir.mkdir(parents=True)
    ran, tries, spawned = [], [], []

    def apply(_snapshot, record, **_hooks):
        tries.append(record["id"])
        if record["kind"] == "raises":
            raise RuntimeError("boom")
        if record["kind"] == "busy":
            return False
        ran.append(record["id"])
        return True

    def put(name, kind, age=0.0):
        (qdir / f"{name}.pending").write_text(json.dumps(
            {"id": name, "kind": kind, "ts": time.time() - age, "seq": 0, "payload": {}}), encoding="utf-8")

    monkeypatch.setattr(queue, "_apply_job", apply)
    monkeypatch.setattr(queue, "ensure_worker", lambda _snapshot: spawned.append(1))
    put.qdir, put.ran, put.tries, put.spawned = qdir, ran, tries, spawned
    return put


def test_a_job_that_raises_does_not_hold_up_the_rest(tmp_path, jobs):
    jobs("first", "raises", age=60)
    jobs("second", "fine")
    assert queue.drain_queue(tmp_path) == 1
    assert jobs.ran == ["second"]
    assert (jobs.qdir / "first.pending").exists()  # it may pass next time


def test_a_job_still_raising_after_a_day_is_set_aside_with_its_reason(tmp_path, jobs):
    jobs("first", "raises", age=queue.STUCK_JOB_AGE_S + 60)
    queue.drain_queue(tmp_path)
    assert (jobs.qdir / "first.failed").exists()
    assert (jobs.qdir / "first.failed.err").read_text(encoding="utf-8") == "RuntimeError: boom"


@pytest.mark.parametrize("kind", ["raises", "busy"])
def test_a_worker_gives_up_on_a_stuck_job_without_spinning_or_respawning(tmp_path, jobs, monkeypatch, kind):
    monkeypatch.setattr(queue.time, "sleep", lambda _seconds: None)
    jobs("stuck", kind)
    queue._run_worker(tmp_path)
    assert len(jobs.tries) == queue.WORKER_IDLE_PASSES
    assert not jobs.spawned
    assert not queue._lease_path(tmp_path).exists()


def test_a_lease_whose_owner_is_still_writing_its_pid_is_respected(tmp_path):
    lease = queue._lease_path(tmp_path)
    lease.parent.mkdir(parents=True)
    lease.touch()
    assert not queue._claim_worker_lease(tmp_path)
    old = time.time() - 60
    os.utime(lease, (old, old))
    assert queue._claim_worker_lease(tmp_path)
    queue._release_worker_lease(tmp_path)


def test_a_long_pass_does_not_let_a_second_worker_in(tmp_path):
    assert queue._claim_worker_lease(tmp_path)
    lease = queue._lease_path(tmp_path)
    old = time.time() - 60  # one pass took a minute
    os.utime(lease, (old, old))
    claim = ("import sys; from pathlib import Path; sys.path.insert(0, sys.argv[1]); import hook_bg_queue as q; "
             "print(q._claim_worker_lease(Path(sys.argv[2])))")
    args = [sys.executable, "-c", claim, str(Path(queue.__file__).parent), str(tmp_path)]
    assert subprocess.run(args, capture_output=True, text=True).stdout.strip() == "False"
    queue._release_worker_lease(tmp_path)
    assert subprocess.run(args, capture_output=True, text=True).stdout.strip() == "True"
    assert subprocess.run(args, capture_output=True, text=True).stdout.strip() == "True", "its owner is gone"


def test_a_claim_that_fails_to_write_its_lease_gives_the_lock_back(tmp_path, monkeypatch):
    def full(_path):
        raise OSError("disk full")
    with monkeypatch.context() as broken:
        broken.setattr(queue, "_claim_lease_file", full)
        with pytest.raises(OSError):
            queue._claim_worker_lease(tmp_path)
    assert queue._claim_worker_lease(tmp_path)
    queue._release_worker_lease(tmp_path)


def test_a_job_published_in_the_last_idle_pass_still_runs(tmp_path, jobs, monkeypatch):
    naps = []
    monkeypatch.setattr(queue.time, "sleep", naps.append)
    jobs("stuck", "raises", age=60)
    drain = queue.drain_queue

    def publish_after_last_pass(*args, **kwargs):
        done = drain(*args, **kwargs)
        if len(naps) == queue.WORKER_IDLE_PASSES - 1 and "late" not in jobs.ran:
            jobs("late", "fine")
        return done

    monkeypatch.setattr(queue, "drain_queue", publish_after_last_pass)
    queue._run_worker(tmp_path)
    assert jobs.ran == ["late"]


def test_an_unexpected_error_leaves_a_note_and_never_follows_a_link(tmp_path, jobs):
    jobs("first", "raises")
    queue.drain_queue(tmp_path)
    note = jobs.qdir / ".last-error"
    assert note.read_text(encoding="utf-8") == "first raises: RuntimeError: boom"
    if hasattr(os, "O_NOFOLLOW"):
        mine = tmp_path / "mine"
        mine.write_text("keep", encoding="utf-8")
        note.unlink()
        note.symlink_to(mine)
        queue.drain_queue(tmp_path)
        assert mine.read_text(encoding="utf-8") == "keep"


def test_reclaiming_a_stale_lease_puts_back_one_that_replaced_it(tmp_path):
    lease = tmp_path / "lease"
    lease.write_text("222 2.0\n", encoding="utf-8")
    queue._remove_stale_lease(lease, "111 1.0")
    assert lease.read_text(encoding="utf-8") == "222 2.0\n"
    queue._remove_stale_lease(lease, "222 2.0")
    assert not list(tmp_path.iterdir())


def test_month_old_failures_and_receipts_go_but_not_while_a_job_waits(tmp_path, jobs):
    old = time.time() - queue.FINISHED_KEEP_S - 60
    for name in ("a.failed", "a.failed.err", "new.failed"):
        (jobs.qdir / name).touch()
        if name != "new.failed":
            os.utime(jobs.qdir / name, (old, old))
    conn = queue._open_receipt_db(tmp_path / "trends.db")
    with conn:
        conn.executemany("INSERT INTO bg_job_receipts VALUES (?, 'savings_event', ?)", [("old", old), ("new", time.time())])
    jobs("waiting", "busy")
    queue.drain_queue(tmp_path)
    assert (jobs.qdir / "a.failed").exists()
    (jobs.qdir / "waiting.pending").unlink()
    queue.drain_queue(tmp_path)
    assert sorted(p.name for p in jobs.qdir.iterdir()) == [".swept", "new.failed"]
    assert [row[0] for row in conn.execute("SELECT id FROM bg_job_receipts")] == ["new"]
    conn.close()


def test_the_structure_log_keeps_two_files_at_most(tmp_path, monkeypatch):
    from _measure import structure_funnel
    monkeypatch.setattr(structure_funnel, "LOG_MAX_BYTES", 50)
    for number in range(9):
        structure_funnel.append(tmp_path, {"number": number, "pad": "x" * 40})
    logs = sorted((tmp_path / "diagnostics").iterdir())
    assert [log.name for log in logs] == ["structure_funnel.jsonl", "structure_funnel.jsonl.1"]
    assert json.loads(logs[0].read_text(encoding="utf-8"))["number"] == 8
