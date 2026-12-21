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
