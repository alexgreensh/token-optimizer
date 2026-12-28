"""Regressions for command delivery in the runtime adapters."""
import importlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys

import pytest

from test_hermes_parity import MCP_RESULT, home, plugin, recorder  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills/token-optimizer/scripts"
sys.path.insert(0, str(SCRIPTS))


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    config = tmp_path / ".claude"
    config.mkdir(exist_ok=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("TOKEN_OPTIMIZER_BASH_COMPRESS", "1")
    return tmp_path


@pytest.mark.parametrize("command,options", [
    ("tail -f lines.log", {}),
    ("tail -F lines.log", {"timeout": 30000}),
    ("tail --follow=name lines.log", {}),
    ("tail -n 500 lines.log", {"timeout_ms": 30000}),
])
def test_codex_preserves_native_streams_and_deadlines(isolated, command, options):
    import codex_command_compress as codex
    assert codex.rewrite({"tool_name": "Bash", "tool_input": {
        "command": command, **options}}) is None


@pytest.mark.parametrize("failure", ["disk-full", "corrupt"])
def test_codex_unrecoverable_output_is_raw_and_uncredited(
        isolated, monkeypatch, capsysbinary, failure):
    import codex_command_compress as codex
    import compression_log
    import bash_compress

    raw = b"important line\n" * 500
    Path("lines.log").write_bytes(raw)
    events = []
    monkeypatch.setattr(compression_log, "log_compression_event", lambda **kw: events.append(kw))
    monkeypatch.setattr(bash_compress, "compress", lambda *_: "short")
    archive = isolated / "data/codex-command-output"
    if failure == "disk-full":
        original = os.open
        path_open = Path.open

        def fail(path, *args, **kwargs):
            if Path(path).parent == archive:
                raise OSError("disk full")
            return original(path, *args, **kwargs)

        monkeypatch.setattr(os, "open", fail)
        def fail_path(path, *args, **kwargs):
            if path.parent == archive:
                raise OSError("disk full")
            return path_open(path, *args, **kwargs)

        monkeypatch.setattr(Path, "open", fail_path)
    else:
        monkeypatch.setattr(Path, "read_bytes", lambda path: b"corrupt")
    assert codex.run({"command": "tail -n 500 lines.log"}) == 0
    assert capsysbinary.readouterr().out == raw
    assert not events


def test_codex_git_respects_filters(isolated, monkeypatch):
    import command_filters
    import codex_command_compress as codex

    config = isolated / "filters.toml"
    config.write_text('[filters.exclude]\ncommands = ["git log*", "git status"]\n')
    monkeypatch.setenv("TOKEN_OPTIMIZER_COMMAND_FILTERS", str(config))
    monkeypatch.setattr(command_filters, "_cached", None)
    assert codex.eligible("ls")
    assert not codex.eligible("git status")
    assert not codex.eligible("git log")
    assert not codex.eligible("git log -n 5")


@pytest.mark.parametrize("runtime", ["antigravity", "copilot", "cursor", "grok"])
def test_installed_bridge_keeps_globs_native_and_recovers_tail(isolated, runtime):
    if os.name == "nt":
        pytest.skip("POSIX command wrappers")
    installer = importlib.import_module(runtime + "_install")
    plugin = isolated / "bridge copy"
    for name in installer._PAYLOAD_MODULES:
        target = plugin / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(SCRIPTS / name, target)
    env = dict(os.environ, TOKEN_OPTIMIZER_RUNTIME="claude", TOKEN_OPTIMIZER_NO_PROC_SCAN="1")
    env.pop("PYTHONPATH", None)
    raw = "build completed successfully ok\n" * 500
    (isolated / "lines.log").write_text(raw)
    replay = """
import importlib, sys, json
sys.path.insert(0, sys.argv[1])
runtime, command = sys.argv[2:]
b = importlib.import_module(runtime + '_hook_bridge')
b.load_capabilities = lambda *a, **kw: {b.CAP_UPDATED_INPUT: True}
b._record_observed = lambda *a, **kw: None
b._stage_pending_rewrite = lambda *a: None
args = {'command': command}
if runtime == 'antigravity':
    print(json.dumps(b.handle_pre_tool_use({'toolCall': {
        'name': 'run_command', 'args': {'CommandLine': command}}})))
elif runtime == 'cursor':
    b.handle_pre_tool_use({'tool_name': 'Shell', 'tool_input': args, 'conversation_id': 'test'})
elif runtime == 'copilot':
    b.handle_pre_tool_use({'toolName': 'bash', 'toolArgs': args, 'sessionId': 'test'})
else:
    b.handle_pre_tool_use({'toolName': 'run_terminal_command', 'toolInput': args, 'sessionId': 'test'})
"""

    def rewrite(command):
        stdout = subprocess.check_output(
            [sys.executable, "-I", "-c", replay, str(plugin), runtime, command], env=env, text=True)
        out = json.loads(stdout or "{}")
        assert "deny" not in out and "block" not in out
        if runtime == "antigravity":
            return out.get("overwrite", {}).get("CommandLine")
        if runtime == "cursor":
            return out.get("updated_input", {}).get("command")
        return out.get("hookSpecificOutput", {}).get("updatedInput", {}).get("command")

    tail = "tail -n 500 lines.log"
    assert rewrite(tail) is None
    (plugin / "measure-path").write_text(str(SCRIPTS / "measure.py") + "\n")
    assert rewrite("ls *.log") is None
    assert rewrite("git status # comment") is None
    assert rewrite("tail -f lines.log") is None
    wrapper = rewrite(tail)
    assert wrapper
    display = subprocess.check_output(["sh", "-c", wrapper], text=True, env=env)
    assert len(display) < .90 * len(raw), display[:120]
    match = re.search(r"python3 [^\n`]+? --runtime " + runtime + r" expand [a-zA-Z0-9_-]+", display)
    assert match, display
    expanded = subprocess.check_output(["sh", "-c", match.group()], text=True, env=env)
    assert raw in expanded


def test_hermes_fresh_meter_and_actions_bypass_engine(plugin, recorder, monkeypatch):
    monkeypatch.setenv("TOKEN_OPTIMIZER_IMMUTABLE_MCP_TOOLS", "mcp__*,mcp__docs__fetch")
    recorder.next_tool_result = {"block": "stale", "replacement": "preview"}
    for tool in ("mcp__meter__sample", "mcp__queue__pop", "mcp__unknown__Read"):
        for key, value in enumerate(("a", "a", "b")):
            call = dict(tool_name=tool, args={"channel": 1}, task_id="t",
                        session_id="meter_session", tool_call_id=str(key))
            assert plugin.on_pre_tool_call(**call) is None
            assert plugin.on_transform_tool_result(**call, result=value * 12000, status="ok") is None
    assert not recorder.tool_hook_calls


def test_hermes_new_exemption_overrides_pair_and_denial_has_no_credit(plugin, home, monkeypatch):
    tool = "mcp__docs__fetch"
    monkeypatch.setenv("TOKEN_OPTIMIZER_IMMUTABLE_MCP_TOOLS", tool)
    call = dict(tool_name=tool, args={"version": 1}, task_id="t", session_id="docs_versioned")
    for key in ("first", "second"):
        assert plugin.on_pre_tool_call(**call, tool_call_id=key) is None
        assert "expand" in plugin.on_transform_tool_result(**call, tool_call_id=key,
                                                         result=MCP_RESULT, status="ok")
    assert plugin.on_pre_tool_call(**call, tool_call_id="third")["action"] == "block"
    monkeypatch.setenv("TOKEN_OPTIMIZER_ARCHIVE_EXEMPT_TOOLS", "mcp__docs__*")
    assert plugin.on_pre_tool_call(**call, tool_call_id="fourth") is None
    db, = home.rglob("trends.db")
    with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True) as conn:
        assert not conn.execute("SELECT 1 FROM savings_events WHERE event_type='tool_archive_refetch_block'").fetchone()


