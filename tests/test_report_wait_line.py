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


def test_a_long_wait_at_a_terminal_gets_one_line(monkeypatch):
    shown = _run(monkeypatch)
    assert shown.count("\n") == 1 and "Reading your history" in shown and "few minutes" in shown


@pytest.mark.parametrize("quiet", [{"tty": False}, {"argv": ("dashboard", "--quiet")}, {"waited": 0.0}])
def test_no_line_without_a_terminal_when_quiet_or_when_fast(monkeypatch, quiet):
    assert _run(monkeypatch, **quiet) == ""
