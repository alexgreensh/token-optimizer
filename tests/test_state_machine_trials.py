import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
import time

import pytest


def test_promotion_cannot_write_while_tripwire_lease_is_busy(tmp_path, monkeypatch):
    scripts = Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    monkeypatch.setenv("HOME", str(tmp_path))
    from _measure import trends

    @contextmanager
    def busy():
        yield False

    writes = []
    facade = SimpleNamespace(
        _tripwire_lock=busy,
        _read_tripwire_sidecar=lambda: {"demoted": [["python", "64-256KB"]]},
        _write_tripwire_sidecar=lambda *args, **kwargs: writes.append((args, kwargs)),
        time=time,
        sys=sys,
    )
    monkeypatch.setattr(trends._compat, "facade", lambda: facade)
    assert trends.cohorts_promote(["python:64-256KB"]) == 0
    assert writes == []


def test_a_killed_trial_can_be_scored_or_run_again_but_never_counts_as_clean(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"))
    import holdout
    monkeypatch.setattr(holdout, "trial_path", lambda: tmp_path / "trials.db")
    details = dict(project="p", family="f", model="m", effort="high", context="200k", feature="bash")

    def row(job):
        with holdout.closing(holdout._connect(holdout.trial_path())) as db:
            return dict(db.execute("SELECT * FROM jobs WHERE job=?", (job,)).fetchone())

    scored, rerun = (holdout.start_job(name, **details) for name in ("scored", "rerun"))
    # The runner is this process, so it is alive and both jobs are left alone.
    with pytest.raises(ValueError, match="running"):
        holdout.finish_job("scored", "abandoned")
    with pytest.raises(ValueError, match="already running"):
        holdout.start_job("rerun", **details)

    monkeypatch.setattr("hook_bg_queue._pid_alive", lambda _pid: False)
    holdout.finish_job("scored", "abandoned")
    assert (row(scored)["running"], row(scored)["status"], row(scored)["partial"]) == (0, "abandoned", 1)

    assert holdout.start_job("rerun", **details) == rerun
    holdout.end_run(rerun, 5)
    assert (row(rerun)["running"], row(rerun)["partial"]) == (0, 1)
    assert row(rerun)["owner"] is None


def test_the_owner_of_a_trial_lives_and_goes_with_its_run(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"))
    import holdout
    db_path = tmp_path / "trials.db"
    monkeypatch.setattr(holdout, "trial_path", lambda: db_path)
    with holdout.closing(holdout.sqlite3.connect(db_path)) as db, db:  # as 5.13.90 made it
        db.executescript(holdout._TRIAL_SCHEMA.replace(", owner INTEGER", ""))
    details = dict(project="p", family="f", model="m", effort="high", context="200k", feature="bash")

    def owner():
        with holdout.closing(holdout._connect(db_path)) as db:
            return db.execute("SELECT running, owner FROM jobs").fetchone()[:]

    for _run in range(2):
        job = holdout.start_job("one", **details)
        assert owner() == (1, holdout.os.getpid())
        holdout.end_run(job, 5)
        assert owner() == (0, None)


def test_a_trial_that_ends_normally_stays_clean(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"))
    import holdout
    monkeypatch.setattr(holdout, "trial_path", lambda: tmp_path / "trials.db")
    details = dict(project="p", family="f", model="m", effort="high", context="200k", feature="bash")
    for _run in range(2):
        job = holdout.start_job("retried", **details)
        holdout.end_run(job, 5)
    with holdout.closing(holdout._connect(holdout.trial_path())) as db:
        assert db.execute("SELECT partial, elapsed_ms FROM jobs").fetchone()[:] == (0, 10)
