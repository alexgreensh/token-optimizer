"""State-machine tests for MCP Re-Fetch Guard & Repeat Pointer (refetch-guard)."""
from __future__ import annotations

import io
import json
import sys
import time
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "skills" / "token-optimizer" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from _measure import context_reset_marker  # noqa: E402
import refetch_fingerprint  # noqa: E402
import refetch_guard  # noqa: E402


def _seed_mcp_archive(snap: Path, sid: str, runtime: str, key: str, tool: str,
                      fp: str, response: str, ts_epoch: float) -> Path:
    adir = snap / "tool-archive" / sid
    adir.mkdir(parents=True, exist_ok=True)
    ts_iso = datetime.fromtimestamp(ts_epoch, tz=timezone.utc).isoformat()
    meta = {
        "tool_name": tool,
        "tool_use_id": key,
        refetch_fingerprint.ARGS_HASH_KEY: fp,
        refetch_fingerprint.AGENT_KEY: "",
        "runtime": runtime,
        "session": sid,
        "chars": len(response),
        "tokens_est": max(1, len(response) // 4),
        "truncated": False,
        "timestamp": ts_iso,
        "protected": True,
    }
    (adir / f"{key}.json").write_text(json.dumps({**meta, "response": response}), encoding="utf-8")
    with (adir / "manifest.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(meta) + "\n")
    return adir


def test_reachability_all_named_states(tmp_path, monkeypatch):
    """Drive NO_PRIOR_MATCH -> REPEAT_POINTER_DELIVERED -> CONTENT_CHANGED -> OUTSIDE_WINDOW_OR_PRE_RESET -> UNGUARDED_BYPASS."""
    snap = tmp_path / "snap"
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(snap))
    monkeypatch.setattr(refetch_guard, "resolve_snapshot_dir", lambda: snap)
    monkeypatch.setattr(refetch_guard, "detect_runtime", lambda: "claude")
    monkeypatch.setattr(refetch_guard, "context_reset_at", lambda sid: context_reset_marker.latest(
        snap / "tool-archive" / f".context-reset-{sid}"
    ))

    sid = "sess_rg_001"
    tool = "mcp__docs__fetch_spec"
    fp = "args-hash-1"
    body = "X" * 2000
    now = time.time()

    # 1. PreToolUse is always NEUTRAL_ALLOW (I-RG1)
    monkeypatch.setattr(refetch_guard, "read_stdin_hook_input", lambda *a, **kw: {"tool_name": tool})
    buf = io.StringIO()
    with redirect_stdout(buf):
        refetch_guard.refetch_guard()
    assert json.loads(buf.getvalue()) == {"hookSpecificOutput": {"hookEventName": "PreToolUse"}}

    # 2. NO_PRIOR_MATCH
    assert refetch_guard.repeat_pointer(sid, tool, fp, body, "cur_1") is None

    # Seed first archive entry + current entry
    _seed_mcp_archive(snap, sid, "claude", "prior_1", tool, fp, body, now - 10)
    _seed_mcp_archive(snap, sid, "claude", "cur_2", tool, fp, body, now)

    # 3. REPEAT_POINTER_DELIVERED pointing at current (I-RG2, I-RG5) + idempotent replay
    ptr1 = refetch_guard.repeat_pointer(sid, tool, fp, body, "cur_2")
    ptr2 = refetch_guard.repeat_pointer(sid, tool, fp, body, "cur_2")
    assert ptr1 is not None and ptr1 == ptr2
    assert "cur_2" in ptr1

    # 4. CONTENT_CHANGED -> returns None (normal preview stands)
    assert refetch_guard.repeat_pointer(sid, tool, fp, body + "CHANGED", "cur_3") is None

    # 5. OUTSIDE_WINDOW_OR_PRE_RESET after /clear reset marker advances past all prior entries (I-RG4)
    reset_marker = snap / "tool-archive" / f".context-reset-{sid}"
    context_reset_marker.publish(reset_marker, now + 1.0, wait=True)
    assert refetch_guard.repeat_pointer(sid, tool, fp, body, "cur_4") is None

    # 6. UNGUARDED_BYPASS on missing fingerprint
    assert refetch_guard.repeat_pointer(sid, tool, "", body, "cur_5") is None


def test_crash_malformed_manifest_tail_and_duplicate_id_fail_open(tmp_path, monkeypatch):
    """Invariant I-RG3: corrupt manifest tail or duplicate tool_use_id fails open to None."""
    snap = tmp_path / "snap"
    monkeypatch.setattr(refetch_guard, "resolve_snapshot_dir", lambda: snap)
    monkeypatch.setattr(refetch_guard, "detect_runtime", lambda: "claude")
    monkeypatch.setattr(refetch_guard, "context_reset_at", lambda sid: 0.0)

    sid = "sess_rg_corrupt"
    tool = "mcp__docs__get_page"
    fp = "fp-dup"
    body = "Y" * 2000
    now = time.time()

    adir = _seed_mcp_archive(snap, sid, "claude", "dup_key", tool, fp, body, now - 20)
    # Later call reuses same tool_use_id for a different tool/args (overwrote dup_key.json)
    _seed_mcp_archive(snap, sid, "claude", "dup_key", "mcp__docs__other", "fp-other", body, now - 10)
    assert refetch_guard.repeat_pointer(sid, tool, fp, body, "cur_x") is None

    # Append truncated JSON line simulating crash mid-manifest append
    with (adir / "manifest.jsonl").open("a", encoding="utf-8") as fh:
        fh.write('{"tool_use_id": "partial')
    assert refetch_guard.repeat_pointer(sid, tool, fp, body, "cur_y") is None


def test_rewind_to_before_the_earlier_call_brings_the_preview_back(tmp_path, monkeypatch):
    """After /rewind the model no longer holds the earlier answer, so there is nothing to point at."""
    snap, sid, tool, body = tmp_path / "snap", "sess_rg_rewind", "mcp__docs__get_page", "Z" * 2000
    monkeypatch.setattr(refetch_guard, "resolve_snapshot_dir", lambda: snap)
    monkeypatch.setattr(refetch_guard, "context_reset_at", lambda _sid: 0.0)
    _seed_mcp_archive(snap, sid, "claude", "tu_1", tool, "fp", body, time.time() - 20)
    rows = [{"type": "user", "uuid": "u1", "message": {"role": "user", "content": "go"}},
            {"type": "assistant", "uuid": "a1", "parentUuid": "u1", "message": {"role": "assistant", "content": []}},
            {"type": "assistant", "uuid": "a2", "parentUuid": "a1", "message": {"role": "assistant", "content": [
                {"type": "tool_use", "id": "tu_1", "name": tool, "input": {}}]}},
            {"type": "user", "uuid": "r1", "parentUuid": "a2", "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "tu_1", "content": "..."}]}}]
    transcript = tmp_path / "session.jsonl"

    def pointer(parent):
        monkeypatch.setattr(refetch_guard, "detect_runtime", lambda: "claude")
        prompt = {"type": "user", "uuid": "u2", "parentUuid": parent, "message": {"role": "user", "content": "again"}}
        transcript.write_text("".join(json.dumps(r) + "\n" for r in [*rows, prompt]), encoding="utf-8")
        payload = {"session_id": sid, "transcript_path": str(transcript)}
        return refetch_guard.repeat_or(("preview", 1), payload, tool, "fp", body, "cur")[0]

    assert pointer("r1").startswith("[Same result as the previous identical call")   # control: still held
    assert pointer("a1") == "preview"                                                 # rewound to before the call
