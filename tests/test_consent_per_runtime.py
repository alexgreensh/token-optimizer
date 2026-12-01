"""`consent --reset` is obeyed by the hooks of the runtime it was run on.

The CLI writes the running runtime's own config.json. Each test runs the real CLI and
the real gate in fresh processes, as a hook does, in an invented home.
"""
import json
import os
import subprocess
import sys

import pytest

from test_consent_gate_race_window import HOOKS, MEASURE_PY, REPO, RUN_PY

KEY, SEEN = "enterprise_consent_shown", "v5_welcome_shown"
SCRIPTS = MEASURE_PY.parent
HOMES = {"claude": ".claude", "codex": ".codex", "antigravity": ".gemini"}

LOAD = """
import importlib.util, sys
spec = importlib.util.spec_from_file_location("gate", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
sys.path.insert(0, sys.argv[2])
spec.loader.exec_module(mod)
"""
GATE = LOAD + "from pathlib import Path\nprint(mod._check_consent(Path(sys.argv[3])))"
RUNNER_GATE = LOAD + "print(mod._check_consent())"
BRIDGE = LOAD + """
calls = []
mod._read_payload = lambda: {}
mod.handle_pre_invocation = lambda p: calls.append(1) or {}
mod._emit = lambda out: None
mod.main(["pre-invocation"])
print(bool(calls))
"""
COLLECT = """
import sys
sys.path.insert(0, sys.argv[1])
import measure
measure._init_trends_db = lambda: sys.exit(7)  # collection began
measure._collect_antigravity_sessions(days=1, quiet=True)
"""
DOCTOR = """
import sys
sys.path.insert(0, sys.argv[1])
import antigravity_doctor as d
print(d._consent_check()[0]["status"])
"""


class Box:
    def __init__(self, tmp_path, runtime):
        self.home = tmp_path / "home"
        self.runtime = runtime
        for name in HOMES.values():
            (self.home / name).mkdir(parents=True, exist_ok=True)
        self.env = {
            "PATH": os.environ.get("PATH", ""), "HOME": str(self.home),
            "USERPROFILE": str(self.home), "TMPDIR": str(tmp_path),
            "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""),
            "TEMP": str(tmp_path), "TMP": str(tmp_path),
            "TOKEN_OPTIMIZER_RUNTIME": runtime, "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONUTF8": "1",
        }

    def config(self, runtime=None):
        return self.home / HOMES[runtime or self.runtime] / "token-optimizer" / "config.json"

    def put(self, path, **flags):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(flags), encoding="utf-8")

    def run(self, *argv):
        return subprocess.run([sys.executable, *map(str, argv)], env=self.env, text=True,
                              capture_output=True, timeout=60, stdin=subprocess.DEVNULL)

    def ask(self, code, *argv):
        done = self.run("-c", code, *argv)
        assert done.returncode == 0, done.stderr
        return done.stdout.strip().splitlines()[-1]

    def consent(self, arg):
        done = self.run(MEASURE_PY, "consent", arg)
        assert done.returncode == 0, done.stderr

    def gates(self):
        run = self.ask(GATE, RUN_PY, HOOKS, REPO)
        runners = [self.ask(RUNNER_GATE, HOOKS / f"{name}_runner.py", HOOKS)
                   for name in ("sessionstart", "userpromptsubmit")]
        return [run, *runners]


@pytest.fixture(params=sorted(HOMES))
def box(request, tmp_path):
    return Box(tmp_path, request.param)


OFF, ON = ["False"] * 3, ["True"] * 3


def test_a_reset_is_seen_by_every_gate_and_stays(box):
    box.put(box.config(), **{KEY: True, SEEN: True})
    assert box.gates() == ON
    box.consent("--reset")
    assert box.gates() == OFF
    assert box.gates() == OFF
    assert json.loads(box.config().read_text(encoding="utf-8"))[KEY] is False


def test_a_reset_holds_when_claude_has_granted(box):
    box.put(box.config("claude"), **{KEY: True, SEEN: True})
    if box.runtime != "claude":
        box.put(box.config(), **{KEY: True, SEEN: True})
    box.consent("--reset")
    assert box.gates() == OFF


