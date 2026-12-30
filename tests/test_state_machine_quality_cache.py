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


# --- What a refresh must remember (I-QC7) ---------------------------------- #

@pytest.fixture
def saves(tmp_path, monkeypatch):
    """The automatic saves, each written nowhere and noted by its trigger."""
    taken = []
    monkeypatch.setattr(measure, "compact_capture", lambda **kw: taken.append(kw["trigger"]) or "saved.md")
    monkeypatch.setattr(measure, "_checkpoint_cooldown_remaining", lambda result: 0)
    return taken


def _writes(count):
    return {"writes": [(i, f"f{i}.py", None) for i in range(count)]}


def _refreshed(result):
    """The next refresh's record: a new score, plus the fields that are carried."""
    return {"score": 75, "fill_pct": 30, **{k: v for k, v in result.items() if k in measure._CARRY_KEYS}}


def test_every_field_a_save_leaves_is_carried(tmp_path, monkeypatch, saves):
    """A new field on a save fails here until a refresh keeps it."""
    import hook_checkpoint_fast as fast
    import hook_quality
    result = {"score": 75, "fill_pct": 30}
    before = set(result)
    for writes in (0, 9):  # the quality save, then the edit batch
        measure._maybe_checkpoint_on_quality_or_milestone(_writes(writes), tmp_path / "c.json", result, "s.jsonl")
    measure._maybe_progressive_checkpoint(30, tmp_path / "c.json", result, "s.jsonl")
    assert saves == ["quality-80", "milestone-edit-batch", "progressive-20"]

    monkeypatch.setattr(fast, "capture_checkpoint_fast", lambda **kw: "saved.md")
    monkeypatch.setattr(fast, "_confined_transcript", lambda path, runtime: path)
    monkeypatch.setattr(fast.hook_state_markers, "read_stdin_json", lambda limit: {
        "session_id": "sess_qc_carry", "transcript_path": "sess_qc_carry.jsonl", "milestone": "pre-fanout"})
    monkeypatch.setattr(fast.hook_context, "build_context", lambda runtime: type("C", (), {"QUALITY_CACHE_DIR": tmp_path}))
    fast.handle_checkpoint_trigger(["--quiet"])
    hook = json.loads((tmp_path / "quality-cache-sess_qc_carry.json").read_text(encoding="utf-8"))

    assert hook["milestones_captured"] == ["pre-fanout"]
    assert (set(result) | set(hook)) - before <= set(measure._CARRY_KEYS)
    assert hook_quality._CARRY_KEYS is measure._CARRY_KEYS


def test_a_low_score_saves_once_however_often_it_is_refreshed(tmp_path, saves):
    result = {"score": 75, "fill_pct": 30}
    for _refresh in range(20):
        measure._maybe_checkpoint_on_quality_or_milestone(_writes(0), tmp_path / "c.json", result, "s.jsonl")
        result = _refreshed(result)
    assert saves == ["quality-80"]


def test_an_edit_batch_saves_per_batch_and_again_after_a_compaction(tmp_path, saves):
    result = {"score": 95, "fill_pct": 30}
    for writes, total in ((9, 1), (9, 1), (10, 1), (13, 2), (2, 2), (6, 3), (6, 3)):  # 13 -> 2: a compaction
        measure._maybe_checkpoint_on_quality_or_milestone(_writes(writes), tmp_path / "c.json", result, "s.jsonl")
        result = dict(_refreshed(result), score=95)
        assert saves == ["milestone-edit-batch"] * total, writes


def test_both_routes_wait_as_long_between_saves(monkeypatch):
    from hook_state_markers import checkpoint_cooldown_remaining as remaining
    monkeypatch.delenv("TOKEN_OPTIMIZER_CHECKPOINT_COOLDOWN_SECONDS", raising=False)
    assert remaining({"last_checkpoint_epoch": 1000}, 1000) == 90 == measure._CHECKPOINT_COOLDOWN_SECONDS
    assert remaining({"last_checkpoint_epoch": 1000}, 1089.5) == 0.5
    assert remaining({"last_checkpoint_time": "1970-01-01T00:16:40Z"}, 1000) == 90
    assert remaining({"last_checkpoint_time": "yesterday"}, 1000) == 0
    monkeypatch.setenv("TOKEN_OPTIMIZER_CHECKPOINT_COOLDOWN_SECONDS", "11")
    assert remaining({"last_checkpoint_epoch": 1000}, 1000) == 11
    monkeypatch.setattr(measure.time, "time", lambda: 1000.0)
    assert measure._checkpoint_cooldown_remaining({"last_checkpoint_epoch": 1000}) == 90, "read once, at start"


def test_a_scripts_failed_call_still_counts_as_a_failure():
    from context_intel import _has_error_signals
    from hook_state_markers import without_script_result
    call = {"tool_name": "Bash", "tool_use_id": "toolu_cc_1", "tool_input": {"command": "x"}}
    failed = without_script_result({**call, "tool_response": "Traceback (most recent call last): secret"})
    assert failed["script_call_failed"] is True and "secret" not in json.dumps(failed)
    assert "script_call_failed" not in without_script_result({**call, "tool_response": "all went well here"})
    for text in ("TypeError: x is not", "3 FAILED, 2 passed", "kernel panic now", "Unhandled exception"):
        assert _has_error_signals(text)
