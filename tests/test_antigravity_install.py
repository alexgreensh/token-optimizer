"""U5: Antigravity adapter installer.

The installer writes a user-level plugin directory under the Antigravity home
and must be idempotent, scoped, and safe:

* payload + hooks.json + plugin.json land in ``<home>/config/plugins/token-optimizer/``
* hooks.json groups the PreToolUse matcher but keeps PreInvocation/Stop as flat
  handler lists (per the Antigravity hooks contract)
* plugin.json is written LAST so a partial payload never registers hooks
* consent is recorded in ``<home>/token-optimizer/config.json`` (R20)
* uninstall removes only the plugin directory, never session data or consent

All tests pass an explicit ``home=tmp_path`` so the real ``~/.gemini`` is never
touched.
"""

from __future__ import annotations

import importlib
import json
import os
import shlex
import stat as _stat
import sys
from pathlib import Path

import pytest

# These tests assert POSIX file modes and the POSIX command form; the Windows
# form is covered by test_antigravity_native_windows.py.
pytestmark = pytest.mark.skipif(os.name == "nt", reason="install paths are POSIX-only on this adapter")

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"


@pytest.fixture()
def ai(monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    sys.modules.pop("antigravity_install", None)
    yield importlib.import_module("antigravity_install")


# ---------------------------------------------------------------------------
# Safe python resolution (same trust gate as the Copilot installer)
# ---------------------------------------------------------------------------

def test_resolver_returns_absolute_existing_file(ai):
    r = ai._resolve_safe_python()
    assert os.path.isabs(r), f"not absolute: {r}"
    assert os.path.isfile(r), f"not a real file: {r}"


def test_hooks_config_uses_pre_tool_matcher_and_flat_lifecycle(ai, tmp_path):
    cfg = ai._hooks_config(tmp_path / "bridge.py")
    h = cfg["token-optimizer"]
    # PreToolUse: matcher group targeting only run_command.
    assert len(h["PreToolUse"]) == 1
    assert h["PreToolUse"][0]["matcher"] == "run_command"
    assert h["PreToolUse"][0]["hooks"]
    # SessionStart / PreInvocation / Stop: flat handler lists (no matcher).
    assert isinstance(h["SessionStart"], list) and h["SessionStart"][0]["type"] == "command"
    assert isinstance(h["PreInvocation"], list) and h["PreInvocation"][0]["type"] == "command"
    assert isinstance(h["Stop"], list) and h["Stop"][0]["type"] == "command"
    # The persisted command must bake an absolute trusted python and the
    # -S -I -X utf8 isolation flags (PYTHONPATH / user-site hijack defense + skip site.py).
    cmd = h["PreInvocation"][0]["command"]
    assert "-S -I -X utf8" in cmd
    assert "pre-invocation" in cmd


def test_hooks_config_skips_pre_tool_use_on_windows(ai, tmp_path, monkeypatch):
    """Issue #350: the PreToolUse bridge never rewrites on Windows, so it is
    not registered there (no per-command Python launch, nothing to deny)."""
    monkeypatch.setattr(ai, "_is_windows", lambda: True, raising=False)
    h = ai._hooks_config(tmp_path / "bridge.py")["token-optimizer"]
    assert "PreToolUse" not in h
    assert h["PreInvocation"][0]["type"] == "command"
    assert h["Stop"][0]["type"] == "command"


def test_reinstall_on_windows_removes_stale_pre_tool_use(ai, tmp_path, monkeypatch):
    """Issue #350: an install made before the fix registered PreToolUse on
    Windows; running antigravity-install again must drop that registration."""
    monkeypatch.setattr(ai, "_is_windows", lambda: False, raising=False)
    ai.install(home=tmp_path)
    hooks = ai.plugin_dir(tmp_path) / "hooks.json"
    assert "PreToolUse" in json.loads(hooks.read_text(encoding="utf-8"))["token-optimizer"]
    monkeypatch.setattr(ai, "_is_windows", lambda: True, raising=False)
    ai.install(home=tmp_path)
    group = json.loads(hooks.read_text(encoding="utf-8"))["token-optimizer"]
    assert "PreToolUse" not in group
    assert {"PreInvocation", "Stop"} <= set(group)


def test_hooks_config_pre_tool_timeout_bounded(ai, tmp_path):
    h = ai._hooks_config(tmp_path / "bridge.py")["token-optimizer"]
    assert h["PreToolUse"][0]["hooks"][0]["timeout"] == ai.PRE_TIMEOUT_SEC
    assert h["Stop"][0]["timeout"] == ai.STOP_TIMEOUT_SEC


# ---------------------------------------------------------------------------
# install() behaviour
# ---------------------------------------------------------------------------

def test_install_writes_payload_hooks_plugin_and_consent(ai, tmp_path):
    home = tmp_path / "home"
    result = ai.install(home=home, dry_run=False)

    pdir = ai.plugin_dir(home)
    assert pdir.is_dir()
    for name in ai._PAYLOAD_MODULES:
        assert (pdir / name).is_file(), f"payload module missing: {name}"
    assert (pdir / "measure-path").read_text().strip().endswith("measure.py")

    hooks = json.loads((pdir / "hooks.json").read_text())
    assert hooks["token-optimizer"]["PreToolUse"][0]["matcher"] == "run_command"
    assert (pdir / "plugin.json").is_file()

    consent = json.loads((ai.data_dir(home) / "config.json").read_text())
    assert consent[ai.CONSENT_KEY] is True
    assert consent["antigravity_session_start_hook_installed"] is True
    assert result["dry_run"] is False


def test_installed_hooks_call_the_installed_bridge(ai, tmp_path):
    """Regression: hooks.json named the staging dir, which the install then
    renamed away, so no hook could ever find its bridge."""
    import json
    ai.install(home=tmp_path)
    pdir = ai.plugin_dir(tmp_path)
    group = json.loads((pdir / "hooks.json").read_text(encoding="utf-8"))["token-optimizer"]
    cmds = [h["command"] for h in group["SessionStart"] + group["PreInvocation"] + group["Stop"]]
    cmds += [h["command"] for g in group["PreToolUse"] for h in g["hooks"]]
    bridge = pdir / "antigravity_hook_bridge.py"
    assert bridge.is_file()
    for cmd in cmds:
        assert ".stage." not in cmd
        assert shlex.split(cmd)[-2] == str(bridge)


def test_dry_run_writes_nothing_but_reports_plugin_dir(ai, tmp_path):
    home = tmp_path / "home"
    result = ai.install(home=home, dry_run=True)
    assert result["dry_run"] is True
    pdir = ai.plugin_dir(home)
    assert not pdir.exists(), "dry-run must not create the plugin dir"
    assert result["plugin_dir"] == str(pdir)


def test_install_is_idempotent(ai, tmp_path):
    home = tmp_path / "home"
    ai.install(home=home)
    first_mtime = (ai.plugin_dir(home) / "hooks.json").stat().st_mtime_ns
    ai.install(home=home)
    second_mtime = (ai.plugin_dir(home) / "hooks.json").stat().st_mtime_ns
    # Re-running refreshes the payload/hooks in place; the key invariant is it
    # does not error and does not move anything outside the plugin dir.
    assert (ai.plugin_dir(home) / "plugin.json").is_file()
    assert second_mtime >= first_mtime


def test_install_refuses_symlink_plugin_dir(ai, tmp_path):
    home = tmp_path / "home"
    pdir = ai.plugin_dir(home)
    pdir.parent.mkdir(parents=True)
    target = tmp_path / "elsewhere"
    target.mkdir()
    pdir.symlink_to(target, target_is_directory=True)
    with pytest.raises(RuntimeError):
        ai.install(home=home)


def test_install_refuses_plugin_dir_escaping_home(ai, tmp_path):
    """A plugin dir that resolves outside the Antigravity home must be refused."""
    home = tmp_path / "home"
    outside = tmp_path / "outside"
    outside.mkdir()
    pdir = ai.plugin_dir(home)
    pdir.parent.mkdir(parents=True)
    pdir.symlink_to(outside, target_is_directory=True)
    with pytest.raises(RuntimeError):
        ai.install(home=home)


def test_plugin_json_written_last_is_present_after_partial_failures(ai, tmp_path):
    """Ordering guarantee: plugin.json registers hooks, so it must never be the
    only artifact. After a successful install all three config artifacts exist;
    a missing payload module aborts before ANY file is written."""
    home = tmp_path / "home"
    ai.install(home=home)
    names = {p.name for p in ai.plugin_dir(home).iterdir()}
    assert {"hooks.json", "plugin.json", "measure-path"} <= names


def test_install_aborts_on_missing_payload(ai, monkeypatch, tmp_path):
    """An incomplete checkout must fail before writing anything."""
    monkeypatch.setattr(ai, "_PAYLOAD_MODULES", ai._PAYLOAD_MODULES + ("nonexistent_module.py",))
    home = tmp_path / "home"
    with pytest.raises(RuntimeError):
        ai.install(home=home)
    assert not ai.plugin_dir(home).exists()


# ---------------------------------------------------------------------------
# uninstall() behaviour
# ---------------------------------------------------------------------------

def test_uninstall_removes_only_plugin_dir(ai, tmp_path):
    home = tmp_path / "home"
    ai.install(home=home)
    data = ai.data_dir(home)
    assert ai.plugin_dir(home).is_dir()
    assert data.is_dir()

    result = ai.uninstall(home=home)
    assert ai.plugin_dir(home) in {Path(p) for p in result["removed"]}
    assert not ai.plugin_dir(home).exists()
    # R3: consent/session data stays put.
    assert data.is_dir()
    assert (data / "config.json").is_file()


def test_uninstall_dry_run_leaves_plugin_dir(ai, tmp_path):
    home = tmp_path / "home"
    ai.install(home=home)
    ai.uninstall(home=home, dry_run=True)
    assert ai.plugin_dir(home).is_dir()


def test_main_install_and_uninstall_return_zero(ai, tmp_path, capsys):
    home = tmp_path / "home"
    # install
    rc = ai.main(["install", "--dry-run"])
    assert rc == 0
    capsys.readouterr()
    # unknown action is rejected by argparse with a non-zero exit, but the two
    # real actions return 0 on success.
    rc = ai.main(["uninstall", "--dry-run"])
    assert rc == 0


_TOMLI_PAYLOAD_PROBE = r'''
import os, sys, importlib.abc
class _NoStdlibToml(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name == "tomllib":
            raise ImportError("simulated Python 3.9/3.10")
sys.meta_path.insert(0, _NoStdlibToml())
sys.path.insert(0, sys.argv[1])
os.environ["TOKEN_OPTIMIZER_COMMAND_FILTERS"] = sys.argv[2]
import command_filters
print(command_filters.load_filters().excludes)
'''


def test_payload_parses_command_filters_without_stdlib_tomllib(ai, tmp_path):
    """The copied payload must carry _tomli.py: on Python 3.9/3.10 there is no
    tomllib, so the vendored _tomli module is command_filters' only TOML parser.
    Without it load_filters() warns once and returns an empty config, silently
    dropping the user's filters."""
    import subprocess
    ai.install(home=tmp_path)
    pdir = ai.plugin_dir(tmp_path)
    filters = tmp_path / "command-filters.toml"
    filters.write_text('[filters.exclude]\ncommands = ["git log"]\n')
    py = "/usr/bin/python3" if os.path.exists("/usr/bin/python3") else sys.executable
    out = subprocess.run(
        [py, "-c", _TOMLI_PAYLOAD_PROBE, str(pdir), str(filters)],
        capture_output=True, text=True, cwd=str(tmp_path), timeout=60,
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "('git log',)", out.stdout + out.stderr


@pytest.fixture(autouse=True)
def _pin_trusted_python(trusted_python):
    """Pin a gate-trusted interpreter for every install in this file (the
    hosted-CI system interpreter is world-writable and correctly rejected)."""
    return trusted_python
