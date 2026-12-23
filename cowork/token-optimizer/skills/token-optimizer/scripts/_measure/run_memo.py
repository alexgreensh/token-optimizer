"""Reuse work inside one short-lived report command.

Nothing is kept unless a command opened the memo with begin(); hooks, the daemon
and library callers compute everything fresh. Entries live in this process, for
the thread that opened them, and are checked against what they were read from:
transcripts by (path, mtime, size), the trends DB by SQLite's data_version (it
changes when any other connection commits).
"""
import copy
import functools
import os
import re
import sqlite3
import threading
import time

LISTING_S = 60
COMMANDS = ("savings", "pilot-report", "dashboard")
_NAME = re.compile(r"[A-Za-z0-9_-]+\Z")
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
_run = None


class _Run:
    def __init__(self):
        self.owner = (os.getpid(), threading.get_ident())
        self.tables = {}
        self.watchers = {}
        self.clean = {}
        self.before = {}


def begin(args):
    """Open the memo for a one-shot report command. A server never gets one.
    A command started inside another one, on the same thread, uses the outer
    run. Returns args."""
    global _run
    if _active() is None and args and args[0] in COMMANDS and "--serve" not in args:
        _run = _Run()
    return args


def end():
    global _run
    run, _run = _run, None
    for _identity, conn in (run.watchers.values() if run else ()):
        try:
            conn.close()
        except sqlite3.Error:
            pass


def closed_after(command):
    """Wrap a command so that a memo it opened does not outlive it, however it ends."""
    @functools.wraps(command)
    def run(*args, **kwargs):
        outer = _run
        try:
            return command(*args, **kwargs)
        finally:
            if _run is not outer:
                end()
    return run


def forget():
    """Drop every remembered value; used when a command changes a setting."""
    if _run is not None:
        _run.tables.clear()


def drop(table):
    """Drop one table of remembered values, when this run has just changed what it says."""
    run = _active()
    if run is not None:
        run.tables.pop(table, None)


def _active():
    run = _run
    if run is not None and run.owner == (os.getpid(), threading.get_ident()):
        return run
    return None


def memo(table, key, compute):
    """compute(), once per key in this run. For immutable or read-only results."""
    run = _active()
    if run is None:
        return compute()
    values = run.tables.setdefault(table, {})
    try:
        hash(key)
    except TypeError:
        return compute()
    if key not in values:
        values[key] = compute()
    return values[key]


def for_a_minute(table, key, compute):
    """compute(), then the same answer for LISTING_S. For facts about sessions that are
    being written while the report runs: its parts agree, and a build that takes minutes
    looks again. The caller must not change the answer."""
    active = _active()
    if active is None:
        return compute()
    values = active.tables.setdefault(table, {})
    if key not in values or time.monotonic() - values[key][0] > LISTING_S:
        values[key] = (time.monotonic(), compute())
    return values[key][1]


def one_listing(find):
    """Wrap the transcript listing: the parts of one report walk the folders once."""
    @functools.wraps(find)
    def run(days=None):
        from . import _compat
        facade = _compat.facade()
        if _active() is None:
            return find(days=days)
        key = (str(facade.CLAUDE_DIR), days, facade.detect_runtime(), bool(facade._use_codex_session_adapter()))
        rows, facade._last_jsonl_scan_incomplete = for_a_minute("listing", key, lambda: (
            tuple(find(days=days)), getattr(facade, "_last_jsonl_scan_incomplete", False)))
        return list(rows)
    return run


def signature(path):
    """What a transcript's parsed content depends on, or None when unreadable."""
    try:
        stat = os.stat(path)
        return (str(path), stat.st_mtime_ns, stat.st_size, stat.st_ino)
    except OSError:
        return None


def file_memo(table, path, key, compute):
    """compute() once per (file state, key). A file that changes is read again,
    and one that changed while being read is not kept."""
    run = _active()
    sign = signature(path) if run is not None else None
    if sign is None:
        return compute()
    values = run.tables.setdefault(table, {})
    if (sign, key) in values:
        return values[sign, key]
    value = compute()
    if signature(path) == sign:
        # Per-turn lists can dwarf the HTML. Older entries live in report-inputs.db.
        if len(values) >= 32:
            values.pop(next(iter(values)))
        values[sign, key] = value
    return value


