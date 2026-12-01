#!/usr/bin/env python3
"""JCode installer: config.toml always holds complete old or new bytes and a\nsave racing the install is never lost (H11), payload
files are replaced or removed only when their digest proves they are ours (H19),
and the saved interpreter passes the full executed-chain check (N9).

All paths are temp folders; no real figures.
Run: python3 -m pytest tests/test_jcode_install_conflicts.py -v
"""

from __future__ import annotations

import errno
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
@pytest.mark.parametrize("dir_fd", [True, False])
def test_settings_saved_by_rename_before_the_comparison_are_kept(tmp_home, monkeypatch, dir_fd):
    """Replaces the H11 move-aside test: a save that renames a new file over
    config.toml after the backup and before the comparison is kept, untouched,
    and the refusal leaves no backup of ours behind."""
    monkeypatch.setattr(state, "HAS_DIR_FD", dir_fd and state.HAS_DIR_FD)
    original = b"[ui]\ntheme = 'dark'\n"
    newer = b"[ui]\ntheme = 'newer'\n"
    home = _profile(tmp_home, original.decode())
    _before_compare(monkeypatch, lambda: _save_by_rename(home, newer))
    with pytest.raises(RuntimeError, match="changed while this ran"):
        inst.install(home=home)
    assert (home / "config.toml").read_bytes() == newer
    assert _backups(home) == []
    assert _strays(home) == []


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


# --- H11: config.toml is complete, old or new, at every instant ---------------

OLD = b"[ui]\ntheme = 'dark'\n"


def _backups(home: Path) -> list:
    d = state.data_dir(home) / "backups"
    return sorted(p.read_bytes() for p in d.iterdir()) if d.exists() else []


def _strays(home: Path) -> list:
    return [p.name for p in home.iterdir() if p.name.endswith(".tmp")]


def _save_by_rename(home: Path, data: bytes) -> None:
    side = home / "editor-save.partial"
    side.write_bytes(data)
    os.rename(side, home / "config.toml")  # os.rename is not patched below


def _save_in_place(home: Path, data: bytes) -> None:
    with open(home / "config.toml", "r+b") as fh:
        fh.truncate(0)
        fh.write(data)


def _before_compare(monkeypatch, action) -> None:
    """Run ``action`` once, right before the installer's last read of
    config.toml (the comparison just ahead of the replace)."""
    real_read = state.read_file
    done = []

    def read(h, target, **kw):
        if (not done and Path(target).name == "config.toml"
                and sys._getframe(1).f_code.co_name == "replace_if_unchanged"):
            done.append(1)
            action()
        return real_read(h, target, **kw)

    monkeypatch.setattr(state, "read_file", read)


def _during_apply(monkeypatch):
    """A flag that is true only while _apply runs (config writing phase)."""
    flag = []
    real_apply = inst._apply

    def apply(*a, **kw):
        flag.append(1)
        try:
            return real_apply(*a, **kw)
        finally:
            flag.clear()

    monkeypatch.setattr(inst, "_apply", apply)
    return flag


def _assert_old_or_new(home: Path, *, allow_new: bool) -> bytes:
    data = (home / "config.toml").read_bytes()
    if data != OLD:
        assert allow_new and "turn_end" in inst._toml_loads(data.decode())["hooks"], data
    return data


@posix_only
@pytest.mark.parametrize("dir_fd", [True, False])
@pytest.mark.parametrize("exc", [PermissionError(errno.EPERM, "Operation not permitted"),
                                 OSError(errno.ENOTSUP, "Operation not supported")],
                         ids=["EPERM", "ENOTSUP"])
def test_no_hard_links_backs_up_from_the_planned_bytes(tmp_home, monkeypatch, dir_fd, exc):
    monkeypatch.setattr(state, "HAS_DIR_FD", dir_fd and state.HAS_DIR_FD)
    home = _profile(tmp_home, OLD.decode())

    def no_link(*a, **kw):
        raise exc

    monkeypatch.setattr(os, "link", no_link)
    r = inst.install(home=home)
    data = _assert_old_or_new(home, allow_new=True)
    assert data != OLD
    assert Path(r["backup"]).read_bytes() == OLD
    assert _strays(home) == []


@posix_only
@pytest.mark.parametrize("dir_fd", [True, False])
def test_replace_failing_leaves_the_old_file(tmp_home, monkeypatch, dir_fd):
    monkeypatch.setattr(state, "HAS_DIR_FD", dir_fd and state.HAS_DIR_FD)
    home = _profile(tmp_home, OLD.decode())
    real_replace = os.replace

    def replace(src, dst, *a, **kw):
        if str(dst).endswith("config.toml"):
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_replace(src, dst, *a, **kw)

    monkeypatch.setattr(os, "replace", replace)
    with pytest.raises(OSError):
        inst.install(home=home)
    assert (home / "config.toml").read_bytes() == OLD
    assert _strays(home) == []
    assert _backups(home) == []


