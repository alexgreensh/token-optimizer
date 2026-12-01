"""Queued session events are read by captures and never pruned undrained."""
import json
import os
import sys
import time
import uuid
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/token-optimizer/scripts"
sys.path.insert(0, str(SCRIPTS))

import session_store  # noqa: E402
import session_store_guard  # noqa: E402
from _measure import session_store_spool  # noqa: E402

DECISION = "We decided to keep the synthetic widget cache because it is simpler"


@pytest.fixture(autouse=True)
def _pinned_homes(tmp_path, monkeypatch):
    for name in ("HOME", "CLAUDE_CONFIG_DIR", "CODEX_HOME"):
        folder = tmp_path / ("home-" + name.lower())
        folder.mkdir()
        monkeypatch.setenv(name, str(folder))


def _queue(store_dir, sid, data, age_hours=0.0, suffix=".pending"):
    spool = store_dir / (sid + ".spool")
    spool.mkdir(parents=True, exist_ok=True, mode=0o700)
    event_id = uuid.uuid4().hex
    path = spool / (event_id + suffix)
    path.write_text(json.dumps(dict(data, id=event_id)), encoding="utf-8")
    if age_hours:
        then = time.time() - age_hours * 3600
        os.utime(path, (then, then))
    return path


def _age(path, hours):
    then = time.time() - hours * 3600
    os.utime(path, (then, then))


def test_compaction_capture_sees_a_queued_decision(tmp_path, monkeypatch, capsys):
    store = session_store.SessionStore("synthetic-compact", snapshot_dir=tmp_path)
    store.insert_intel_event("Read", "t1", "read a synthetic file", 7)
    store.close()
    _queue(store._store_dir, "synthetic-compact", {"kind": "decisions", "decisions": [DECISION]})
    # Files that run earlier drop session_store from sys.modules, so the capture
    # would import a fresh copy that never sees the patch below.
    monkeypatch.setitem(sys.modules, "session_store", session_store)
    monkeypatch.setattr(session_store, "SNAPSHOT_DIR", tmp_path)
    import measure
    measure.dynamic_compact_instructions(session_id="synthetic-compact")
    out = capsys.readouterr().out
    assert "CRITICAL DECISIONS" in out and DECISION[:60] in out
    assert not list((store._store_dir / "synthetic-compact.spool").glob("*.pending"))


def test_drain_for_read_is_bounded_by_its_deadline(tmp_path, monkeypatch):
    store = session_store.SessionStore("synthetic-bound", snapshot_dir=tmp_path)
    store._connect()
    calls = []
    monkeypatch.setattr(session_store_spool, "drain", lambda *a, **k: calls.append(1))
    _queue(store._store_dir, "synthetic-bound", {"kind": "decisions", "decisions": [DECISION]})
    start = time.monotonic()
    session_store_spool.drain_for_read(store, seconds=0.05)
    assert time.monotonic() - start < 0.5 and calls
    store.close()


def _old_store(tmp_path, sid, hours=72):
    store = session_store.SessionStore(sid, snapshot_dir=tmp_path)
    store.set_meta("synthetic", "kept")
    store.close()
    db = store._store_dir / (sid + ".db")
    for suffix in (".db-wal", ".db-shm"):
        try:
            db.with_suffix(suffix).unlink()
        except FileNotFoundError:
            pass
    _age(db, hours)
    return store._store_dir, db


def test_prune_keeps_a_store_with_undrained_pending_events(tmp_path):
    if session_store_guard.fcntl is None:
        pytest.skip("pruning is disabled without fcntl")
    store_dir, db = _old_store(tmp_path, "synthetic-undrained")
    pending = _queue(store_dir, "synthetic-undrained",
                     {"kind": "decisions", "decisions": [DECISION]}, age_hours=72)
    _age(pending.parent, 72)
    assert session_store_guard.prune_old_stores(store_dir, time.time() - 48 * 3600) == 0
    assert db.exists() and pending.exists()


def test_prune_removes_drained_spool_with_its_store(tmp_path):
    if session_store_guard.fcntl is None:
        pytest.skip("pruning is disabled without fcntl")
    store_dir, db = _old_store(tmp_path, "synthetic-drained")
    stale = _queue(store_dir, "synthetic-drained",
                   {"kind": "hint_serves", "paths": [], "timestamp": 0}, age_hours=72, suffix=".deferred")
    _age(stale.parent, 72)
    assert session_store_guard.prune_old_stores(store_dir, time.time() - 48 * 3600) == 1
    assert not db.exists() and not stale.parent.exists()


def test_pending_past_the_hard_cap_is_abandoned_so_disk_is_bounded(tmp_path):
    if session_store_guard.fcntl is None:
        pytest.skip("pruning is disabled without fcntl")
    hours = session_store_guard.MAX_RETENTION_HOURS + 24
    store_dir, db = _old_store(tmp_path, "synthetic-abandoned", hours=hours)
    pending = _queue(store_dir, "synthetic-abandoned",
                     {"kind": "decisions", "decisions": [DECISION]}, age_hours=hours)
    _age(pending.parent, hours)
    assert session_store_guard.prune_old_stores(store_dir, time.time() - 48 * 3600) == 1
    assert not db.exists() and not pending.parent.exists()


def test_recent_spool_activity_keeps_an_old_store(tmp_path):
    if session_store_guard.fcntl is None:
        pytest.skip("pruning is disabled without fcntl")
    store_dir, db = _old_store(tmp_path, "synthetic-live")
    (store_dir / "synthetic-live.spool").mkdir(mode=0o700)
    assert session_store_guard.prune_old_stores(store_dir, time.time() - 48 * 3600) == 0
    assert db.exists()


def test_orphan_spool_without_store_is_removed_once_stale(tmp_path):
    if session_store_guard.fcntl is None:
        pytest.skip("pruning is disabled without fcntl")
    store_dir = tmp_path / "session-store"
    hours = session_store_guard.MAX_RETENTION_HOURS + 24
    stale = _queue(store_dir, "synthetic-orphan", {"kind": "decisions", "decisions": [DECISION]}, age_hours=hours)
    young = _queue(store_dir, "synthetic-young", {"kind": "decisions", "decisions": [DECISION]}, age_hours=72)
    _age(stale.parent, hours)
    _age(young.parent, 72)
    session_store_guard.prune_old_stores(store_dir, time.time() - 48 * 3600)
    assert not stale.parent.exists()
    assert young.exists()