def _version(run, db):
    """(file identity, data_version) seen by an idle connection, or None when it
    cannot be read. A database replaced under the same name is another file: its
    watcher is opened again, and nothing remembered for the old one matches."""
    db = str(db)
    try:
        # Stat before connecting: a swap in between leaves the watcher tagged
        # with the old identity, so the next call reopens it.
        stat = os.stat(db)
        identity = (stat.st_dev, stat.st_ino)
        watcher = run.watchers.get(db)
        if watcher is not None and watcher[0] != identity:
            del run.watchers[db]
            watcher[1].close()
            watcher = None
        if watcher is None:
            watcher = run.watchers[db] = (identity, sqlite3.connect(db, timeout=1.0))
        return identity + (watcher[1].execute("PRAGMA data_version").fetchone()[0],)
    except (OSError, sqlite3.Error):
        return None


def ready(facade):
    """An open trends connection when the migrations already ran on this exact
    database state in this run, else None."""
    run = _active()
    if run is None:
        return None
    db = str(facade.TRENDS_DB)
    version = run.before[db] = _version(run, db)
    if version is None or run.clean.get(db) != version:
        return None
    facade.SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
    conn = facade._connect_trends_db()
    # The migrations also give each connection its session_activity view.
    facade.ensure_activity_view(conn)
    return conn


def or_close(conn, step, *args):
    """step(*args), closing `conn` when it fails: a migration that stops half-way
    must not leave the file open (Windows could not replace it)."""
    try:
        return step(*args)
    except BaseException:
        conn.close()
        raise


def initialized(facade, conn):
    """Remember the database as migrated, only if the pass changed nothing.

    A pass that wrote (a migration, or one batch of a backfill) is followed by
    another full pass, so batched work advances exactly as it always did.
    """
    run = _active()
    if run is not None:
        db = str(facade.TRENDS_DB)
        version = _version(run, db)
        if version is not None and version == run.before.get(db):
            run.clean[db] = version
    return conn


def db_memo(table, db, key, compute, latest=False):
    """compute() once per committed state of the trends DB.

    Values of a superseded state are released. latest: hold one value only, for
    large rows; the previous one is released before the next is computed.
    """
    run = _active()
    version = _version(run, db) if run is not None else None
    if version is None:
        return compute()
    values = run.tables.setdefault(table, {})
    if (version, str(db), key) not in values:
        for old in [k for k in values if latest or (k[1] == str(db) and k[0] != version)]:
            del values[old]
        values[version, str(db), key] = compute()
    return values[version, str(db), key]


def conn_memo(table, conn, key, compute, latest=False):
    """db_memo for the database `conn` has open, unless it holds uncommitted work."""
    if _active() is None or conn.in_transaction:
        return compute()
    try:
        db = next(row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main")
    except (sqlite3.Error, StopIteration):
        return compute()
    return db_memo(table, db, key, compute, latest) if db else compute()


def counted_excluded(conn, prefix, table):
    """Event keys the counted views leave out. The views must already exist."""
    def read():
        return frozenset(row[0] for row in conn.execute(
            f"SELECT '{prefix}:'||id FROM main.{table} EXCEPT SELECT '{prefix}:'||id FROM counted_{table}"))
    return conn_memo("excluded", conn, table, read)


def candidate_events(facade, conn):
    return list(conn_memo("candidates", conn, None,
                          lambda: tuple(tuple(row) for row in facade._counted_candidate_events(conn))))


def _index(base):
    out = {}
    with os.scandir(base) as folders:
        for folder in folders:
            try:
                if not folder.is_dir():
                    continue
                with os.scandir(folder.path) as entries:
                    for entry in entries:
                        if entry.name.lower().endswith(".jsonl"):
                            out.setdefault(entry.name.lower(), []).append(entry)
            except OSError:
                continue
    return out


def project_transcripts(base, name):
    """list(base.glob("*/<name>.jsonl")), from one directory pass per run."""
    run, name = _active(), str(name)
    filename = name + ".jsonl"
    if run is not None and _NAME.match(name):
        try:
            found = memo("projects", str(base), lambda: _index(base)).get(filename.lower(), ())
        except OSError:
            found = None
        # A different spelling may or may not be the same file here: ask the
        # filesystem, as the glob does.
        # A miss asks the filesystem: a hook may have started the session after
        # the index was taken. A hit is checked to still be there.
        if found and all(entry.name == filename for entry in found):
            paths = [base / os.path.basename(os.path.dirname(entry.path)) / entry.name for entry in found]
            if all(os.path.lexists(path) for path in paths):
                return paths
    return list(base.glob("*/" + filename))


def activity_coverage(facade, conn):
    from .own_price_card import own_rows_sql
    own = (own_rows_sql(facade),)
    return copy.deepcopy(conn_memo("coverage", conn, own, lambda: facade.activity_coverage(conn, *filter(None, own))))
