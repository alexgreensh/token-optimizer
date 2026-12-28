"""Settings, dashboard and installer races reported in the second lane B review."""
import ast
import hmac
import http.server  # Define the real HTTPServer before mocking TCPServer.
import io
import json
import socket
import socketserver
import subprocess
import sys
from unittest.mock import MagicMock
from pathlib import Path

import pytest

from test_settings_checked_mutation import config


def _aliased_settings(mod, other, replacement):
    path = mod.SETTINGS_PATH
    original = path.with_name("first.json")
    original.write_text('{"model":"keep"}')
    path.symlink_to(original)
    other.write_text(replacement)

    def switch():
        path.unlink()
        path.symlink_to(other)

    return switch


def test_self_heal_never_transplants_another_targets_highwater(config):
    mod, other = config
    switch = _aliased_settings(mod, other, "{}")
    mod._maybe_self_heal_settings()
    assert mod._settings_read_highwater()["model"] == "keep"
    switch()
    mod._maybe_self_heal_settings()
    assert other.read_text() == "{}"


def test_self_heal_refuses_interleaved_metadata_and_values(config):
    mod, other = config
    switch = _aliased_settings(mod, other, '{"model":"second"}')
    mod._maybe_self_heal_settings()
    snapshot = mod._settings_heal_dir() / "highwater.json"
    first = snapshot.read_bytes()
    switch()
    mod._maybe_self_heal_settings()
    second = snapshot.read_bytes()
    assert first != second
    other.write_text("{}")
    snapshot.write_bytes(first)
    mod._maybe_self_heal_settings()
    assert other.read_text() == "{}"
    snapshot.write_bytes(second)
    mod._maybe_self_heal_settings()
    assert json.loads(other.read_text()) == {"model": "second"}


def test_settings_snapshot_switch_after_read_preserves_explicit_cleanup(config, monkeypatch):
    mod, other = config
    switch = _aliased_settings(mod, other, '{"cleanupPeriodDays":7}')
    read = mod._read_settings_json_checked

    def read_then_switch(**kwargs):
        result = read(**kwargs)
        switch()
        return result

    with monkeypatch.context() as mp:
        mp.setattr(mod, "_read_settings_json_checked", read_then_switch)
        data, ok = mod._read_settings_for_write()
    if ok and data and "cleanupPeriodDays" not in data:
        mod._write_settings_atomic(dict(data, cleanupPeriodDays=99999))
    assert json.loads(other.read_text()) == {"cleanupPeriodDays": 7}


def test_settings_snapshot_keeps_concurrent_cleanup_choice(config):
    mod, _ = config
    mod.SETTINGS_PATH.write_text('{"model":"keep"}')
    data, ok = mod._read_settings_for_write()
    assert ok
    mod.SETTINGS_PATH.write_text('{"model":"keep","cleanupPeriodDays":7}')
    mod._write_settings_atomic(dict(data, cleanupPeriodDays=99999))
    assert json.loads(mod.SETTINGS_PATH.read_text())["cleanupPeriodDays"] == 7


@pytest.fixture
def compact(config, monkeypatch):
    import codex_compact_prompt as module
    _, path = config
    monkeypatch.setattr(module, "codex_home", lambda: path.parent)
    prompt = module._prompt_path()
    prompt.parent.mkdir(exist_ok=True)
    prompt.write_bytes(b"user changes\r\n")
    return module, path, prompt


def test_compact_prompt_failed_config_commit_preserves_user_bytes(compact, monkeypatch):
    module, path, prompt = compact
    path.write_text('model = "keep"\n')
    write = module.codex_io.atomic_write

    def fail_config(target, *args, **kwargs):
        if Path(target) == path:
            raise OSError("config replace failed")
        return write(target, *args, **kwargs)

    monkeypatch.setattr(module.codex_io, "atomic_write", fail_config)
    with pytest.raises((OSError, ValueError)):
        module.install(force=True)
    assert prompt.read_bytes() == b"user changes\r\n"
    assert path.read_text() == 'model = "keep"\n'


def test_compact_prompt_uninstall_leaves_unmarked_reference_intact(compact):
    module, path, prompt = compact
    reference = f'experimental_compact_prompt_file = {json.dumps(str(prompt))}\n'
    path.write_text(reference)
    assert module.uninstall() == "noop"
    assert prompt.read_bytes() == b"user changes\r\n"
    assert path.read_text() == reference


