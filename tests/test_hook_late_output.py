"""What the runners that share one deadline hand the host when it fires.

The runner copies run through the registered command with a short budget and one
later handler stuck in C code (no alarm reaches it). Nothing else is replaced.
"""
import json
import os
import subprocess
import sys
import time

import pytest

from hook_wire import run_hook
from test_env_fingerprint_matrix import (
    HOSTS, SCRIPTS, SID, Machine, claude_hook_commands, hooks_json_of, materialize,
    transcript_for, write_transcript)

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX hook wire")

STUCK = ("    import sqlite3 as _s\n"
         "    _s.connect(':memory:').execute('WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL"
         " SELECT i + 1 FROM n WHERE i < 4000000000) SELECT max(i) FROM n').fetchone()\n")
MAIN = '\nif __name__ == "__main__":'


class Hook:
    def __init__(self, tmp_path, host, runner, event):
        self.m, self.h = Machine(tmp_path / "m"), HOSTS[host]
        self.env, self.home, self.project, plugin = materialize(self.m, self.h)
        self.env["TOKEN_OPTIMIZER_VERBOSITY_STEER"] = "1"
        self.env["PYTHONPYCACHEPREFIX"] = str(tmp_path / "pyc")
        self.file = plugin / "hooks" / f"{runner}.py"
        self.source = self.file.read_text(encoding="utf-8")
        transcript = transcript_for(self.m, self.h, self.project)
        write_transcript(transcript, self.project, tokens=800_000)
        (self.command,) = claude_hook_commands(event, "Bash" if event == "PostToolUse" else None,
                                               hooks_json_of(self.h))
        self.payload = {"session_id": SID, "transcript_path": str(transcript), "cwd": str(self.project),
                        "hook_event_name": event, "source": "startup", "prompt": "fix the failing login test",
                        "reason": "other"}

    def plant(self, code, total="4.0"):
        head, main = self.source.rsplit(MAIN, 1)
        lines = [f"_RUNNER_TOTAL_BUDGET = {total}" if ln.startswith("_RUNNER_TOTAL_BUDGET = ") else ln
                 for ln in head.split("\n")]
        self.file.write_text("\n".join(lines) + "\n" + code + "\n" + MAIN + main, encoding="utf-8")

    def restore(self):
        self.file.write_text(self.source, encoding="utf-8")

    def run(self, **more):
        proc = run_hook(self.command, self.env, self.project, {**self.payload, **more}, tries=1)
        assert proc.returncode == 0, proc.stderr
        return proc


def warm(hook):
    """Compile measure.py into the prefix, so the short budget is not spent on it."""
    sys_path = str(hook.file.parent.parent / "skills/token-optimizer/scripts")
    subprocess.run([sys.executable, "-c", "import compileall,sys\n"
                    "compileall.compile_dir(sys.argv[1], quiet=1)\ncompileall.compile_dir(sys.argv[2], quiet=1)",
                    sys_path, str(hook.file.parent)], env=hook.env, check=True, timeout=120)


@pytest.mark.parametrize("host", ["cli", "codex_plugin"])
def test_session_start_says_once_what_it_marked_as_said(tmp_path, host):
    hook = Hook(tmp_path, host, "sessionstart_runner", "SessionStart")
    warm(hook)
    hook.plant("def _sub_keepwarm_notice(hook_input, shown):\n" + STUCK, total="6.0")
    first = hook.run()
    hook.restore()
    again = hook.run(session_id=SID.replace("c0de", "beef"))
    # SessionStart queues the protected write. Only the worker knows it succeeded.
    said = "Queued model-routing guidance"
    assert "hook budget exceeded" in first.stderr
    assert "model-routing guidance" not in again.stdout
    assert any("Model & Effort Routing" in f.read_text(errors="replace")
               for f in hook.m.path(hook.h.state_root).glob("*.md"))
    doc = json.loads(first.stdout)
    assert doc["systemMessage"].count(said) == 1
    assert "Added model-routing guidance" not in first.stdout


def test_prompt_hook_keeps_the_nudge_it_used_up(tmp_path):
    hook = Hook(tmp_path, "cli", "userpromptsubmit_runner", "UserPromptSubmit")
    warm(hook)
    # The cold warning is also written to a ledger as given.
    hook.plant("def _sub_quality_cache_warn(hook_input):\n" + STUCK)
    first = hook.run()
    hook.restore()
    again = hook.run()
    assert "hook budget exceeded" in first.stderr and "cache went cold" not in again.stdout
    assert "cache went cold" in json.loads(first.stdout)["systemMessage"]


def test_prompt_hook_gives_a_hold_alone(tmp_path):
    hook = Hook(tmp_path, "cli", "userpromptsubmit_runner", "UserPromptSubmit")
    warm(hook)
    # The hold went out, then the process hangs until the deadline.
    hook.plant("def _sub_cold_guard(hook_input):\n    print('noise before the hold')\n    return 'held'\n"
               "def _clear_runner_deadline():\n" + STUCK)
    assert json.loads(hook.run().stdout) == {"decision": "block", "reason": "held"}


