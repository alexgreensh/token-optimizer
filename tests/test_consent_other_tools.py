"""`consent --reset` is obeyed by the Copilot, Cursor, Grok and Hermes hooks and collectors.

The real CLI, the real hook entry point and the real rollup command, each in a fresh
process and an invented home. Only an explicit false in the tool's own file is an opt-out.
"""
import json
import os
import subprocess
import sys

import pytest

from test_consent_gate_race_window import MEASURE_PY, REPO
from test_consent_per_runtime import KEY, SEEN, SCRIPTS, Box

HOMES = {"copilot": ".copilot", "cursor": ".cursor", "grok": ".grok", "hermes": ".hermes"}
EVENTS = {"copilot": "post-tool-use", "cursor": "postToolUse", "grok": "PostToolUse"}
PAYLOAD = {
    "sessionId": "s-1", "session_id": "s-1", "conversation_id": "s-1", "generation_id": "g-1",
    "toolName": "bash", "tool_name": "Shell", "toolArgs": {"command": "ls"},
    "tool_input": {"command": "ls"}, "toolInput": {"command": "ls"}, "tool_use_id": "t-1",
    "toolUseId": "t-1", "toolResult": {"resultType": "success", "textResultForLlm": "x"},
}
# The plugin entry point as the Hermes host calls it: register(ctx), then the callbacks.
HERMES = """
import asyncio, json, os, sys
sys.path[:0] = [sys.argv[1], sys.argv[2]]
import importlib.util
spec = importlib.util.spec_from_file_location("to_hermes_plugin", sys.argv[2] + "/hermes/__init__.py")
plugin = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plugin)
import hermes_hook_bridge as bridge
bridge.redaction_patterns = lambda *a, **k: []
ran, got = [], {}
async def later(**kwargs): ran.append("async")
def recorder(name):
    return lambda **kwargs: ran.append(name)
names = [name for name, _ in plugin.HOOKS]
plugin.HOOKS = tuple((n, recorder(n)) for n in names) + (("later", later),)
class Ctx:
    def register_hook(self, name, callback): got[name] = callback
    def register_command(self, *a, **k): pass
    def register_cli_command(self, *a, **k): pass
plugin.register(Ctx())
for name in names:
    got[name](session_id="s-1", tool_name="terminal")
asyncio.run(got["later"](session_id="s-1"))
probe = bridge.DELIVERY_PROBE_TOOL
got[names[0]](session_id="s-1", tool_name=probe)
print(json.dumps({"ran": ran, "names": names, "probes": len(bridge._DELIVERY_PROBES)}))
"""
PROFILES = """
import sys, types
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import hermes_hook_bridge as bridge
active = [None]
host = types.ModuleType("hermes_constants")
host.get_hermes_home = lambda: active[0]
sys.modules["hermes_constants"] = host
ran = []
hook = bridge.counted_hook("pre_llm_call", lambda **k: ran.append(active[0]))
for home in sys.argv[2:]:
    active[0] = Path(home)
    hook(session_id="s-1")
print([Path(h).name for h in ran])
"""
DROPS_ONLY = {"on_session_reset", "on_session_delete"}


class Tool(Box):
    def __init__(self, tmp_path, runtime):
        super().__init__(tmp_path, runtime)
        self.dir = self.home / HOMES[runtime]
        (self.dir / "token-optimizer").mkdir(parents=True)
        if runtime == "hermes":
            self.env["HERMES_HOME"] = str(self.dir)

    def config(self, runtime=None):
        return self.home / HOMES.get(runtime or self.runtime, ".claude") / "token-optimizer" / "config.json"

    def _files(self):
        return {p for p in self.dir.rglob("*") if p.is_file()}

    def hook(self):
        """(something was written or said)."""
        before = self._files()
        if self.runtime == "hermes":
            out = json.loads(self.ask(HERMES, SCRIPTS, REPO))
            assert out["probes"] == 1       # the doctor's own call is still counted
            return bool(set(out["ran"]) - DROPS_ONLY)
        done = subprocess.run(
            [sys.executable, str(SCRIPTS / f"{self.runtime}_hook_bridge.py"), EVENTS[self.runtime]],
            input=json.dumps(PAYLOAD), env=self.env, text=True, capture_output=True, timeout=60)
        assert done.returncode == 0, done.stderr
        return bool(done.stdout.strip() or self._files() - before)

    def collects(self, *extra):
        """The rollup command opened the trends database."""
        for path in self.dir.rglob("trends.db*"):
            path.unlink()
        done = self.run(MEASURE_PY, f"{self.runtime}-rollup", "--quiet")
        assert done.returncode == 0, done.stderr
        return any(self.dir.rglob("trends.db"))


