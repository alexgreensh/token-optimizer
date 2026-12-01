"""What a PostToolUse hook prints when its time budget runs out.

Two ways to run out, both driven through the command the plugin registers:
the first handler overruns its own share (nothing is finished, nothing is
printed, stderr says so), or a LATER handler sits in C code where SIGALRM
cannot reach it until the shared deadline ends the process. In the second the
compression was already finished, archived and counted, so it must be printed.
"""
import json
import os
import sqlite3
import subprocess

import pytest

from hook_wire import run_hook
from test_env_fingerprint_matrix import (
    HOSTS, SID, Machine, claude_hook_commands, hooks_json_of, materialize,
    transcript_for, write_transcript)

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX hook wire")

# One SQLite statement that runs for far longer than the budget: C code, so the
# per-handler alarm is not delivered until it returns.
STUCK_IN_C = (
    "\n\nimport sqlite3 as _s\n"
    "def handle_post_tool_use():\n"
    "    _s.connect(':memory:').execute('WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL"
    " SELECT i + 1 FROM n WHERE i < 4000000000) SELECT max(i) FROM n').fetchone()\n")
SLOW_ONCE = (
    "\n\nimport os as _o, time as _t\n"
    "_fast_main = main\n"
    "def main():\n"
    "    flag = _o.path.join(_o.environ['HOME'], 'slow-left')\n"
    "    left = int(open(flag).read())\n"
    "    open(flag, 'w').write(str(left - 1))\n"
    "    if left > 0:\n"
    "        _t.sleep(5)\n"
    "    _fast_main()\n")


def session(tmp_path, host, target, code):
    m = Machine(tmp_path / "m")
    h = HOSTS[host]
    env, home, project, plugin = materialize(m, h)
    with open(plugin / "skills/token-optimizer/scripts" / target, encoding="utf-8") as fh:
        source = fh.read()
    cut = source.rfind('\nif __name__ == "__main__":')
    (plugin / "skills/token-optimizer/scripts" / target).write_text(source[:cut] + code, encoding="utf-8")
    transcript = transcript_for(m, h, project)
    write_transcript(transcript, project)
    out = "\n".join(f"./src/pkg{i // 50}/module_{i}.py" for i in range(500))
    payload = {"session_id": SID, "transcript_path": str(transcript), "cwd": str(project),
               "hook_event_name": "PostToolUse", "tool_name": "Bash", "tool_use_id": "toolu_01BUDGET",
               "tool_input": {"command": "find . -name '*.py'"},
               "tool_response": {"stdout": out, "stderr": "", "interrupted": False}}
    commands = claude_hook_commands("PostToolUse", "Bash", hooks_json_of(h))
    assert len(commands) == 1
    return m, h, env, home, project, commands[0], payload


@pytest.mark.parametrize("host", ["cli", "codex_plugin"])
def test_a_finished_compression_is_printed_when_a_later_handler_eats_the_budget(tmp_path, host):
    m, h, env, home, project, command, payload = session(tmp_path, host, "context_intel.py", STUCK_IN_C)
    for _ in range(4):      # a loaded machine may first run out inside the compression itself
        proc = run_hook(command, env, project, payload, tries=1)
        if "bash_compress_hook budget" not in proc.stderr:
            break
    assert proc.returncode == 0
    assert "hook budget exceeded" in proc.stderr        # the condition really happened
    (db,) = m.path(h.state_root).rglob("trends.db")
    con = sqlite3.connect(str(db))
    tiers = [r[0] for r in con.execute("SELECT tier FROM compression_events")]
    con.close()
    assert [t for t in tiers if t != "opportunity"] == ["measured"]                        # the saving was counted ...
    doc = json.loads(proc.stdout)                       # ... so the host must have got it
    hso = doc["hookSpecificOutput"]
    assert hso["hookEventName"] == "PostToolUse"
    assert len(hso["updatedToolOutput"]["stdout"]) < len(payload["tool_response"]["stdout"])


def counted(m, h):
    """Non-opportunity compression rows: what the savings headline would show."""
    dbs = list(m.path(h.state_root).rglob("trends.db"))
    if not dbs:
        return []
    con = sqlite3.connect(str(dbs[0]))
    try:
        return [r[0] for r in con.execute("SELECT tier FROM compression_events WHERE tier != 'opportunity'")]
    except sqlite3.OperationalError:
        return []
    finally:
        con.close()


