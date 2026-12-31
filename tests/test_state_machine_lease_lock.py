"""State-machine tests for LeaseLock & stale-lease sweeper (lease-lock)."""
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

import hook_runtime  # noqa: E402
from hook_runtime import LeaseLock, _sweep_stale_leases  # noqa: E402


def _write_lease(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload, separators=(",", ":"), sort_keys=True), encoding="utf-8")


def test_reachability_all_named_states(tmp_path):
    """Drive LeaseLock through FREE -> HELD -> RELEASED_* -> EXPIRED -> MALFORMED -> CLOCK_SKEWED -> FREE."""
    lease_path = tmp_path / "test.lease"
    # 1. FREE
    assert not lease_path.exists()

    # 2. FREE -> HELD -> RELEASED_RECLAIMABLE
    lock = LeaseLock(lease_path, acquire_timeout=0.0, lease_seconds=10.0, cohort_throttle=False)
    assert lock.acquire() is True
    assert lease_path.exists()
    owner = json.loads(lease_path.read_text(encoding="utf-8"))
    assert owner["released"] == 0
    assert owner["nonce"] == lock.nonce

    lock.release()
    # Invariant I-LL4: tombstone remains on disk with released=1
    assert lease_path.exists()
    tombstone = json.loads(lease_path.read_text(encoding="utf-8"))
    assert tombstone["released"] == 1
    assert not lock._owner_path.exists()

    # 3. RELEASED_RESERVED (different PID, reuse_wall in future, reclaim_released=False)
    now = time.time()
    _write_lease(lease_path, {
        "pid": os.getpid() + 99999,
        "nonce": "other-nonce-1",
        "released": 1,
        "created_wall": now - 1.0,
        "reuse_wall": now + 30.0,
        "expires_wall": now + 30.0,
    })
    blocked = LeaseLock(lease_path, acquire_timeout=0.02, cohort_throttle=True, reclaim_released=False)
    assert blocked.acquire() is False
    # Opting into reclaim_released=True reclaims RELEASED_RESERVED immediately
    distinct = LeaseLock(lease_path, acquire_timeout=0.0, cohort_throttle=False, reclaim_released=True)
    assert distinct.acquire() is True
    distinct.release()

    # 4. EXPIRED -> reclaimed -> FREE -> HELD
    _write_lease(lease_path, {
        "pid": os.getpid() + 99999,
        "nonce": "expired-nonce",
        "released": 0,
        "created_wall": now - 60.0,
        "reuse_wall": now - 50.0,
        "expires_wall": now - 10.0,
    })
    reclaimer = LeaseLock(lease_path, acquire_timeout=0.0, reclaim_grace=0.25)
    assert reclaimer.acquire() is True
    assert json.loads(lease_path.read_text(encoding="utf-8"))["nonce"] == reclaimer.nonce
    reclaimer.release()

    # 5. MALFORMED -> reclaimed after grace
    lease_path.write_text("{truncated-json", encoding="utf-8")
    old_ts = now - 5.0
    os.utime(lease_path, (old_ts, old_ts))
    healer = LeaseLock(lease_path, acquire_timeout=0.0, reclaim_grace=0.25)
    assert healer.acquire() is True
    healer.release()

    # 6. CLOCK_SKEWED -> never stolen (I-LL6)
    _write_lease(lease_path, {
        "pid": os.getpid() + 99999,
        "nonce": "future-nonce",
        "released": 0,
        "created_wall": now + 3600.0,
        "reuse_wall": now + 3610.0,
        "expires_wall": now + 3610.0,
    })
    skew_contender = LeaseLock(lease_path, acquire_timeout=0.0, reclaim_grace=0.25)
    assert skew_contender.acquire() is False
    assert json.loads(lease_path.read_text(encoding="utf-8"))["nonce"] == "future-nonce"


def test_invalid_transitions_and_idempotent_release(tmp_path):
    """Releasing twice or releasing an unacquired lock is idempotent; live lease is never stolen."""
    lease_path = tmp_path / "live.lease"
    holder = LeaseLock(lease_path, acquire_timeout=0.0, lease_seconds=30.0)
    assert holder.acquire() is True

    contender = LeaseLock(lease_path, acquire_timeout=0.02, lease_seconds=30.0)
    assert contender.acquire() is False
    # Calling release() on an unacquired contender does not touch holder's lease
    contender.release()
    assert json.loads(lease_path.read_text(encoding="utf-8"))["released"] == 0

    # Double release on holder is idempotent
    holder.release()
    holder.release()
    assert json.loads(lease_path.read_text(encoding="utf-8"))["released"] == 1


