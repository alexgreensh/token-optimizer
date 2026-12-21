"""Known-bad controls for Speed Step 7: PreToolUse Read and PostToolUse decision/accounting split."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import session_store  # noqa: E402

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX fast_dispatch path")


def _run_fast(script_rel: str, args: list[str], payload: dict, home: Path, proj: Path, snap: Path,
              extra_env: dict | None = None) -> subprocess.CompletedProcess:
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "CLAUDE_PLUGIN_ROOT": str(REPO),
        "CLAUDE_CONFIG_DIR": str(home / ".claude"),
        "CLAUDE_PROJECT_DIR": str(proj),
        "TOKEN_OPTIMIZER_SNAPSHOT_DIR": str(snap),
        "TMPDIR": str(home),
    }
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["bash", str(REPO / "hooks" / "python-launcher.sh"),
         str(REPO / "hooks" / "run.py"), script_rel, *args],
        cwd=proj,
        env=env,
        input=json.dumps(payload).encode("utf-8"),
        capture_output=True,
        timeout=20,
        check=True,
    )


def _setup(tmp_path: Path):
    home = tmp_path / "home"
    proj = home / "proj"
    snap = home / "snap"
    for d in (proj, snap, home / ".claude" / "token-optimizer"):
        d.mkdir(parents=True, exist_ok=True)
    (home / ".claude" / "token-optimizer" / "config.json").write_text(
        json.dumps({"v5_welcome_shown": True, "enterprise_consent_shown": True}),
        encoding="utf-8",
    )
    return home, proj, snap


def test_contextignore_access_policy_blocks_before_fast_exit(tmp_path):
    home, proj, snap = _setup(tmp_path)
    (proj / ".contextignore").write_text("secret.txt\n", encoding="utf-8")
    target = proj / "secret.txt"
    target.write_text("top secret data\n", encoding="utf-8")
    proc = _run_fast(
        "skills/token-optimizer/scripts/read_cache.py", ["--quiet"],
        {"session_id": "s-ci", "tool_name": "Read", "tool_use_id": "t1",
         "tool_input": {"file_path": str(target)}},
        home, proj, snap,
    )
    out = json.loads(proc.stdout.decode("utf-8"))
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert ".contextignore" in out["hookSpecificOutput"]["permissionDecisionReason"]


def test_read_confirm_edit_then_immediate_read_sequence(tmp_path):
    home, proj, snap = _setup(tmp_path)
    f = proj / "app.py"
    body1 = "".join(f"def fn_{i}(x):\n    return x + {i}\n\n" for i in range(60))
    f.write_text(body1, encoding="utf-8")
    sid = "s-seq"

    # 1. PreToolUse Read (first read -> allow, records pending_read)
    p1 = _run_fast(
        "skills/token-optimizer/scripts/read_cache.py", ["--quiet"],
        {"session_id": sid, "tool_name": "Read", "tool_use_id": "tid-1",
         "tool_input": {"file_path": str(f)}},
        home, proj, snap,
    )
    assert p1.stdout.strip() == b""

    # 2. PostToolUse Read (confirms delivery)
    _run_fast(
        "hooks/posttooluse_runner.py", [],
        {"session_id": sid, "hook_event_name": "PostToolUse", "tool_name": "Read",
         "tool_use_id": "tid-1", "tool_input": {"file_path": str(f)},
         "tool_response": {"content": body1}},
        home, proj, snap,
    )
    st = session_store.SessionStore(sid, snapshot_dir=snap)
    try:
        row = st.get_file_entry(str(f.resolve()))
        assert row is not None and row["pending_read"] == "" and row["ranges_seen"] == [[0, 0]]
    finally:
        st.close()

    # 3. Edit the file and run PostToolUse Edit -> must invalidate cached range!
    body2 = body1 + "def fn_added(x):\n    return x * 2\n"
    f.write_text(body2, encoding="utf-8")
    _run_fast(
        "hooks/posttooluse_runner.py", [],
        {"session_id": sid, "hook_event_name": "PostToolUse", "tool_name": "Edit",
         "tool_use_id": "tid-2", "tool_input": {"file_path": str(f), "old_string": "x", "new_string": "y"},
         "tool_response": {"success": True}},
        home, proj, snap,
    )
    st2 = session_store.SessionStore(sid, snapshot_dir=snap)
    try:
        row2 = st2.get_file_entry(str(f.resolve()))
        assert row2 is not None and row2["ranges_seen"] == []
    finally:
        st2.close()

    # 4. Immediate PreToolUse Read after Edit -> must NOT deny as unchanged!
    p4 = _run_fast(
        "skills/token-optimizer/scripts/read_cache.py", ["--quiet"],
        {"session_id": sid, "tool_name": "Read", "tool_use_id": "tid-3",
         "tool_input": {"file_path": str(f)}},
        home, proj, snap,
    )
    out4 = p4.stdout.decode("utf-8").strip()
    if out4:
        parsed = json.loads(out4)
        assert parsed.get("hookSpecificOutput", {}).get("permissionDecisionReason", "").find("unchanged") == -1


def test_native_4095_vs_4096_and_mcp_8191_vs_8192_boundaries(tmp_path):
    home, proj, snap = _setup(tmp_path)
    sid = "s-bound"
    # Native 4095 chars -> below archive threshold (no archive file created).
    _run_fast(
        "hooks/posttooluse_runner.py", [],
        {"session_id": sid, "hook_event_name": "PostToolUse", "tool_name": "Grep",
         "tool_use_id": "g-4095", "tool_input": {"pattern": "x"},
         "tool_response": "a" * 4095},
        home, proj, snap,
    )
    assert not list((snap / "tool-archive" / sid).glob("*g-4095*"))

    # Native 4096 chars -> archived!
    _run_fast(
        "hooks/posttooluse_runner.py", [],
        {"session_id": sid, "hook_event_name": "PostToolUse", "tool_name": "Grep",
         "tool_use_id": "g-4096", "tool_input": {"pattern": "x"},
         "tool_response": ("grep match line src/mod.py:42 value=123\n" * 110)[:4096]},
        home, proj, snap,
    )
    archived = list((snap / "tool-archive" / sid).glob("*")) if (snap / "tool-archive" / sid).is_dir() else []
    assert archived, "expected archive file for 4096-char native Grep result"

    # MCP 8191 chars -> no updatedMCPToolOutput replacement.
    p_8191 = _run_fast(
        "hooks/posttooluse_runner.py", [],
        {"session_id": sid, "hook_event_name": "PostToolUse", "tool_name": "mcp__fixture__lookup",
         "tool_use_id": "m-8191", "tool_input": {"q": "1"},
         "tool_response": "m" * 8191},
        home, proj, snap,
    )
    assert b"updatedMCPToolOutput" not in p_8191.stdout

    # MCP 8192 chars -> replaced with updatedMCPToolOutput!
    p_8192 = _run_fast(
        "hooks/posttooluse_runner.py", [],
        {"session_id": sid, "hook_event_name": "PostToolUse", "tool_name": "mcp__fixture__lookup",
         "tool_use_id": "m-8192", "tool_input": {"q": "2"},
         "tool_response": ("record line value=12345\n" * 400)[:8192]},
        home, proj, snap,
    )
    out = json.loads(p_8192.stdout.decode("utf-8"))
    assert out["hookSpecificOutput"]["updatedMCPToolOutput"]
