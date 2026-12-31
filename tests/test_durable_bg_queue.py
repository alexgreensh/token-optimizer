"""Tests and known-bad controls for Speed Step 5: durable background queue,
immediate state markers, stdlib pycache preservation, and macOS ancestor scan."""
from __future__ import annotations

import errno
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import hook_bg_queue  # noqa: E402
import hook_state_markers  # noqa: E402
from _measure import session_store_spool  # noqa: E402


def _savings_count(snap: Path) -> int:
    db = snap / "trends.db"
    if not db.is_file():
        return 0
    with sqlite3.connect(str(db), timeout=5) as conn:
        row = conn.execute("SELECT COUNT(*) FROM savings_events WHERE tokens_saved > 0").fetchone()
        return int(row[0]) if row else 0


def test_crash_before_and_after_commit_leaves_exactly_one_savings_row(tmp_path, monkeypatch):
    monkeypatch.setattr(hook_bg_queue, "_consent_allows", lambda _rt: True)
    monkeypatch.setattr(hook_bg_queue, "_is_ephemeral_vm", lambda: False)
    snap = tmp_path / "snap"
    eid = hook_bg_queue.publish_job(
        snap,
        "savings_event",
        {"event_type": "tool_archive", "tokens_saved": 1200, "cost_saved_usd": 0.0036, "detail": "mcp"},
        session_id="sess-crash",
        durable=True,
        spawn_worker=False,
    )
    assert eid

    # 1. Simulated kill BEFORE commit: job stays pending, 0 rows committed.
    class _Killed(BaseException):
        pass

    with pytest.raises(_Killed):
        hook_bg_queue.drain_queue(snap, on_before_commit=lambda: (_ for _ in ()).throw(_Killed()))
    assert _savings_count(snap) == 0
    assert (snap / "session-store" / ".bg-queue" / f"{eid}.pending").is_file()

    # 2. Simulated kill AFTER commit (before unlink): row committed, .pending still on disk.
    with pytest.raises(_Killed):
        hook_bg_queue.drain_queue(snap, on_after_commit=lambda: (_ for _ in ()).throw(_Killed()))
    assert _savings_count(snap) == 1
    assert (snap / "session-store" / ".bg-queue" / f"{eid}.pending").is_file()

    # 3. Worker restart replays the still-pending file: receipt deduplicates -> STILL 1 row.
    done = hook_bg_queue.drain_queue(snap)
    assert done == 1
    assert _savings_count(snap) == 1
    assert not (snap / "session-store" / ".bg-queue" / f"{eid}.pending").exists()


def test_high_water_32_saturation_drains_and_preserves_all_savings(tmp_path, monkeypatch):
    monkeypatch.setattr(hook_bg_queue, "_consent_allows", lambda _rt: True)
    monkeypatch.setattr(hook_bg_queue, "_is_ephemeral_vm", lambda: False)
    snap = tmp_path / "snap"
    for i in range(hook_bg_queue.HIGH_WATER):
        hook_bg_queue.publish_job(
            snap,
            "savings_event",
            {"event_type": "tool_archive", "tokens_saved": 100 + i, "cost_saved_usd": 0.001, "detail": f"k{i}"},
            session_id="sess-hw",
            seq=i,
            spawn_worker=False,
        )
    # One pass stops when its time is up, and on a slow disk that is before the last job.
    # Whatever it leaves is still waiting, and nothing was dropped.
    queue = snap / "session-store" / ".bg-queue"
    for _ in range(hook_bg_queue.HIGH_WATER):
        hook_bg_queue.drain_queue(snap)
        waiting = len(list(queue.glob("*.pending")))
        assert _savings_count(snap) + waiting == hook_bg_queue.HIGH_WATER
        if not waiting:
            break
    assert _savings_count(snap) == hook_bg_queue.HIGH_WATER


def test_locked_sqlite_preserves_job_until_lock_released(tmp_path, monkeypatch):
    monkeypatch.setattr(hook_bg_queue, "_consent_allows", lambda _rt: True)
    monkeypatch.setattr(hook_bg_queue, "_is_ephemeral_vm", lambda: False)
    snap = tmp_path / "snap"
    hook_bg_queue.publish_job(
        snap,
        "savings_event",
        {"event_type": "bash_compress", "tokens_saved": 500, "cost_saved_usd": 0.0015},
        session_id="sess-lock",
        spawn_worker=False,
    )
    # Create trends.db and hold a write lock.
    conn = hook_bg_queue._open_receipt_db(snap / "trends.db")
    conn.execute("BEGIN IMMEDIATE")
    try:
        done = hook_bg_queue.drain_queue(snap, budget_seconds=0.1)
        assert done == 0
    finally:
        conn.rollback()
        conn.close()
    # Once released, drain completes cleanly with 1 row.
    assert hook_bg_queue.drain_queue(snap) == 1
    assert _savings_count(snap) == 1


def test_disabled_consent_suppresses_savings_commit(tmp_path, monkeypatch):
    monkeypatch.setattr(hook_bg_queue, "_consent_allows", lambda _rt: False)
    monkeypatch.setattr(hook_bg_queue, "_is_ephemeral_vm", lambda: False)
    snap = tmp_path / "snap"
    hook_bg_queue.publish_job(
        snap,
        "savings_event",
        {"event_type": "tool_archive", "tokens_saved": 999},
        session_id="sess-noconsent",
        spawn_worker=False,
    )
    assert hook_bg_queue.drain_queue(snap) == 1
    assert _savings_count(snap) == 0


