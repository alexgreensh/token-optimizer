"""State-machine tests for Read Cache & Compaction Marker Cursor (read-cache)."""
from __future__ import annotations

import io
import json
import sys
from contextlib import redirect_stdout
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "skills" / "token-optimizer" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import read_cache  # noqa: E402
from session_store import SessionStore  # noqa: E402


def _make_py_file(path: Path) -> Path:
    lines = [f"def func_{i}(x: int) -> int:\n    return x + {i}\n" for i in range(60)]
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def _run_read(payload: dict, mode: str = "block") -> dict:
    buf = io.StringIO()
    with redirect_stdout(buf):
        read_cache.handle_read(payload, mode, True)
    raw = buf.getvalue().strip()
    return json.loads(raw) if raw else {}


def test_reachability_all_named_states_and_escape_hatch(tmp_path, monkeypatch):
    """Drive UNREAD -> READ_IN_CONTEXT -> idempotent replay -> DENIED_STREAK -> ESCAPED -> INVALIDATED -> RESET_CLEARED."""
    snap = tmp_path / "snap"
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(snap))
    monkeypatch.setenv("TOKEN_OPTIMIZER_READ_CACHE", "block")
    monkeypatch.setenv("TOKEN_OPTIMIZER_FIRST_READ_ACTIVE", "0")
    monkeypatch.setenv("TOKEN_OPTIMIZER_FIRST_READ_SHADOW", "0")
    monkeypatch.setattr(read_cache, "SNAPSHOT_DIR", snap)
    monkeypatch.setattr(read_cache, "CACHE_DIR", snap / "read-cache")
    monkeypatch.setattr(read_cache, "TRENDS_DB", snap / "trends.db")
    import session_store
    monkeypatch.setattr(session_store, "SNAPSHOT_DIR", snap)
    monkeypatch.setattr(session_store, "SESSION_STORE_DIR", snap / "session-store")

    target = _make_py_file(tmp_path / "sample.py")
    sid = "sess_rc_001"
    transcript = tmp_path / f"{sid}.jsonl"
    transcript.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": "hi"}}) + "\n", encoding="utf-8")

    # 1. UNREAD -> PENDING_READ -> CONFIRMED via read_delivery.confirm_read (PostToolUse:Read)
    import read_delivery
    d1 = _run_read({
        "session_id": sid, "tool_name": "Read", "tool_use_id": "t1",
        "transcript_path": str(transcript),
        "tool_input": {"file_path": str(target)},
    })
    assert d1.get("hookSpecificOutput", {}).get("permissionDecision") != "deny"
    read_delivery.confirm_read({
        "session_id": sid, "tool_name": "Read", "tool_use_id": "t1",
        "tool_input": {"file_path": str(target)},
        "tool_response": target.read_text(encoding="utf-8"),
    })

    # 2. Idempotent double-fire with SAME tool_use_id -> allowed (I-RC2)
    d1_dup = _run_read({
        "session_id": sid, "tool_name": "Read", "tool_use_id": "t1",
        "transcript_path": str(transcript),
        "tool_input": {"file_path": str(target)},
    })
    assert d1_dup.get("hookSpecificOutput", {}).get("permissionDecision") != "deny"

    # 3. DENIED_STREAK (new tool_use_id, unchanged file -> denied twice)
    d2 = _run_read({
        "session_id": sid, "tool_name": "Read", "tool_use_id": "t2",
        "transcript_path": str(transcript),
        "tool_input": {"file_path": str(target)},
    })
    assert d2.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"

    d3 = _run_read({
        "session_id": sid, "tool_name": "Read", "tool_use_id": "t3",
        "transcript_path": str(transcript),
        "tool_input": {"file_path": str(target)},
    })
    assert d3.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"

    # 4. ESCAPED on 3rd consecutive denial (I-RC3: persisted consecutive_denials reaches MAX_CONSECUTIVE_DENIALS=3)
    d4 = _run_read({
        "session_id": sid, "tool_name": "Read", "tool_use_id": "t4",
        "transcript_path": str(transcript),
        "tool_input": {"file_path": str(target)},
    })
    assert d4.get("hookSpecificOutput", {}).get("permissionDecision") != "deny"

    # 5. INVALIDATED by PostToolUse:Edit -> next read is fresh allow
    read_cache.handle_invalidate({
        "session_id": sid, "tool_name": "Edit",
        "tool_input": {"file_path": str(target)},
    }, quiet=True)
    # Modify file content on disk so mtime/size differ
    target.write_text(target.read_text(encoding="utf-8") + "\n# edited\n", encoding="utf-8")
    d5 = _run_read({
        "session_id": sid, "tool_name": "Read", "tool_use_id": "t5",
        "transcript_path": str(transcript),
        "tool_input": {"file_path": str(target)},
    })
    assert d5.get("hookSpecificOutput", {}).get("permissionDecision") != "deny"

    # 6. RESET_CLEARED via compaction boundary in transcript (proactive scan)
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "system", "subtype": "compact_boundary", "uuid": "cb-1"}) + "\n")
    d6 = _run_read({
        "session_id": sid, "tool_name": "Read", "tool_use_id": "t6",
        "transcript_path": str(transcript),
        "tool_input": {"file_path": str(target)},
    })
    assert d6.get("hookSpecificOutput", {}).get("permissionDecision") != "deny"


def test_corrupt_cohort_tripwire_fails_closed(tmp_path, monkeypatch):
    """Invariant I-RC6: corrupt cohort_tripwire.json demotes all cohorts fail-closed."""
    snap = tmp_path / "snap"
    snap.mkdir(parents=True)
    (snap / "cohort_tripwire.json").write_text("{corrupt", encoding="utf-8")
    monkeypatch.setattr(read_cache, "SNAPSHOT_DIR", snap)
    demoted = read_cache._demoted_cohorts()
    assert isinstance(demoted, read_cache._AllCohortsDemoted)
    assert "python:medium" in demoted


def test_compaction_scan_crash_safety_reset_before_cursor(tmp_path):
    """Invariant I-RC4: if cursor save fails after reset(), next scan still detects boundary safely."""
    snap = tmp_path / "snap"
    store = SessionStore("sess_scan_crash", snapshot_dir=snap)
    transcript = tmp_path / "t.jsonl"
    transcript.write_text(
        json.dumps({"type": "system", "subtype": "compact_boundary", "uuid": "cb-crash"}) + "\n",
        encoding="utf-8",
    )
    resets = []
    real_set_meta = store.set_meta

    def fail_set_meta(k, v):
        raise OSError("crash before cursor save")

    store.set_meta = fail_set_meta
    try:
        found = read_cache._scan_for_compaction(store, str(transcript), reset=lambda: resets.append(1))
        assert found is True
        assert len(resets) == 1
    finally:
        store.set_meta = real_set_meta

    # Next scan re-applies cleanly and advances cursor
    found2 = read_cache._scan_for_compaction(store, str(transcript), reset=lambda: resets.append(2))
    assert found2 is True
    assert len(resets) == 2
    # Third scan with no new boundary is idempotent False
    found3 = read_cache._scan_for_compaction(store, str(transcript), reset=lambda: resets.append(3))
    assert found3 is False
    assert len(resets) == 2
    store.close()
