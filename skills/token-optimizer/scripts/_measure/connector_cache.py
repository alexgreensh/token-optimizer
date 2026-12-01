"""Keep transcript_product's per-file records between commands.

Transcripts are append-only and mostly finished, but every dashboard build read
all of them again to find the few connector records inside. Holds names, sizes
and stamps only: no transcript text, no path (hashed), no argument values, no
call ids (hashed). A record that is anything else is not stored. Never trusted:
a file that is not ours is rebuilt, and a row that does not match its checksum
and shape counts as absent, so the transcript is read.
"""
import hashlib
import json
import os
import re
import sqlite3
import stat as stat_module
import time
import zlib
from datetime import datetime
from pathlib import Path

NAME = 'connector-records-v1.db'
MAX_BYTES = 32 * 1024 * 1024  # stored rows; the oldest transcripts go first
_ROW_BYTES = 250  # keys, index and page overhead of one row
_SETTLED_NS = 2_000_000_000  # a younger file may still change within one mtime tick
_BATCH = 200
_SCHEMA = ('CREATE TABLE records (path TEXT PRIMARY KEY, mtime_ns INTEGER, size INTEGER, '
           'code TEXT, digest TEXT, data BLOB)')
_KINDS = ('deferred_tools_delta', 'mcp_instructions_delta')
# Connector names may hold spaces ("claude.ai Google Drive"); a path, a sentence
# or a long text does not fit.
_A_NAME = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.:@-]*(?: [A-Za-z0-9_.:@()-]+){0,4}\Z')
_A_CALL = re.compile(r'[0-9a-f]{32}\Z')


def _code(source):
    return hashlib.sha256(Path(source).read_bytes()).hexdigest()


def _key(source):
    return hashlib.sha256(os.fsencode(str(source))).hexdigest()


def _digest(*row):
    return hashlib.sha256(b'\0'.join(v if isinstance(v, bytes) else str(v).encode('ascii') for v in row)).hexdigest()


def _stamp(value):
    return value.isoformat() if value is not None else None


def _when(value):
    return datetime.fromisoformat(value) if value is not None else None


def _size(value):
    return type(value) is int and value >= 0


def _name(value):
    return type(value) is str and len(value) <= 128 and _A_NAME.match(value) is not None


def _allowed(rows):
    """True when the rows are names, sizes, stamps and hashed call ids only."""
    bad, listings, ops, calls = rows
    for row in listings + ops + calls:
        _when(row[0])
    return (type(bad) is bool
            and all(_size(size) and (count is None or type(count) is int) for _, size, count in listings)
            and all(kind in _KINDS and type(removed) is list and all(map(_name, removed)) and error is None
                    and type(mismatch) is bool and all(_name(name) and _size(size) for name, size in adds)
                    for _, kind, removed, error, mismatch, adds in ops)
            and all(_name(server) and (call is None or type(call) is str and (not call or _A_CALL.match(call)))
                    for _, call, server in calls))


def _pack(ev):
    rows = [ev['bad'],
            [[_stamp(t), size, count] for t, size, count in ev['listings']],
            [[_stamp(t), kind, removed, error.__name__ if error else None, mismatch, adds]
             for t, kind, removed, error, mismatch, adds in ev['ops']],
            [[_stamp(t), call, server] for t, call, server in ev['calls']]]
    if not _allowed(rows):
        raise ValueError('not names and sizes')
    return zlib.compress(json.dumps(rows).encode('ascii'), 1)


def _unpack(blob):
    rows = json.loads(zlib.decompress(blob))
    if not _allowed(rows):
        raise ValueError('not names and sizes')
    bad, listings, ops, calls = rows
    return {'bad': bad, 'error': False,
            'listings': [(_when(t), size, count) for t, size, count in listings],
            'ops': [(_when(t), kind, removed, None, mismatch, adds)
                    for t, kind, removed, _error, mismatch, adds in ops],
            'calls': [(_when(t), call, server) for t, call, server in calls]}


class _Foreign(Exception):
    pass


def _files(folder):
    return [Path(folder) / (NAME + suffix) for suffix in ('', '-wal', '-shm', '-journal')]


def stored(facade, this_install_only=False, inside=()):
    """Every records file on disk, for purge and cleanup. A sandboxed data dir
    never reaches into the real installs; files under `inside` are left out."""
    only = this_install_only or facade._daemon_snapshot_sandboxed()
    folders = [facade.SNAPSHOT_DIR] if only else facade._daemon_identity_snapshot_dirs(False)
    return [path for folder in folders for path in _files(folder)
            if os.path.lexists(path) and not any(parent in path.parents for parent in inside)]


def remove(facade, this_install_only, dry_run):
    """Delete them, with one line each (a dry run only prints)."""
    for path in stored(facade, this_install_only):
        try:
            if not dry_run:
                path.unlink()
            print(f"  {'Would delete' if dry_run else 'Deleted'}: {path}")
        except OSError as exc:
            print(f"  Could not delete {path}: {exc}")