def test_disk_full_surfaces_error_and_leaves_no_partial_pending(tmp_path, monkeypatch):
    snap = tmp_path / "snap"

    def _enospc(*_a, **_k):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(os, "replace", _enospc)
    with pytest.raises(OSError) as exc_info:
        hook_bg_queue.publish_job(
            snap, "savings_event", {"event_type": "x", "tokens_saved": 10}, spawn_worker=False
        )
    assert exc_info.value.errno == errno.ENOSPC
    qdir = snap / "session-store" / ".bg-queue"
    assert not list(qdir.glob("*.pending"))
    assert not list(qdir.glob("*.writing"))


def test_abandoned_writing_file_from_dead_pid_is_swept(tmp_path):
    snap = tmp_path / "snap"
    qdir = snap / "session-store" / ".bg-queue"
    qdir.mkdir(parents=True, mode=0o700)
    stale = qdir / ("a" * 32 + ".99999999.writing")
    stale.write_text("partial", encoding="utf-8")
    old = time.time() - hook_bg_queue.ABANDONED_WRITING_AGE_S - 60
    os.utime(stale, (old, old))
    removed = hook_bg_queue._sweep_abandoned_writing(qdir, time.time())
    assert removed == 1
    assert not stale.exists()


def test_immediate_reset_and_edit_markers_without_sqlite(tmp_path):
    snap = tmp_path / "snap"
    sid = "sess-markers"
    assert hook_state_markers.read_reset_generation(snap, sid) == 0
    g1 = hook_state_markers.publish_reset_generation(snap, sid, reason="cwd_changed")
    g2 = hook_state_markers.publish_reset_generation(snap, sid, reason="precompact")
    assert g1 == 1 and g2 == 2
    assert hook_state_markers.read_reset_generation(snap, sid) == 2

    t0 = time.time()
    eg1 = hook_state_markers.publish_edit_marker(snap, sid, "/proj/a.py", mtime_ns=123, size_bytes=45)
    eg2 = hook_state_markers.publish_edit_marker(snap, sid, "/proj/b.py", mtime_ns=456, size_bytes=78)
    assert eg1 == 1 and eg2 == 2
    assert hook_state_markers.has_edit_since(snap, sid, "/proj/a.py", t0 - 1.0)
    assert hook_state_markers.get_edit_entry(snap, sid, "/proj/b.py")["size_bytes"] == 78
    # No SQLite database was created.
    assert not (snap / "session-store" / f"{sid}.db").exists()


def test_read_drain_seconds_is_bounded_under_50ms():
    assert session_store_spool.READ_DRAIN_SECONDS <= 0.05


def test_stdlib_pyc_preserved_and_macos_ancestor_avoids_subprocess(tmp_path):
    """Escape-analysis control: cold run with PYTHONPYCACHEPREFIX reuses stdlib .pyc
    and runtime_env.detect_runtime() does not import subprocess on macOS."""
    home = tmp_path / "home"
    (home / ".claude" / "token-optimizer").mkdir(parents=True)
    (home / ".claude" / "token-optimizer" / "config.json").write_text(
        json.dumps({"v5_welcome_shown": True, "enterprise_consent_shown": True}),
        encoding="utf-8",
    )
    pyc = tmp_path / "pyc"
    code = (
        "import os, sys; "
        f"sys.path.insert(0, {str(SCRIPTS)!r}); "
        "os.environ['TOKEN_OPTIMIZER_HOOK_STARTED_WALL'] = '1.0'; "
        "import runtime_env; "
        "rt = runtime_env.detect_runtime(); "
        "had_sub = 'subprocess' in sys.modules; "
        f"sys.path.insert(0, {str(REPO / 'hooks')!r}); "
        "import run; "
        f"run._apply_bytecode_prefix({str(pyc)!r}); "
        "import sqlite3, hashlib; "
        "print(rt, had_sub, sys.pycache_prefix)"
    )
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "CLAUDE_PLUGIN_ROOT": str(REPO),
        "CLAUDE_CONFIG_DIR": str(home / ".claude"),
        "TMPDIR": str(home),
    }
    proc = subprocess.run(
        [sys.executable, "-S", "-I", "-X", "utf8", "-c", code],
        env=env, capture_output=True, text=True, check=True, timeout=15,
    )
    parts = proc.stdout.strip().split(" ", 2)
    assert parts[0] == "claude"
    if sys.platform == "darwin":
        assert parts[1] == "False", f"macOS ancestor scan fell back to subprocess: {proc.stdout}"
    assert parts[2] == str(pyc)
    # Stdlib .pyc must NOT have been duplicated into pyc dir (only plugin files).
    # Python drops the drive letter too; with it, the join below would leave pyc on Windows.
    stdlib_dir = os.path.splitdrive(os.path.dirname(os.__file__))[1].lstrip(os.sep)
    assert not (pyc / stdlib_dir).exists(), "stdlib .pyc was needlessly recompiled into pycache_prefix"
