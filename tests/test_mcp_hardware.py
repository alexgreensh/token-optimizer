"""Exercise the real hooks across independent processes and sessions."""
import json

from test_hermes_parity import home, plugin  # noqa: F401 - plugin uses the isolated home fixture
from test_media_and_live_state_guards import REPEAT, SID, _hook, _post

TOOL = "mcp__hwlab__read_registers"
ARGS = {"bank": 3}


def read(root, key, value, session=SID):
    payload = _post(TOOL, "0" * 20000 + value, key, ARGS)
    payload["session_id"] = session
    return _hook("archive_result.py", payload, root)


def guard(root):
    return _hook("refetch_guard.py", {"hook_event_name": "PreToolUse",
                 "session_id": SID, "tool_name": TOOL, "tool_input": ARGS}, root)


def test_mcp_hardware_learns_live_across_sessions(tmp_path):
    first = read(tmp_path, "reg1", "1")
    assert "expand" in first and "fresh data" in first and "Do NOT call" not in first
    assert "deny" not in guard(tmp_path)
    assert not read(tmp_path, "reg2", "2", "another-session")
    assert not read(tmp_path, "reg3", "1")
    archives = tmp_path / "snap/tool-archive"
    only, = archives.glob("*/reg*.json")
    assert only.stem.startswith("reg1_mcp_") and json.loads(only.read_text())["host_key"] == "reg1"
    assert json.loads(guard(tmp_path))["hookSpecificOutput"].get("permissionDecision") is None


def test_hermes_missing_args_are_distinct_from_empty_args(plugin, monkeypatch):
    monkeypatch.setenv("TOKEN_OPTIMIZER_IMMUTABLE_MCP_TOOLS", TOOL)
    call = dict(tool_name=TOOL, session_id=SID, task_id="t")
    result = "register data\n" * 1000
    # Missing input can be archived, but cannot supply evidence of a repeat.
    for key, args in (("unknown", {}), ("known1", {"args": {}}), ("known2", {"args": {}})):
        assert plugin.on_pre_tool_call(**call, **args, tool_call_id=key) is None
        out = plugin.on_transform_tool_result(**call, **args, tool_call_id=key, result=result, status="ok")
        assert out and f"--runtime hermes expand {key}" in out
    assert plugin.on_pre_tool_call(**call, tool_call_id="missing") is None
    blocked = plugin.on_pre_tool_call(**call, args={}, tool_call_id="known3")
    assert blocked and blocked["action"] == "block"
    assert "--runtime hermes expand known2" in blocked["message"]


def test_duplicate_manifest_rows_do_not_prove_a_repeat(tmp_path):
    assert read(tmp_path, "reg1", "1")
    manifest = tmp_path / "snap/tool-archive" / SID / "manifest.jsonl"
    manifest.write_bytes(manifest.read_bytes() * 2)
    assert json.loads(guard(tmp_path))["hookSpecificOutput"].get("permissionDecision") is None


def test_guard_requires_identical_archive_bodies(tmp_path):
    assert read(tmp_path, "reg1", "1")
    # Older archives can predate live-tool learning. One differing byte
    # anywhere in the saved result must prevent the pointer.
    entry, = (tmp_path / "snap/tool-archive" / SID).glob("reg1_mcp_*.json")
    saved = json.loads(entry.read_text())
    saved["response"] = saved["response"][:-1] + "2"
    entry.write_text(json.dumps(saved))
    second = read(tmp_path, "reg2", "1")
    assert "expand" in second and REPEAT not in second
    assert json.loads(guard(tmp_path))["hookSpecificOutput"].get("permissionDecision") is None


def test_mcp_hardware_loop_requires_two_matching_results(tmp_path):
    first = read(tmp_path, "reg1", "1")
    assert "expand" in first and REPEAT not in first
    assert "deny" not in guard(tmp_path)
    # The second identical answer is delivered as a pointer; the call itself is never denied.
    assert REPEAT in read(tmp_path, "reg2", "1")
    assert json.loads(guard(tmp_path))["hookSpecificOutput"].get("permissionDecision") is None


def test_mcp_hardware_live_overrides_previous_loop(tmp_path):
    import sqlite3

    assert read(tmp_path, "r1", "1")
    assert read(tmp_path, "r2", "1")
    assert not read(tmp_path, "r3", "2", "other")
    with sqlite3.connect(tmp_path / "snap/mcp-live.sqlite3") as conn:
        assert conn.execute("SELECT tool FROM live").fetchall() == [(TOOL,)]
        assert conn.execute("SELECT * FROM seen").fetchall() == []
    assert json.loads(guard(tmp_path))["hookSpecificOutput"].get("permissionDecision") is None


def test_mcp_archive_break_even(tmp_path):
    import sqlite3

    def archive(length, key):
        return _hook("archive_result.py", _post(TOOL, "x" * length, key, {"bank": length}), tmp_path)

    assert archive(4607, "small") == ""
    assert archive(4608, "old-cutoff") == ""
    assert archive(8191, "below") == ""
    pointer = json.loads(archive(8192, "large"))["hookSpecificOutput"]["updatedMCPToolOutput"]
    with sqlite3.connect(tmp_path / "snap/trends.db") as conn:
        saved, = conn.execute("SELECT tokens_saved FROM savings_events WHERE event_type='tool_archive'").fetchone()
    from math import ceil
    command = pointer.splitlines()[-2].strip()
    denial = "Identical results twice. Saved window (omit range for full):\n    " + command
    recovery = max(288, ceil(len(command) / 3.3) + 16 + 192)
    overhead = recovery + max(96, ceil(len(denial) / 3.3))
    assert saved == int(8192 / 3.3) - ceil(len(pointer) / 3.3) - overhead > 0


def test_mcp_loop_window_cannot_exceed_two_minutes(monkeypatch):
    from datetime import datetime, timezone
    from refetch_guard import _within_window

    monkeypatch.setenv("TOKEN_OPTIMIZER_REFETCH_GUARD_WINDOW_SECONDS", "300")
    stamp = datetime.fromtimestamp(1000, timezone.utc).isoformat()
    assert _within_window(stamp, 1120)
    assert not _within_window(stamp, 1120.01)