def test_stop_prints_nothing_and_keeps_its_checkpoint(tmp_path):
    hook = Hook(tmp_path, "cli", "stop_runner", "Stop")
    warm(hook)
    hook.plant("def _sub_session_end_flush_stop(hook_input):\n" + STUCK)
    stuck = hook.run()
    assert "hook budget exceeded" in stuck.stderr and stuck.stdout == ""
    hook.restore()
    assert hook.run().stdout == ""      # and nothing was there to lose


def test_late_envelope_collapses_like_the_one_on_time(tmp_path):
    code = ("import sys, json; sys.path[:0] = [sys.argv[1], sys.argv[2]]\n"
            "import sessionstart_runner as r\n"
            "print(r._late_answer(['plain', json.dumps({'systemMessage': 'a'}), ''], 'SessionStart'), end='')\n"
            "r._emit_session_start_stdout(['plain', json.dumps({'systemMessage': 'a'}), ''], {})\n")
    proc = subprocess.run([sys.executable, "-c", code, str(SCRIPTS), str(SCRIPTS.parents[2] / "hooks")],
                          capture_output=True, text=True, timeout=60,
                          env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"})
    late, on_time = proc.stdout.splitlines()
    assert late == on_time and json.loads(late)["systemMessage"] == "a"


def test_a_remote_session_start_answers_under_its_own_event(tmp_path):
    """#162: in a remote session the text went out as 'UserPromptSubmit' and the host refused it."""
    code = ("import sys; sys.path[:0] = [sys.argv[1], sys.argv[2]]\n"
            "import sessionstart_runner as r\n"
            "r._emit_session_start_stdout(['plain'], {'hook_event_name': 'SessionStart', 'source': 'compact'})\n")
    proc = subprocess.run([sys.executable, "-c", code, str(SCRIPTS), str(SCRIPTS.parents[2] / "hooks")],
                          capture_output=True, text=True, timeout=60,
                          env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "CLAUDE_CODE_REMOTE": "true"})
    answer = json.loads(proc.stdout)["hookSpecificOutput"]
    assert answer["hookEventName"] == "SessionStart" and "plain" in answer["additionalContext"]


# --- the pipe nobody reads, the race, and the second answer ----------------- #

CHILD = """
import sys, time, threading
sys.path.insert(0, sys.argv[1])
import hook_late_output as h
from hook_runtime import HookDeadline
mode, size, wrap = sys.argv[2], int(sys.argv[3]), '{"a": "%s"}'
text = wrap % ("x" * (size - 9))
d = HookDeadline(0.7).start()
a = h.OneAnswer(lambda: text, d)
if mode == "late":
    time.sleep(30)
elif mode == "on_time":
    a.on_time(sys.stdout.write, text); time.sleep(30)
elif mode == "on_time_slow":
    def slow(t):
        time.sleep(0.9); sys.stdout.write(t)
    a.on_time(slow, text); time.sleep(30)
elif mode == "late_then_on_time":
    while not a._done:
        time.sleep(0.001)
    a.on_time(sys.stdout.write, text); sys.stdout.flush(); time.sleep(30)
"""


def child(mode, size, *, reader, channel="pipe"):
    import socket
    import threading
    if channel == "pipe":
        r, w = os.pipe()
    else:
        left, right = socket.socketpair()
        r, w = left.detach(), right.detach()
    got = []

    def drain():
        while True:
            piece = os.read(r, 65536)
            if not piece:
                return
            got.append(piece)
    thread = threading.Thread(target=drain, daemon=True)
    started = time.monotonic()
    proc = subprocess.Popen([sys.executable, "-c", CHILD, str(SCRIPTS), mode, str(size)], stdout=w,
                            stderr=subprocess.DEVNULL)
    os.close(w)
    if reader:
        thread.start()
    try:
        assert proc.wait(timeout=20) == 0
    finally:
        proc.kill()
    took = time.monotonic() - started
    if not reader:
        thread.start()      # only now: see what the dead process left behind
    thread.join(10)
    os.close(r)
    return b"".join(got), took


@pytest.mark.parametrize("channel", ["pipe", "socket"])
@pytest.mark.parametrize("size", [10, 1900, 8000, 8193, 16384, 65536, 65537, 200_000])
@pytest.mark.parametrize("reader", [True, False])
def test_the_late_answer_is_whole_or_absent_and_in_time(channel, size, reader):
    got, took = child("late", size, reader=reader, channel=channel)
    assert got == b"" or len(json.loads(got)["a"]) == size - 9
    assert len(got) in (0, size)
    if size <= 8000:
        assert got                      # an ordinary answer always arrives
    if size > 65536 and channel == "pipe" and sys.platform == "darwin":
        assert got == b""
    assert took < 0.7 + 1.0 + 1.5       # deadline + callback bound + start-up


@pytest.mark.parametrize("mode", ["on_time", "on_time_slow", "late_then_on_time"])
def test_the_host_gets_one_document(mode):
    got, _ = child(mode, 1900, reader=True)
    assert len(json.loads(got)["a"]) == 1891


def test_an_on_time_write_to_a_full_pipe_ends_with_the_deadline():
    got, took = child("on_time", 200_000, reader=False)
    assert took < 0.7 + 1.0 + 1.5
    assert len(got) < 200_000           # what is left is the host's own unread pipe