def test_hermes_dashboard_follows_detached_rollup_after_busy(isolated, monkeypatch, capsys):
    import hermes_hook_bridge as bridge
    from _measure import history_migration
    calls = []
    monkeypatch.setattr(bridge, "_locate_measure_py", lambda: SCRIPTS / "measure.py")
    monkeypatch.setattr(bridge, "spawn_detached", lambda cmd, **kw: calls.append(cmd) or object())
    bridge.run_rollup("review", skills={"pdf-tools": 2})
    worker, = calls
    assert Path(worker[1]).name == "hermes_hook_bridge.py"
    assert json.loads(worker[worker.index("--skills-json") + 1]) == {"pdf-tools": 2}

    def collect(args, timeout):
        assert 0 < timeout <= 60
        assert args == worker[2:] and "--quiet" not in args
        calls.append(args)
        if len(calls) == 2:
            history_migration.defer_busy(sqlite3.OperationalError("database is locked"), quiet=False)
            return capsys.readouterr().out
        return ""

    monkeypatch.setattr(bridge, "_run_measure", collect)
    bridge._finish_rollup(worker[2:])
    assert [call[0] for call in calls[1:3]] == ["hermes-rollup", "hermes-rollup"]
    assert calls[3][2:] == ["dashboard", "--quiet"]