def test_a_grant_turns_the_gates_back_on(box):
    box.put(box.config(), **{KEY: False, SEEN: False})
    box.consent("--grant")
    assert box.gates() == ON


@pytest.mark.parametrize("home_set", [False, True])
def test_codex_reset_holds_in_a_plugin_install(tmp_path, home_set):
    box = Box(tmp_path, "codex")
    data = box.home / ".codex" / "plugins" / "data" / "token-optimizer-market"
    if home_set:
        box.env["CODEX_HOME"] = str(box.home / ".codex")
    box.put(data / "config" / "config.json", **{KEY: True, SEEN: True})
    box.consent("--reset")
    assert json.loads((data / "config" / "config.json").read_text(encoding="utf-8"))[KEY] is False
    assert box.gates() == OFF


def test_a_codex_choice_is_not_overruled_by_a_claude_plugin_folder(tmp_path):
    box = Box(tmp_path, "codex")
    data = box.home / ".claude" / "plugins" / "data" / "token-optimizer-market"
    box.put(data / "config" / "config.json", **{KEY: True, SEEN: True})
    box.env["CLAUDE_PLUGIN_DATA"] = str(data)
    box.put(box.config(), **{KEY: True, SEEN: True})
    box.consent("--reset")
    assert box.gates() == OFF


@pytest.mark.parametrize("flags", [None, {SEEN: True}, {"last_hook_heal_check": 1}])
def test_without_a_choice_of_its_own_an_opt_out_on_claude_still_gates(tmp_path, flags):
    """Nobody who is off today is switched on by the runtime's own file being read."""
    box = Box(tmp_path, "codex")
    box.put(box.config("claude"), **{KEY: False})
    if flags is not None:
        box.put(box.config(), **flags)
    assert box.gates() == OFF


@pytest.mark.parametrize("registered", [False, True])
def test_only_a_registered_plugin_folder_can_grant_over_an_opt_out(tmp_path, registered):
    """The resolver's last resort is any token-optimizer-* folder, a foreign one included."""
    box = Box(tmp_path, "codex")
    plugins = box.home / ".codex" / "plugins"
    box.put(plugins / "data" / "token-optimizer-market" / "config" / "config.json", **{KEY: True})
    box.put(box.config("claude"), **{KEY: False})
    if registered:
        box.put(plugins / "installed_plugins.json", plugins={"token-optimizer@market": []})
    assert box.gates() == (ON if registered else OFF)


def test_a_damaged_own_file_leaves_the_gate_as_it_was(tmp_path):
    box = Box(tmp_path, "codex")
    box.put(box.config())  # makes the folder
    box.config().write_text("{not json", encoding="utf-8")
    assert box.gates() == ON
    box.put(box.config("claude"), **{KEY: False})
    assert box.gates() == OFF


def _antigravity(tmp_path):
    box = Box(tmp_path, "antigravity")
    box.put(box.config(), antigravity_consent=True)
    return box


def _collects(box):
    done = box.run("-c", COLLECT, SCRIPTS)
    assert done.returncode in (0, 7), done.stderr
    return done.returncode == 7


def _bridge(box):
    return box.ask(BRIDGE, SCRIPTS / "antigravity_hook_bridge.py", SCRIPTS)


def test_the_antigravity_hook_obeys_a_reset_and_a_grant(tmp_path):
    box = _antigravity(tmp_path)
    assert _bridge(box) == "True"
    box.consent("--reset")
    assert _bridge(box) == "False"
    box.consent("--grant")
    assert _bridge(box) == "True"


def test_the_antigravity_collector_obeys_a_reset(tmp_path):
    box = _antigravity(tmp_path)
    assert _collects(box)
    box.consent("--reset")
    assert not _collects(box)


def test_the_antigravity_doctor_reports_a_reset_and_how_to_undo_it(tmp_path):
    box = _antigravity(tmp_path)
    assert box.ask(DOCTOR, SCRIPTS) == "ok"
    box.consent("--reset")
    done = box.ask(DOCTOR.replace('["status"]', ""), SCRIPTS)
    assert "'warn'" in done and "consent --grant" in done
    assert "install.sh" not in done   # a reinstall does not end an opt-out
