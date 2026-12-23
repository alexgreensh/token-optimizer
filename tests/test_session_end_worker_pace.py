"""The worker after a session has 20 seconds in all. It has to work in them, not rest (5.13.89)."""
import contextlib
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/token-optimizer/scripts"))
from _measure import report_work  # noqa: E402

WORKER = "_run_session_end_flush_worker"


@pytest.fixture
def run(monkeypatch):
    """Runs 100 files of 0.3 CPU seconds under one report. Returns when it rested and its priority calls."""
    def go(name, argv, files=100):
        cpu, rests, priority = [0.0], [], []
        monkeypatch.setattr(sys, "argv", ["measure.py", *argv])
        monkeypatch.setattr(report_work.time, "process_time", lambda: cpu[0])
        monkeypatch.setattr(report_work.time, "sleep", lambda _seconds: rests.append(round(cpu[0], 1)))
        monkeypatch.setattr(report_work, "_give_way", lambda: priority.append("give way"))
        monkeypatch.setattr(report_work, "_background", lambda: priority.append("slow cores"))
        monkeypatch.setattr(report_work, "explicit_hook", lambda: False)
        monkeypatch.setattr(report_work, "report_lock", lambda _m, _name: contextlib.nullcontext(True))
        monkeypatch.setattr(report_work.Pass, "connect", lambda _self: None)
        monkeypatch.setattr(report_work._compat, "facade", lambda: object())

        def operation():
            for _ in range(files):
                report_work.checkpoint()
                cpu[0] += 0.3
        operation.__name__ = name
        report_work.guarded(operation)()
        return rests, priority
    return go


def test_the_worker_does_not_rest_inside_its_20_seconds(run):
    rests, priority = run(WORKER, ("session-end-flush-worker",), files=66)
    assert rests == [] and priority == ["give way"]


def test_a_worker_without_a_time_limit_rests_after_them(run):
    rests, _ = run(WORKER, ("session-end-flush-worker",))
    assert rests and min(rests) >= report_work.WORKER_CPU_SECONDS


def test_other_quiet_work_still_rests_and_stays_on_the_slow_cores(run):
    rests, priority = run("_quiet_report", ("dashboard", "--quiet"))
    assert len(rests) > 30 and rests[0] < 1 and priority == ["slow cores"]


@pytest.mark.skipif(not hasattr(report_work.os, "nice"), reason="no priorities here")
def test_giving_way_lowers_our_own_process_only(monkeypatch):
    asked = []
    monkeypatch.setattr(report_work.os, "nice", lambda step: asked.append(step) or 5)
    monkeypatch.setattr(sys, "argv", ["measure.py", "session-end-flush-worker"])
    assert report_work._give_way() is True and asked == [0, 10]
    asked.clear()
    for argv in (["host.py"], ["measure.py", "dashboard", "--serve"]):
        monkeypatch.setattr(sys, "argv", argv)
        assert report_work._give_way() is False and asked == []