_STEPS = ["open", "write", "fsync", "link", "backup-write", "compare", "replace"]


@posix_only
@pytest.mark.parametrize("dir_fd", [True, False])
@pytest.mark.parametrize("step", _STEPS)
def test_fault_at_each_step_leaves_the_old_file(tmp_home, monkeypatch, dir_fd, step):
    monkeypatch.setattr(state, "HAS_DIR_FD", dir_fd and state.HAS_DIR_FD)
    home = _profile(tmp_home, OLD.decode())
    flag = _during_apply(monkeypatch)
    boom = OSError(errno.EIO, f"injected at {step}")

    def fault(name, when=lambda *a, **kw: True):
        real = getattr(os, name)

        def wrapped(*a, **kw):
            if flag and when(*a, **kw):
                raise boom
            return real(*a, **kw)

        monkeypatch.setattr(os, name, wrapped)

    if step == "open":
        fault("open", lambda path, *a, **kw: str(path).endswith(".tmp"))
    elif step in ("write", "fsync", "link", "replace"):
        fault({"write": "write", "fsync": "fsync", "link": "link", "replace": "replace"}[step])
    elif step == "backup-write":
        monkeypatch.setattr(os, "link", lambda *a, **kw: (_ for _ in ()).throw(
            PermissionError(errno.EPERM, "no links")))
        fault("open", lambda path, *a, **kw: os.path.basename(str(path)).startswith("config.toml."))
    elif step == "compare":
        _before_compare(monkeypatch, lambda: (_ for _ in ()).throw(boom))
    with pytest.raises(OSError):
        inst.install(home=home)
    assert (home / "config.toml").read_bytes() == OLD
    assert _strays(home) == []
    assert _backups(home) == []


@posix_only
@pytest.mark.parametrize("dir_fd", [True, False])
@pytest.mark.parametrize("links", [True, False])
def test_config_is_complete_at_every_instant(tmp_home, monkeypatch, dir_fd, links):
    """A kill can land between any two file-system calls: probe config.toml
    before and after each one while the config is being written."""
    monkeypatch.setattr(state, "HAS_DIR_FD", dir_fd and state.HAS_DIR_FD)
    home = _profile(tmp_home, OLD.decode())
    flag = _during_apply(monkeypatch)
    seen = []
    busy = []

    def probe():
        if flag and not busy:
            busy.append(1)
            try:
                seen.append(_assert_old_or_new(home, allow_new=True))
            finally:
                busy.clear()

    if not links:
        monkeypatch.setattr(os, "link", lambda *a, **kw: (_ for _ in ()).throw(
            OSError(errno.ENOTSUP, "no links")))
    for name in ("open", "write", "fsync", "close", "link", "replace", "rename", "unlink",
                 "mkdir", "fchmod", "chmod"):
        real = getattr(os, name)

        def wrapped(*a, _real=real, **kw):
            probe()
            try:
                return _real(*a, **kw)
            finally:
                probe()

        monkeypatch.setattr(os, name, wrapped)
    inst.install(home=home)
    assert seen and seen[0] == OLD and seen[-1] != OLD
    _assert_old_or_new(home, allow_new=True)


@posix_only
@pytest.mark.parametrize("dir_fd", [True, False])
@pytest.mark.parametrize("links", [True, False])
def test_settings_saved_in_place_before_the_comparison_are_kept(tmp_home, monkeypatch, dir_fd,
                                                                 links):
    monkeypatch.setattr(state, "HAS_DIR_FD", dir_fd and state.HAS_DIR_FD)
    newer = b"[ui]\ntheme = 'saved-in-place'\n"
    home = _profile(tmp_home, OLD.decode())
    if not links:
        monkeypatch.setattr(os, "link", lambda *a, **kw: (_ for _ in ()).throw(
            PermissionError(errno.EPERM, "no links")))
    _before_compare(monkeypatch, lambda: _save_in_place(home, newer))
    with pytest.raises(RuntimeError, match="changed while this ran"):
        inst.install(home=home)
    assert (home / "config.toml").read_bytes() == newer
    assert _backups(home) == []
    assert _strays(home) == []


@posix_only
def test_backup_is_a_link_so_an_in_place_save_reaches_it(tmp_home, monkeypatch):
    home = _profile(tmp_home, OLD.decode())
    newer = b"[ui]\ntheme = 'saved-in-place'\n"
    real_link = os.link
    names = []

    def link(src, dst, *a, **kw):
        out = real_link(src, dst, *a, **kw)
        if os.path.basename(str(src)) == "config.toml":
            names.append(dst)
            _save_in_place(home, newer)  # after the backup, before the comparison
            backup = state.data_dir(home) / "backups" / os.path.basename(str(dst))
            assert backup.read_bytes() == newer  # the in-place save reached it
        return out

    monkeypatch.setattr(os, "link", link)
    with pytest.raises(RuntimeError, match="changed while this ran"):
        inst.install(home=home)
    assert names and (home / "config.toml").read_bytes() == newer
    assert _backups(home) == []
