"""State-machine tests for Keep-Warm Consent, Tripwire, Arm & Safety (keepwarm)."""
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

from _measure import keepwarm_rearm, keepwarm_safety  # noqa: E402
import measure  # noqa: E402


def test_reachability_tripwire_ladder_and_corrupt_fail_closed(tmp_path, monkeypatch):
    """Drive ABSENT(sustain) -> PROBE_ONLY (strike 1) -> same-day no-op -> OFF (strike 2 >= 24h) -> repromote -> CORRUPT(off)."""
    snap = tmp_path / "snap"
    snap.mkdir(parents=True)
    monkeypatch.setattr(measure, "SNAPSHOT_DIR", snap)

    # 1. ABSENT reads as sustain
    assert measure.keepwarm_tripwire_mode() == "sustain"

    # 2. Zero-spend window NEVER demotes (I-KW1)
    t0 = 1_700_000_000.0
    rec0 = measure.evaluate_keepwarm_tripwire(now=t0, rows=[])
    assert rec0["mode"] == "sustain" and rec0["strikes"] == 0

    # 3. Breach strike 1 -> SUSTAIN -> PROBE_ONLY
    losing_rows = [
        {"status": "ok", "session_id": f"s{i}", "ts": t0 - 100 - i, "cost_usd": 0.05}
        for i in range(measure._KEEPWARM_TRIPWIRE_MIN_PINGS + 2)
    ]
    rec1 = measure.evaluate_keepwarm_tripwire(now=t0, rows=losing_rows)
    assert rec1["mode"] == "probe-only" and rec1["strikes"] == 1

    # 4. Same-day breach (< 24h) does NOT add strike 2 (I-KW3, idempotent)
    rec1_same = measure.evaluate_keepwarm_tripwire(now=t0 + 3600, rows=losing_rows)
    assert rec1_same["mode"] == "probe-only" and rec1_same["strikes"] == 1

    # 5. Breach >= 24h later with >= MIN_PINGS -> PROBE_ONLY -> OFF
    t2 = t0 + 90_000
    losing_rows_2 = [
        {"status": "ok", "session_id": f"s2_{i}", "ts": t2 - 100 - i, "cost_usd": 0.05}
        for i in range(measure._KEEPWARM_TRIPWIRE_MIN_PINGS + 2)
    ]
    rec2 = measure.evaluate_keepwarm_tripwire(now=t2, rows=losing_rows_2)
    assert rec2["mode"] == "off" and rec2["strikes"] == 2

    # 6. Sticky: good window NEVER auto-promotes out of OFF (I-KW2)
    rec_good = measure.evaluate_keepwarm_tripwire(now=t2 + 90_000, rows=[])
    assert rec_good["mode"] == "off"

    # 7. Explicit repromote is sole walk-up path -> SUSTAIN
    measure.keepwarm_tripwire_repromote(now=t2 + 90_100)
    assert measure.keepwarm_tripwire_mode() == "sustain"

    # 8. CORRUPT sidecar fails closed to OFF (I-KW2)
    measure._keepwarm_tripwire_path().write_text("{corrupt", encoding="utf-8")
    assert measure.keepwarm_tripwire_mode() == "off"


def test_consent_and_session_ended_fence(tmp_path, monkeypatch):
    """Drive consent states + unknown rejection (I-KW7) and SessionEnd mark_ended fence (I-KW5)."""
    cfg_dir = tmp_path / "cfg"
    snap = tmp_path / "snap"
    cfg_dir.mkdir(parents=True)
    snap.mkdir(parents=True)
    monkeypatch.setattr(measure, "CONFIG_DIR", cfg_dir)
    monkeypatch.setattr(measure, "CONFIG_PATH", cfg_dir / "config.json")
    monkeypatch.setattr(measure, "_CONFIG_LOCK_PATH", cfg_dir / ".config.lock")
    monkeypatch.setattr(measure, "SNAPSHOT_DIR", snap)

    # Consent transitions: unasked -> asked -> declined; unknown value rejected
    assert measure.keepwarm_consent() == "unasked"
    measure.keepwarm_mark_asked()
    assert measure.keepwarm_consent() == "asked"
    measure.keepwarm_disable()
    assert measure.keepwarm_consent() == "declined"
    assert measure._keepwarm_set_consent("typo-invalid-value") is None
    assert measure.keepwarm_consent() == "declined"

    # SessionEnd fence: direct write AND busy-lock kw2-ends/ fallback (I-KW5)
    sid = "sess_kw_end"
    t_arm = time.time() - 5.0
    assert keepwarm_safety.session_ended(snap, sid, t_arm) is False
    assert keepwarm_safety.mark_ended(snap, sid) is True
    assert keepwarm_safety.session_ended(snap, sid, t_arm) is True
    # Older SessionEnd timestamp does not end a NEWER arm
    assert keepwarm_safety.session_ended(snap, sid, time.time() + 100.0) is False

    # Busy writer lock forces fallback to kw2-ends/<hash>.<rand>
    sid_busy = "sess_kw_busy"
    with keepwarm_rearm.state_lock(snap, 0.5) as held:
        assert held is True
        assert keepwarm_safety.mark_ended(snap, sid_busy) is True
    assert list((snap / "kw2-ends").glob("*"))
    assert keepwarm_safety.session_ended(snap, sid_busy, t_arm) is True


def test_arm_record_classification_and_dedup(tmp_path, monkeypatch):
    """Drive arm classification (still_paused -> resumed -> gone) and pause dedup (I-KW4)."""
    snap = tmp_path / "snap"
    snap.mkdir(parents=True)
    monkeypatch.setattr(measure, "SNAPSHOT_DIR", snap)
    monkeypatch.setattr(keepwarm_safety, "owner_alive", lambda owner, **kw: bool(owner))

    tp = tmp_path / "sess_kw_arm.jsonl"
    tp.write_text('{"type":"assistant"}\n', encoding="utf-8")
    st = tp.stat()
    now = time.time()
    rec = {
        "session_id": "sess_kw_arm",
        "transcript_path": str(tp),
        "model": "claude-sonnet-4-6",
        "prefix_proxy": 20000,
        "ttl_kind": "5m",
        "last_turn_ts": now - 10,
        "transcript_mtime": st.st_mtime,
        "byte_size": st.st_size,
        "ts": now,
        "state": "armed",
        "owner": {"pid": os.getpid(), "start": "now"},
    }

    # 1. still_paused while snapshot unchanged
    assert measure.classify_keepwarm_record(rec, now=now + 60) == "still_paused"

    # 2. resumed when transcript grows (size and mtime move)
    tp.write_text('{"type":"assistant"}\n{"type":"user","text":"back"}\n', encoding="utf-8")
    os.utime(tp, (now + 20, now + 20))
    assert measure.classify_keepwarm_record(rec, now=now + 60) == "resumed"

    # 3. gone when transcript deleted
    tp.unlink()
    assert measure.classify_keepwarm_record(rec, now=now + 60) == "gone"

    # 4. Concurrent/duplicate arm publishing deduplicates to 1 record (I-KW4)
    keepwarm_rearm.publish_arm(measure, rec)
    keepwarm_rearm.publish_arm(measure, rec)
    records = measure.load_keepwarm_records(strict=True)
    assert len(records) == 1
