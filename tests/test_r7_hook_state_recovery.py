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