def test_crash_simulation_orphans_and_sweeper(tmp_path):
    """Simulate crashes leaving orphan candidates, reclaim claims, and long-expired .qlease tombstones."""
    now = time.time()
    qlease_old = tmp_path / "sess1.qlease"
    _write_lease(qlease_old, {
        "pid": 12345, "nonce": "old1", "released": 1,
        "created_wall": now - 7200, "reuse_wall": now - 7190, "expires_wall": now - 7190,
    })
    qlease_live = tmp_path / "sess2.qlease"
    _write_lease(qlease_live, {
        "pid": os.getpid(), "nonce": "live2", "released": 0,
        "created_wall": now - 1, "reuse_wall": now + 10, "expires_wall": now + 10,
    })
    orphan_cand = tmp_path / ".sess1.qlease.candidate-deadbeef"
    orphan_cand.write_text("{}", encoding="utf-8")
    os.utime(orphan_cand, (now - 90000, now - 90000))

    orphan_reclaim = tmp_path / ".sess1.qlease.reclaim-deadbeef"
    orphan_reclaim.write_text("{}", encoding="utf-8")
    os.utime(orphan_reclaim, (now - 90000, now - 90000))

    fresh_cand = tmp_path / ".sess2.qlease.candidate-fresh"
    fresh_cand.write_text("{}", encoding="utf-8")

    removed = _sweep_stale_leases(tmp_path, now=now)
    assert removed == 3
    assert not qlease_old.exists()
    assert not orphan_cand.exists()
    assert not orphan_reclaim.exists()
    # Live artifacts untouched (I3.1)
    assert qlease_live.exists()
    assert fresh_cand.exists()

    # Crash during _try_create before os.link cleans up candidate
    bad_dir = tmp_path / "not-a-dir"
    bad_dir.write_text("blocker", encoding="utf-8")
    fail_lock = LeaseLock(bad_dir / "x.lease", acquire_timeout=0.0)
    assert fail_lock.acquire() is False
    assert fail_lock.storage_error is True


def test_concurrency_mutual_exclusion_and_single_reclaimer(tmp_path):
    """Two concurrent writers observe strict mutual exclusion (I-LL1) and single reclaim (I-LL2)."""
    lease_path = tmp_path / "race.lease"
    barrier = threading.Barrier(4)
    # The winner holds on until all four have tried. After a fixed time a slow
    # thread could come after the release and win a free lease fairly.
    all_tried = threading.Barrier(4)
    winners = []
    lock_mu = threading.Lock()

    def worker():
        barrier.wait(timeout=5)
        lk = LeaseLock(lease_path, acquire_timeout=0.0, lease_seconds=60.0)
        won = lk.acquire()
        if won:
            with lock_mu:
                winners.append(lk.nonce)
        all_tried.wait(timeout=30)
        if won:
            lk.release()

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(winners) == 1

    # Now plant one expired lease and race 4 reclaimers simultaneously
    now = time.time()
    _write_lease(lease_path, {
        "pid": 999999, "nonce": "stale-gen", "released": 0,
        "created_wall": now - 100, "reuse_wall": now - 90, "expires_wall": now - 50,
    })
    reclaim_winners = []
    barrier2 = threading.Barrier(4)
    all_tried2 = threading.Barrier(4)

    def reclaim_worker():
        barrier2.wait()
        lk = LeaseLock(lease_path, acquire_timeout=0.0, lease_seconds=60.0)
        won = lk.acquire()
        if won:
            with lock_mu:
                reclaim_winners.append(lk.nonce)
        all_tried2.wait(timeout=30)
        if won:
            lk.release()

    threads2 = [threading.Thread(target=reclaim_worker) for _ in range(4)]
    for t in threads2:
        t.start()
    for t in threads2:
        t.join()

    assert len(reclaim_winners) == 1


def test_non_object_owner_is_reclaimed_after_grace(tmp_path):
    path = tmp_path / "malformed.lease"
    path.write_text("[]", encoding="utf-8")
    old = time.time() - 5.0
    os.utime(path, (old, old))

    lock = LeaseLock(path, acquire_timeout=0.0, reclaim_grace=0.25)
    assert lock.acquire()
    try:
        assert json.loads(path.read_text(encoding="utf-8"))["nonce"] == lock.nonce
    finally:
        lock.release()


def test_sweep_removes_aged_non_object_owner(tmp_path):
    path = tmp_path / "malformed.qlease"
    path.write_text("[]", encoding="utf-8")
    now = time.time()
    old = now - 90000
    os.utime(path, (old, old))

    assert _sweep_stale_leases(tmp_path, now=now) == 1
    assert not path.exists()
