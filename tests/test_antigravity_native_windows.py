"""Native Windows (#296): the Antigravity installer writes hook commands that
PowerShell and cmd.exe both run, instead of refusing."""
from __future__ import annotations

import importlib
import json
import os
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "skills" / "token-optimizer" / "scripts"


def _install_as_windows(tmp_path, monkeypatch):
    sys.path.insert(0, str(SCRIPTS))
    ai = importlib.import_module("antigravity_install")
    monkeypatch.setenv("TOKEN_OPTIMIZER_PYTHON", sys.executable)
    monkeypatch.setattr(ai, "_resolve_safe_python", lambda: sys.executable)
    # Faking os.name breaks pathlib on Python 3.14, so the command builder and
    # install()'s own Windows check are switched to Windows instead.
    import adapter_hook_command
    monkeypatch.setattr(adapter_hook_command, "_is_windows", lambda _w: True)
    monkeypatch.setattr(ai, "_is_windows", lambda: True, raising=False)
    ai.install(home=tmp_path)
    return ai


def test_windows_install_writes_shell_neutral_commands(tmp_path, monkeypatch):
    ai = _install_as_windows(tmp_path, monkeypatch)
    pdir = ai.plugin_dir(tmp_path)
    config = json.loads((pdir / "hooks.json").read_text(encoding="utf-8"))
    group = config["token-optimizer"]
    commands = [h["command"] for h in group["SessionStart"] + group["PreInvocation"] + group["Stop"]]
    # PreToolUse is not registered on Windows (issue #350).
    assert "PreToolUse" not in group
    bridge = str(pdir / "antigravity_hook_bridge.py")
    assert len(commands) == 3
    assert "session-start" in commands[0]
    for cmd in commands:
        assert "TOKEN_OPTIMIZER_RUNTIME=" not in cmd
        assert not cmd.startswith(('"', "'", "&"))
        assert f' -S -I -X utf8 "{bridge}" ' in cmd


def test_windows_doctor_accepts_install_and_selftest_message_is_windows_safe(tmp_path, monkeypatch):
    """A real Windows install has no PreToolUse hook, so the doctor must not
    describe its bridge probe as proof about a PreToolUse registration."""
    _install_as_windows(tmp_path, monkeypatch)
    doctor = importlib.import_module("antigravity_doctor")
    monkeypatch.setattr(doctor, "antigravity_home", lambda: tmp_path)
    monkeypatch.setattr(doctor, "_is_windows", lambda: True, raising=False)

    checks = doctor.run_checks()
    hooks = next(c for c in checks if c["name"] == "plugin hooks")
    assert hooks["status"] == "ok", hooks
    selftest = next(c for c in checks if c["name"] == "bridge self-test")
    assert selftest["status"] == "ok", selftest
    assert "PreToolUse reply carries a decision" not in selftest["detail"]


def test_bridge_pins_its_own_runtime(monkeypatch):
    """The Windows command has no env prefix, so the bridge sets the runtime."""
    sys.path.insert(0, str(SCRIPTS))
    bridge = importlib.import_module("antigravity_hook_bridge")
    monkeypatch.delenv("TOKEN_OPTIMIZER_RUNTIME", raising=False)
    monkeypatch.setattr(bridge, "_read_payload", lambda: {})
    bridge.main(["unknown-event"])
    assert os.environ.get("TOKEN_OPTIMIZER_RUNTIME") == "antigravity"
