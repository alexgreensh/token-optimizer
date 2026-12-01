"""Issue #1: what SessionEnd must finish inside the host's 1.5 s, and what it must not touch."""
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
sys.path.insert(0, str(SCRIPTS))
from _measure import keepwarm_safety

SID = "0f8fad5b-d9cb-469f-a165-70867728950e"


@pytest.fixture
def box(tmp_path):
    (tmp_path / ".claude").mkdir()
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("CLAUDE", "CODEX", "TOKEN_OPTIMIZER", "TO_"))}
    env.update({"HOME": str(tmp_path), "USERPROFILE": str(tmp_path),
                "CLAUDE_CONFIG_DIR": str(tmp_path / ".claude"), "CLAUDE_PLUGIN_ROOT": str(REPO),
                "TOKEN_OPTIMIZER_SNAPSHOT_DIR": str(tmp_path / "data"),
                "TOKEN_OPTIMIZER_NO_PROC_SCAN": "1", "PYTHONPYCACHEPREFIX": str(tmp_path / "pyc")})
    return tmp_path, env


def _payload(sid=SID, event="SessionEnd"):
    return json.dumps({"session_id": sid, "hook_event_name": event, "reason": "exit"}).encode()


def _runner(box, prelude, payload=None):
    """module_runner in a process of its own, after `prelude` has run in it."""
    home, env = box
    code = (f"import sys, os, json; sys.path.insert(0, {str(SCRIPTS)!r}); sys.path.insert(0, {str(REPO / 'hooks')!r})\n"
            + prelude +
            f"\nimport module_runner; sys.argv=['module_runner', {str(REPO / 'hooks')!r}, 'stop_runner']\n"
            "try: module_runner.main()\n"
            "finally: json.dump({'measure': 'measure' in sys.modules}, open(os.environ['HOME'] + '/seen.json', 'w'))\n")
    proc = subprocess.run([sys.executable, "-c", code], input=payload or _payload(), env=env, cwd=home,
                          capture_output=True, timeout=60)
    return json.loads((home / "seen.json").read_text()), proc


def _marker(home, sid=SID):
    return keepwarm_safety._end_path(home / "data", sid)


# The spawn is replaced by a note of whether the marker was already there.
RECORD = ("import spawn_utils, pathlib\n"
          "def spawn(argv, **kw):\n"
          "    data = pathlib.Path(os.environ['TOKEN_OPTIMIZER_SNAPSHOT_DIR'])\n"
          "    with open(os.environ['HOME'] + '/spawn.json', 'x') as out:  # the first spawn, and only one\n"
          "        json.dump({'argv': argv, 'marker': any(data.glob('kw2-ended-*')), 'stdout': kw.get('stdout')}, out)\n"
          "    return object()\n"
          "spawn_utils.spawn_detached = spawn\n")


def test_session_end_marks_then_spawns_and_never_imports_measure(box):
    home, _ = box
    seen, proc = _runner(box, RECORD)
    assert proc.stdout == b""
    assert seen == {"measure": False}
    spawned = json.loads((home / "spawn.json").read_text())
    assert spawned["marker"] is True, "the worker started before the end marker was on disk"
    assert spawned["argv"][1:] == [str(SCRIPTS / "measure.py"), "session-end-flush-worker", "--trigger", "end", "--defer"]
    assert spawned["stdout"] == subprocess.DEVNULL  # an inherited pipe keeps the host waiting
    if os.name == "posix":
        assert _marker(home).stat().st_mode & 0o777 == 0o600


def test_a_cold_bytecode_cache_does_not_delay_session_end(box):
    home, _ = box
    _runner(box, RECORD + "import module_runner\n"
            "def gate(*a): open(os.environ['HOME'] + '/gate', 'w').close(); return False\n"
            "module_runner._measure_bytecode_ready = gate\n")
    assert _marker(home).is_file()
    assert not (home / "gate").exists()


def test_stop_still_waits_at_the_gate(box):
    home, _ = box
    _runner(box, RECORD + "import module_runner\n"
            "def gate(*a): open(os.environ['HOME'] + '/gate', 'w').close(); return False\n"
            "module_runner._measure_bytecode_ready = gate\n", _payload(event="Stop"))
    assert (home / "gate").exists()
    assert not _marker(home).exists()


def test_stop_gets_the_payload_that_was_already_read(box):
    home, _ = box
    _runner(box, RECORD + "import module_runner\nmodule_runner._measure_bytecode_ready = lambda *a: True\n",
            _payload(event="Stop"))
    argv = json.loads((home / "spawn.json").read_text())["argv"]
    assert argv[argv.index("--session-id") + 1] == SID
    status = json.loads((home / ".claude/token-optimizer/hook-status.json").read_text())
    assert "session_id=yes" in status["stop_payload"]["result"]


