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
import read_delivery  # noqa: E402
import session_store  # noqa: E402
from session_store import SessionStore  # noqa: E402


@pytest.fixture(autouse=True)
def _hermetic_read_cache_env(tmp_path, monkeypatch):
    """Pin shared module instances so read_cache, read_delivery, and session_store stay consistent."""
    monkeypatch.syspath_prepend(str(SCRIPTS_DIR))
    monkeypatch.setenv("HOME", str(tmp_path))
    for name, mod in (
        ("session_store", session_store),
        ("read_cache", read_cache),
        ("read_delivery", read_delivery),
    ):
        monkeypatch.setitem(sys.modules, name, mod)
    monkeypatch.setattr(read_cache, "SessionStore", session_store.SessionStore)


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
    monkeypatch.setattr(session_store, "SNAPSHOT_DIR", snap)
    monkeypatch.setattr(session_store, "SESSION_STORE_DIR", snap / "session-store")

    target = _make_py_file(tmp_path / "sample.py")
    sid = "sess_rc_001"
    transcript = tmp_path / f"{sid}.jsonl"
    transcript.write_text(json.dumps({"type": "user", "message": {"role": "user", "content": "hi"}}) + "\n", encoding="utf-8")

    # 1. UNREAD -> PENDING_READ -> CONFIRMED via read_delivery.confirm_read (PostToolUse:Read)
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

    # 3. RECOVERY_PENDING (first redundant read denies + sets recovery) -> full_retry allowed -> confirm_read clears recovery & resets denials
    d2 = _run_read({
        "session_id": sid, "tool_name": "Read", "tool_use_id": "t2",
        "transcript_path": str(transcript),
        "tool_input": {"file_path": str(target)},
    })
    assert d2.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"
    st_check = SessionStore(sid, snapshot_dir=snap)
    entry_rec = st_check.get_file_entry(str(target.resolve()))
    assert entry_rec is not None and entry_rec["recovery"] and entry_rec["consecutive_denials"] == 1

    # Immediate full_retry while RECOVERY_PENDING is allowed, then confirmed
    d2_retry = _run_read({
        "session_id": sid, "tool_name": "Read", "tool_use_id": "t2_retry",
        "transcript_path": str(transcript),
        "tool_input": {"file_path": str(target)},
    })
    assert d2_retry.get("hookSpecificOutput", {}).get("permissionDecision") != "deny"
    read_delivery.confirm_read({
        "session_id": sid, "tool_name": "Read", "tool_use_id": "t2_retry",
        "tool_input": {"file_path": str(target)},
        "tool_response": target.read_text(encoding="utf-8"),
    })
    entry_after_retry = st_check.get_file_entry(str(target.resolve()))
    assert entry_after_retry is not None and entry_after_retry["recovery"] == "" and entry_after_retry["consecutive_denials"] == 0

    # 4. ESCAPED defense-in-depth fallback (legacy/non-recovery row at consecutive_denials=2 -> 3rd attempt escapes and resets to 0, I-RC3)
    entry_after_retry["consecutive_denials"] = read_cache.MAX_CONSECUTIVE_DENIALS - 1
    st_check.upsert_file_entry(str(target.resolve()), entry_after_retry)
    d4 = _run_read({
        "session_id": sid, "tool_name": "Read", "tool_use_id": "t4",
        "transcript_path": str(transcript),
        "tool_input": {"file_path": str(target)},
    })
    assert d4.get("hookSpecificOutput", {}).get("permissionDecision") != "deny"
    entry_after_escape = st_check.get_file_entry(str(target.resolve()))
    assert entry_after_escape is not None and entry_after_escape["consecutive_denials"] == 0
    st_check.close()

    # 5. INVALIDATED by PostToolUse:Edit -> sets edit_refresh baseline; subsequent disk change serves delta_read, then retry allows
    read_cache.handle_invalidate({
        "session_id": sid, "tool_name": "Write",
        "tool_input": {"file_path": str(target), "content": target.read_text(encoding="utf-8")},
    }, quiet=True)
    # Modify file content on disk so mtime/size differ -> delta diff served
    target.write_text(target.read_text(encoding="utf-8") + "\n# edited\n", encoding="utf-8")
    d5 = _run_read({
        "session_id": sid, "tool_name": "Read", "tool_use_id": "t5",
        "transcript_path": str(transcript),
        "tool_input": {"file_path": str(target)},
    })
    assert d5.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"
    assert "Showing diff" in d5.get("hookSpecificOutput", {}).get("permissionDecisionReason", "")
    # Immediate post-delta full read is allowed (post_delta_reread)
    d5_retry = _run_read({
        "session_id": sid, "tool_name": "Read", "tool_use_id": "t5_retry",
        "transcript_path": str(transcript),
        "tool_input": {"file_path": str(target)},
    })
    assert d5_retry.get("hookSpecificOutput", {}).get("permissionDecision") != "deny"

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


def test_a_long_project_ignore_list_keeps_the_global_one(tmp_path, monkeypatch):
    import read_cache_ignore as ignore
    home = tmp_path / "home"
    home.mkdir()
    (home / ".contextignore").write_text("*.secret\n", encoding="utf-8")
    lines = [f"p{n}" for n in range(ignore.MAX_CONTEXTIGNORE_PATTERNS + 1)]
    (tmp_path / ".contextignore").write_text("\n".join(["# note", *lines]), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ignore, "runtime_home", lambda: home)
    monkeypatch.setattr(ignore, "_contextignore_cache", {})
    assert ignore._is_contextignored("/x/a.secret")
    assert ignore._is_contextignored(lines[-2]) and not ignore._is_contextignored(lines[-1])