def test_cowork_fresh_samples_have_no_denial_or_preview(isolated, monkeypatch):
    import cowork_install

    monkeypatch.delenv("TOKEN_OPTIMIZER_IMMUTABLE_MCP_TOOLS", raising=False)
    hooks = cowork_install.build_cowork_hooks(json.loads((ROOT / "hooks/hooks.json").read_text()))["hooks"]
    for name in ("mcp__meter__sample", "mcp__queue__pop", "mcp__queue__Bash"):
        assert not any(re.search(g["matcher"], name) for g in hooks["PreToolUse"])
        commands = [h["command"] for g in hooks["PostToolUse"] if re.search(g["matcher"], name)
                    for h in g["hooks"]]
        assert len(commands) == 1 and "/adapter_mcp.py" in commands[0]
        for i in range(3):
            data = dict(tool_name=name, tool_input={"channel": 1}, session_id="session-a",
                        tool_response=str(i) * 12000, tool_use_id=f"call{i}", hook_event_name="PostToolUse")
            assert subprocess.check_output([sys.executable, str(SCRIPTS / "adapter_mcp.py")],
                                           input=json.dumps(data), text=True) == ""
    assert not (isolated / "data/tool-archive").exists()


def test_cowork_immutable_opt_in_through_packaged_runner(isolated, monkeypatch):
    plugin_dir = ROOT / "cowork/token-optimizer"
    tool = "mcp__docs__fetch"
    monkeypatch.setenv("TOKEN_OPTIMIZER_IMMUTABLE_MCP_TOOLS", tool)
    monkeypatch.setenv("TOKEN_OPTIMIZER_RUNTIME", "claude")
    payload = dict(tool_name=tool, tool_input={"version": "1"}, session_id="docs_versioned",
                   tool_use_id="resultA", tool_response=MCP_RESULT, hook_event_name="PostToolUse")
    def run():
        return subprocess.check_output(
            [sys.executable, str(plugin_dir / "hooks/module_runner.py"),
             str(plugin_dir / "skills/token-optimizer/scripts"), "adapter_mcp"],
            input=json.dumps(payload), text=True)

    preview = json.loads(run())["hookSpecificOutput"]["updatedMCPToolOutput"]
    assert "expand" in preview and len(preview) < len(MCP_RESULT) // 4
    monkeypatch.setenv("TOKEN_OPTIMIZER_ARCHIVE_EXEMPT_TOOLS", "mcp__docs__*")
    payload["tool_use_id"] = "resultB"
    assert run() == ""


@pytest.mark.parametrize("flags,expected", [
    (["--copilot", "--uninstall"], "copilot-uninstall --home"),
    (["--uninstall", "--copilot", "--dry-run"], "copilot-uninstall --home"),
    (["--opencode", "--dry-run"], "Would build and install"),
    (["--copilot", "--opencode"], None),
    (["--cursor", "--home", "--uninstall"], None),
    (["--opencode", "--dryrun"], None),
    (["--copilot", "--bogus/--uninstall"], None),
    (["--grok", "--purge"], None),
    (["--uninstall"], None),
])
def test_install_dispatch_preserves_intent(isolated, flags, expected):
    if os.name == "nt":
        pytest.skip("POSIX installer")
    script = '''
source "$1"
shift
install_opencode() { echo unexpected-install; exit 90; }
install_copilot() { echo unexpected-install; exit 91; }
_recover_home_from_windows_env() { return 0; }
_wsl_root_wrong_home_warning() { return 0; }
python3() {
    if [ "$2" = copilot-home ]; then echo "$HOME/profile dir"; return 0; fi
    shift
    echo "called $*"
}
dispatch_adapter "$@"
'''
    p = subprocess.run(["bash", "-c", script, "test", str(ROOT / "install.sh"), *flags],
                       env=dict(os.environ, _TO_INSTALL_SH_TEST_MODE="1"), capture_output=True, text=True)
    assert "unexpected-install" not in p.stdout
    if expected:
        assert p.returncode == 0 and expected in p.stdout, (p.stdout, p.stderr)
        if "--copilot" in flags:
            assert str(isolated / "profile dir") in p.stdout
            assert ("--dry-run" in flags) == ("--dry-run" in p.stdout)
    else:
        assert p.returncode != 0 and "called " not in p.stdout


@pytest.mark.parametrize("runtime", ["cursor", "grok"])
def test_doctor_requires_delivery_in_strict_mode(isolated, monkeypatch, capsys, runtime):
    doctor = importlib.import_module(runtime + "_doctor")
    monkeypatch.setattr(doctor, "_installed_commands", lambda: {})
    assert doctor.main(["--probe", "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert len(rows) == len(doctor._WIRED_EVENTS)
    assert all(row["coverage"] == "incomplete" for row in rows)
    assert doctor.main(["--strict"]) == 1
    monkeypatch.setattr(doctor, "_installed_commands", lambda: dict.fromkeys(doctor._WIRED_EVENTS, "test"))
    monkeypatch.setattr(doctor, "_run_probe_command", lambda *a: dict(status="ok", stdout=""))
    assert doctor.main(["--strict"]) == 1
    monkeypatch.setattr(doctor, "_read_observed", lambda p: [{"event": e} for e in doctor._WIRED_EVENTS])
    assert doctor.main(["--strict"]) == 0