def test_cloud_marks_then_flushes_in_this_process(box):
    home, env = box
    env["CLAUDE_CODE_REMOTE_ENVIRONMENT_TYPE"] = "cloud_default"
    env["CLAUDE_CODE_REMOTE"] = "true"
    env["CLAUDE_CODE_REMOTE_SESSION_ID"] = "cse_1"
    seen, _ = _runner(box, RECORD + "import module_runner\nmodule_runner._measure_bytecode_ready = lambda *a: True\n")
    assert _marker(home).is_file()
    assert seen["measure"] is True
    assert not (home / "spawn.json").exists()


@pytest.mark.parametrize("sid", ["../../escape", "/etc/x", "a\x00b", "..", "\ud800", {"a": 1}, "x" * 5000])
def test_a_hostile_session_id_stays_in_the_folder_and_keeps_the_flush(box, sid):
    home, _ = box
    before = {p.name for p in home.parent.iterdir()}
    _runner(box, RECORD, _payload(sid))
    assert (home / "spawn.json").is_file()
    assert {p.name for p in home.parent.iterdir()} == before
    made = {p.name for p in (home / "data").iterdir() if not p.name.startswith(".")} if (home / "data").is_dir() else set()
    assert all(len(n) == len("kw2-ended-") + 64 for n in made if n.startswith("kw2-ended-"))
    assert {n for n in made if not n.startswith("kw2-")} == set()
    assert {p.name for p in home.iterdir()} <= {".claude", ".cache", "data", "pyc", "spawn.json", "seen.json"}


def test_the_marker_folder_is_the_one_measure_reads(box):
    home, env = box
    (home / ".claude/plugins/data/token-optimizer-alexgreensh-token-optimizer").mkdir(parents=True)
    code = (f"import sys; sys.path.insert(0, {str(SCRIPTS)!r})\n"
            "import plugin_env, measure; print(plugin_env.resolve_snapshot_dir() == measure.SNAPSHOT_DIR)")
    data = {"CLAUDE_PLUGIN_DATA": str(home / ".claude/plugins/data/token-optimizer-alexgreensh-token-optimizer")}
    for extra in ({}, data, {"TOKEN_OPTIMIZER_SNAPSHOT_DIR": ""}, {"TOKEN_OPTIMIZER_SNAPSHOT_DIR": "", **data}):
        out = subprocess.run([sys.executable, "-c", code], env={**env, **extra}, capture_output=True, text=True, timeout=120)
        assert out.stdout.strip() == "True", (extra, out.stderr[-500:])


@pytest.mark.skipif(os.name != "posix", reason="process groups")
def test_the_flush_runs_when_the_hook_is_killed_right_after_the_spawn(box):
    """The real worker, started by a hook whose whole process group is killed at once."""
    home, env = box
    code = (f"import sys, os, time, json; sys.path.insert(0, {str(SCRIPTS)!r})\n"
            f"import session_end; session_end._payload = None\n"
            "assert session_end.handled(); print('spawned', flush=True); time.sleep(60)")
    proc = subprocess.Popen([sys.executable, "-c", code], env=env, cwd=home, stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, start_new_session=True)
    start = time.time()
    proc.stdin.write(_payload())
    proc.stdin.close()
    assert proc.stdout.readline() == b"spawned\n"
    os.killpg(proc.pid, signal.SIGKILL)
    proc.wait()
    proc.stdout.close()
    assert keepwarm_safety.session_ended(home / "data", SID, start) is True  # keep-warm refuses it
    status = home / ".claude/token-optimizer/hook-status.json"
    end, data = time.monotonic() + 90, {}
    while time.monotonic() < end and "stop_flush" not in data:
        try:
            data = json.loads(status.read_text())
        except (OSError, ValueError):
            pass
        time.sleep(0.1)
    assert data["stop_flush"]["result"] == "ran"
    assert "session_id=yes" in data["stop_payload"]["result"]


def test_keepwarm_refuses_an_ended_session_until_it_is_armed_again(tmp_path):
    armed = time.time()
    assert keepwarm_safety.session_ended(tmp_path, SID, armed) is False
    assert keepwarm_safety.mark_ended(tmp_path, SID)
    assert keepwarm_safety.session_ended(tmp_path, SID, armed) is True
    assert keepwarm_safety.session_ended(tmp_path, SID, time.time() + 1) is False
    assert keepwarm_safety.session_ended(tmp_path, "another", armed) is False


@pytest.mark.parametrize("folder, twin, expected", [
    ("Python", True, "pythonw.exe"), ("Python", False, "python.exe"), ("WindowsApps", True, "python.exe")])
def test_windows_worker_interpreter_follows_the_measure_rule(tmp_path, monkeypatch, folder, twin, expected):
    from types import SimpleNamespace
    import session_end
    (tmp_path / folder).mkdir()
    if twin:
        (tmp_path / folder / "pythonw.exe").touch()
    monkeypatch.setattr(session_end, "os", SimpleNamespace(name="nt", path=os.path))
    monkeypatch.setattr(session_end, "sys", SimpleNamespace(executable=str(tmp_path / folder / "python.exe")))
    assert Path(session_end.detached_python()).name == expected
