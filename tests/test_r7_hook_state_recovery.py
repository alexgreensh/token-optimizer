"""R7 state-machine invariants, crash consistency, idempotency, and queue liveness tests."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import hook_bg_queue  # noqa: E402
import hook_state_markers  # noqa: E402


def test_bg_queue_publish_is_idempotent_and_durable(tmp_path):
    """Publishing the same event_id twice does not create duplicate pending records."""
    snap = tmp_path / "snap"
    snap.mkdir()
    j1 = hook_bg_queue.publish_job(
        snap, "clear_session_reads", {"session_id": "s1"},
        session_id="s1", event_id="stable-evt-1", spawn_worker=False,
    )
    j2 = hook_bg_queue.publish_job(
        snap, "clear_session_reads", {"session_id": "s1"},
        session_id="s1", event_id="stable-evt-1", spawn_worker=False,
    )
    assert j1 == "stable-evt-1" and j2 == "stable-evt-1"
    qdir = hook_bg_queue._queue_dir(snap)
    pending = list(qdir.glob("*.pending"))
    assert len(pending) == 1


def test_reset_and_edit_generations_are_strictly_monotonic(tmp_path):
    """Reset and edit generation numbers never roll backward."""
    snap = tmp_path / "snap"
    snap.mkdir()
    sid = "sess-mono"
    g0 = hook_state_markers.read_reset_generation(snap, sid)
    g1 = hook_state_markers.publish_reset_generation(snap, sid, reason="test1")
    g2 = hook_state_markers.publish_reset_generation(snap, sid, reason="test2")
    assert g0 < g1 < g2

    e0 = int(hook_state_markers.read_edit_state(snap, sid).get("gen", 0))
    e1 = hook_state_markers.publish_edit_marker(snap, sid, str(tmp_path / "f.py"))
    e2 = hook_state_markers.publish_edit_marker(snap, sid, str(tmp_path / "f.py"))
    assert e0 < e1 < e2


def test_bg_queue_unknown_and_malformed_jobs_enter_failed_state(tmp_path):
    """Unknown job kinds and malformed .pending files transition to .failed instead of succeeding or looping."""
    snap = tmp_path / "snap"
    snap.mkdir()
    # 1. Unknown job kind MUST fail loudly into .failed (never silently return True).
    eid = hook_bg_queue.publish_job(
        snap, "nonexistent_kind_xyz", {"x": 1},
        event_id="unknown-1", spawn_worker=False,
    )
    assert eid == "unknown-1"
    # 2. Malformed JSON .pending file MUST transition to .failed.
    qdir = hook_bg_queue._queue_dir(snap)
    bad = qdir / "corrupt-1.pending"
    bad.write_text("{not-valid-json", encoding="utf-8")

    done = hook_bg_queue.drain_queue(snap)
    assert done == 0
    assert not (qdir / "unknown-1.pending").exists()
    assert (qdir / "unknown-1.failed").is_file()
    assert not bad.exists()
    assert (qdir / "corrupt-1.failed").is_file()


def test_checkpoint_crash_before_body_write_does_not_commit_generation(tmp_path, monkeypatch):
    """Crash window regression: failing during body/sidecar write MUST NOT advance committed generation."""
    import hook_checkpoint_fast

    home = tmp_path / "home"
    proj = home / "proj"
    snap = home / "snap"
    log = home / ".claude" / "projects" / "fixture" / "sess-crash-cp.jsonl"
    for d in (proj, snap, log.parent, home / ".claude" / "token-optimizer"):
        d.mkdir(parents=True, exist_ok=True)
    log.write_text(
        json.dumps({"type": "user", "sessionId": "sess-crash-cp",
                    "message": {"role": "user", "content": "fix crash window"}}) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / ".claude"))
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(snap))

    gen1 = hook_state_markers.claim_capture_generation(snap, "sess-crash-cp", reason="auto", durable=True)
    orig_write = hook_checkpoint_fast._atomic_write_bytes

    def _fail_md(path, data, **kw):
        if str(path).endswith(".md"):
            return False
        return orig_write(path, data, **kw)

    monkeypatch.setattr(hook_checkpoint_fast, "_atomic_write_bytes", _fail_md)
    res = hook_checkpoint_fast.capture_checkpoint_fast(
        session_id="sess-crash-cp", transcript_path=str(log),
        trigger="auto", cwd=str(proj), runtime="claude", ordering_generation=gen1,
    )
    assert res is None
    # Generation MUST remain uncommitted (0) because body write failed!
    assert int(hook_state_markers.read_capture_state(snap, "sess-crash-cp").get("committed", 0)) == 0

    # Now restore writer and prove delayed older generation is superseded by newer Stop generation.
    monkeypatch.setattr(hook_checkpoint_fast, "_atomic_write_bytes", orig_write)
    gen2 = hook_state_markers.claim_capture_generation(snap, "sess-crash-cp", reason="stop", durable=True)
    assert gen2 > gen1
    res2 = hook_checkpoint_fast.capture_checkpoint_fast(
        session_id="sess-crash-cp", transcript_path=str(log),
        trigger="stop", cwd=str(proj), runtime="claude", ordering_generation=gen2,
    )
    assert res2 is not None and Path(res2).is_file()
    assert int(hook_state_markers.read_capture_state(snap, "sess-crash-cp").get("committed", 0)) == gen2

    # Delayed older PreCompact capture (gen1) MUST NOT supersede gen2 and leaves no orphan file.
    cp_dir = home / ".claude" / "token-optimizer" / "checkpoints"
    before_files = set(cp_dir.iterdir())
    res_stale = hook_checkpoint_fast.capture_checkpoint_fast(
        session_id="sess-crash-cp", transcript_path=str(log),
        trigger="auto", cwd=str(proj), runtime="claude", ordering_generation=gen1,
    )
    assert res_stale is None
    assert set(cp_dir.iterdir()) == before_files


def _run_posttool_subproc(payload: dict, home: Path, proj: Path, snap: Path):
    import subprocess
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "CLAUDE_PLUGIN_ROOT": str(REPO),
        "CLAUDE_CONFIG_DIR": str(home / ".claude"),
        "CLAUDE_PROJECT_DIR": str(proj),
        "TOKEN_OPTIMIZER_SNAPSHOT_DIR": str(snap),
        "TOKEN_OPTIMIZER_RUNTIME": "claude",
        "TMPDIR": str(home),
    }
    return subprocess.run(
        ["bash", str(REPO / "hooks" / "python-launcher.sh"), str(REPO / "hooks" / "run.py"), "hooks/posttooluse_runner.py"],
        cwd=proj,
        env=env,
        input=json.dumps(payload).encode("utf-8"),
        capture_output=True,
        timeout=30,
        check=True,
    )


def _seed_posttool_home(base: Path):
    home = base / "home"
    proj = home / "proj"
    snap = home / "snap"
    to_dir = home / ".claude" / "token-optimizer"
    for d in (proj, snap, to_dir):
        d.mkdir(parents=True, exist_ok=True)
    (to_dir / "config.json").write_text(
        json.dumps({"v5_welcome_shown": True, "enterprise_consent_shown": True}), encoding="utf-8"
    )
    return home, proj, snap


@pytest.mark.skipif(os.name == "nt", reason="POSIX launcher test")
def test_step3_posttool_mcp_boundaries_agent_read_and_large_bash(tmp_path):
    """Step 3: 1/8191/8192 MCP, 4096 dict Read, 4200 Agent, 30KB/300KB/1MB Bash & pipeline truncation."""
    import sqlite3
    home, proj, snap = _seed_posttool_home(tmp_path / "step3_edges")
    sid = "sess-step3-edges"

    # 1, 8191, and 8192-char MCP bodies
    for size, expect_replace in ((1, False), (8191, False), (8192, True)):
        body = ("mcp item record value=7\n" * ((size // 20) + 2))[:size]
        r = _run_posttool_subproc({
            "session_id": sid, "hook_event_name": "PostToolUse",
            "tool_name": "mcp__fixture__lookup", "tool_use_id": f"tu-mcp-{size}",
            "tool_input": {"q": f"s-{size}"}, "tool_response": body,
        }, home, proj, snap)
        out = r.stdout.decode("utf-8", errors="replace").strip()
        if expect_replace:
            parsed = json.loads(out)["hookSpecificOutput"]["updatedMCPToolOutput"]
            assert "[Full result archived" in parsed
            # Archive pointer MUST resolve to an existing file on disk.
            arc_files = list((snap / "tool-archive" / sid).glob("*.json"))
            assert arc_files, "MCP pointer emitted without durable archive file"
        else:
            assert out == "", f"MCP size={size} unexpectedly replaced: {out!r}"

    # 4,096-char dictionary Read archived synchronously
    f = proj / "dict4096.txt"
    txt4096 = ("read dictionary line 0123456789\n" * 150)[:4096]
    f.write_text(txt4096, encoding="utf-8")
    _run_posttool_subproc({
        "session_id": sid, "hook_event_name": "PostToolUse",
        "tool_name": "Read", "tool_use_id": "tu-read-4096",
        "tool_input": {"file_path": str(f)}, "tool_response": {"content": txt4096},
    }, home, proj, snap)
    assert (snap / "tool-archive" / sid / "tu-read-4096.json").is_file()

    # 4,200-char Agent output archived synchronously
    agent_txt = ("agent analysis report finding=99\n" * 150)[:4200]
    _run_posttool_subproc({
        "session_id": sid, "hook_event_name": "PostToolUse",
        "tool_name": "Agent", "tool_use_id": "tu-agent-4200",
        "tool_input": {"description": "audit"}, "tool_response": agent_txt,
    }, home, proj, snap)
    assert (snap / "tool-archive" / sid / "tu-agent-4200.json").is_file()

    # Full fixture Bash (find listing) + 30 KB/300 KB/1 MB git log outputs (baseline truncation invariant)
    fixture_find = "".join(f"./src/pkg_{i % 8}/sub/module_{i}.py\n" for i in range(250))
    r_find = _run_posttool_subproc({
        "session_id": sid, "hook_event_name": "PostToolUse",
        "tool_name": "Bash", "tool_use_id": "tu-bash-find",
        "tool_input": {"command": "find . -name '*.py'"},
        "tool_response": {"stdout": fixture_find, "stderr": "", "exit_code": 0, "interrupted": False},
    }, home, proj, snap)
    out_find = r_find.stdout.decode("utf-8", errors="replace").strip()
    assert out_find and "[Full result archived" in json.loads(out_find)["hookSpecificOutput"]["updatedToolOutput"]["stdout"]

    for label, target_bytes in (("30kb", 30_000), ("31kb", 31_000), ("300kb", 300_000), ("1mb", 1_000_000)):
        entry = (
            "commit 0123456789abcdef0123456789abcdef01234567\n"
            "Author: Dev User <dev@example.com>\n"
            "Date:   Mon Dec 21 12:00:00 2026 +0000\n\n"
            "    feat(core): update pipeline component {i} with details\n\n"
        )
        chunks = [entry.replace("{i}", str(i)) for i in range((target_bytes // len(entry)) + 5)]
        body = "".join(chunks)[:target_bytes]
        r = _run_posttool_subproc({
            "session_id": sid, "hook_event_name": "PostToolUse",
            "tool_name": "Bash", "tool_use_id": f"tu-bash-{label}",
            "tool_input": {"command": "git log"},
            "tool_response": {"stdout": body, "stderr": "", "exit_code": 0, "interrupted": False},
        }, home, proj, snap)
        out = r.stdout.decode("utf-8", errors="replace").strip()
        assert (snap / "tool-archive" / sid / f"tu-bash-{label}.json").is_file()
        if target_bytes <= 250_000:
            assert out, f"Bash {label} produced empty stdout"
            upd = json.loads(out)["hookSpecificOutput"]["updatedToolOutput"]["stdout"]
            assert "[Full result archived" in upd
            assert len(upd) < len(body)
            if target_bytes > 30_000:
                assert len(upd) <= 2_300, f"Bash {label} exceeded CC persisted-output baseline invariant: {len(upd)}"
        else:
            # Giant (>256KB) outputs skip expensive regex compression and rely on native archival.
            assert out == "" or len(json.loads(out)["hookSpecificOutput"]["updatedToolOutput"]["stdout"]) <= 2_300

    # Confirm durable compression_events and savings_events rows landed in trends.db
    with sqlite3.connect(str(snap / "trends.db")) as conn:
        comp_cnt = conn.execute("SELECT count(*) FROM compression_events WHERE original_tokens > compressed_tokens").fetchone()[0]
        sav_cnt = conn.execute("SELECT count(*) FROM savings_events WHERE event_type = 'tool_archive' AND tokens_saved > 0").fetchone()[0]
    assert comp_cnt >= 3, f"Expected >=3 compression_events, got {comp_cnt}"
    assert sav_cnt >= 1, f"Expected >=1 tool_archive savings_events, got {sav_cnt}"


@pytest.mark.skipif(os.name == "nt", reason="POSIX launcher test")
def test_step3_failed_archive_and_locked_ledger_fail_safe(tmp_path):
    """Step 3: failed archive never emits dangling pointer; locked trends.db never aborts PostToolUse."""
    import sqlite3
    home, proj, snap = _seed_posttool_home(tmp_path / "step3_fail_safe")
    sid = "sess-step3-fs"

    # 1. Make tool-archive/<sid> a regular file (unwritable as dir) -> archive MUST fail cleanly with NO pointer.
    bad_parent = snap / "tool-archive"
    bad_parent.mkdir(parents=True, exist_ok=True)
    (bad_parent / sid).write_text("blocker", encoding="utf-8")
    mcp_body = ("mcp record line=42\n" * 500)[:8192]
    r_fail = _run_posttool_subproc({
        "session_id": sid, "hook_event_name": "PostToolUse",
        "tool_name": "mcp__fixture__lookup", "tool_use_id": "tu-fail-arc",
        "tool_input": {"q": "blocked"}, "tool_response": mcp_body,
    }, home, proj, snap)
    assert r_fail.stdout.decode("utf-8", errors="replace").strip() == "", (
        "Failed archive emitted a dangling pointer!"
    )

    # 2. Remove blocker, lock trends.db with EXCLUSIVE transaction -> PostToolUse still succeeds fail-open.
    (bad_parent / sid).unlink()
    db_path = snap / "trends.db"
    lock_conn = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        lock_conn.execute("CREATE TABLE IF NOT EXISTS _lock_test (x INT)")
        lock_conn.execute("BEGIN EXCLUSIVE")
        r_lock = _run_posttool_subproc({
            "session_id": sid, "hook_event_name": "PostToolUse",
            "tool_name": "mcp__fixture__lookup", "tool_use_id": "tu-locked-db",
            "tool_input": {"q": "locked"}, "tool_response": mcp_body,
        }, home, proj, snap)
        assert r_lock.returncode == 0
    finally:
        lock_conn.execute("ROLLBACK")
        lock_conn.close()


def test_step5_stop_and_session_end_publish_durable_flush_receipt_and_drain(tmp_path, monkeypatch):
    """Step 5: Stop/SessionEnd publish durable session_end_flush receipts with full args and drain cleanly."""
    import io
    import types
    import hook_checkpoint_fast

    home = tmp_path / "home"
    proj = home / "proj"
    snap = home / "snap"
    to_dir = home / ".claude" / "token-optimizer"
    log = home / ".claude" / "projects" / "fixture" / "sess-flush.jsonl"
    for d in (proj, snap, to_dir, log.parent):
        d.mkdir(parents=True, exist_ok=True)
    (to_dir / "config.json").write_text(
        json.dumps({"v5_welcome_shown": True, "enterprise_consent_shown": True}), encoding="utf-8"
    )
    log.write_text(
        json.dumps({"type": "user", "sessionId": "sess-flush",
                    "message": {"role": "user", "content": "verify durable flush"}}) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / ".claude"))
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(snap))
    monkeypatch.delenv("CLAUDE_CODE_REMOTE", raising=False)

    # SessionEnd publishes durable receipt instead of foreground spawning.
    spawned = []
    monkeypatch.setattr(hook_checkpoint_fast, "_spawn_detached_flush", lambda *a, **k: spawned.append(a) or True)
    payload_end = {
        "hook_event_name": "SessionEnd",
        "session_id": "sess-flush",
        "transcript_path": str(log),
        "cwd": str(proj),
    }
    monkeypatch.setattr(hook_state_markers, "read_stdin_json", lambda _n=1_000_000: dict(payload_end))
    rc = hook_checkpoint_fast.handle_stop_or_session_end(str(SCRIPTS), str(REPO / "hooks"), runtime="claude")
    assert rc == 0
    assert spawned == [], "SessionEnd spawned a foreground flush process instead of publishing a durable receipt"

    qdir = hook_bg_queue._queue_dir(snap)
    pending = list(qdir.glob("flush-end-*.pending"))
    assert len(pending) == 1
    rec = json.loads(pending[0].read_text(encoding="utf-8"))
    assert rec["kind"] == "session_end_flush"
    assert rec["runtime"] == "claude"
    assert "--trigger" in rec["payload"]["args"] and "end" in rec["payload"]["args"]
    assert "--session-id" in rec["payload"]["args"] and "sess-flush" in rec["payload"]["args"]

    # Drain queue with stubbed measure._run_session_end_flush_worker and confirm exact args delivered.
    seen_calls = []
    fake_measure = types.ModuleType("measure")
    fake_measure._run_session_end_flush_worker = lambda args, budget_seconds=15.0: seen_calls.append(
        (list(args), budget_seconds, os.environ.get("TOKEN_OPTIMIZER_RUNTIME"))
    )
    monkeypatch.setitem(sys.modules, "measure", fake_measure)
    drained = hook_bg_queue.drain_queue(snap)
    assert drained == 1
    assert len(seen_calls) == 1
    assert "--trigger" in seen_calls[0][0] and "end" in seen_calls[0][0]
    assert seen_calls[0][2] == "claude"
    assert not list(qdir.glob("*.pending"))

    # Stop initializes .last-stop-flush on first run (throttled), then publishes once >60s old.
    payload_stop = {
        "hook_event_name": "Stop",
        "session_id": "sess-flush",
        "transcript_path": str(log),
        "cwd": str(proj),
    }
    monkeypatch.setattr(hook_state_markers, "read_stdin_json", lambda _n=1_000_000: dict(payload_stop))
    assert hook_checkpoint_fast.handle_stop_or_session_end(str(SCRIPTS), str(REPO / "hooks"), runtime="claude") == 0
    stamp = snap / "session-store" / ".last-stop-flush"
    assert stamp.is_file()
    assert not list(qdir.glob("flush-stop-*.pending"))

    # Backdate stamp by 120s -> next Stop publishes durable flush receipt.
    old_ts = os.stat(stamp).st_mtime - 120.0
    os.utime(stamp, (old_ts, old_ts))
    monkeypatch.setattr(hook_state_markers, "read_stdin_json", lambda _n=1_000_000: dict(payload_stop))
    assert hook_checkpoint_fast.handle_stop_or_session_end(str(SCRIPTS), str(REPO / "hooks"), runtime="claude") == 0
    assert len(list(qdir.glob("flush-stop-*.pending"))) == 1
    assert spawned == []


def test_step5_install_pointer_atomic_and_stale_fallback(tmp_path):
    """Step 5: install_pointer writes atomically and fails closed on stale or symlinked targets."""
    import install_pointer

    base = tmp_path / "marketplace"
    v1 = base / "5.14.0"
    (v1 / "hooks").mkdir(parents=True)
    (v1 / "hooks" / "python-launcher.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    (v1 / "hooks" / "run.py").write_text("pass\n", encoding="utf-8")

    msg = install_pointer.refresh_version_pointer(v1)
    assert "updated:" in msg
    assert install_pointer.read_version_pointer(base) == v1.resolve()
    assert "already current:" in install_pointer.refresh_version_pointer(v1)

    # Stale pointer (deleted target version) must return None so caller falls back.
    (v1 / "hooks" / "run.py").unlink()
    assert install_pointer.read_version_pointer(base) is None

    # Symlink pointer must be rejected.
    ptr = base / install_pointer.POINTER_FILENAME
    ptr.unlink()
    decoy = tmp_path / "decoy.txt"
    decoy.write_text(f"{v1.resolve()}/\n", encoding="utf-8")
    ptr.symlink_to(decoy)
    assert install_pointer.read_version_pointer(base) is None
