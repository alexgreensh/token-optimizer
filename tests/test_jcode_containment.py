#!/usr/bin/env python3
"""JCode path containment: install, uninstall, state writer, lock, ledger reader.

Every directory from the jcode home down to a target must be a real folder,
never a symlink or a Windows junction; the home itself may be a link. Each
test puts a canary in a folder outside the jcode home and checks it survives
(and that config.toml is byte-for-byte untouched on a refusal).

Run: python3 -m pytest tests/test_jcode_containment.py -v
"""

from __future__ import annotations

import json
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


def _swap_data_dir_after_check(env, monkeypatch):
    real_check = state.check_contained

    def check_then_swap(home, target, **kw):
        out = real_check(home, target, **kw)
        data = state.data_dir(home)
        if not data.is_symlink():
            data.rename(env.tmp / "moved-away")
            link(data, env.outside)
        return out

    monkeypatch.setattr(state, "check_contained", check_then_swap)


def _payload_in(folder: Path):
    folder.mkdir(parents=True, exist_ok=True)
    for name in inst.PAYLOAD_MODULES:
        (folder / name).write_text("# payload\n", encoding="utf-8")


def test_remove_files_holds_the_folder_by_fd_against_a_late_swap(env, monkeypatch):
    if not state.HAS_DIR_FD:
        pytest.skip("dir_fd removal needs POSIX")
    plugin = state.plugin_dir(env.home)
    _payload_in(plugin)
    _payload_in(env.outside / "plugin")
    _swap_data_dir_after_check(env, monkeypatch)
    before = snapshot(env.outside)
    with pytest.raises(state.ContainmentError):
        state.remove_files(env.home, plugin, inst.PAYLOAD_MODULES)
    assert_untouched(env, before, CONFIG)


def test_without_dir_fd_the_files_are_left_in_place(env, monkeypatch):
    """Where removal cannot hold the folder by handle (Windows, no dir_fd),
    nothing is removed, so a parent swapped after the check redirects nothing."""
    plugin = state.plugin_dir(env.home)
    _payload_in(plugin)
    _payload_in(env.outside / "plugin")
    monkeypatch.setattr(state, "HAS_DIR_FD", False)
    _swap_data_dir_after_check(env, monkeypatch)
    before = snapshot(env.outside)
    out = state.remove_files(env.home, plugin, inst.PAYLOAD_MODULES)
    assert out["left_in_place"] and not out["removed"]
    assert_untouched(env, before, CONFIG)


def test_write_file_without_dir_fd_still_refuses_links(env, monkeypatch):
    monkeypatch.setattr(state, "HAS_DIR_FD", False)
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


# --- follow-up: session store, normcase, fd leak, config link ---------------

def _fake_reparse_lstat(monkeypatch, target: Path, tag: int, mode: int):
    """Make os.lstat report ``target`` as a Windows reparse point whose st_mode
    is a plain dir/file: how a junction or a WSL symlink looks to Python on
    Windows, where Path.is_symlink() (S_ISLNK) does not see it."""
    real_lstat = os.lstat
    want = os.path.realpath(target)

    def lstat(path, *a, **kw):
        st = real_lstat(path, *a, **kw)
        if os.path.abspath(os.fspath(path)) == want and not a and not kw:
            return SimpleNamespace(st_mode=mode, st_reparse_tag=tag, st_file_attributes=0x410,
                                   st_size=st.st_size, st_mtime=st.st_mtime)
        return st

    monkeypatch.setattr(os, "lstat", lstat)


def _seed_session(folder: Path, sid: str = "s1") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    snap = folder / f"{sid}.json"
    snap.write_text(json.dumps({"id": sid, "messages": [
        {"role": "assistant", "id": "m1", "token_usage": {"input_tokens": 7, "output_tokens": 3}}]}))
    return snap


def test_session_store_refuses_a_junction_sessions_folder(env, monkeypatch):
    _seed_session(env.home / "sessions")
    _fake_reparse_lstat(monkeypatch, env.home / "sessions", 0xA0000003, 0o040755)
    assert sess.iter_snapshots(env.home) == []
    assert sess.collect(env.home) == []


def test_session_store_refuses_a_symlinked_sessions_folder(env, capsys):
    _seed_session(env.outside / "store")
    (env.home / "sessions").symlink_to(env.outside / "store", target_is_directory=True)
    before = snapshot(env.outside)
    assert sess.collect(env.home) == []
    assert capsys.readouterr().err == ""  # quiet
    assert snapshot(env.outside) == before  # read-only


