#!/usr/bin/env python3
"""JCode installer: pinned home, exact hook ownership, file-by-name removal,
bound bridge home, config race and untouched user hook text (5.13.86 review).

All paths are temp folders; every figure is invented.
Run: python3 -m pytest tests/test_jcode_install_ownership.py -v
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import jcode_doctor  # noqa: E402
import jcode_install as inst  # noqa: E402
import jcode_session as sess  # noqa: E402
import jcode_state as state  # noqa: E402

posix_only = pytest.mark.skipif(os.name != "posix", reason="needs symlinks and dir_fd")


@pytest.fixture
def tmp_home(tmp_path, monkeypatch):
    user = tmp_path / "user"
    user.mkdir()
    monkeypatch.setenv("HOME", str(user))
    monkeypatch.setenv("USERPROFILE", str(user))
    for key in ("JCODE_HOME", "TOKEN_OPTIMIZER_JCODE_HOME"):
        monkeypatch.delenv(key, raising=False)
    for key in list(os.environ):
        if key.startswith("JCODE_HOOK"):
            monkeypatch.delenv(key, raising=False)
    if os.name == "posix" and os.path.exists("/usr/bin/python3"):
        monkeypatch.setenv("TOKEN_OPTIMIZER_PYTHON", "/usr/bin/python3")
    return tmp_path


def _profile(root: Path, name: str, config: str = "") -> Path:
    home = root / name
    home.mkdir(parents=True)
    if config:
        (home / "config.toml").write_text(config, encoding="utf-8")
    return home


def _hooks(home: Path) -> dict:
    return inst._toml_loads((home / "config.toml").read_text(encoding="utf-8")).get("hooks", {})


# --- finding 3: one pinned home, verified handles ---------------------------

@posix_only
def test_home_link_swapped_after_pinning_redirects_nothing(tmp_home, monkeypatch):
    real = _profile(tmp_home, "real", "[ui]\ntheme = 'dark'\n")
    other = _profile(tmp_home, "other", "[ui]\ntheme = 'light'\n")
    link = tmp_home / "jlink"
    link.symlink_to(real, target_is_directory=True)
    real_lock = inst._lock

    def swap_then_lock(home):
        link.unlink()
        link.symlink_to(other, target_is_directory=True)
        return real_lock(home)

    monkeypatch.setattr(inst, "_lock", swap_then_lock)
    inst.install(home=link)
    assert (real / "token-optimizer" / "plugin" / inst.BRIDGE_NAME).is_file()
    assert inst.is_ours(_hooks(real)["turn_end"][0], inst.bridge_path(real), "turn_end")
    assert sorted(p.name for p in other.iterdir()) == ["config.toml"]
    assert (other / "config.toml").read_text() == "[ui]\ntheme = 'light'\n"


@posix_only
def test_config_swapped_to_a_link_after_the_check_is_not_read(tmp_home, monkeypatch):
    home = _profile(tmp_home, "prof", "[ui]\ntheme = 'dark'\n")
    secret = tmp_home / "elsewhere.toml"
    secret.write_text("[hooks]\nturn_end = 'from-elsewhere'\n")
    real_check = state.check_contained

    def check_then_swap(h, target, **kw):
        out = real_check(h, target, **kw)
        if Path(target).name == "config.toml" and not Path(target).is_symlink():
            Path(target).unlink()
            Path(target).symlink_to(secret)
        return out

    monkeypatch.setattr(state, "check_contained", check_then_swap)
    with pytest.raises(RuntimeError):
        inst._read_config(home, home / "config.toml")


@posix_only
def test_snapshot_swapped_to_a_link_after_the_check_is_not_read(tmp_home, monkeypatch):
    home = _profile(tmp_home, "prof")
    (home / "sessions").mkdir()
    snap = home / "sessions" / "s1.json"
    snap.write_text(json.dumps({"id": "s1", "messages": []}))
    outside = tmp_home / "outside.json"
    outside.write_text(json.dumps({"id": "s1", "messages": [
        {"id": "a", "role": "assistant", "token_usage": {"input_tokens": 7, "output_tokens": 3}}]}))
    real_check = state.check_contained

    def check_then_swap(h, target, **kw):
        out = real_check(h, target, **kw)
        if Path(target) == snap and not snap.is_symlink():
            snap.unlink()
            snap.symlink_to(outside)
        return out

    monkeypatch.setattr(state, "check_contained", check_then_swap)
    assert sess.read_session(snap, home=home) is None


def test_relative_home_registers_an_absolute_bridge(tmp_home, monkeypatch):
    _profile(tmp_home, "rel")
    monkeypatch.chdir(tmp_home)
    inst.install(home=Path("rel"))
    argv = inst.shlex.split(_hooks(tmp_home / "rel")["turn_end"][0])
    assert Path(argv[1]).is_absolute()
    assert Path(argv[1]) == (tmp_home / "rel").resolve() / "token-optimizer" / "plugin" / inst.BRIDGE_NAME


# --- finding 4: exact ownership, removal by name ----------------------------

def test_another_profiles_bridge_is_never_ours(tmp_home):
    def bridge_of(h):
        return h.resolve() / "token-optimizer" / "plugin" / inst.BRIDGE_NAME

    other = inst.hook_command("/usr/bin/python3", bridge_of(_profile(tmp_home, "other")), "turn_end")
    home = _profile(tmp_home, "prof")
    wrong_event = inst.hook_command("/usr/bin/python3", bridge_of(home), "session_end")
    cfg = "[hooks]\nturn_end = [" + inst._toml_str(other) + ", " + inst._toml_str(wrong_event) + "]\n"
    (home / "config.toml").write_text(cfg)
    inst.install(home=home)
    hooks = _hooks(home)
    assert hooks["turn_end"][:2] == [other, wrong_event]
    assert len(hooks["turn_end"]) == 3
    inst.uninstall(home=home)
    assert _hooks(home)["turn_end"] == [other, wrong_event]


@posix_only
def test_uninstall_keeps_user_files_in_the_plugin_folder(tmp_home):
    home = _profile(tmp_home, "prof")
    inst.install(home=home)
    plugin = state.plugin_dir(home)
    (plugin / "my-notes.txt").write_text("mine")
    cache = plugin / "__pycache__"
    cache.mkdir()
    (cache / "jcode_state.cpython-311.pyc").write_bytes(b"x")
    r = inst.uninstall(home=home)
    assert (plugin / "my-notes.txt").read_text() == "mine"
    assert not any((plugin / m).exists() for m in inst.PAYLOAD_MODULES)
    assert not cache.exists()
    assert r["plugin_removal"]["kept"] == ["my-notes.txt"]
    (plugin / "my-notes.txt").unlink()
    inst.install(home=home)
    inst.uninstall(home=home)
    assert not plugin.exists()


# --- finding 20: the installed bridge keeps its --home ----------------------

@posix_only
def test_bridge_records_into_the_home_it_was_installed_in(tmp_home):
    mounted = _profile(tmp_home / "mnt", "profile")  # outside $HOME, so env cannot name it
    inst.install(home=mounted)
    argv = inst.shlex.split(_hooks(mounted)["turn_end"][0])
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("JCODE") and k != "TOKEN_OPTIMIZER_JCODE_HOME"}
    env.update({"JCODE_HOOK_EVENT": "turn_end", "JCODE_HOOK_SESSION_ID": "s_1",
                "JCODE_HOOK_INPUT_TOKENS": "11", "JCODE_HOOK_OUTPUT_TOKENS": "4"})
    run = subprocess.run(argv, env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
    assert run.returncode == 0, run.stderr
    rows = state.ledger_rows(mounted)
    assert len(rows) == 1 and rows[0]["usage"]["input_tokens"] == 11
    assert not (Path(os.environ["HOME"]) / ".jcode").exists()
    checks = {c["name"]: c["status"] for c in jcode_doctor.run_checks(home=mounted, env={})}
    assert checks["hook turn_end"] == "pass" and checks["turn_end ledger"] == "pass"


# --- finding 22: config changed mid-run, unique backups ---------------------

def test_config_edit_during_payload_copy_is_not_overwritten(tmp_home, monkeypatch):
    home = _profile(tmp_home, "prof", "[ui]\ntheme = 'dark'\n")
    real_write = state.write_file
    edited = "[ui]\ntheme = 'edited-meanwhile'\n"

    def write_and_user_edits(h, target, data, mode):
        if Path(target).name == inst.PAYLOAD_MODULES[0]:
            (home / "config.toml").write_text(edited)
        return real_write(h, target, data, mode)

    monkeypatch.setattr(state, "write_file", write_and_user_edits)
    with pytest.raises(RuntimeError, match="changed while this ran"):
        inst.install(home=home)
    assert (home / "config.toml").read_text() == edited


def test_two_changes_in_one_second_keep_both_backups(tmp_home, monkeypatch):
    original = "[ui]\ntheme = 'dark'\n"
    home = _profile(tmp_home, "prof", original)
    monkeypatch.setattr(inst.time, "time", lambda: 1_700_000_000.0)
    first = inst.install(home=home)["backup"]
    second = inst.uninstall(home=home)["backup"]
    assert first != second
    assert Path(first).read_text() == original
    assert len(list((state.data_dir(home) / "backups").iterdir())) == 2


# --- finding 31: untouched hook text stays as written -----------------------

USER_ONLY = """[hooks]
turn_end = "~/bin/notify"   # ping me
session_end = []
"""


def test_uninstall_without_our_hooks_leaves_config_byte_identical(tmp_home):
    home = _profile(tmp_home, "prof", USER_ONLY)
    r = inst.uninstall(home=home)
    assert not r["changed"]
    assert (home / "config.toml").read_text() == USER_ONLY


def test_edited_line_keeps_its_comment_and_untouched_keys_stay(tmp_home):
    home = _profile(tmp_home, "prof", USER_ONLY)
    inst.install(home=home)
    text = (home / "config.toml").read_text()
    assert "# ping me" in text
    inst.uninstall(home=home)
    text = (home / "config.toml").read_text()
    assert "# ping me" in text and "~/bin/notify" in text
    assert _hooks(home)["turn_end"] == ["~/bin/notify"]
