"""Coordinate session-store connections with age-based cleanup."""
import errno
import os
import re
import sqlite3
import time

try:
    import fcntl
except ImportError:
    fcntl = None


DEFAULT_RETENTION_HOURS = 48
MAX_RETENTION_HOURS = 720


def retention_hours():
    """TOKEN_OPTIMIZER_CACHE_RETENTION_HOURS, clamped to 1..720; 48 when it is not a whole number."""
    raw = os.environ.get("TOKEN_OPTIMIZER_CACHE_RETENTION_HOURS", "").strip()
    # ASCII digits only: int() alone also takes "1_0" and other scripts' digits.
    if not re.fullmatch(r"[+-]?[0-9]{1,18}", raw):
        return DEFAULT_RETENTION_HOURS
    return max(1, min(MAX_RETENTION_HOURS, int(raw)))


def _open_guard(db_path):
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    return os.fdopen(os.open(str(db_path.with_suffix(".db.guard")), flags, 0o600), "r+b")


def connect(store, timeout):
    if fcntl is None:
        return sqlite3.connect(str(store.db_path), timeout=timeout)
    guard = _open_guard(store.db_path)
    try:
        try:
            deadline = time.monotonic() + timeout
            while True:
                try:
                    fcntl.flock(guard.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
                    break
                except BlockingIOError as exc:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise sqlite3.OperationalError("session store cleanup lock timed out") from exc
                    time.sleep(min(0.01, remaining))
        except OSError as exc:
            if exc.errno in (errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP):
                guard.close()
                return sqlite3.connect(str(store.db_path), timeout=timeout)
            raise
        conn = sqlite3.connect(str(store.db_path), timeout=timeout)
    except BaseException:
        guard.close()
        raise
    store._cleanup_guard = guard
    return conn


def release(store):
    guard = getattr(store, "_cleanup_guard", None)
    if guard is not None:
        store._cleanup_guard = None
        guard.close()


def prune_old_stores(directory, cutoff):
    # Unsupported platforms retain stores rather than race an active connection.
    if fcntl is None or not directory.exists():
        return 0
    deleted = 0
    for db_path in directory.glob("*.db"):
        try:
            with _open_guard(db_path) as guard:
                try:
                    fcntl.flock(guard.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                if db_path.stat().st_mtime >= cutoff or db_path.with_suffix(".db-wal").exists():
                    continue
                spool = db_path.with_suffix(".spool")
                if not _spool_prunable(spool, cutoff, min(cutoff, time.time() - MAX_RETENTION_HOURS * 3600)):
                    continue
                db_path.unlink()
                shm = db_path.with_suffix(".db-shm")
                if shm.exists():
                    shm.unlink()
                _remove_spool(spool)
                deleted += 1
        except OSError:
            continue
    # Queues left without a store (pruned by an older release) follow the same rule.
    for spool in directory.glob("*.spool"):
        db_path = spool.with_suffix(".db")
        try:
            with _open_guard(db_path) as guard:
                try:
                    fcntl.flock(guard.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                if not db_path.exists() and _spool_prunable(
                        spool, cutoff, min(cutoff, time.time() - MAX_RETENTION_HOURS * 3600)):
                    _remove_spool(spool)
        except OSError:
            continue
    return deleted


def _spool_prunable(spool, cutoff, hard_cutoff):
    """A store keeps its queue's destination while that queue may still drain.

    Undrained ``.pending`` events hold the store for up to MAX_RETENTION_HOURS
    after they were written; the next collect drains them meanwhile. Past that
    cap they are abandoned with the store, so a queue that can never drain
    cannot keep disk growing. A spool touched since ``cutoff`` is live."""
    try:
        if spool.is_symlink() or not spool.is_dir():
            return True
        if spool.stat().st_mtime >= cutoff:
            return False
        with os.scandir(spool) as entries:
            for entry in entries:
                if (entry.name.endswith(".pending")
                        and entry.stat(follow_symlinks=False).st_mtime >= hard_cutoff):
                    return False
    except OSError:
        return False
    return True


def _remove_spool(spool):
    """Delete a pruned store's queue files (never following links) and its folder."""
    try:
        if spool.is_symlink() or not spool.is_dir():
            return
        with os.scandir(spool) as entries:
            for entry in entries:
                if not entry.is_dir(follow_symlinks=False):
                    os.unlink(entry.path)
        os.rmdir(spool)
    except OSError:
        pass
