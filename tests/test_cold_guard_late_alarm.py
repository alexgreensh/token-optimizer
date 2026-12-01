"""An alarm that lands after its budget closed must not end the hook process.

Clearing an interval timer does not recall a signal already sent. With the
default handler back in place, that signal killed the hook and its output.
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"
pytestmark = pytest.mark.skipif(os.name == "nt", reason="No interval timer on Windows")


def _run(body):
    code = f"import os, signal, sys\nsys.path.insert(0, {str(SCRIPTS)!r})\nfrom _measure.cold_guard import BudgetExceeded, deadline\n" + body
    return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=20)


LATE = "os.kill(os.getpid(), signal.SIGALRM)\nprint('alive')\n"


@pytest.mark.parametrize("body", [
    "with deadline(30):\n    pass\n",
    "with deadline(30):\n    with deadline(10):\n        pass\n",
    "try:\n    with deadline(0.01):\n        import time; time.sleep(5)\nexcept BudgetExceeded:\n    pass\n",
])
def test_a_late_alarm_is_ignored(body):
    done = _run(body + LATE)
    assert (done.returncode, done.stdout) == (0, "alive\n"), done.stderr


def test_a_late_inner_alarm_still_reaches_a_live_outer_budget():
    done = _run("try:\n    with deadline(30):\n        with deadline(10):\n            pass\n"
                "        os.kill(os.getpid(), signal.SIGALRM)\n        print('missed')\n"
                "except BudgetExceeded:\n    print('outer')\n")
    assert (done.returncode, done.stdout) == (0, "outer\n"), done.stderr


def test_a_handler_of_the_callers_own_is_put_back():
    done = _run("mine = lambda *a: None\nsignal.signal(signal.SIGALRM, mine)\n"
                "with deadline(30):\n    pass\nprint(signal.getsignal(signal.SIGALRM) is mine)\n")
    assert (done.returncode, done.stdout) == (0, "True\n"), done.stderr


def test_a_child_started_later_gets_the_default_alarm():
    done = _run("import subprocess\nwith deadline(30):\n    pass\n"
                "print(subprocess.run([sys.executable, '-c', "
                "'import signal; print(signal.getsignal(signal.SIGALRM) == signal.SIG_DFL)'],"
                " capture_output=True, text=True).stdout.strip())\n")
    assert (done.returncode, done.stdout) == (0, "True\n"), done.stderr


HOOKS = Path(__file__).resolve().parents[1] / "hooks"


@pytest.mark.parametrize("body", [
    "with ptr._handler_deadline(30):\n    pass\n",
    "try:\n    with ptr._handler_deadline(0.01):\n        import time; time.sleep(5)\n"
    "except ptr._HandlerBudgetExceeded:\n    pass\n",
])
def test_a_late_alarm_never_ends_the_shared_hook_runner(body):
    done = _run(f"sys.path.insert(0, {str(HOOKS)!r})\nimport posttooluse_runner as ptr\n"
                "ptr._RUNNER_DEADLINE = object()\n" + body + LATE)
    assert (done.returncode, done.stdout) == (0, "alive\n"), done.stderr


def test_an_alarm_between_the_body_and_cleanup_keeps_the_outer_budget():
    """The alarm lands as the cleanup starts: cleanup still runs to its end and
    the outer timer is armed again."""
    done = _run(f"sys.path.insert(0, {str(HOOKS)!r})\nimport posttooluse_runner as ptr\n"
                "ptr._RUNNER_DEADLINE = object()\n"
                "class Flag(list):\n"
                "    def __setitem__(self, i, v):\n"
                "        first = not getattr(self, 'hit', False)\n"
                "        self.hit = True\n"
                "        if first:\n"
                "            os.kill(os.getpid(), signal.SIGALRM)\n"
                "            for _ in range(1000): pass\n"
                "        list.__setitem__(self, i, v)\n"
                "import inspect, textwrap\n"
                "src = inspect.getsource(ptr._handler_deadline).replace('live = [True]', 'live = Flag([True])')\n"
                "ptr.Flag = Flag\nexec(src, ptr.__dict__)\n"
                "signal.signal(signal.SIGALRM, lambda *a: None)\n"
                "signal.setitimer(signal.ITIMER_REAL, 60)\n"
                "with ptr._handler_deadline(30):\n    pass\n"
                "print(50 < signal.getitimer(signal.ITIMER_REAL)[0] <= 60)\n")
    assert (done.returncode, done.stdout) == (0, "True\n"), done.stderr
