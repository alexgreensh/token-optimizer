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


@pytest.mark.parametrize("folder", ["token-optimizer", "resume-checkpoint", "token-coach", "fleet-auditor"])
def test_codex_recovery_skill_cannot_be_disabled_by_path(config, folder):
    mod, path = config
    mod.detect_runtime = lambda: "codex"
    target = path.parent / "skills" / folder / "SKILL.md"
    target.parent.mkdir(parents=True)
    target.write_text("# Recovery")
    path.write_text('model = "keep"\n')
    assert not mod._manage_codex_skill("disable", raw_path=str(target))
    assert path.read_text() == 'model = "keep"\n'
    assert mod._is_own_tool_skill(str(target))
    assert mod._is_own_tool_skill(str(target).replace("/", "\\"))
    inventory = mod._collect_codex_skill_inventory({}, project=path.parent)
    assert not next(s for s in inventory["active"] if s["name"] == folder)["disable_cmd"]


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


def test_self_heal_binds_target_before_reconstruction(config, monkeypatch):
    mod, other = config
    path = mod.SETTINGS_PATH
    a = path.with_name("a.json")
    a.write_text('{"model":"keep"}')
    path.symlink_to(a)
    mod._maybe_self_heal_settings()
    assert mod._settings_read_highwater()["model"] == "keep"
    other.write_text("{}")
    a.write_text("{}")
    resolve = mod._settings_resolve_restore_value

    def switch(*args):
        path.unlink()
        path.symlink_to(other)
        return resolve(*args)

    monkeypatch.setattr(mod, "_settings_resolve_restore_value", switch)
    mod._maybe_self_heal_settings()
    assert path.resolve() == other.resolve()
    assert a.read_text() == other.read_text() == "{}"
    assert not (mod._settings_heal_dir() / "backups").exists()


def test_snapshot_merge_distinguishes_number_from_boolean(config):
    mod, _ = config
    path = mod.SETTINGS_PATH
    path.write_text('{"mcpServers":{"a":{"option":1},"b":{}}}')
    mine, ok = mod._read_settings_for_write()
    assert ok
    mine["mcpServers"]["b"]["command"] = "new"
    path.write_text('{"mcpServers":{"a":{"option":true},"b":{}}}')
    assert mod._write_settings_atomic(mine)
    saved = json.loads(path.read_bytes())["mcpServers"]
    assert saved["b"]["command"] == "new"
    assert saved["a"]["option"] is True


def test_codex_enable_respects_implicit_default(config, monkeypatch):
    mod, path = config
    mod.detect_runtime = lambda: "codex"
    original = b'[mcp_servers.x]\ncommand = "keep"\n'
    path.write_bytes(original)
    monkeypatch.setattr(mod.codex_io, "atomic_write", lambda *a, **k: pytest.fail("redundant write"))
    assert mod._manage_codex_mcp("enable", "x")
    assert path.read_bytes() == original


@pytest.fixture(params=["codex_statusline", "codex_compact_prompt"])
def installer(config, request, monkeypatch):
    mod, path = config
    mod.detect_runtime = lambda: "codex"
    module = __import__(request.param)
    monkeypatch.setattr(module, "codex_home", lambda: path.parent)
    monkeypatch.setattr(mod, "_CODEX_CONFIG_LOCK_PATH", path.parent / ".codex-config.lock")
    return module, mod, path


@pytest.mark.parametrize("bad", [b'model = "keep"\n# \xff', b'model = "keep"\n[broken'])
def test_codex_installer_refuses_unreadable_or_invalid(installer, bad):
    module, _, path = installer
    path.write_bytes(bad)
    with pytest.raises(ValueError):
        module.install()
    assert path.read_bytes() == bad
    assert not (path.parent / "token-optimizer/codex-compact-prompt.md").exists()


def test_codex_installer_shares_dashboard_lease(installer):
    module, mod, path = installer
    original = b'model = "keep"\n'
    path.write_bytes(original)
    with mod._codex_config_lock() as acquired:
        assert acquired
        with pytest.raises((OSError, ValueError)):
            module.install()
    assert path.read_bytes() == original


def test_codex_installer_preserves_interleaved_edit(installer, monkeypatch):
    module, _, path = installer
    path.write_bytes(b'model = "keep"\r\n')
    edited = b'model = "editor"\r\n'
    replace = module._replace_or_append_config

    def interleave(*args, **kwargs):
        path.write_bytes(edited)
        return replace(*args, **kwargs)

    monkeypatch.setattr(module, "_replace_or_append_config", interleave)
    with pytest.raises((OSError, ValueError)):
        module.install()
    assert path.read_bytes() == edited


def test_codex_reinstall_skips_identical_files(installer, monkeypatch):
    module, mod, path = installer
    path.write_bytes(b'model = "keep"\r\n')
    assert module.install() == "installed"
    before = path.read_bytes()
    monkeypatch.setattr(mod.codex_io, "atomic_write", lambda *a, **k: pytest.fail("redundant write"))
    assert module.install() == "updated"
    assert before.startswith(b'model = "keep"\r\n')
    assert path.read_bytes() == before


