"""Regression tests for locked configuration edits against disposable homes."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from contextlib import contextmanager, nullcontext
from pathlib import Path

import pytest

from helpers.measure_split import exec_source_module

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"


@pytest.fixture
def config(tmp_path, monkeypatch):
    for key in ("HOME", "USERPROFILE", "CLAUDE_CONFIG_DIR"):
        monkeypatch.setenv(key, str(tmp_path))
    monkeypatch.setenv("TOKEN_OPTIMIZER_RUNTIME", "claude")
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(tmp_path / "data"))
    monkeypatch.syspath_prepend(str(SCRIPTS))
    spec = importlib.util.spec_from_file_location("measure", SCRIPTS / "measure.py")
    mod = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "measure", mod)
    exec_source_module(mod)
    monkeypatch.setattr(mod, "runtime_home", lambda: tmp_path)
    monkeypatch.setattr(mod, "CONFIG_DIR", tmp_path / "data")
    monkeypatch.setattr(mod, "RUNTIME_DIR", tmp_path)
    monkeypatch.setattr(mod, "_is_foreign_runtime", lambda: False)
    monkeypatch.setattr(mod, "SETTINGS_PATH", tmp_path / "settings.json")
    monkeypatch.setattr(mod, "_SETTINGS_LOCK_PATH", tmp_path / ".settings.lock")
    monkeypatch.setattr(mod, "_CODEX_CONFIG_LOCK_PATH", tmp_path / ".config.lock")
    return mod, tmp_path / "config.toml"


@pytest.mark.parametrize("action", ["enable", "disable"])
def test_refuse_occupied_mcp_destination(config, action):
    mod, _ = config
    before = json.dumps({"mcpServers": {"x": {"command": "live"}},
                         "_disabledMcpServers": {"x": {"command": "other"}}})
    mod.SETTINGS_PATH.write_text(before)
    assert not mod._manage_mcp(action, "x")
    assert mod.SETTINGS_PATH.read_text() == before


def test_codex_mcp_stops_at_array_table(config):
    mod, path = config
    mod.detect_runtime = lambda: "codex"
    server = '[mcp_servers.x]\ncommand = "live"\n'
    skills = '[[skills.config]]\npath = "other"\nenabled = true\n'
    path.write_text(server + skills)
    assert mod._manage_codex_mcp("disable", "x")
    assert path.read_text() == server + "enabled = false\n" + skills


def test_codex_lock_denied_is_failure(config, monkeypatch):
    mod, path = config
    mod.detect_runtime = lambda: "codex"
    before = '[mcp_servers.x]\ncommand = "live"\n'
    path.write_text(before)
    monkeypatch.setattr(mod, "_codex_config_lock", lambda: nullcontext(False))
    assert not mod._manage_codex_mcp("disable", "x")
    assert path.read_text() == before


def test_unbound_codex_replacement_is_refused(config):
    mod, path = config
    mod.detect_runtime = lambda: "codex"
    before = 'model = "keep"\n'
    path.write_text(before)
    with pytest.raises(ValueError, match="unbound"):
        mod._write_codex_config('model = "stale"\n')
    assert path.read_text() == before


def test_claude_denied_lease_leaves_settings_untouched(config, monkeypatch):
    mod, _ = config
    before = '{"mcpServers":{"x":{"command":"keep"}}}'
    mod.SETTINGS_PATH.write_text(before)
    monkeypatch.setattr(mod, "_settings_lock", lambda **kwargs: nullcontext(False))
    assert not mod._manage_mcp("disable", "x")
    assert mod.SETTINGS_PATH.read_text() == before


def test_self_heal_rechecks_wipe_under_lease(config, monkeypatch):
    mod, _ = config
    path = mod.SETTINGS_PATH
    path.write_text(json.dumps({"model": "old", "permissions": {"allow": ["Read"]},
                                "mcpServers": {"a": {"command": "old"}}}))
    mod._maybe_self_heal_settings()
    assert "model" in mod._settings_read_highwater()
    path.write_text("{}")
    other = json.dumps({"permissions": {"deny": ["Read"]}, "mcpServers": {"a": {"command": "new"}}})

    @contextmanager
    def interleave(**kwargs):
        path.write_text(other)
        yield True

    monkeypatch.setattr(mod, "_settings_lock", interleave)
    mod._maybe_self_heal_settings()
    assert path.read_text() == other
    assert not (mod._settings_heal_dir() / "backups").exists()


def test_self_heal_preserves_present_machine_keys_and_backs_up_live_state(config, monkeypatch):
    mod, _ = config
    path = mod.SETTINGS_PATH
    path.write_text(json.dumps({"model": "opus", "mcpServers": {"a": {"command": "old"}}}))
    mod._maybe_self_heal_settings()
    path.write_text("{}")
    other = {"mcpServers": {"a": {"command": "new"}}}

    @contextmanager
    def interleave(**kwargs):
        path.write_text(json.dumps(other))
        yield True

    monkeypatch.setattr(mod, "_settings_lock", interleave)
    mod._maybe_self_heal_settings()
    assert json.loads(path.read_text()) == dict(other, model="opus")
    backup = mod._settings_heal_dir() / "backups" / "settings.json"
    assert json.loads(backup.read_text()) == other


def test_claude_moves_one_server_in_fresh_state(config, monkeypatch):
    mod, _ = config
    path = mod.SETTINGS_PATH
    path.write_text('{"mcpServers":{"x":{"command":"x"}}}')

    @contextmanager
    def interleave(**kwargs):
        path.write_text('{"mcpServers":{"x":{"command":"x"},"y":{"command":"keep"}}}')
        yield True

    monkeypatch.setattr(mod, "_settings_lock", interleave)
    assert mod._manage_mcp("disable", "x")
    assert json.loads(path.read_text()) == {
        "mcpServers": {"y": {"command": "keep"}}, "_disabledMcpServers": {"x": {"command": "x"}}}


@pytest.mark.parametrize("conflict", [False, True])
def test_snapshot_merge_preserves_sibling_or_refuses_collision(config, conflict):
    mod, _ = config
    path = mod.SETTINGS_PATH
    path.write_text('{"mcpServers":{"x":{"command":"x"}}}')
    mine, ok = mod._read_settings_for_write()
    assert ok
    mine["_disabledMcpServers"] = {"x": mine["mcpServers"].pop("x")}
    current = {"mcpServers": {"x": {"command": "x"}, "y": {"command": "keep"}},
               "_disabledMcpServers": {"z": {"command": "also keep"}}}
    if conflict:
        current["_disabledMcpServers"]["x"] = {"command": "other"}
    path.write_text(json.dumps(current))
    assert mod._write_settings_atomic(mine) is (not conflict)
    if not conflict:
        current["_disabledMcpServers"]["x"] = current["mcpServers"].pop("x")
    assert json.loads(path.read_text()) == current


def test_approval_binds_file_path_digest_entry_and_runtime(config):
    mod, _ = config
    from config_mutation import move_mcp
    path = mod.SETTINGS_PATH
    before = b'{"mcpServers":{"x":{"command":"approved"}}}'
    path.write_bytes(before)
    binding = dict(expected_path=path.resolve(), expected_sha256=hashlib.sha256(before).hexdigest(),
                   expected_server={"command": "approved"})
    for changes in (dict(expected_path=path.parent / "other.json"),
                    dict(expected_sha256=hashlib.sha256(before + b" ").hexdigest()),
                    dict(expected_server={"command": "other"})):
        assert not move_mcp(mod, "disable", "x", **{**binding, **changes})
        assert path.read_bytes() == before
    mod.detect_runtime = lambda: "codex"
    assert not move_mcp(mod, "disable", "x", **binding)
    mod.detect_runtime = lambda: "claude"
    assert move_mcp(mod, "disable", "x", **binding)
    assert not move_mcp(mod, "enable", "x", **binding)
    binding["expected_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    assert move_mcp(mod, "enable", "x", **binding)
    assert json.loads(path.read_bytes()) == json.loads(before)


def test_claude_late_edit_and_failed_persistence(config, monkeypatch):
    mod, _ = config
    path = mod.SETTINGS_PATH
    before = '{"mcpServers":{"x":{"command":"before"}}}'
    after = '{"mcpServers":{"x":{"command":"other"}}}'
    path.write_text(before)
    guard = mod._settings_write_guard

    def edit(*args):
        result = guard(*args)
        path.write_text(after)
        return result

    monkeypatch.setattr(mod, "_settings_write_guard", edit)
    assert not mod._manage_mcp("disable", "x")
    assert path.read_text() == after
    monkeypatch.setattr(mod, "_write_settings_atomic_locked", lambda *a, **k: True)
    assert not mod._manage_mcp("disable", "x")
    assert path.read_text() == after


def test_codex_interleaved_toggles_preserve_crlf_comments_and_quoted_names(config, monkeypatch):
    mod, path = config
    mod.detect_runtime = lambda: "codex"
    first = b'[mcp_servers.x]\r\nenabled = true\r\n'
    second = b'[mcp_servers."y.z"] # second\r\nenabled=true # keep\r\n'
    path.write_bytes(first + second)

    @contextmanager
    def interleave():
        path.write_bytes(first.replace(b"true", b"false") + second)
        yield True

    monkeypatch.setattr(mod, "_codex_config_lock", interleave)
    assert mod._manage_codex_mcp("disable", "y.z")
    assert path.read_bytes() == (first + second).replace(b"true", b"false")


@pytest.mark.parametrize("failure", ["read", "malformed", "invalid_utf8", "duplicate", "wrong_type"])
def test_codex_skill_refuses_unknown_or_ambiguous_config(config, monkeypatch, failure):
    mod, path = config
    mod.detect_runtime = lambda: "codex"
    target = path.parent / "SKILL.md"
    target.write_text("# sample")
    entry = ('[[skills.config]]\npath = ' + json.dumps(str(target)) + '\nenabled = true\n').encode()
    raw = {"read": b'model = "keep"\n', "malformed": b"[broken", "invalid_utf8": b"\xff",
           "duplicate": entry + entry, "wrong_type": entry.replace(b"true", b"1")}[failure]
    path.write_bytes(raw)
    read = Path.open

    def denied(self, *args, **kwargs):
        if self == path and failure == "read":
            raise PermissionError("denied")
        return read(self, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "open", denied)
        assert not mod._manage_codex_skill("disable", raw_path=str(target))
    assert path.read_bytes() == raw


def test_codex_skill_first_install_and_reenable(config):
    mod, path = config
    mod.detect_runtime = lambda: "codex"
    target = path.parent / "a#b" / "SKILL.md"
    target.parent.mkdir()
    target.write_text("# sample")
    assert mod._manage_codex_skill("disable", raw_path=str(target))
    first = path.read_bytes()
    assert mod.tomllib.loads(first.decode()) == {
        "skills": {"config": [{"path": str(target), "enabled": False}]}}
    assert mod._manage_codex_skill("enable", raw_path=str(target))
    assert path.read_bytes() == first.replace(b"false", b"true")


def test_codex_validates_candidate_and_persistence(config, monkeypatch):
    mod, path = config
    mod.detect_runtime = lambda: "codex"
    original = '[mcp_servers.x]\nenabled = true\n[other]\nenabled = true\n'
    path.write_text(original)
    with monkeypatch.context() as mp:
        mp.setattr(mod.codex_io, "_toggle", lambda *a: "enabled = false\n")
        assert not mod._manage_codex_mcp("disable", "x")
    assert path.read_text() == original
    monkeypatch.setattr(mod.codex_io, "atomic_write", lambda *a, **k: None)
    assert not mod._manage_codex_mcp("disable", "x")
    assert path.read_text() == original


def test_codex_rechecks_identity_after_staging(config, monkeypatch):
    mod, path = config
    mod.detect_runtime = lambda: "codex"
    path.write_text("[mcp_servers.x]\nenabled = true\n")
    other = 'model = "editor"\n'
    chmod = mod.os.chmod

    def edit_during_chmod(file, *args, **kwargs):
        if Path(file).name.startswith(".config.toml."):
            path.write_text(other)
        chmod(file, *args, **kwargs)

    monkeypatch.setattr(mod.os, "chmod", edit_during_chmod)
    assert not mod._manage_codex_mcp("disable", "x")
    assert path.read_text() == other