@pytest.fixture(params=sorted(HOMES))
def tool(request, tmp_path):
    return Tool(tmp_path, request.param)


def test_the_hook_obeys_a_reset_and_a_grant(tool):
    assert tool.hook()
    tool.consent("--reset")
    assert json.loads(tool.config().read_text(encoding="utf-8"))[KEY] is False
    for path in tool._files() - {tool.config()}:
        path.unlink()
    assert not tool.hook() and not tool.hook()
    tool.consent("--grant")
    assert tool.hook()


def test_the_collector_obeys_a_reset_and_a_grant(tool):
    assert tool.collects()
    tool.consent("--reset")
    assert not tool.collects()
    tool.consent("--grant")
    assert tool.collects()


def test_a_rebuild_after_a_reset_deletes_nothing(tool):
    assert tool.collects()
    db = next(tool.dir.rglob("trends.db"))
    sql = ("import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); "
           "c.execute(\"INSERT INTO session_log (jsonl_path, date) VALUES ('old','2026-01-01')\"); c.commit()")
    assert tool.run("-c", sql, db).returncode == 0
    anchor = db.parent / "workload_anchor.json"     # the frozen comparison a rebuild drops
    anchor.write_text(json.dumps({"runtime": tool.runtime}), encoding="utf-8")
    tool.consent("--reset")
    code = ("import sys; sys.path.insert(0, sys.argv[1]); import measure; "
            "print(measure.collect_sessions(days=1, quiet=True, rebuild=True))")
    assert tool.ask(code, SCRIPTS) == "0"
    count = "import sqlite3,sys; print(sqlite3.connect(sys.argv[1]).execute('select count(*) from session_log').fetchone()[0])"
    assert tool.ask(count, db) == "1"
    assert json.loads(anchor.read_text(encoding="utf-8")) == {"runtime": tool.runtime}


@pytest.mark.parametrize("text", [
    None, "{}", json.dumps({SEEN: False}), json.dumps({KEY: None}), json.dumps({KEY: 0}),
    json.dumps({KEY: ""}), json.dumps({KEY: True}), "[]", "{not json", "\x00"])
def test_anything_but_an_explicit_false_changes_nothing(tool, text):
    if text is not None:
        tool.config().write_text(text, encoding="utf-8")
    assert tool.hook() and tool.collects()


def test_an_opt_out_on_another_tool_changes_nothing(tool):
    for other in [*HOMES, "claude"]:
        if other != tool.runtime:
            tool.put(tool.config(other), **{KEY: False})
    assert tool.hook() and tool.collects()


@pytest.mark.skipif(os.name == "nt", reason="symlinks need a privilege on Windows")
def test_a_linked_config_is_no_choice(tool, tmp_path):
    (tmp_path / "elsewhere.json").write_text(json.dumps({KEY: False}), encoding="utf-8")
    tool.config().symlink_to(tmp_path / "elsewhere.json")
    assert tool.hook() and tool.collects()


def test_a_reset_written_to_a_plugin_folder_holds(tool):
    data = tool.dir / "plugins" / "data" / "token-optimizer-market"
    data.mkdir(parents=True)
    tool.consent("--reset")
    assert json.loads((data / "config" / "config.json").read_text(encoding="utf-8"))[KEY] is False
    assert not tool.hook() and not tool.collects()


