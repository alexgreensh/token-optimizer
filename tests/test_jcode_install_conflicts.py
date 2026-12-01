#!/usr/bin/env python3
"""JCode installer: a settings save during the swap is never lost (H11), payload
files are replaced or removed only when their digest proves they are ours (H19),
and the saved interpreter passes the full executed-chain check (N9).

All paths are temp folders; no real figures.
Run: python3 -m pytest tests/test_jcode_install_conflicts.py -v
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import jcode_install as inst  # noqa: E402
import jcode_state as state  # noqa: E402
import py_trust  # noqa: E402

posix_only = pytest.mark.skipif(os.name != "posix", reason="needs symlinks, modes and dir_fd")


@pytest.fixture
def tmp_home(tmp_path, monkeypatch):
    user = tmp_path / "user"
    user.mkdir()
    for key, sub in (("HOME", "user"), ("USERPROFILE", "user"), ("CLAUDE_CONFIG_DIR", "claude"),
                     ("CODEX_HOME", "codex"), ("TOKEN_OPTIMIZER_PLUGIN_DATA", "data")):
        monkeypatch.setenv(key, str(tmp_path / sub))
    for key in list(os.environ):
        if key.startswith("JCODE_") or key == "TOKEN_OPTIMIZER_JCODE_HOME":
            monkeypatch.delenv(key, raising=False)
    if os.name == "posix" and os.path.exists("/usr/bin/python3"):
        monkeypatch.setenv("TOKEN_OPTIMIZER_PYTHON", "/usr/bin/python3")
    return tmp_path


def _profile(root: Path, config: str = "") -> Path:
    home = root / "prof"
    home.mkdir()
    if config:
        (home / "config.toml").write_text(config, encoding="utf-8")
    return home


# --- H11: a save racing the swap stays in the live file -----------------------

@posix_only
@pytest.mark.parametrize("dir_fd", [True, False])
def test_settings_saved_during_the_swap_are_not_lost(tmp_home, monkeypatch, dir_fd):
    monkeypatch.setattr(state, "HAS_DIR_FD", dir_fd and state.HAS_DIR_FD)
    original = "[ui]\ntheme = 'dark'\n"
    edited = b"[ui]\ntheme = 'saved-by-editor'\n"
    home = _profile(tmp_home, original)
    real_raw = inst._config_raw

    def raw_then_editor_saves(h, path):
        got = real_raw(h, path)
        if sys._getframe(1).f_code.co_name == "_apply":  # the last check before the write
            (home / "config.toml").write_bytes(edited)
        return got

    monkeypatch.setattr(inst, "_config_raw", raw_then_editor_saves)
    with pytest.raises(RuntimeError, match="changed while this ran"):
        inst.install(home=home)
    assert (home / "config.toml").read_bytes() == edited
    backups = state.data_dir(home) / "backups"
    kept = [p.read_bytes() for p in backups.iterdir()] if backups.exists() else []
    assert edited in kept or not kept


@posix_only
def test_settings_created_after_the_move_aside_are_kept(tmp_home, monkeypatch):
    original = b"[ui]\ntheme = 'dark'\n"
    newer = b"[ui]\ntheme = 'newer'\n"
    home = _profile(tmp_home, original.decode())
    real_read = state.read_file

    def read_then_editor_recreates(h, target, **kw):
        got = real_read(h, target, **kw)
        if "backups" in str(target):
            (home / "config.toml").write_bytes(newer)
        return got

    monkeypatch.setattr(state, "read_file", read_then_editor_recreates)
    with pytest.raises(RuntimeError, match="was created while this ran"):
        inst.install(home=home)
    assert (home / "config.toml").read_bytes() == newer
    assert [p.read_bytes() for p in (state.data_dir(home) / "backups").iterdir()] == [original]


@posix_only
def test_plain_install_still_backs_up_and_writes(tmp_home):
    original = "[ui]\ntheme = 'dark'\n"
    home = _profile(tmp_home, original)
    r = inst.install(home=home)
    assert Path(r["backup"]).read_text() == original
    assert "turn_end" in inst._toml_loads((home / "config.toml").read_text())["hooks"]


# --- H19: a matching name is not proof of ownership ----------------------------

@posix_only
def test_install_preserves_a_users_file_with_a_payload_name(tmp_home):
    home = _profile(tmp_home)
    plugin = state.plugin_dir(home)
    plugin.mkdir(parents=True)
    (plugin / "runtime_env.py").write_bytes(b"# my own helper\n")
    with pytest.raises(RuntimeError, match="runtime_env.py"):
        inst.install(home=home)
    assert (plugin / "runtime_env.py").read_bytes() == b"# my own helper\n"
    assert not (home / "config.toml").exists()


@posix_only
def test_edited_bridge_survives_reinstall_and_uninstall(tmp_home):
    home = _profile(tmp_home)
    inst.install(home=home)
    bridge = state.plugin_dir(home) / inst.BRIDGE_NAME
    bridge.write_bytes(bridge.read_bytes() + b"# my local tweak\n")
    mine = bridge.read_bytes()
    with pytest.raises(RuntimeError, match=inst.BRIDGE_NAME):
        inst.install(home=home)
    assert bridge.read_bytes() == mine
    r = inst.uninstall(home=home)
    assert bridge.read_bytes() == mine
    assert inst.BRIDGE_NAME in r["plugin_removal"]["kept"]
    assert not (state.plugin_dir(home) / "jcode_state.py").exists()


@posix_only
def test_unchanged_install_upgrades_and_uninstalls(tmp_home):
    home = _profile(tmp_home)
    inst.install(home=home)
    inst.install(home=home)  # our own unchanged files are replaced
    r = inst.uninstall(home=home)
    assert sorted(r["plugin_removal"]["removed"]) == sorted(inst.PAYLOAD_MODULES)
    assert not state.plugin_dir(home).exists()


# --- N9: the saved interpreter's whole chain is checked -------------------------

def _fake_python(folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    py = folder / "python3"
    py.write_bytes(b"#!/bin/sh\n")
    py.chmod(0o755)
    return py


@posix_only
def test_interpreter_under_a_writable_ancestor_is_not_saved(tmp_home, monkeypatch):
    shared = tmp_home / "shared"
    shared.mkdir()
    py = _fake_python(shared / "sub" / "bin")
    shared.chmod(0o777)
    assert py_trust.py_path_is_trusted(str(py))  # only the folder above it is open
    monkeypatch.setenv("TOKEN_OPTIMIZER_PYTHON", str(py))
    try:
        chosen = inst._resolve_safe_python()
    except RuntimeError:
        chosen = None
    assert chosen != str(py)


@posix_only
def test_chain_check_walks_dotdot_after_a_link_like_the_os(tmp_path):
    safe = tmp_path / "safe"
    shared = tmp_path / "shared"
    safe.mkdir()
    shared.mkdir()
    _fake_python(safe)
    (shared / "sub").mkdir()
    _fake_python(shared)  # what exec() reaches: shared/sub/.. -> shared
    shared.chmod(0o777)
    (safe / "lnk").symlink_to(shared / "sub")
    path = str(safe / "lnk") + "/../python3"
    assert os.path.realpath(path) == str(shared / "python3")
    assert py_trust.py_link_chain_reason(path) is not None


@posix_only
def test_chain_check_still_accepts_a_clean_dotdot(tmp_path):
    safe = tmp_path / "safe"
    (safe / "bin").mkdir(parents=True)
    _fake_python(safe)
    assert py_trust.py_link_chain_reason(str(safe / "bin") + "/../python3") is None
