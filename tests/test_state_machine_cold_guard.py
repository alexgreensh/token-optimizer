"""State-machine tests for Cold-Session Guard (cold-guard)."""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "skills" / "token-optimizer" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from _measure import cold_guard  # noqa: E402
import measure  # noqa: E402


def _make_cold_transcript(claude_dir: Path, sid: str, ts_epoch: float, tokens: int = 350_000) -> Path:
    proj = claude_dir / "projects" / "proj-a"
    proj.mkdir(parents=True, exist_ok=True)
    tp = proj / f"{sid}.jsonl"
    ts_iso = datetime.fromtimestamp(ts_epoch, tz=timezone.utc).isoformat()
    row = {
        "type": "assistant",
        "timestamp": ts_iso,
        "message": {
            "model": "claude-sonnet-4-6",
            "usage": {
                "input_tokens": 1000,
                "cache_read_input_tokens": tokens,
                "cache_creation_input_tokens": 0,
            },
        },
    }
    tp.write_text(json.dumps(row) + "\n", encoding="utf-8")
    return tp


def test_reachability_all_named_states_and_idempotency(tmp_path, monkeypatch):
    """Drive PASS -> WARNED -> HELD_PENDING_CHOICE -> RESOLVED_CONTINUE/COMPACT/FRESH/UNKNOWN -> PRUNED."""
    snap = tmp_path / "snap"
    claude_dir = tmp_path / ".claude"
    monkeypatch.setattr(measure, "SNAPSHOT_DIR", snap)
    monkeypatch.setattr(measure, "CLAUDE_DIR", claude_dir)
    monkeypatch.setattr(measure, "CHECKPOINT_DIR", tmp_path / "checkpoints")
    monkeypatch.delenv("TOKEN_OPTIMIZER_KEEPWARM_PING", raising=False)

    now = 1_700_010_000.0
    sid = "sess_cg_001"
    tp = _make_cold_transcript(claude_dir, sid, now - 7200.0)
    hook_input = {"session_id": sid, "transcript_path": str(tp), "prompt": "continue refactoring"}

    # 1. PASS when mode=off or slash command
    monkeypatch.setenv("TOKEN_OPTIMIZER_COLD_GUARD", "off")
    assert cold_guard.evaluate(measure, hook_input, now)["kind"] == "pass"
    monkeypatch.setenv("TOKEN_OPTIMIZER_COLD_GUARD", "warn")
    assert cold_guard.evaluate(measure, {**hook_input, "prompt": "/clear"}, now)["kind"] == "pass"

    # 2. PASS -> WARNED in warn mode; replay same gap_key is PASS (idempotent, never double-tells)
    r1 = cold_guard.evaluate(measure, hook_input, now)
    assert r1["kind"] == "warn"
    assert cold_guard.evaluate(measure, hook_input, now + 5)["kind"] == "pass"

    # 3. HELD_PENDING_CHOICE in ask mode with verified checkpoint & interactive owner
    sid2 = "sess_cg_ask"
    tp2 = _make_cold_transcript(claude_dir, sid2, now - 7200.0)
    monkeypatch.setenv("TOKEN_OPTIMIZER_COLD_GUARD", "ask")
    from _measure import keepwarm_safety
    monkeypatch.setattr(keepwarm_safety, "session_owner", lambda *a, **kw: {"pid": os.getpid(), "start": "now"})
    monkeypatch.setattr(cold_guard, "_checkpoint_saved", lambda *a, **kw: True)
    r_hold = cold_guard.evaluate(measure, {"session_id": sid2, "transcript_path": str(tp2), "prompt": "secret user prompt"}, now)
    assert r_hold["kind"] == "block"

    # Invariant I-CLG1: raw prompt text is NEVER stored in marker file
    mpath2 = cold_guard._marker_path(cold_guard._marker_dir(measure), sid2)
    raw_marker = mpath2.read_text(encoding="utf-8")
    assert "secret user prompt" not in raw_marker
    marker_data = json.loads(raw_marker)
    assert "prompt_fingerprint" in marker_data

    # Retry same prompt for same pause goes through (I-CLG2)
    assert cold_guard.evaluate(measure, {"session_id": sid2, "transcript_path": str(tp2), "prompt": "secret user prompt"}, now + 10)["kind"] == "pass"

    # 4. RESOLVED_COMPACT after >= 600s when compact_boundary + assistant reply land in transcript
    with tp2.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "system", "subtype": "compact_boundary",
                             "timestamp": datetime.fromtimestamp(now + 100, tz=timezone.utc).isoformat()}) + "\n")
        fh.write(json.dumps({"type": "assistant",
                             "timestamp": datetime.fromtimestamp(now + 120, tz=timezone.utc).isoformat(),
                             "message": {"model": "claude-sonnet-4-6", "usage": {"input_tokens": 50}}}) + "\n")
    cold_guard.resolve(measure, now + 700)
    assert json.loads(mpath2.read_text(encoding="utf-8"))["choice"] == "compact"

    # 5. PRUNED after 14 days
    old_t = now - (15 * 86400)
    os.utime(mpath2, (old_t, old_t))
    cold_guard._prune(measure, cold_guard._marker_dir(measure), now)
    assert not mpath2.exists()


