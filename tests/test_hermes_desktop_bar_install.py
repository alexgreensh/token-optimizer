"""The experimental Hermes Desktop bar is installed and removed by our Hermes installer.

Hermes v0.23.5 (NousResearch/hermes-agent a428f534) loads a unified package from
``$HERMES_HOME/plugins/<id>/`` (plugin.yaml, dashboard/, desktop/plugin.js) and
copies the desktop half into ``desktop-plugins/<id>/`` itself
(apps/desktop/electron/desktop-plugins-root.ts:12-16), so the installer writes
only the package folder. Every installer run here is the real CLI in a child.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from test_hermes_parity import SCRIPTS, _clean_env, home  # noqa: F401  (fixture used by name)

ROOT = SCRIPTS.parents[2]
BAR_SRC = ROOT / "hermes" / "desktop" / "token-optimizer-bar"


def _env(home: Path) -> dict:
    """Child env pinned inside the test's tree: HOME, CLAUDE_CONFIG_DIR and HERMES_HOME."""
    claude_dir = home / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    return {**_clean_env(home), "HOME": str(home), "CLAUDE_CONFIG_DIR": str(claude_dir),
            "HERMES_HOME": str(home / ".hermes")}


def _run(home: Path, *args: str) -> dict:
    env = _env(home)
    out = subprocess.run([sys.executable, str(SCRIPTS / "measure.py"), "hermes-install", *args, "--json"],
                         check=True, env=env, capture_output=True, text=True, timeout=120)
    return json.loads(out.stdout)


def _files(root: Path) -> list[str]:
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file() and "__pycache__" not in p.parts)


def test_bar_files_list_matches_the_shipped_package():
    import hermes_desktop_bar
    assert sorted(hermes_desktop_bar.BAR_FILES) == _files(BAR_SRC)


def test_plain_install_ships_no_desktop_sources(home):
    _run(home)
    hermes = home / ".hermes"
    assert not (hermes / "plugins" / "token-optimizer-bar").exists()
    assert not any(p.startswith("desktop") for p in _files(hermes / "plugins" / "token-optimizer"))


def test_desktop_bar_install_copies_exactly_the_package(home):
    payload = _run(home, "--desktop-bar")
    target = home / ".hermes" / "plugins" / "token-optimizer-bar"
    assert payload["details"]["bar_action"] == "installed"
    assert _files(target) == _files(BAR_SRC)
    for rel in _files(BAR_SRC):
        assert (target / rel).read_bytes() == (BAR_SRC / rel).read_bytes(), rel
    assert not (home / ".hermes" / "desktop-plugins").exists(), "Hermes Desktop makes its own copy"
    locator = home / ".hermes" / "plugins" / "token-optimizer" / "measure-path"
    if sys.platform != "win32":  # every writable Windows file reports 0o666
        assert locator.stat().st_mode & 0o022 == 0, "the bar refuses a group- or world-writable locator"
    assert "activation_result" in payload["details"] and "bar_activation_result" not in payload["details"]


def test_enable_allow_lists_both_plugins_once(home):
    _run(home, "--desktop-bar", "--enable")
    _run(home, "--desktop-bar", "--enable")
    text = (home / ".hermes" / "config.yaml").read_text()
    lines = [line.strip() for line in text.splitlines()]
    assert lines.count("- token-optimizer") == 1
    assert lines.count("- token-optimizer-bar") == 1


def test_bar_entry_does_not_count_as_the_main_plugin():
    import hermes_install
    text = "plugins:\n  enabled:\n    - token-optimizer-bar\n"
    assert not hermes_install._enabled_in_text(text)
    assert hermes_install._enabled_in_text(text, "token-optimizer-bar")
    new, status = hermes_install._patch_config_text(text)
    assert status == "enabled" and "- token-optimizer\n" in new


def test_dry_run_writes_nothing(home):
    payload = _run(home, "--desktop-bar", "--enable", "--dry-run")
    assert payload["details"]["bar_action"] == "would-install"
    assert payload["details"]["bar_activation_result"]["status"] == "would-enable"
    assert _files(home / ".hermes") == []


def test_uninstall_removes_the_bar_too(home):
    _run(home, "--desktop-bar")
    payload = _run(home, "--uninstall")
    assert payload["details"]["bar_action"] == "removed"
    assert "token-optimizer-bar" in payload["details"]["activation_note"]
    assert not (home / ".hermes" / "plugins" / "token-optimizer-bar").exists()
    assert not (home / ".hermes" / "plugins" / "token-optimizer").exists()
    assert _run(home, "--uninstall")["details"]["bar_action"] == "not-found"


def test_uninstall_refuses_a_linked_bar_folder(home, tmp_path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "keep.txt").write_text("user data")
    plugins = home / ".hermes" / "plugins"
    plugins.mkdir(parents=True)
    (plugins / "token-optimizer-bar").symlink_to(outside, target_is_directory=True)
    env = _env(home)
    out = subprocess.run([sys.executable, str(SCRIPTS / "measure.py"), "hermes-install", "--uninstall"],
                         env=env, capture_output=True, text=True, timeout=120)
    assert out.returncode == 1
    assert (outside / "keep.txt").read_text() == "user data"


def test_doctor_reports_the_bar_honestly(home, monkeypatch):
    import hermes_doctor
    monkeypatch.setenv("HERMES_HOME", str(home / ".hermes"))

    def check():
        [result] = hermes_doctor._desktop_bar_checks()
        return result["status"], result["detail"]

    status, detail = check()
    assert status == "OK" and "not installed" in detail
    _run(home, "--desktop-bar")
    status, detail = check()
    assert status == "WARN" and "not in plugins.enabled" in detail
    _run(home, "--desktop-bar", "--enable")
    status, detail = check()
    assert status == "OK" and "cannot see the desktop toggle" in detail
    (home / ".hermes" / "plugins" / "token-optimizer-bar" / "desktop" / "plugin.js").write_text("// edited")
    status, detail = check()
    assert status == "WARN" and "desktop/plugin.js" in detail
    (home / ".hermes" / "plugins" / "token-optimizer-bar" / "dashboard" / "plugin_api.py").unlink()
    status, detail = check()
    assert status == "FAIL" and "dashboard/plugin_api.py" in detail


def test_doctor_checks_every_script_the_installer_imports():
    import ast
    import hermes_doctor
    tree = ast.parse((SCRIPTS / "hermes_install.py").read_text(encoding="utf-8"))
    local = {node.module for node in tree.body if isinstance(node, ast.ImportFrom) and node.module
             and (SCRIPTS / f"{node.module}.py").is_file()}
    assert "hermes_desktop_bar" in local
    for name in local:
        assert f"scripts/{name}.py" in hermes_doctor.SKILL_INSTALL_FILES, name
