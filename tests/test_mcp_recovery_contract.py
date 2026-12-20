"""MCP replacements must resolve to the exact result even after later calls."""
import io
import json
import os
import shlex
import sqlite3
import subprocess
import sys
from contextlib import redirect_stdout
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import archive_result as archive
import refetch_fingerprint as fingerprint
import refetch_guard as guard

TOOL = "mcp__docs__version"
SESSION = "3c43ab11-12bb-41c3-8ad1-3e39d22bb920"
BODY = "line of output\n" * 700 + "FINAL"


@pytest.fixture
def hooks(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TOKEN_OPTIMIZER_RUNTIME", "claude")
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(tmp_path))
    monkeypatch.setattr(archive, "SNAPSHOT_DIR", tmp_path)
    monkeypatch.setattr(archive, "TRENDS_DB", tmp_path / "trends.db")
    monkeypatch.setattr(guard, "resolve_snapshot_dir", lambda: tmp_path)
    monkeypatch.setattr(guard, "context_reset_at", lambda sid: 0)

    def run(response=BODY, tid="call", sid=SESSION, pre=False, **extra):
        event = dict(tool_name=TOOL, tool_input={}, tool_use_id=tid, session_id=sid, tool_response=response)
        event.update(extra)
        module = guard if pre else archive
        monkeypatch.setattr(module, "read_stdin_hook_input", lambda size: event)
        out = io.StringIO()
        with redirect_stdout(out):
            if pre:
                guard.refetch_guard()
            else:
                archive.archive_result(quiet=True)
        return json.loads(out.getvalue() or "{}").get("hookSpecificOutput", {})

    return run


@pytest.mark.parametrize("response", [
    {"content": [{"type": "text", "text": BODY}], "isError": True},
    {"content": [{"type": "text", "text": BODY}], "nextCursor": "more"},
    {"content": [{"type": "text", "text": BODY}], "structuredContent": {"status": 1}},
    [{"type": "text", "text": BODY}, {"type": "resource", "resource": {"blob": "AA=="}}],
    {"type": "text", "text": BODY, "annotations": {"priority": 1}},
    {"content": [{"type": "text", "text": BODY}], "cursor": "more"},
    [{"type": "text", "text": BODY}, {"type": "text", "text": "second"}],
    {"error": BODY},
    {"blob": BODY},
    BODY + "\x00",
])
def test_no_lossy_replacement(hooks, response):
    assert "updatedMCPToolOutput" not in hooks(response)


def test_new_exemption_overrides_old_pair(hooks, monkeypatch):
    for tid in ("first", "second"):
        assert "updatedMCPToolOutput" in hooks(tid=tid)
    assert hooks(pre=True)["permissionDecision"] == "deny"
    monkeypatch.setenv("TOKEN_OPTIMIZER_ARCHIVE_EXEMPT_TOOLS", "mcp__docs__*")
    assert "permissionDecision" not in hooks(pre=True)


def test_recovery_hint_starts_bounded(hooks):
    hint = hooks()["updatedMCPToolOutput"]
    assert "expand " in hint and "--lines" in hint
    assert hint.count("measure.py") == 1


def test_exemption_applies_to_legacy_manifest_without_learning_history(tmp_path, monkeypatch):
    from test_media_and_live_state_guards import _guard, _seed_manifest
    tool = "mcp__github__get_file_contents"
    _seed_manifest(tmp_path, tool, {}, "bare", age_seconds=2)
    assert _guard(tmp_path, tool, {}) is None
    assert _guard(tmp_path, tool, {}, TOKEN_OPTIMIZER_ARCHIVE_EXEMPT_DEFAULTS="off") == "deny"
    assert _guard(tmp_path, tool, {}, TOKEN_OPTIMIZER_ARCHIVE_EXEMPT_DEFAULTS="off",
                  TOKEN_OPTIMIZER_ARCHIVE_EXEMPT_TOOLS="mcp__github__*") is None


def test_a_new_session_cannot_spend_capacity_reserved_by_another(hooks, tmp_path, monkeypatch):
    monkeypatch.setenv("TOKEN_OPTIMIZER_ARCHIVE_RETENTION_MAX_FILES", "5")
    argv = command(hooks())
    assert not hooks(sid="other-session")
    assert not (tmp_path / "tool-archive" / "other-session" / "manifest.jsonl").exists()
    archive.cleanup_old_archives()
    assert expand(argv[:-2]) == BODY


def test_ambiguous_plugin_roots_disable_refetch(hooks, tmp_path, monkeypatch):
    import plugin_env
    command(hooks(tid="first"))
    argv = command(hooks(tid="second"))
    sibling = tmp_path / "other-identity"
    directory = sibling / "tool-archive" / SESSION
    directory.mkdir(parents=True)
    (directory / (argv[5] + ".json")).write_text('{"response":"wrong"}')
    monkeypatch.setattr(plugin_env, "snapshot_dir_candidates", lambda: [sibling, tmp_path])
    assert not hooks(tid="second")
    assert "permissionDecision" not in hooks(pre=True)


def test_long_recovery_path_can_erase_savings(monkeypatch):
    from _measure.mcp_archive_tripwire import replacement_for
    monkeypatch.setattr(fingerprint, "recovery_command", lambda *args: "x" * 4000)
    assert replacement_for("x" * 8192, "call", SESSION, "claude", False, None) is None


def command(result):
    return shlex.split(result["updatedMCPToolOutput"].splitlines()[-2])


