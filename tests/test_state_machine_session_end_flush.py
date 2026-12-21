"""State-machine tests for Session-End Flush, Backfill & Dashboard Self-Heal (session-end-flush)."""
from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "skills" / "token-optimizer" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from _measure import dashboard_heal_claim, selfheal_guard, session_flush_lock, status_bar_lock  # noqa: E402
import measure  # noqa: E402


def test_reachability_flush_lock_and_status_bar_lock_states(tmp_path):
    """Drive session_flush_lock (IDLE -> LOCKED -> STALE_DEAD_OWNER -> STALE_NO_OWNER -> IDLE) and status_bar_lock."""
    snap = tmp_path / "snap"
    facade = SimpleNamespace(
        SNAPSHOT_DIR=snap,
        _STATUS_BAR_LOCK_STALE_S=30.0,
        _status_bar_lock_path=lambda sid: snap / f"status-bar-{sid}.lock",
    )

    # 1. IDLE -> LOCKED -> contending caller gets None -> release -> IDLE
    h1 = session_flush_lock.acquire(facade, max_age_seconds=120)
    assert h1 is not None
    assert session_flush_lock.acquire(facade, max_age_seconds=120) is None
    session_flush_lock.release(h1)
    # Idempotent double release
    session_flush_lock.release(h1)
    assert not (snap / ".session-end-flush.lock").exists()

    # 2. STALE_DEAD_OWNER (dead PID + valid 32-hex nonce) -> reclaimed immediately
    lock_dir = snap / ".session-end-flush.lock"
    lock_dir.mkdir(parents=True)
    (lock_dir / "owner").write_text(f"99999999 {'a' * 32}", encoding="ascii")
    h2 = session_flush_lock.acquire(facade, max_age_seconds=120)
    assert h2 is not None
    session_flush_lock.release(h2)

    # 3. STALE_NO_OWNER (crash between mkdir and owner write) -> blocked while fresh, reclaimed after max_age
    lock_dir.mkdir(parents=True)
    assert session_flush_lock.acquire(facade, max_age_seconds=120) is None
    old_t = time.time() - 200
    os.utime(lock_dir, (old_t, old_t))
    h3 = session_flush_lock.acquire(facade, max_age_seconds=120)
    assert h3 is not None
    session_flush_lock.release(h3)

    # 4. Status-bar lock: FREE -> CLAIMED -> ADOPTED -> RELEASED; wrong token refused (I-SEF6)
    tok = status_bar_lock.acquire(facade, "sess_sb")
    assert tok is not None
    assert status_bar_lock.acquire(facade, "sess_sb") is None
    assert status_bar_lock.adopt(facade, "sess_sb", "wrong-token") is False
    assert status_bar_lock.adopt(facade, "sess_sb", tok) is True
    assert status_bar_lock.release(facade, "sess_sb", "wrong-token") is False
    assert status_bar_lock.release(facade, "sess_sb", tok) is True
    assert status_bar_lock.release(facade, "sess_sb", tok) is False


def test_selfheal_guard_backoff_and_ceilings(tmp_path):
    """Drive selfheal_guard through IDLE -> BACKED_OFF_24H -> IDLE and check time/memory ceilings."""
    snap = tmp_path / "snap"
    assert selfheal_guard.backoff_active(snap) is False
    assert selfheal_guard.check(snap, started=0.0, now=10.0, rss_mb=100.0) is None
    assert selfheal_guard.check(snap, started=0.0, now=700.0, rss_mb=100.0) is not None
    assert selfheal_guard.check(snap, started=0.0, now=10.0, rss_mb=2000.0) is not None

    selfheal_guard._write_backoff(snap, "time 700s > 600s")
    assert selfheal_guard.backoff_active(snap) is True
    selfheal_guard.clear_backoff(snap)
    assert selfheal_guard.backoff_active(snap) is False


def test_concurrency_flush_lock_single_winner(tmp_path):
    """Two concurrent flush workers racing on session_flush_lock yield exactly 1 holder."""
    snap = tmp_path / "snap"
    facade = SimpleNamespace(SNAPSHOT_DIR=snap)
    barrier = threading.Barrier(2)
    handles = []
    mu = threading.Lock()

    def worker():
        barrier.wait(timeout=5)
        h = session_flush_lock.acquire(facade, max_age_seconds=120)
        with mu:
            handles.append(h)
        if h is not None:
            time.sleep(0.03)
            session_flush_lock.release(h)

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    assert sum(1 for h in handles if h is not None) == 1


@pytest.mark.xfail(
    strict=True,
    reason="DEFECT D1: session_flush_lock.acquire permanently deadlocks forever when .session-end-flush.lock/owner is truncated or corrupt (ignores max_age_seconds)",
)
def test_defect_d1_truncated_owner_permanently_deadlocks_flush_lock(tmp_path):
    """Invariant I-SEF1: a crash leaving a truncated/empty owner file must be reclaimable once max_age_seconds passes."""
    snap = tmp_path / "snap"
    lock_dir = snap / ".session-end-flush.lock"
    lock_dir.mkdir(parents=True)
    # Simulate process killed mid-write of non-atomic write_text -> empty/truncated owner file
    owner_file = lock_dir / "owner"
    owner_file.write_text("", encoding="ascii")
    old_t = time.time() - 3600  # 1 hour old, far past 120s max_age_seconds
    os.utime(owner_file, (old_t, old_t))
    os.utime(lock_dir, (old_t, old_t))

    facade = SimpleNamespace(SNAPSHOT_DIR=snap)
    handle = session_flush_lock.acquire(facade, max_age_seconds=120)
    try:
        assert handle is not None, "Flush lock permanently deadlocked on stale corrupt owner file"
    finally:
        session_flush_lock.release(handle)


@pytest.mark.xfail(
    strict=True,
    reason="DEFECT D7: dashboard_heal_claim.claim returns True on OSError (unwritable SNAPSHOT_DIR), causing a detached self-heal spawn storm",
)
def test_defect_d7_dashboard_heal_claim_fails_open_on_unwritable_dir(tmp_path):
    """Invariant I-SEF4: claim() must fail CLOSED (False) when SNAPSHOT_DIR is unwritable/degraded."""
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("file blocking mkdir", encoding="utf-8")
    facade = SimpleNamespace(
        SNAPSHOT_DIR=blocker / "snap",
        _DASHBOARD_HEAL_LOCK_NAME="dashboard.heal.lock",
        _DASHBOARD_HEAL_LOCK_STALE_SECONDS=60,
        _dashboard_selfheal_inflight=lambda: False,
        os=os,
        time=time,
    )
    assert dashboard_heal_claim.claim(facade) is False
