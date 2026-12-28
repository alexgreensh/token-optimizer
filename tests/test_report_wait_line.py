"""Someone who waits for a long report at a terminal sees one line saying that it is working."""
import io
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/token-optimizer/scripts"))
from _measure import report_work  # noqa: E402


class Screen(io.StringIO):
    def __init__(self, tty):
        super().__init__()
        self.tty = tty

    def isatty(self):
        return self.tty


def _run(monkeypatch, *, tty=True, argv=("savings",), waited=6.0):
    screen = Screen(tty)
    monkeypatch.setattr(sys, "stderr", screen)
    monkeypatch.setattr(sys, "argv", ["measure.py", *argv])
    monkeypatch.setattr(report_work.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(report_work, "_give_way", lambda: True)
    work = report_work.Pass(object())
    work.started -= waited
    token = report_work._active.set(work)
    try:
        for _ in range(3):
            work.deadline = 0
            report_work.checkpoint()
    finally:
        report_work._active.reset(token)
    return screen.getvalue()


def test_a_long_wait_gets_one_line_and_another_when_the_rests_begin(monkeypatch):
    first, second = _run(monkeypatch).splitlines()
    assert "Reading your history" in first and "few minutes, longest the first time after an update." in first and "rest" not in first
    assert "Still reading" in second and "rests in between" in second


@pytest.mark.parametrize("quiet", [{"tty": False}, {"argv": ("dashboard", "--quiet")}, {"waited": 0.0}])
def test_no_line_without_a_terminal_when_quiet_or_when_fast(monkeypatch, quiet):
    assert _run(monkeypatch, **quiet) == ""


class Clock:
    """Counted CPU seconds, and everything the report does about them."""
    def __init__(self, monkeypatch, argv, tty, spent):
        self.cpu, self.did = spent, []
        monkeypatch.setattr(sys, "stderr", Screen(tty))
        monkeypatch.setattr(sys, "argv", ["measure.py", *argv])
        monkeypatch.setattr(report_work.time, "process_time", lambda: self.cpu)
        monkeypatch.setattr(report_work.time, "sleep", lambda seconds: self.did.append(("rest", self.cpu)))
        monkeypatch.setattr(report_work, "_give_way", lambda: self.did.append(("give way", self.cpu)))
        monkeypatch.setattr(report_work, "explicit_hook", lambda: False)


def _report(monkeypatch, tmp_path, seconds, *, argv=("savings",), tty=True, spent=0.0, times=1):
    clock = Clock(monkeypatch, argv, tty, spent)

    def _history(_facade):
        for _ in range(int(seconds * 10)):
            clock.cpu = round(clock.cpu + 0.1, 1)
            report_work.checkpoint()

    facade = type("Facade", (), {"SNAPSHOT_DIR": tmp_path})()
    for _ in range(times):
        report_work.guarded(_history)(facade)
    return clock.did


def test_someone_at_a_terminal_waits_without_rests_for_ten_minutes_only(monkeypatch, tmp_path):
    assert _report(monkeypatch, tmp_path, 599.9) == [("give way", 0.0)]
    did = _report(monkeypatch, tmp_path, 602)
    assert did[:2] == [("give way", 0.0), ("rest", 600.0)]
    assert [what for what, _ in did].count("give way") == 1
    assert len(did) >= 5 and all(b - a < 0.6 for (_, a), (_, b) in zip(did[1:], did[2:]))


def test_several_reports_in_one_command_share_the_ten_minutes(monkeypatch, tmp_path):
    did = _report(monkeypatch, tmp_path, 400, times=3)
    rests = [at for what, at in did if what == "rest"]
    assert rests[0] == 600.0
    assert ("give way", 800.0) in did and any(800.0 <= at <= 800.5 for at in rests)  # the third one rests at once


@pytest.mark.parametrize("nobody", [{"tty": False}, {"argv": ("dashboard", "--quiet")}, {"spent": 600.0}])
def test_a_run_nobody_waits_for_rests_from_the_start(monkeypatch, tmp_path, nobody):
    start = nobody.get("spent", 0.0)
    did = _report(monkeypatch, tmp_path, 1, **nobody)
    assert did[0] == ("give way", start) and did[1][0] == "rest" and did[1][1] <= start + 0.5


def test_the_line_still_comes_after_five_seconds_of_waiting(monkeypatch):
    screen = Screen(True)
    monkeypatch.setattr(sys, "stderr", screen)
    monkeypatch.setattr(sys, "argv", ["measure.py", "savings"])
    monkeypatch.setattr(report_work.time, "process_time", lambda: 6.0)
    work = report_work.Pass(object())
    work.started -= 6
    token = report_work._active.set(work)
    try:
        report_work.checkpoint()
    finally:
        report_work._active.reset(token)
    assert "Reading your history" in screen.getvalue() and "rest" not in screen.getvalue() and work.brisk