def expand(argv):
    proc = subprocess.run(argv, text=True, encoding="utf-8", capture_output=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


def test_duplicate_ids_recover_exact_bodies_across_sessions_and_arguments(hooks):
    bodies = [BODY + "A", BODY + "B", BODY + "C"]
    commands = [command(hooks(body, tid="-sensor", sid=sid, tool_input={"q": i}))
                for i, (sid, body) in enumerate(zip(("abc", SESSION, SESSION), bodies))]
    assert len({c[c.index("expand") + 1] for c in commands}) == 3
    for argv, body in zip(commands, bodies):
        assert argv[2:5] == ["--runtime", "claude", "expand"]
        assert "--session" in argv and not argv[5].startswith("-")
        assert argv[-2] == "--lines"
        assert expand(argv[:-2]) == body
    window = expand(commands[0])
    assert "line of output" in window and "FINAL" not in window and len(window) < len(BODY)


def test_single_line_is_really_bounded(hooks):
    body = "x" * 2000 + "MIDDLE" + "y" * 9000
    argv = command(hooks({"content": [{"type": "text", "text": body}], "isError": False}))
    assert argv[-4:] == ["--start", "1536", "--chars", "1200"]
    window = expand(argv)
    assert "MIDDLE" in window and len(window) < len(body)
    assert expand(argv[:-4]) == body


@pytest.mark.parametrize("action", ["corrupt", "missing", "same-length", "live", "demote", "live-env"])
def test_invalid_latest_evidence_never_revives_older_pair(hooks, tmp_path, monkeypatch, action):
    for key in ("first", "second", "latest"):
        argv = command(hooks(tid=key))
    assert hooks(pre=True)["permissionDecision"] == "deny"
    path = tmp_path / "tool-archive" / SESSION / (argv[5] + ".json")
    if action == "live":
        assert not hooks("changed")
    elif action == "live-env":
        monkeypatch.setenv("TOKEN_OPTIMIZER_LIVE_STATE_TOOLS", TOOL)
    elif action == "demote":
        with sqlite3.connect(tmp_path / "trends.db") as db:
            db.execute("INSERT INTO mcp_archive_net_demotions VALUES (?,1,20,1,1,1)", (TOOL,))
            assert db.execute("SELECT tool FROM mcp_archive_net_demotions").fetchone() == (TOOL,)
    elif action == "same-length":
        path.write_text(path.read_text().replace("FINAL", "OTHER"))
    elif action == "corrupt":
        path.write_text("{")
    else:
        path.unlink()
    assert "permissionDecision" not in hooks(pre=True)


@pytest.mark.parametrize("fault", ["disk-full", "corrupt", "missing-cli", "redacted", "error"])
def test_no_pointer_or_credit_on_loss(hooks, monkeypatch, tmp_path, fault):
    actual_write = archive._atomic_write_json

    def broken_write(path, data):
        if path.suffix == ".json":
            if fault == "disk-full":
                raise OSError(28, "full")
            data = '{"response":"wrong"}'
        actual_write(path, data)

    if fault == "missing-cli":
        monkeypatch.setattr(fingerprint, "measure_py_path", lambda: str(tmp_path / "measure.py"))
    elif fault == "redacted":
        monkeypatch.setattr(archive, "_redact_credentials", lambda value, **kw: value.replace("FINAL", "*****"))
    elif fault != "error":
        monkeypatch.setattr(archive, "_atomic_write_json", broken_write)
    monkeypatch.setattr(archive, "_log_savings_event", lambda *a, **kw: pytest.fail("unearned credit"))
    assert not hooks(is_error=fault == "error")
    assert "permissionDecision" not in hooks(pre=True)


def test_cursor_bridge_uses_installed_measure_locator(hooks, monkeypatch, tmp_path):
    bridge = tmp_path / "plugin"
    bridge.mkdir()
    monkeypatch.setattr(fingerprint, "__file__", str(bridge / "refetch_fingerprint.py"))
    monkeypatch.setenv("TOKEN_OPTIMIZER_RUNTIME", "cursor")
    assert not hooks()
    (bridge / "measure-path").write_text(str(SCRIPTS / "measure.py") + "\n")
    argv = command(hooks())
    assert argv[1:4] == [str(SCRIPTS / "measure.py"), "--runtime", "cursor"]
    assert expand(argv[:-2]) == BODY


def test_capacity_reserves_active_recovery_and_prunes_stale_search(hooks, monkeypatch, tmp_path):
    monkeypatch.setenv("TOKEN_OPTIMIZER_ARCHIVE_RETENTION_MAX_BYTES", "15000")
    argv = command(hooks(tid="kept"))
    assert not hooks(tid="too-big")
    assert not hooks(tool_name="Read", tid="read")
    directory = tmp_path / "tool-archive" / SESSION
    os.utime(directory / (argv[5] + ".json"), (1, 1))
    archive.cleanup_old_archives()
    assert expand(argv[:-2]) == BODY
    assert not (directory / "read.json").exists()
    assert [json.loads(s)["tool_use_id"] for s in (directory / "manifest.jsonl").read_text().splitlines()] == [argv[5]]
    with sqlite3.connect(tmp_path / "session-store" / (SESSION + ".db")) as db:
        assert db.execute("SELECT tool_use_id FROM tool_outputs").fetchall() == [(argv[5],)]
    os.utime(directory / ".active", (1, 1))
    os.utime(directory, (1, 1))
    assert archive.cleanup_old_archives() == 1
    with sqlite3.connect(tmp_path / "session-store" / (SESSION + ".db")) as db:
        assert db.execute("SELECT tool_use_id FROM tool_outputs").fetchall() == []
