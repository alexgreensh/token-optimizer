"""`measure.py dashboard` while another report is being built: it says so instead of ending without a word."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
sys.path[:0] = [str(SCRIPTS), str(REPO / "tests")]

import _hook_harness as hh  # noqa: E402
from _measure import report_work  # noqa: E402

BUSY = "Another report is being built right now"
# The real command, except that the browser stays closed.
RUN = """import sys, measure
from _measure import dashboard_publish
dashboard_publish.request_refresh = lambda facade, days, quiet=False: True
measure._open_dashboard = lambda fallback_filepath: print("OPENED", fallback_filepath)
sys.argv = ["measure.py", *sys.argv[1:]]
measure._dispatch_dashboard(sys.argv[1:])
"""


def _dashboard(tmp_path, *flags):
    env = {"HOME": str(tmp_path / "home"), "PATH": os.environ.get("PATH", ""), "PYTHONPATH": str(SCRIPTS),
           "TOKEN_OPTIMIZER_NO_PROC_SCAN": "1", "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.run([sys.executable, "-c", RUN, "dashboard", "--user", *flags], env=env, cwd=tmp_path,
                          capture_output=True, text=True, encoding="utf-8", timeout=120)


@pytest.fixture
def page(tmp_path):
    """Where the page goes, in a home that agreed to everything."""
    store = hh.consented_home(tmp_path) / ".claude" / "_backups" / "token-optimizer"
    store.mkdir(parents=True, exist_ok=True)
    return store / "dashboard.html"


@pytest.mark.parametrize("flags", [(), ("--quiet",)], ids=["typed", "quiet"])
@pytest.mark.parametrize("old_page", [False, True], ids=["no-page", "old-page"])
def test_a_running_report_is_named_to_the_person_who_waits(tmp_path, page, old_page, flags):
    if old_page:
        page.write_text('<html><body><script>window.__TOKEN_DATA__ = {"old": 1};</script></body></html>', encoding="utf-8")
        os.utime(page, (1_760_000_000, 1_760_000_000))
    with report_work.single_flight(page.parent) as held:
        assert held
        out = _dashboard(tmp_path, *flags)
    assert out.returncode == (0 if old_page else 1)
    assert page.exists() is old_page
    assert ("The dashboard refresh has been requested." in out.stderr) is not bool(flags)
    if flags:
        assert out.stdout == out.stderr == ""
    elif old_page:
        assert BUSY in out.stderr and str(page) in out.stderr and "from 2025-10-" in out.stderr
        assert out.stdout.splitlines()[1:] == [f"OPENED {page}"] and "as of 2025-10-" in out.stdout
    else:
        assert BUSY in out.stderr and "no page yet" in out.stderr and out.stdout == ""


def test_nothing_is_said_when_no_other_report_runs(tmp_path, page):
    out = _dashboard(tmp_path)
    assert out.returncode == 0, out.stderr
    assert BUSY not in out.stderr and f"OPENED {page}" in out.stdout
