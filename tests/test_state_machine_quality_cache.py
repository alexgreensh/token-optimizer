"""State-machine tests for Quality-Cache Throttle & Once-Per-Session Markers (quality-cache)."""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "skills" / "token-optimizer" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import measure  # noqa: E402
import quality_cache_gate  # noqa: E402


def test_reachability_throttle_gate_and_path_parity(tmp_path, monkeypatch):
    """Drive MISSING_NOT_DUE -> THROTTLED_FRESH -> EXPIRED_DUE and prove path parity (I-QC1, I-QC2)."""
    qdir = tmp_path / "qcache"
    qdir.mkdir(parents=True)
    monkeypatch.setattr(measure, "QUALITY_CACHE_DIR", qdir)
    sid = "sess_qc_001"
    transcript = str(tmp_path / "abc12345.jsonl")

    # Path parity between lightweight gate and measure.py (I-QC2)
    gate_marker = quality_cache_gate._throttle_marker(transcript, sid, cache_dir=qdir)
    canon_marker = measure._quality_cache_throttle_marker(transcript, sid)
    assert gate_marker == canon_marker

    # 1. MISSING_NOT_DUE -> False (I-QC1: cache miss never triggers transcript parse)
    assert quality_cache_gate._tick_due(120, transcript, sid, cache_dir=qdir) is False

    # 2. THROTTLED_FRESH -> False
    gate_marker.write_text("1", encoding="utf-8")
    assert quality_cache_gate._tick_due(120, transcript, sid, cache_dir=qdir) is False
    # Idempotent replay
    assert quality_cache_gate._tick_due(120, transcript, sid, cache_dir=qdir) is False

    # 3. EXPIRED_DUE -> True once age >= throttle_seconds
    old_t = time.time() - 150.0
    os.utime(gate_marker, (old_t, old_t))
    assert quality_cache_gate._tick_due(120, transcript, sid, cache_dir=qdir) is True

    # Malformed non-string payloads fail open as not-due (I-QC5)
    assert quality_cache_gate._coerce_str(12345) is None
    assert quality_cache_gate._coerce_str(["bad"]) is None
    assert quality_cache_gate._tick_due(120, None, None, cache_dir=qdir) is False


def test_once_per_session_marker_states_and_concurrency(tmp_path, monkeypatch):
    """Drive UNCLAIMED -> CLAIMED_ATOMIC -> MARKED_SESSION_START -> UNUSABLE_SID_OPEN and race 4 threads."""
    qdir = tmp_path / "qcache"
    qdir.mkdir(parents=True)
    monkeypatch.setattr(measure, "QUALITY_CACHE_DIR", qdir)

    # 1. UNUSABLE_SID_OPEN (< 6 chars or empty -> None -> fails open)
    assert measure._once_per_session_marker("ensure-health", "a!") is None
    assert measure._ran_once_this_session("ensure-health", "a!") is False
    assert measure._ran_once_this_session("ensure-health", "a!") is False

    # 2. Concurrent O_CREAT|O_EXCL single winner (I-QC3)
    sid = "sess_once_race_01"
    barrier = threading.Barrier(4)
    results = []
    mu = threading.Lock()

    def claimer():
        barrier.wait(timeout=5)
        already = measure._ran_once_this_session("ensure-health", sid)
        with mu:
            results.append(already)

    threads = [threading.Thread(target=claimer) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # Exactly 1 thread got False ("go ahead") and 3 got True ("already ran")
    assert results.count(False) == 1
    assert results.count(True) == 3

    # 3. Replay returns True (idempotent)
    assert measure._ran_once_this_session("ensure-health", sid) is True

    # 4. _mark_ran_this_session writes/refreshes unconditionally (SessionStart --once-mark)
    sid2 = "sess_mark_02"
    measure._mark_ran_this_session("quality-cache-force", sid2)
    marker2 = measure._once_per_session_marker("quality-cache-force", sid2)
    assert marker2 is not None and marker2.is_file()
    assert measure._ran_once_this_session("quality-cache-force", sid2) is True
