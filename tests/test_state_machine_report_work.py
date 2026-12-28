"""State-machine tests for Report Work Coordinator & Input Cache (report-work)."""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import threading
import time
import types
import zlib
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "skills" / "token-optimizer" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from _measure import report_work  # noqa: E402
from _measure import transcript_stream  # noqa: E402


def _make_facade(snap: Path):
    snap.mkdir(parents=True, exist_ok=True)
    return types.SimpleNamespace(
        SNAPSHOT_DIR=snap,
        CLAUDE_DIR=snap / ".claude",
        DASHBOARD_PATH=snap / "dashboard.html",
        _USAGE_PARSER_VERSION=1,
        _PROJECT_JSONL_STAT_TTL=30.0,
        _load_pricing_tier=lambda: "pro",
        PRICING_TIERS={"pro": 1},
        _cleanup_quality_cache=lambda: None,
    )


def test_reachability_all_named_states_and_idempotency(tmp_path, monkeypatch):
    """Drive UNLOCKED -> ACTIVE_SINGLE_FLIGHT -> INPUTS_CACHE_MISS -> INPUTS_CACHE_HIT -> CORRUPT_SELF_HEAL -> DEFERRED_HOOK."""
    snap = tmp_path / "snap"
    facade = _make_facade(snap)
    src = tmp_path / "session_001.jsonl"
    src.write_text(json.dumps({"type": "user"}) + "\n", encoding="utf-8")
    monkeypatch.setattr(transcript_stream, "needs_resume", lambda p: False)

    # 1. UNLOCKED -> ACTIVE_SINGLE_FLIGHT
    with report_work.single_flight(snap) as held:
        assert held is True
        # Contended second acquisition on same state dir fails immediately (single-flight)
        with report_work.single_flight(snap) as held2:
            assert held2 is False

    # 2. Released lock is immediately re-acquirable
    with report_work.single_flight(snap) as held3:
        assert held3 is True

    # 3. INPUTS_CACHE_MISS -> INPUTS_CACHE_HIT -> idempotent replay
    work = report_work.Pass(facade)
    work.connect()
    assert work.db is not None
    token = report_work._active.set(work)
    try:
        calls = []

        def compute():
            calls.append(1)
            return {"tokens": 123, "tags": {"a", "b"}}

        v1 = report_work.cached("parse_test", str(src), compute)
        assert v1 == {"tokens": 123, "tags": {"a", "b"}}
        assert len(calls) == 1

        # Idempotent cache hit: compute() not re-run
        v2 = report_work.cached("parse_test", str(src), compute)
        assert v2 == v1
        assert len(calls) == 1

        # 4. INPUTS_CACHE_CORRUPT_SELF_HEAL: corrupt zlib payload triggers clean recompute and heals DB
        work.db.execute("UPDATE inputs SET value=? WHERE kind='parse_test'", (b"not-valid-zlib",))
        v3 = report_work.cached("parse_test", str(src), compute)
        assert v3 == v1
        assert len(calls) == 2
        # Subsequent read hits healed entry without recomputing
        v4 = report_work.cached("parse_test", str(src), compute)
        assert v4 == v1
        assert len(calls) == 2

        # 5. Evolving source (mutated mid-compute) is NEVER stamped into inputs cache
        def mutating_compute():
            src.write_text(json.dumps({"type": "user", "extra": 1}) + "\n", encoding="utf-8")
            return {"tokens": 999}

        v_mut = report_work.cached("mut_test", str(src), mutating_compute)
        assert v_mut == {"tokens": 999}
        row = work.db.execute("SELECT value FROM inputs WHERE kind='mut_test'").fetchone()
        assert row is None
    finally:
        report_work._active.reset(token)
        work.db.close()

    # 6. DEFERRED_HOOK: explicit hook context never blocks or runs heavy work
    with report_work.hook_only():
        assert report_work.explicit_hook() is True
    assert report_work._defer(facade, "collect_sessions") == 0
    assert report_work._defer(facade, "_live_savings_payload") == {"ok": False, "refresh_pending": True}