class Cache:
    """One command's view of the stored records. Never raises."""

    def __init__(self, data_dir, source):
        self.conn, self.new, self.used, self.rebuilt = None, [], set(), False
        self.folder = Path(data_dir)
        try:
            self.code = _code(source)
        except OSError:
            return
        self._open()

    def _open(self):
        try:
            path = _files(self.folder)[0]
            # A link, or anything else that is not a plain file, is not ours.
            if os.path.lexists(path) and not stat_module.S_ISREG(os.lstat(path).st_mode):
                raise _Foreign
            # Owner-only before SQLite opens it; its -wal and -shm copy the mode.
            # Windows has no O_NOFOLLOW and its files take the folder's ACL: there
            # the two lstat checks are what refuses a link.
            fd = os.open(str(path), os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
            try:
                if hasattr(os, 'fchmod'):
                    os.fchmod(fd, 0o600)
                ours = os.fstat(fd)
            finally:
                os.close(fd)  # before SQLite locks it: closing later would drop its locks
            self.conn = sqlite3.connect(str(path), timeout=0.5)
            # SQLite opens the name again. Read first, and write only when the name
            # still is the file opened above.
            schema = self._schema()
            now = os.lstat(path)
            if not stat_module.S_ISREG(now.st_mode) or (now.st_dev, now.st_ino) != (ours.st_dev, ours.st_ino):
                raise _Foreign
            self.conn.execute('PRAGMA journal_mode=WAL')
            if not schema:
                self.conn.execute(_SCHEMA.replace('TABLE', 'TABLE IF NOT EXISTS', 1))
                schema = self._schema()
            if schema != [_SCHEMA]:
                raise _Foreign
        except (OSError, sqlite3.Error, _Foreign) as exc:
            self._failed(exc)

    def _schema(self):
        return [row[0] for row in self.conn.execute('SELECT sql FROM sqlite_master WHERE sql IS NOT NULL')]

    def _failed(self, exc):
        """A corrupt or foreign file is deleted and started again, once. Being
        locked out or short of space is not corruption."""
        self.close()
        if self.rebuilt or not (isinstance(exc, _Foreign) or (
                isinstance(exc, sqlite3.DatabaseError) and not isinstance(exc, sqlite3.OperationalError))):
            return
        self.rebuilt = True
        try:
            for path in _files(self.folder):
                if os.path.lexists(path):
                    os.unlink(path)
        except OSError:
            return
        self._open()

    def get(self, source, mtime_ns, size):
        if self.conn is None:
            return None
        key = _key(source)
        self.used.add(key)
        try:
            row = self.conn.execute('SELECT digest, data FROM records WHERE path=? AND mtime_ns=? AND size=? AND code=?',
                                    (key, mtime_ns, size, self.code)).fetchone()
            if row is None or row[0] != _digest(key, mtime_ns, size, self.code, row[1]):
                return None
            return _unpack(row[1])
        except sqlite3.Error as exc:
            self._failed(exc)
        except Exception:
            pass
        return None

    def put(self, source, mtime_ns, size, ev):
        # A record that replays an exception is cheap to find again; keep the
        # stored form free of exception types.
        if (self.conn is None or ev['error'] or any(op[3] for op in ev['ops'])
                or time.time_ns() - mtime_ns < _SETTLED_NS):
            return
        try:
            stat = os.stat(source)
            if (stat.st_mtime_ns, stat.st_size) != (mtime_ns, size):
                return
            row = (_key(source), mtime_ns, size, self.code)
            data = _pack(ev)
            self.new.append(row + (_digest(*row, data), data))
        except Exception:
            return
        if len(self.new) >= _BATCH:
            self._write()

    def _write(self):
        rows, self.new = self.new, []
        try:
            with self.conn:
                self.conn.executemany('INSERT OR REPLACE INTO records VALUES (?,?,?,?,?,?)', rows)
                kept, evict = 0, []
                for path, length in self.conn.execute(
                        'SELECT path, LENGTH(data) FROM records ORDER BY mtime_ns DESC, path'):
                    kept += length + _ROW_BYTES
                    if kept > MAX_BYTES:
                        evict.append((path,))
                self.conn.executemany('DELETE FROM records WHERE path=?', evict)
        except sqlite3.Error as exc:
            self._failed(exc)

    def finish(self, complete):
        """Save what was read; after a full pass forget files no longer asked for."""
        if self.conn is None:
            return
        if self.new:
            self._write()
        if complete and self.conn is not None:
            try:
                stale = [(p,) for (p,) in self.conn.execute('SELECT path FROM records') if p not in self.used]
                if stale:
                    with self.conn:
                        self.conn.executemany('DELETE FROM records WHERE path=?', stale)
            except sqlite3.Error:
                pass
        self.close()

    def close(self):
        if self.conn is not None:
            try:
                self.conn.close()
            except sqlite3.Error:
                pass
        self.conn = None
