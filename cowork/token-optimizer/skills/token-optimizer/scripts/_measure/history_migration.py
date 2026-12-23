"""Open shared history for collection and upgrade legacy parser metadata in place."""
import sqlite3
from contextlib import closing
from contextvars import ContextVar


# The initializer can reopen the database during a migration. Keep every
# connection it opens nonblocking without changing other threads' timeouts.
_collecting = ContextVar("collecting_history", default=False)


def keep_private(path):
    """Owner-only, like every other store: sqlite3 creates files with the umask's mode.

    Never opens an existing database: closing any descriptor of it would drop
    the locks this process holds through SQLite.
    """
    import os
    if os.name == "nt":
        return
    for name in (str(path), f"{path}-wal", f"{path}-shm"):
        try:
            if os.stat(name).st_mode & 0o077:
                os.chmod(name, 0o600)
        except FileNotFoundError:
            if name == str(path):
                try:
                    os.close(os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
                except OSError:
                    pass  # sqlite3 reports a folder it cannot write to
        except OSError:
            pass


def connect(facade):
    from .upgrade_drain_control import CollectionConnection, SessionLogConnection
    fast = _collecting.get()
    return facade.sqlite3.connect(str(facade.TRENDS_DB), timeout=0 if fast else 5,
                                  factory=CollectionConnection if fast else SessionLogConnection)


def nonblocking(operation, *args):
    token = _collecting.set(True)
    try:
        return operation(*args)
    finally:
        _collecting.reset(token)


def _busy(exc):
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None:
        return code & 255 in (5, 6)  # SQLITE_BUSY / SQLITE_LOCKED, including extended codes
    # Python 3.9 and 3.10 do not expose SQLite result codes.
    return any(word in str(exc).lower() for word in ("locked", "busy"))


def defer_busy(exc, quiet):
    if not _busy(exc):
        raise exc
    if not quiet:
        print("[Token Optimizer] History is busy. Collection deferred.")
    return 0


def _repair_indexes(uri):
    """Only repair proven index damage. Leave table damage for offline recovery.

    Renaming an open WAL database can strand committed events in its sidecars.
    Work through SQLite so the original files and journals always stay together.
    """
    with closing(sqlite3.connect(uri, uri=True, timeout=0)) as db, db:
        if db.execute("PRAGMA locking_mode=EXCLUSIVE").fetchone() != ("exclusive",):
            return False
        db.execute("BEGIN EXCLUSIVE")
        errors = [r[0] for r in db.execute("PRAGMA integrity_check")]
        if not errors or not all(" missing from index " in e or
                                 e.startswith("wrong # of entries in index ") for e in errors):
            return False
        db.execute("REINDEX")
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            db.rollback()
            return False
        return True


def open_history(facade, quiet, rebuild):
    """Avoid the initializer's multi-second schema waits behind an active writer."""
    path = facade.TRENDS_DB
    try:
        if path.exists():
            uri = path.absolute().as_uri() + "?mode=rw"
            with closing(sqlite3.connect(uri, uri=True, timeout=0)) as probe:
                probe.execute("BEGIN IMMEDIATE")
                probe.rollback()
        try:
            db = nonblocking(facade._init_trends_db)
        except sqlite3.DatabaseError as exc:
            # A full integrity check belongs only on an explicit rebuild.
            if not (rebuild and getattr(exc, "sqlite_errorcode", 0) & 255 == 11
                    and path.exists() and _repair_indexes(path.absolute().as_uri() + "?mode=rw")):
                raise
            db = nonblocking(facade._init_trends_db)
        db.execute("PRAGMA busy_timeout=0")
        return db
    except sqlite3.DatabaseError as exc:
        defer_busy(exc, quiet)
        return None


def upgrade(conn):
    """Let the bounded stale-row collector reparse available legacy transcripts.

    Old databases predate usage_parser_version. NULL already queues those rows
    for refresh, including files that only become available on a later pass.
    No event, claim, session or daily total needs to be discarded to do this.
    """
    if conn.execute("PRAGMA user_version").fetchone()[0] < 3:
        conn.execute("PRAGMA user_version = 3")