@pytest.mark.parametrize("name", ["copilot", "cursor", "grok"])
def test_the_hook_finds_its_own_file_without_a_runtime_variable(tmp_path, name):
    """The Windows hook command carries no variable; the bridge pins the runtime itself."""
    tool = Tool(tmp_path, name)
    tool.consent("--reset")
    del tool.env["TOKEN_OPTIMIZER_RUNTIME"]
    tool.env["CODEX_HOME"] = str(tool.home / ".codex")   # decided before any process scan
    assert not tool.hook()


def test_one_hermes_process_obeys_each_profiles_own_choice(tmp_path):
    tool = Tool(tmp_path, "hermes")
    off, on = tool.home / "off", tool.home / "on"
    for folder, choice in ((off, False), (on, True)):
        tool.put(folder / "token-optimizer" / "config.json", **{KEY: choice})
    assert tool.ask(PROFILES, SCRIPTS, off, on, off) == "['on']"


def test_a_hermes_reset_still_lets_the_hooks_that_only_drop_data_run(tmp_path):
    tool = Tool(tmp_path, "hermes")
    tool.consent("--reset")
    out = json.loads(tool.ask(HERMES, SCRIPTS, REPO))
    assert set(out["ran"]) == DROPS_ONLY & set(out["names"])
    assert not (tool.dir / "token-optimizer" / "hook-delivery.json").exists()


@pytest.mark.parametrize("name", ["antigravity", "copilot", "cursor", "grok"])
def test_a_large_payload_after_a_reset_never_meets_a_closed_pipe(tmp_path, name):
    home = {"antigravity": ".gemini", **HOMES}[name]
    box = Box(tmp_path, name)
    config = box.home / home / "token-optimizer" / "config.json"
    flags = {"antigravity_consent": True} if name == "antigravity" else {}
    box.put(config, **{KEY: True}, **flags)
    box.consent("--reset")
    before = {p for p in box.home.rglob("*") if p.is_file()}
    event = {"antigravity": "pre-invocation", **EVENTS}[name]
    payload = json.dumps({**PAYLOAD, "filler": "x" * (1 << 20)}).encode()
    child = subprocess.Popen(
        [sys.executable, str(SCRIPTS / f"{name}_hook_bridge.py"), event], env=box.env, bufsize=0,
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    sent, broken = 0, None
    try:
        while sent < len(payload):      # by hand: communicate() hides a broken pipe
            sent += child.stdin.write(payload[sent:])
        child.stdin.close()
    except OSError as error:
        broken = error
    out, err = child.stdout.read(), child.stderr.read()
    code = child.wait(timeout=60)
    for stream in (child.stdin, child.stdout, child.stderr):
        try:
            stream.close()
        except OSError:
            pass
    assert broken is None and sent == len(payload), (broken, sent)
    assert (code, out.strip(), err) == (0, b"{}" if name == "antigravity" else b"", b"")
    assert {p for p in box.home.rglob("*") if p.is_file()} == before


@pytest.mark.parametrize("stdin", ["nested", "not utf-8", "empty", "closed"])
@pytest.mark.parametrize("name", ["copilot", "cursor", "grok"])
def test_an_unreadable_payload_after_a_reset_is_still_a_silent_exit_0(tmp_path, name, stdin):
    tool = Tool(tmp_path, name)
    tool.consent("--reset")
    before = tool._files()
    bridge = str(SCRIPTS / f"{name}_hook_bridge.py")
    data = {"nested": b"[" * 200_000, "not utf-8": b"\xff\xfe{", "empty": b"", "closed": b""}[stdin]
    cmd = [sys.executable, bridge, EVENTS[name]]
    if stdin == "closed":           # the interpreter starts with no stdin at all
        cmd = [sys.executable, "-c",
               "import runpy, sys; sys.stdin = None; sys.argv = sys.argv[1:]; "
               "sys.path.insert(0, sys.argv[0].rpartition('/')[0]); "
               "runpy.run_path(sys.argv[0], run_name='__main__')", bridge.replace("\\", "/"), EVENTS[name]]
    done = subprocess.run(cmd, input=data, env=tool.env, capture_output=True, timeout=60)
    assert (done.returncode, done.stdout, done.stderr) == (0, b"", b"")
    assert tool._files() == before