def test_compact_prompt_failed_first_install_rolls_back_new_file(config, monkeypatch):
    import codex_compact_prompt as module
    _, path = config
    monkeypatch.setattr(module, "codex_home", lambda: path.parent)
    path.write_text('model = "keep"\n')
    replace = module.os.replace

    def fail_config(source, target):
        if Path(target) == path:
            raise OSError("config replace failed")
        return replace(source, target)

    monkeypatch.setattr(module.os, "replace", fail_config)
    with pytest.raises(OSError, match="config replace failed"):
        module.install()
    assert not module._prompt_path().exists()
    assert path.read_text() == 'model = "keep"\n'


def test_compact_prompt_uninstall_retains_edited_managed_file(compact):
    module, path, prompt = compact
    path.write_text(module._managed_block(prompt))
    assert module.plan_uninstall()["would_remove_prompt"] is False
    assert module.uninstall() == "removed"
    assert prompt.read_bytes() == b"user changes\r\n"
    assert module.MANAGED_BEGIN not in path.read_text()


def _dashboard_post(mod, monkeypatch, body, action="disable"):
    # Capture the real nested handler without opening a port.
    monkeypatch.setattr(mod, "_get_or_create_daemon_token", lambda: "fixture")
    monkeypatch.setattr(mod, "_read_daemon_token", lambda: "fixture")
    server = MagicMock()
    with monkeypatch.context() as mp:
        mp.setattr(socket, "socket", MagicMock())
        mp.setattr(socketserver, "TCPServer", server)
        mod._serve_dashboard(mod.SETTINGS_PATH, port=12345, host="127.0.0.1")
    handler = server.call_args.args[1]
    request = object.__new__(handler)
    request._require_loopback_peer = request._local_origin = lambda: True
    request.path = "/api/mcp/" + action
    payload = json.dumps(body).encode()
    request.rfile = io.BytesIO(payload)
    request.headers = {"Content-Length": str(len(payload)), "Host": "localhost:12345",
                       "X-TO-Token": "fixture"}
    response = {}
    request._json_response = lambda code, result: response.update(result)
    request.do_POST()
    return response


@pytest.mark.parametrize("runtime", ["claude", "codex"])
def test_dashboard_click_rejects_replacement_since_display(config, monkeypatch, runtime):
    mod, toml = config
    mod.detect_runtime = lambda: runtime
    path = toml if runtime == "codex" else mod.SETTINGS_PATH
    text = ('[mcp_servers.x]\ncommand = "worker"\n' if runtime == "codex"
            else '{"mcpServers":{"x":{"command":"worker"}}}')
    path.write_text(text)
    row, = mod._collect_management_data({})["mcp_servers"]["active"]
    assert row["command"] == "worker"
    body = {"name": row["name"], "binding": row.get("binding")}
    replacement = text.replace("worker", "replacement")
    path.write_text(replacement)
    assert not _dashboard_post(mod, monkeypatch, body)["ok"]
    assert path.read_text() == replacement
    assert not _dashboard_post(mod, monkeypatch, {"name": "x"})["ok"]
    path.write_text(text)
    assert _dashboard_post(mod, monkeypatch, body)["ok"]
    assert path.read_text() != text
    disabled, = mod._collect_management_data({})["mcp_servers"]["disabled"]
    assert not _dashboard_post(mod, monkeypatch, body, "enable")["ok"]
    assert _dashboard_post(mod, monkeypatch, {"name": "x", "binding": disabled["binding"]}, "enable")["ok"]