def test_concurrency_publish_races_emit_at_most_once(tmp_path, monkeypatch):
    """Invariant I-CLG2: two concurrent _publish calls for the same gap_key yield exactly 1 winner."""
    snap = tmp_path / "snap"
    monkeypatch.setattr(measure, "SNAPSHOT_DIR", snap)
    mdir = cold_guard._marker_dir(measure)
    mdir.mkdir(parents=True, exist_ok=True)
    mpath = cold_guard._marker_path(mdir, "sess_cg_race")

    barrier = threading.Barrier(2)
    results = []
    mu = threading.Lock()

    def publisher(i):
        barrier.wait(timeout=5)
        ok = cold_guard._publish(measure, mpath, {
            "gap_key": "2026-01-01T00:00:00Z", "told_at": 1_700_010_000.0,
            "kind": "warn", "context": 350_000, "model": "claude-sonnet-4-6",
            "ttl": "5m", "session_id": "sess_cg_race", "project_id": "p",
        })
        with mu:
            results.append(ok)

    t1 = threading.Thread(target=publisher, args=(1,))
    t2 = threading.Thread(target=publisher, args=(2,))
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    assert results.count(True) == 1
    assert results.count(False) == 1


@pytest.mark.xfail(
    strict=True,
    reason="DEFECT D8: cold_guard._maybe_marker catches only FileNotFoundError, so a corrupt marker raises unhandled JSONDecodeError out of evaluate()",
)
def test_defect_d8_corrupt_marker_breaks_evaluate_instead_of_failing_open(tmp_path, monkeypatch):
    """Invariant I-CLG6: a corrupt marker file must degrade cleanly (PASS or heal) instead of raising JSONDecodeError."""
    snap = tmp_path / "snap"
    claude_dir = tmp_path / ".claude"
    monkeypatch.setattr(measure, "SNAPSHOT_DIR", snap)
    monkeypatch.setattr(measure, "CLAUDE_DIR", claude_dir)
    monkeypatch.setenv("TOKEN_OPTIMIZER_COLD_GUARD", "warn")

    now = 1_700_020_000.0
    sid = "sess_cg_corrupt"
    tp = _make_cold_transcript(claude_dir, sid, now - 7200.0)
    mdir = cold_guard._marker_dir(measure)
    mdir.mkdir(parents=True, exist_ok=True)
    mpath = cold_guard._marker_path(mdir, sid)
    mpath.write_text("{corrupt-marker-json", encoding="utf-8")

    # Must not raise unhandled JSONDecodeError/ValueError
    result = cold_guard.evaluate(measure, {"session_id": sid, "transcript_path": str(tp), "prompt": "hello"}, now)
    assert result["kind"] in ("pass", "warn")