def run_into_a_full_pipe(command, env, cwd, payload):
    """The host has not read what is already in the pipe, so a late answer has no room."""
    r, w = os.pipe()
    os.write(w, b"x")
    proc = subprocess.run(["/bin/sh", "-c", command], input=json.dumps(payload).encode(), stdout=w,
                          stderr=subprocess.PIPE, env=env, cwd=str(cwd), timeout=90)
    os.close(w)
    out = b""
    while True:
        piece = os.read(r, 65536)
        if not piece:
            break
        out += piece
    os.close(r)
    return proc.returncode, out, proc.stderr.decode("utf-8", "replace")


@pytest.mark.parametrize("host", ["cli", "codex_plugin"])
def test_a_dropped_compression_is_not_counted(tmp_path, host):
    m, h, env, home, project, command, payload = session(tmp_path, host, "context_intel.py", STUCK_IN_C)
    for _ in range(4):      # a loaded machine may first run out inside the compression itself
        rc, out, err = run_into_a_full_pipe(command, env, project, payload)
        if "bash_compress_hook budget" not in err:
            break
    assert rc == 0 and "hook budget exceeded" in err    # the late path really ran
    assert out == b"x"                                  # the answer was dropped ...
    assert counted(m, h) == []                          # ... so its saving never happened


@pytest.mark.parametrize("host", ["cli", "codex_plugin"])
def test_an_overrun_compression_prints_nothing_and_says_so(tmp_path, host):
    m, h, env, home, project, command, payload = session(tmp_path, host, "bash_compress_hook.py", SLOW_ONCE)
    (home / "slow-left").write_text("1")
    proc = run_hook(command, env, project, payload, tries=1)
    assert proc.returncode == 0 and proc.stdout == ""
    assert "bash_compress_hook budget exceeded" in proc.stderr
    # The next call is fast: the matrix's driver waits for exactly this.
    proc = run_hook(command, env, project, payload, tries=1)
    assert json.loads(proc.stdout)["hookSpecificOutput"]["hookEventName"] == "PostToolUse"


def test_the_matrix_driver_waits_out_a_budget_skip_but_not_a_silent_hook(tmp_path):
    m, h, env, home, project, command, payload = session(
        tmp_path, "codex_plugin", "bash_compress_hook.py", SLOW_ONCE)
    (home / "slow-left").write_text("2")
    proc = run_hook(command, env, project, payload)
    assert json.loads(proc.stdout)["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
    assert int((home / "slow-left").read_text()) == -1  # 2 slow + 1 fast: 2 - 3
    # A hook that is silent for any other reason runs once: the test must see it.
    (home / "slow-left").write_text("0")
    payload["tool_response"]["stdout"] = "tiny"
    proc = run_hook(command, env, project, payload)
    assert proc.stdout == "" and int((home / "slow-left").read_text()) == -1


def test_the_cold_compile_gate_never_silences_a_tool_call(tmp_path):
    """Another hook's compile is running (fresh lock, no measure bytecode, no
    time to wait): the prompt hook stays silent, the PostToolUse hook, which is
    not gated, still prints."""
    m, h, env, home, project, command, payload = session(tmp_path, "cli", "bash_compress_hook.py", "\n")
    env["TOKEN_OPTIMIZER_COLD_COMPILE_WAIT_S"] = "0"
    env["TOKEN_OPTIMIZER_VERBOSITY_STEER"] = "1"
    write_transcript(transcript_for(m, h, project), project, tokens=800_000)
    env["PYTHONPYCACHEPREFIX"] = str(tmp_path / "pyc")   # one known place, empty
    scripts = (m.path(h.plugin) / "skills/token-optimizer/scripts").resolve()
    cache = tmp_path / "pyc" / scripts.relative_to(scripts.anchor)
    cache.mkdir(parents=True)
    lock = cache / ".token-optimizer-compile.lock"
    lock.write_text("1 0\n")
    proc = run_hook(command, env, project, payload, tries=1)
    assert json.loads(proc.stdout)["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
    # Control: the gate really was closed, and opens when the lock goes.
    prompt = {**payload, "hook_event_name": "UserPromptSubmit", "prompt": "fix the failing login test"}

    def said():
        return "".join(run_hook(c, env, project, prompt).stdout
                       for c in claude_hook_commands("UserPromptSubmit", None, hooks_json_of(h))).strip()
    assert said() == ""
    assert lock.read_text() == "1 0\n" and not list(cache.glob("measure.*.pyc"))   # our lock held it
    lock.unlink()
    env["TOKEN_OPTIMIZER_COLD_COMPILE_WAIT_S"] = "60"
    assert said() != ""
    assert list(cache.glob("measure.*.pyc"))
