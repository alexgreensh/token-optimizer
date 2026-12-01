#!/usr/bin/env python3
"""JCode path containment: install, uninstall, state writer, lock, ledger reader.

Every directory from the jcode home down to a target must be a real folder,
never a symlink or a Windows junction; the home itself may be a link. Each
test puts a canary in a folder outside the jcode home and checks it survives
(and that config.toml is byte-for-byte untouched on a refusal).

Run: python3 -m pytest tests/test_jcode_containment.py -v
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import jcode_doctor  # noqa: E402
import jcode_hook_bridge as bridge  # noqa: E402
import jcode_install as inst  # noqa: E402
import jcode_session as sess  # noqa: E402
import jcode_state as state  # noqa: E402

CONFIG = "# keep me\n[ui]\ntheme = 'dark'\n\n[hooks]\nturn_end = ['notify-send done']\n"


@pytest.fixture
def env(tmp_path, monkeypatch):
    if os.name != "posix":
        pytest.skip("needs symlink creation")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    jhome = tmp_path / ".jcode"
    jhome.mkdir()
    monkeypatch.setenv("JCODE_HOME", str(jhome))
    monkeypatch.delenv("TOKEN_OPTIMIZER_JCODE_HOME", raising=False)
    for key in list(os.environ):
        if key.startswith("JCODE_HOOK"):
            monkeypatch.delenv(key, raising=False)
    if os.path.exists("/usr/bin/python3"):
        monkeypatch.setenv("TOKEN_OPTIMIZER_PYTHON", "/usr/bin/python3")
    (jhome / "config.toml").write_text(CONFIG, encoding="utf-8")
    outside = tmp_path / "outside"
    (outside / "plugin").mkdir(parents=True)
    (outside / "canary.txt").write_text("canary", encoding="utf-8")
    (outside / "plugin" / "canary.txt").write_text("canary", encoding="utf-8")
    return SimpleNamespace(home=jhome, outside=outside, tmp=tmp_path)


def snapshot(root: Path) -> dict:
    out = {}
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            p = Path(dirpath) / name
            out[str(p.relative_to(root))] = p.read_bytes() if p.is_file() and not p.is_symlink() else None
    return out


def assert_untouched(e, before_outside: dict, config: str | bytes):
    assert (e.outside / "canary.txt").read_text() == "canary"
    assert (e.outside / "plugin" / "canary.txt").read_text() == "canary"
    assert snapshot(e.outside) == before_outside
    data = (e.home / "config.toml").read_bytes()
    assert data == (config.encode() if isinstance(config, str) else config)


def link(at: Path, to: Path):
    at.parent.mkdir(parents=True, exist_ok=True)
    at.symlink_to(to, target_is_directory=True)


INSTALL_LEVELS = ["token-optimizer", "token-optimizer/plugin", "token-optimizer/backups"]


@pytest.mark.parametrize("level", INSTALL_LEVELS)
def test_install_refuses_link_at_every_level(env, level, capsys):
    link(env.home / level, env.outside)
    before = snapshot(env.outside)
    assert inst.main(["install", "--home", str(env.home)]) == 1
    assert "symlink or junction" in capsys.readouterr().err
    assert_untouched(env, before, CONFIG)


@pytest.mark.parametrize("level", ["token-optimizer", "token-optimizer/plugin"])
def test_uninstall_refuses_link_at_every_level(env, level, capsys):
    assert inst.main(["install", "--home", str(env.home)]) == 0
    installed = (env.home / "config.toml").read_bytes()
    victim = env.home / level
    victim.rename(env.tmp / "moved-away")
    link(victim, env.outside)
    before = snapshot(env.outside)
    assert inst.main(["uninstall", "--home", str(env.home)]) == 1
    assert "symlink or junction" in capsys.readouterr().err
    assert_untouched(env, before, installed)


def test_lock_file_link_is_refused(env):
    (env.home / "token-optimizer").mkdir()
    (env.home / "token-optimizer" / ".install.lock").symlink_to(env.outside / "canary.txt")
    before = snapshot(env.outside)
    assert inst.main(["install", "--home", str(env.home)]) == 1
    assert_untouched(env, before, CONFIG)


@pytest.mark.parametrize("action", ["install", "uninstall"])
def test_link_swapped_in_between_plan_and_lock(env, monkeypatch, action):
    if action == "uninstall":
        assert inst.main(["install", "--home", str(env.home)]) == 0
    config = (env.home / "config.toml").read_bytes()
    real_lock = inst._lock

    def swapping_lock(home):
        data = state.data_dir(home)
        if data.exists():
            data.rename(env.tmp / "moved-away")
        link(data, env.outside)
        return real_lock(home)

    monkeypatch.setattr(inst, "_lock", swapping_lock)
    before = snapshot(env.outside)
    assert inst.main([action, "--home", str(env.home)]) == 1
    assert_untouched(env, before, config)


@pytest.mark.parametrize("kind", ["dangling", "loop"])
def test_dangling_and_looping_links_are_refused(env, kind, capsys):
    data = env.home / "token-optimizer"
    if kind == "dangling":
        data.symlink_to(env.outside / "missing")
    else:
        data.symlink_to(data)
    before = snapshot(env.outside)
    for action in ("install", "uninstall"):
        assert inst.main([action, "--home", str(env.home)]) == 1
    assert "symlink or junction" in capsys.readouterr().err
    assert not (env.outside / "missing").exists()
    assert_untouched(env, before, CONFIG)


def test_uninstall_after_refused_install(env):
    link(env.home / "token-optimizer" / "plugin", env.outside)
    before = snapshot(env.outside)
    assert inst.main(["install", "--home", str(env.home)]) == 1
    assert inst.main(["uninstall", "--home", str(env.home)]) == 1  # link still there
    assert_untouched(env, before, CONFIG)
    (env.home / "token-optimizer" / "plugin").unlink()  # the user fixes it by hand
    assert inst.main(["uninstall", "--home", str(env.home)]) == 0
    assert_untouched(env, before, CONFIG)  # nothing of ours was installed


def test_normal_install_and_uninstall_unchanged(env):
    before = snapshot(env.outside)
    assert inst.main(["install", "--home", str(env.home)]) == 0
    plugin = state.plugin_dir(env.home)
    assert sorted(p.name for p in plugin.iterdir()) == sorted(inst.PAYLOAD_MODULES)
    assert "jcode_hook_bridge.py turn_end" in (env.home / "config.toml").read_text()
    assert len(list((env.home / "token-optimizer" / "backups").iterdir())) == 1
    state.append_jsonl(state.data_dir(env.home) / state.LEDGER_NAME, {"event": "turn_end", "ts": 1},
                       home=env.home)
    assert inst.main(["uninstall", "--home", str(env.home)]) == 0
    assert not plugin.exists()
    assert state.ledger_rows(env.home) == [{"event": "turn_end", "ts": 1}]  # ledger kept
    assert_untouched(env, before, CONFIG)  # round trip is byte-identical


@pytest.mark.parametrize("kind", ["home-link", "dangling-home", "looping-home"])
def test_jcode_home_itself_may_be_a_link(env, kind, capsys):
    real = env.tmp / "dotfiles" / "jcode"
    real.mkdir(parents=True)
    (real / "config.toml").write_text(CONFIG, encoding="utf-8")
    home = env.tmp / ".jcode-link"
    if kind == "home-link":
        home.symlink_to(real, target_is_directory=True)
    elif kind == "dangling-home":
        home.symlink_to(env.tmp / "nowhere")
    else:
        home.symlink_to(home)
    before = snapshot(env.outside)
    if kind != "home-link":
        assert inst.main(["install", "--home", str(home)]) == 1
        assert "does not resolve" in capsys.readouterr().err
        assert not (env.tmp / "nowhere").exists()
        assert_untouched(env, before, CONFIG)
        return
    assert inst.main(["install", "--home", str(home)]) == 0
    assert (real / "token-optimizer" / "plugin" / inst.BRIDGE_NAME).is_file()
    assert inst.main(["uninstall", "--home", str(home)]) == 0
    assert not (real / "token-optimizer" / "plugin").exists()
    assert (real / "config.toml").read_text() == CONFIG
    assert_untouched(env, before, CONFIG)


def test_state_writer_and_ledger_reader_refuse_links(env, capsys):
    link(env.home / "token-optimizer", env.outside)
    (env.outside / state.LEDGER_NAME).write_text('{"event": "turn_end", "ts": 5}\n')
    before = snapshot(env.outside)
    assert bridge.handle("turn_end", {"JCODE_HOOK_INPUT_TOKENS": "1",
                                      "JCODE_HOOK_OUTPUT_TOKENS": "2"}) is False
    assert bridge.handle("session_start", {}) is False
    with pytest.raises(state.ContainmentError):
        state.ledger_rows(env.home)
    checks = {c["name"]: c for c in jcode_doctor.run_checks(home=env.home, env={})}
    assert checks["data folder"]["status"] == "fail"
    assert sess.main(["summary", "--home", str(env.home)]) == 1
    assert "symlink or junction" in capsys.readouterr().err
    assert_untouched(env, before, CONFIG)


def test_remove_tree_holds_parent_by_fd_against_a_late_swap(env, monkeypatch):
    if not state.RMTREE_DIR_FD:
        pytest.skip("rmtree(dir_fd=) needs POSIX and Python 3.11+")
    plugin = state.plugin_dir(env.home)
    plugin.mkdir(parents=True)
    real_check = state.check_contained

    def check_then_swap(home, target, **kw):
        out = real_check(home, target, **kw)
        data = state.data_dir(home)
        if not data.is_symlink():
            data.rename(env.tmp / "moved-away")
            link(data, env.outside)
        return out

    monkeypatch.setattr(state, "check_contained", check_then_swap)
    before = snapshot(env.outside)
    with pytest.raises(state.ContainmentError):
        state.remove_tree(env.home, plugin)
    assert_untouched(env, before, CONFIG)


def test_without_dir_fd_the_late_swap_gap_is_real(env, monkeypatch):
    """Documents what stays open where rmtree has no dir_fd (Windows,
    Python 3.9/3.10): a parent swapped after the check is followed."""
    plugin = state.plugin_dir(env.home)
    plugin.mkdir(parents=True)
    monkeypatch.setattr(state, "RMTREE_DIR_FD", False)
    real_check = state.check_contained

    def check_then_swap(home, target, **kw):
        out = real_check(home, target, **kw)
        data = state.data_dir(home)
        if not data.is_symlink():
            data.rename(env.tmp / "moved-away")
            link(data, env.outside)
        return out

    monkeypatch.setattr(state, "check_contained", check_then_swap)
    assert state.remove_tree(env.home, plugin) is True
    assert not (env.outside / "plugin").exists()  # the outside folder was deleted


def test_write_file_without_dir_fd_still_refuses_links(env, monkeypatch):
    monkeypatch.setattr(state, "HAS_DIR_FD", False)
    monkeypatch.setattr(state, "RMTREE_DIR_FD", False)
    before = snapshot(env.outside)
    assert inst.main(["install", "--home", str(env.home)]) == 0
    assert inst.main(["uninstall", "--home", str(env.home)]) == 0
    (env.home / "token-optimizer").rename(env.tmp / "moved-away")
    link(env.home / "token-optimizer", env.outside)
    assert inst.main(["install", "--home", str(env.home)]) == 1
    assert state.append_jsonl(env.home / "token-optimizer" / "x.jsonl", {}, home=env.home) is False
    assert_untouched(env, before, CONFIG)


@pytest.mark.parametrize("tag,attrs,is_link", [
    (0xA0000003, 0x410, True),   # IO_REPARSE_TAG_MOUNT_POINT (junction)
    (0xA000000C, 0x410, True),   # IO_REPARSE_TAG_SYMLINK
    (0xA000001D, 0x410, True),   # IO_REPARSE_TAG_LX_SYMLINK
    (0x9000001A, 0x410, False),  # IO_REPARSE_TAG_CLOUD_A (OneDrive folder in place)
    (0, 0x410, True),            # reparse point, tag unreadable: refuse
    (0, 0x10, False),            # plain directory
])
def test_windows_reparse_tags(tag, attrs, is_link):
    st = SimpleNamespace(st_mode=0o040755, st_reparse_tag=tag, st_file_attributes=attrs)
    assert state.is_link_stat(st) is is_link