@pytest.mark.parametrize("undo", [False, True])
def test_apply_safe_binds_mcp_before_lease(config, monkeypatch, undo):
    mod, _ = config
    from _measure import apply_safe
    path = mod.SETTINGS_PATH
    path.write_text('{"mcpServers":{"x":{"command":"approved"}}}')
    item = {"id": "unused_mcp:x", "kind": "unused_mcp", "tokens_per_request": 100}
    item["mcp_binding"] = apply_safe._mcp_binding(path.resolve(), path.read_bytes())
    monkeypatch.setattr(apply_safe, "build_plan", lambda _: {"items": [item]})

    def apply():
        return apply_safe.apply(mod, {}, [item["id"]], apply_safe.plan_token([item]))

    if undo:
        result = apply()
        assert result["ok"]
        receipt = result["receipt"]["receipt_id"]
    group = "_disabledMcpServers" if undo else "mcpServers"
    replaced = json.dumps({group: {"x": {"command": "replacement"}}})

    @contextmanager
    def replace(**kwargs):
        path.write_text(replaced)
        yield True

    monkeypatch.setattr(mod, "_settings_lock", replace)
    result = apply_safe.undo(mod, receipt) if undo else apply()
    assert not result["ok"]
    assert path.read_text() == replaced


def test_apply_safe_token_covers_mcp_binding(config):
    from _measure import apply_safe
    item = {"id": "unused_mcp:x", "kind": "unused_mcp", "mcp_binding": "first"}
    assert apply_safe.plan_token([item]) != apply_safe.plan_token([dict(item, mcp_binding="second")])


def test_dashboard_refuses_same_name_replacement_before_lease(config, monkeypatch):
    mod, _ = config
    path = mod.SETTINGS_PATH
    path.write_text('{"mcpServers":{"x":{"option":1}}}')
    replacement = '{"mcpServers":{"x":{"option":true}}}'

    @contextmanager
    def replace(**kwargs):
        path.write_text(replacement)
        yield True

    monkeypatch.setattr(mod, "_settings_lock", replace)
    assert not mod._manage_mcp("disable", "x")
    assert path.read_text() == replacement


def test_codex_config_mutation_cannot_drop_unrelated_managed_keys(installer):
    module, _, path = installer
    original = f'{module.MANAGED_BEGIN}\nmodel = "keep"\n{module.MANAGED_END}\n'.encode()
    path.write_bytes(original)
    with pytest.raises(ValueError):
        module.install()
    assert path.read_bytes() == original


def test_codex_installer_denied_read_leaves_prompt_and_settings_untouched(installer, monkeypatch):
    module, mod, path = installer
    original = b'model = "keep"\n'
    path.write_bytes(original)

    def fail(_):
        raise PermissionError("cannot read")

    monkeypatch.setattr(mod.codex_io, "read_config_text", fail)
    with pytest.raises(ValueError, match="config.toml"):
        module.install()
    assert path.read_bytes() == original
    assert not (path.parent / "token-optimizer/codex-compact-prompt.md").exists()


def test_codex_uninstall_cannot_race_install(installer):
    module, mod, path = installer
    module.install()
    original = path.read_bytes()
    with mod._codex_config_lock() as acquired:
        assert acquired
        with pytest.raises(ValueError, match="busy"):
            module.uninstall()
    assert path.read_bytes() == original
    if hasattr(module, "_prompt_path"):
        assert module._prompt_path().is_file()
    assert module.uninstall() == "removed"
    assert module.MANAGED_BEGIN not in path.read_text()


def test_apply_safe_rejects_changed_target_with_identical_bytes(config, monkeypatch):
    mod, other = config
    from _measure import apply_safe
    path = mod.SETTINGS_PATH
    original = b'{"mcpServers":{"x":{"command":"approved"}}}'
    path.write_bytes(original)
    item = {"id": "unused_mcp:x", "kind": "unused_mcp", "tokens_per_request": 100,
            "mcp_binding": apply_safe._mcp_binding(path.resolve(), original)}
    monkeypatch.setattr(apply_safe, "build_plan", lambda _: {"items": [item]})
    path.rename(other)
    path.symlink_to(other)
    result = apply_safe.apply(mod, {}, [item["id"]], apply_safe.plan_token([item]))
    assert not result["ok"]
    assert other.read_bytes() == original


def test_undo_rejects_modified_server_even_before_lease(config, monkeypatch):
    mod, _ = config
    from _measure import apply_safe
    path = mod.SETTINGS_PATH
    original = b'{"mcpServers":{"x":{"option":1}}}'
    path.write_bytes(original)
    item = {"id": "unused_mcp:x", "kind": "unused_mcp", "tokens_per_request": 100,
            "mcp_binding": apply_safe._mcp_binding(path.resolve(), original)}
    monkeypatch.setattr(apply_safe, "build_plan", lambda _: {"items": [item]})
    result = apply_safe.apply(mod, {}, [item["id"]], apply_safe.plan_token([item]))
    assert result["ok"]
    edited = '{"_disabledMcpServers":{"x":{"option":true}}}'
    path.write_text(edited)
    assert not apply_safe.undo(mod, result["receipt"]["receipt_id"])["ok"]
    assert path.read_text() == edited