def test_dashboard_daemon_forwards_display_binding_to_cli(config, monkeypatch, capsys):
    mod, _ = config
    from _measure import cli
    mod.SETTINGS_PATH.write_text('{"mcpServers":{"x":{"command":"worker"}}}')
    row, = mod._collect_management_data({})["mcp_servers"]["active"]
    payload = json.dumps({"name": "x", "binding": row["binding"]}).encode()
    # Run the generated handler without starting its server or launching a process.
    tree = ast.parse(mod._generate_daemon_script())
    post, = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "do_POST"]
    namespace = dict(sys=sys, hmac=hmac, json=json, _NO_WINDOW=0, _read_token=lambda: "fixture",
                     _is_localhost_host=lambda host: True, _is_localhost_origin=lambda origin: True,
                     _resolve_measure_py=lambda: mod.__file__)
    exec(compile(ast.Module(body=[post], type_ignores=[]), "daemon", "exec"), namespace)
    request = MagicMock(path="/api/mcp/disable")
    request.headers = {"Origin": "http://localhost", "X-TO-Token": "fixture", "Content-Length": str(len(payload))}
    request.rfile = io.BytesIO(payload)
    run = MagicMock(return_value=MagicMock(stdout='{"ok":true}'))
    with monkeypatch.context() as mp:
        mp.setattr(subprocess, "run", run)
        namespace["do_POST"](request)
    argv = run.call_args.args[0][1:]
    assert argv[1:] == ["api-manage", "mcp/disable", "x", row["binding"]]
    monkeypatch.setattr(mod.sys, "argv", argv)
    monkeypatch.setattr(mod, "reexec_in_utf8_mode", lambda: None)
    monkeypatch.setattr(mod, "enforce_utf8_io", lambda: None)
    replacement = '{"mcpServers":{"x":{"command":"replacement"}}}'
    mod.SETTINGS_PATH.write_text(replacement)
    with pytest.raises(SystemExit) as exit_info:
        cli.main()
    assert exit_info.value.code == 0
    assert not json.loads(capsys.readouterr().out)["ok"]
    assert mod.SETTINGS_PATH.read_text() == replacement


def test_apply_safe_pending_mcp_undo_does_not_consume_receipt(config, monkeypatch):
    mod, _ = config
    from _measure import apply_safe
    path = mod.SETTINGS_PATH
    path.write_text('{"mcpServers":{"x":{"command":"approved"}}}')
    item = {"id": "unused_mcp:x", "kind": "unused_mcp", "tokens_per_request": 100,
            "mcp_binding": apply_safe._mcp_binding(path.resolve(), path.read_bytes())}
    monkeypatch.setattr(apply_safe, "build_plan", lambda _: {"items": [item]})
    append = apply_safe._append_receipt
    early = []

    def interleave(facade, row):
        append(facade, row)
        if row.get("status") == "pending":
            early.append(apply_safe.undo(facade, row["receipt_id"]))

    monkeypatch.setattr(apply_safe, "_append_receipt", interleave)
    result = apply_safe.apply(mod, {}, [item["id"]], apply_safe.plan_token([item]))
    assert result["ok"] and "x" in json.loads(path.read_text())["_disabledMcpServers"]
    assert len(early) == 1 and not early[0]["ok"]
    assert apply_safe.undo(mod, result["receipt"]["receipt_id"])["ok"]
    assert "x" in json.loads(path.read_text())["mcpServers"]


def test_apply_safe_legacy_mixed_receipt_restores_only_verifiable_items(config, monkeypatch):
    mod, _ = config
    from _measure import apply_safe
    server = {"x": {"command": "worker"}}
    backup = mod.SNAPSHOT_DIR / "apply-safe-backups/settings.json"
    backup.parent.mkdir(parents=True)
    backup.write_text(json.dumps({"mcpServers": server}))
    mod.SETTINGS_PATH.write_text(json.dumps({"_disabledMcpServers": server}))
    archive = mod.CLAUDE_DIR / "_backups/skills-archived-legacy/tool"
    archive.mkdir(parents=True)
    restored = []
    monkeypatch.setattr(mod, "_manage_skill", lambda action, name: restored.append((action, name)) or True)
    apply_safe._append_receipt(mod, {
        "receipt_id": "legacy", "status": "complete", "backup_path": str(backup),
        "items": [{"id": "unused_mcp:x", "kind": "unused_mcp", "undo_action": "enable", "ok": True},
                  {"id": "unused_skill:tool", "kind": "unused_skill", "undo_action": "restore",
                   "archive": str(archive), "ok": True}]})
    result = apply_safe.undo(mod, "legacy")
    assert not result["ok"]
    assert restored == [("restore", "tool")]
    assert {i["id"]: i["ok"] for i in result["items"]} == {"unused_skill:tool": True, "unused_mcp:x": False}
    assert json.loads(mod.SETTINGS_PATH.read_text()) == {"_disabledMcpServers": server}
    assert not apply_safe.undo(mod, "legacy")["ok"]
    assert restored == [("restore", "tool")]


@pytest.mark.parametrize("original", [None, "", 'model = "keep"\n'])
def test_codex_implicit_skill_enable_is_noop(config, original):
    mod, path = config
    mod.detect_runtime = lambda: "codex"
    skill = path.with_name("SKILL.md")
    skill.write_text("# active")
    if original is not None:
        path.write_text(original)
    assert mod._manage_codex_skill("enable", raw_path=str(skill))
    assert (path.read_text() if path.exists() else None) == original