def test_invalid_transitions_symlink_db_and_prune_guards(tmp_path):
    """Symlinked report-inputs.db is skipped; prune respects .DO-NOT-DELETE, symlinks, hardlinks, and allowlist."""
    snap = tmp_path / "snap"
    facade = _make_facade(snap)

    # Symlinked report-inputs.db must be refused (fail-open to db=None)
    target = tmp_path / "outside.db"
    target.write_bytes(b"")
    (snap / "report-inputs.db").symlink_to(target)
    work = report_work.Pass(facade)
    work.connect()
    assert work.db is None

    # Prune guards
    qdir = tmp_path / "qcache"
    qdir.mkdir()
    old_t = time.time() - (20 * 86400)

    eligible = qdir / "quality-cache-sess1.json"
    unrelated = qdir / "user-notes.json"
    linked_orig = tmp_path / "hardlinked-orig.json"
    hardlinked = qdir / "resumable-sess2.json"
    sym_marker = qdir / "prompt-cache-sess3.json"
    for p in (eligible, unrelated, linked_orig):
        p.write_text("{}", encoding="utf-8")
        os.utime(p, (old_t, old_t))
    os.link(linked_orig, hardlinked)
    sym_marker.symlink_to(unrelated)

    # .DO-NOT-DELETE opts out entire directory
    dnd = qdir / ".DO-NOT-DELETE"
    dnd.write_text("keep\n", encoding="utf-8")
    assert report_work.prune(qdir, days=7) == 0
    assert eligible.exists()

    # Remove opt-out: ONLY eligible regular nlink=1 allowlisted marker is pruned
    dnd.unlink()
    removed = report_work.prune(qdir, days=7)
    assert removed == 1
    assert not eligible.exists()
    assert unrelated.exists()
    assert hardlinked.exists()
    assert sym_marker.is_symlink()

    # Idempotent replay of prune removes 0
    assert report_work.prune(qdir, days=7) == 0


def test_prune_works_where_folder_listings_have_no_link_counts(tmp_path, monkeypatch):
    """Windows fills st_nlink with 0 in a listing. Old files still go, hard links still stay."""
    listing = os.scandir

    class Entry:
        def __init__(self, entry):
            self.name, self.path, self._entry = entry.name, entry.path, entry

        def stat(self, follow_symlinks=True):
            fields = list(self._entry.stat(follow_symlinks=follow_symlinks))
            fields[3] = 0
            return os.stat_result(fields)

    class Listing(list):
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    old = time.time() - 20 * 86400
    gone, kept, other = (tmp_path / name for name in ("quality-cache-a.json", "resumable-b.json", "other.json"))
    for path in (gone, other):
        path.write_text("{}", encoding="utf-8")
        os.utime(path, (old, old))
    os.link(other, kept)

    def windows_listing(folder):
        with listing(folder) as entries:
            return Listing(Entry(entry) for entry in entries)

    monkeypatch.setattr(report_work.os, "scandir", windows_listing)
    assert report_work.prune(tmp_path, days=7) == 1
    assert not gone.exists() and kept.exists() and other.exists()


def test_concurrency_single_flight_strictly_one_winner(tmp_path):
    """Under 4 concurrent contenders on report-work.lock, exactly 1 holds the lock at a time."""
    snap = tmp_path / "snap"
    snap.mkdir()
    barrier = threading.Barrier(4)
    winners = []
    mu = threading.Lock()
    release_evt = threading.Event()

    def contender(idx: int):
        barrier.wait(timeout=5)
        with report_work.single_flight(snap) as held:
            with mu:
                winners.append((idx, held))
            if held:
                release_evt.wait(timeout=1.0)

    threads = [threading.Thread(target=contender, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    time.sleep(0.15)
    release_evt.set()
    for t in threads:
        t.join(timeout=5)

    held_count = sum(1 for _, h in winners if h)
    assert held_count == 1, f"Expected exactly 1 single-flight winner, got {winners}"
