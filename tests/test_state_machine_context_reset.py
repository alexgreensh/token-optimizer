"""State-machine tests for Context-Reset Coordination & Reset Epoch (context-reset)."""
from __future__ import annotations

import json
import math
import os
import sys
import threading
import time
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "skills" / "token-optimizer" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from _measure import context_reset_marker  # noqa: E402
import compact_markers  # noqa: E402
from reset_epoch import snapshot_reset_epoch  # noqa: E402
from session_store import SessionStore  # noqa: E402


def test_reachability_reset_epoch_and_archive_marker_states(tmp_path):
    """Drive EPOCH_0 -> EPOCH_N -> DEFERRED_RESET_PENDING -> EPOCH_CORRUPT and marker states."""
    snap = tmp_path / "snap"
    store = SessionStore("sess_cr_001", snapshot_dir=snap)
    try:
        # 1. EPOCH_0
        assert store.get_reset_epoch() == 0
        e0 = snapshot_reset_epoch(store)
        assert e0 == 0
        assert store.upsert_file_entry("/f.py", {"mtime_ns": 1, "size_bytes": 10}, expected_reset_epoch=0) is True

        # 2. EPOCH_0 -> EPOCH_1 -> stale writer dropped (I-CR1)
        store.reset_context_state()
        assert store.get_reset_epoch() == 1
        assert store.get_file_entry("/f.py") is None
        assert store.upsert_file_entry("/f.py", {"mtime_ns": 1, "size_bytes": 10}, expected_reset_epoch=0) is False
        assert store.get_file_entry("/f.py") is None

        # 3. DEFERRED_RESET_PENDING -> applied on next guarded write
        store.defer_context_reset(strict=False)
        assert store.upsert_file_entry("/f.py", {"mtime_ns": 2, "size_bytes": 20}, expected_reset_epoch=1) is False
        assert store.get_reset_epoch() == 2

        # 4. EPOCH_CORRUPT -> guarded write drops fail-open
        store.set_meta("reset_epoch", "not-an-int")
        assert store.upsert_file_entry("/f.py", {"mtime_ns": 3, "size_bytes": 30}, expected_reset_epoch=2) is False
        assert store.upsert_file_entry("/f.py", {"mtime_ns": 3, "size_bytes": 30}, expected_reset_epoch=0) is False
    finally:
        store.close()

    # 5. Archive reset marker: NO_RESET -> PUBLISHED_T -> monotonic -> FAIL_OPEN_INF
    marker = snap / "tool-archive" / ".context-reset-sess_cr_001"
    assert context_reset_marker.latest(marker) == 0.0
    assert context_reset_marker.publish(marker, 1000.5, wait=True) is True
    assert context_reset_marker.latest(marker) == 1000.5
    # Idempotent replay & monotonicity (I-CR3): smaller timestamp cannot roll back marker
    assert context_reset_marker.publish(marker, 900.0, wait=True) is True
    assert context_reset_marker.latest(marker) == 1000.5
    # TICKET_QUEUED when pending ticket exists directly
    pdir = marker.with_suffix(".pending")
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "1200.25.reset").touch()
    assert context_reset_marker.latest(marker) == 1200.25
    # Publishing merges pending ticket and cleans it
    assert context_reset_marker.publish(marker, 1100.0, wait=True) is True
    assert context_reset_marker.latest(marker) == 1200.25
    assert list(pdir.glob("*.reset")) == []
    # FAIL_OPEN_INF on corrupt marker (I-CR4)
    marker.write_text("corrupt", encoding="utf-8")
    assert math.isinf(context_reset_marker.latest(marker))


def test_compact_markers_structured_parsing_and_watermarks():
    """Invariants I-CR5 & I-CR6: quoted strings ignored; context_management watermark monotonic; boundary resets it."""
    quoted = json.dumps({"type": "tool_result", "content": "compact_boundary microcompact_boundary"}).encode()
    assert compact_markers.compact_boundary_id(quoted) is None

    seen = []
    new_ids = []
    wm = [0, 0, 0]
    cm1 = json.dumps({"message": {"context_management": {"client_cut_tool_uses": 2}}}).encode()
    bid1 = compact_markers.compact_boundary_id(cm1)
    assert bid1 == "cm:2:0:0"
    assert compact_markers.should_invalidate_for_id(bid1, seen, new_ids, wm) is True
    # Replaying identical cumulative total does NOT re-invalidate
    assert compact_markers.should_invalidate_for_id(bid1, seen, new_ids, wm) is False

    # Full compact_boundary invalidates once and resets cm watermark
    cb = json.dumps({"type": "system", "subtype": "compact_boundary", "uuid": "uuid-1"}).encode()
    bid2 = compact_markers.compact_boundary_id(cb)
    assert bid2 == "u:uuid-1"
    assert compact_markers.should_invalidate_for_id(bid2, seen, new_ids, wm) is True
    assert wm == [0, 0, 0]
    assert compact_markers.should_invalidate_for_id(bid2, seen, new_ids, wm) is False


def test_concurrency_archive_reset_marker_monotonic(tmp_path):
    """Two concurrent publish calls preserve max(ts) without corruption."""
    marker = tmp_path / "snap" / "tool-archive" / ".context-reset-race"
    barrier = threading.Barrier(2)

    def pub(ts):
        barrier.wait(timeout=5)
        context_reset_marker.publish(marker, ts, wait=True)

    t1 = threading.Thread(target=pub, args=(2000.0,))
    t2 = threading.Thread(target=pub, args=(2500.0,))
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    assert context_reset_marker.latest(marker) == 2500.0


@pytest.mark.xfail(
    strict=True,
    reason="DEFECT D10: bump_reset_epoch uses CAST(CAST(value AS INTEGER) + 1 AS TEXT), healing corrupt reset_epoch down to '1' and allowing ABA collision with a stale epoch-1 writer",
)
def test_defect_d10_corrupt_epoch_heal_aba_rollback(tmp_path):
    """Invariant I-CR2: reset_epoch must never move backwards or accept a stale pre-corruption epoch-1 writer."""
    snap = tmp_path / "snap"
    store = SessionStore("sess_aba", snapshot_dir=snap)
    try:
        store.reset_context_state()  # epoch 1
        stale_epoch = snapshot_reset_epoch(store)
        assert stale_epoch == 1
        store.reset_context_state()  # epoch 2
        assert store.get_reset_epoch() == 2

        # External corruption lands in session_meta.reset_epoch
        store.set_meta("reset_epoch", "corrupted-value")
        # Next context reset runs
        store.reset_context_state()
        healed_epoch = store.get_reset_epoch()

        # Invariant I-CR2: epoch must never roll back to <= 1, and stale epoch-1 writer MUST be rejected!
        assert healed_epoch > 2
        assert store.upsert_file_entry(
            "/stale.py", {"mtime_ns": 1, "size_bytes": 10}, expected_reset_epoch=stale_epoch
        ) is False
    finally:
        store.close()