def test_session_store_skips_a_linked_session_file(env, monkeypatch):
    good = _seed_session(env.home / "sessions", "good")
    bad = _seed_session(env.home / "sessions", "bad")
    _fake_reparse_lstat(monkeypatch, bad, 0xA000001D, 0o100644)  # WSL symlink, S_IFREG mode
    assert sess.iter_snapshots(env.home) == [good]
    assert [s["session_id"] for s in sess.collect(env.home)] == ["good"]


def test_session_store_skips_a_symlinked_session_file_and_journal(env):
    folder = env.home / "sessions"
    _seed_session(folder, "good")
    outside = _seed_session(env.outside / "store", "evil")
    (folder / "evil.json").symlink_to(outside)
    journal = env.outside / "store" / "good.journal.jsonl"
    journal.write_text(json.dumps({"append_messages": [{"role": "user", "id": "x"}]}) + "\n")
    (folder / "good.journal.jsonl").symlink_to(journal)
    got = sess.collect(env.home)
    assert [s["session_id"] for s in got] == ["good"]
    assert got[0]["journal_entries"] == 0  # linked journal not read


def test_containment_compares_paths_case_insensitively_on_windows(env, monkeypatch):
    import ntpath
    (env.home / "token-optimizer").mkdir()
    rhome = os.path.realpath(env.home)
    real_realpath = os.path.realpath

    def mixed_case_realpath(p, *a, **kw):
        out = real_realpath(p, *a, **kw)
        # NTFS hands back the on-disk casing, which can differ from the
        # casing the home was spelled with.
        return out.replace(rhome, rhome.upper(), 1) if out.startswith(rhome + os.sep) else out

    # Patches are scoped to the call so pytest's own reporting is unaffected.
    with monkeypatch.context() as m:
        m.setattr(os.path, "realpath", mixed_case_realpath)
        m.setattr(os.path, "normcase", ntpath.normcase)
        m.setattr(os.path, "commonpath", ntpath.commonpath)
        try:
            got = state.check_contained(env.home, env.home / "token-optimizer" / "x.json",
                                        final="file")
        except state.ContainmentError as exc:
            got = exc
    assert got == Path(rhome) / "token-optimizer" / "x.json", got


def test_read_jsonl_closes_fd_when_fstat_raises(env, monkeypatch):
    if not state.HAS_DIR_FD or not os.path.isdir("/proc/self/fd"):
        pytest.skip("needs the dir_fd read path and /proc/self/fd")
    ledger = state.data_dir(env.home) / state.LEDGER_NAME
    state.append_jsonl(ledger, {"event": "turn_end", "ts": 1}, home=env.home)
    opened = []
    real_open = os.open

    def tracking_open(*a, **kw):
        fd = real_open(*a, **kw)
        opened.append(fd)
        return fd

    def broken_fstat(fd):
        raise OSError(5, "I/O error")

    with monkeypatch.context() as m:
        m.setattr(os, "open", tracking_open)
        m.setattr(os, "fstat", broken_fstat)
        try:
            rows = state.read_jsonl(ledger, home=env.home)
        except OSError as exc:
            rows = exc
    assert rows == [], rows
    still_open = [fd for fd in opened if os.path.exists(f"/proc/self/fd/{fd}")]
    assert still_open == []


def test_symlinked_config_is_refused_by_the_containment_check(env, capsys):
    (env.home / "config.toml").rename(env.outside / "config.toml")
    (env.home / "config.toml").symlink_to(env.outside / "config.toml")
    before = snapshot(env.outside)
    assert inst.main(["install", "--home", str(env.home)]) == 1
    err = capsys.readouterr().err
    assert "config.toml is a symlink or junction" in err
    assert snapshot(env.outside) == before


def test_windows_pinned_removal_refuses_a_folder_swapped_after_the_check(env, monkeypatch):
    """Windows branch (no dir_fd): a swap after the check is refused before any
    delete, and the pin file never stays behind anywhere."""
    plugin = state.plugin_dir(env.home)
    _payload_in(plugin)
    _payload_in(env.outside / "plugin")
    monkeypatch.setattr(state, "HAS_DIR_FD", False)
    monkeypatch.setattr(state, "HAS_PIN_REMOVAL", True, raising=False)
    _swap_data_dir_after_check(env, monkeypatch)
    before = snapshot(env.outside)
    with pytest.raises(state.ContainmentError):
        state.remove_files(env.home, plugin, inst.PAYLOAD_MODULES)
    assert_untouched(env, before, CONFIG)
    assert sorted(p.name for p in (env.tmp / "moved-away" / "plugin").iterdir()) == sorted(inst.PAYLOAD_MODULES)
