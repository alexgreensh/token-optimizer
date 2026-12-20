"""Keep transcript_product's per-file records between commands.

Transcripts are append-only and mostly finished, but every dashboard build read
all of them again to find the few connector records inside. Holds names, sizes
and stamps only: no transcript text, no path (hashed), no argument values, no
call ids (hashed). A record that is anything else is not stored. Never trusted:
a file that is not ours is rebuilt, and a row that does not match its checksum
and shape counts as absent, so the transcript is read.

Ownership: the file carries MARK as its SQLite application_id from the moment
it has its name: it is built under a temp name in the same folder and linked
into place only when the name is absent. Nothing at these names is opened for writing, rebuilt, re-moded
or deleted unless it is a plain, single-link file of this user that carries the
mark, in a folder only this user can write. Anything else is left alone and
reported by path; the transcripts are then read directly.
"""
import hashlib
import json
import os
import re
import errno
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
MARK = 0x544F4343  # SQLite application_id, header bytes 68-71: "TOCC"
_MAGIC = b'SQLite format 3\x00'
_KINDS = ('deferred_tools_delta', 'mcp_instructions_delta')
# Connector names may hold spaces ("claude.ai Google Drive"); a path, a sentence
# or a long text does not fit.
_A_NAME = re.compile(r'[A-Za-z0-9_][A-Za-z0-9_.:@-]*(?: [A-Za-z0-9_.:@()-]+){0,4}\Z')
_A_CALL = re.compile(r'[0-9a-f]{32}\Z')
_TEMP = re.compile(re.escape('.' + NAME) + r'\.[0-9a-f]{16}\.tmp\Z')
_TEMP_STALE_S = 60  # a creation in progress takes milliseconds
_SIDECARS = ('-wal', '-shm', '-journal')
_NOFOLLOW = getattr(os, 'O_NOFOLLOW', 0)
# Check and delete through one handle on the folder, so a folder swapped in
# between is never touched. Windows has no such handle (see unlink).
# (stat follows open: every POSIX system with openat has fstatat.)
_AT = hasattr(os, 'O_DIRECTORY') and os.open in os.supports_dir_fd and os.unlink in os.supports_dir_fd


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
    from .schema_cost import KINDS
    bad, listings, ops, calls, surface = rows
    for row in listings + ops + calls + surface:
        _when(row[0])
    return (type(bad) is bool
            and all(kind in KINDS and _name(name) and _size(size) and _size(tokens)
                    for _, kind, name, size, tokens in surface)
            and all(_size(size) and (count is None or type(count) is int) for _, size, count in listings)
            and all(kind in _KINDS and type(removed) is list and all(map(_name, removed)) and error is None
                    and type(mismatch) is bool and all(_name(name) and _size(size) for name, size in adds)
                    for _, kind, removed, error, mismatch, adds in ops)
            and all(_name(server) and (call is None or type(call) is str and (not call or _A_CALL.match(call)))
                    for _, call, server in calls))


def _clean(rows):
    """True when no stored name looks like a credential (the shared scrubber).
    A record with one is not stored at all."""
    _, listings, ops, calls, surface = rows
    names = [name for op in ops for name in op[2]] + [name for op in ops for name, _ in op[5]]
    names += [server for _, _, server in calls]
    names += [row[2] for row in surface]
    if not names:
        return True
    try:
        from credential_patterns import redact_credentials
        text = '\n'.join(names)
        return redact_credentials(text) == text
    except Exception:  # unavailable or misconfigured: fail closed
        return False


def _pack(ev):
    rows = [ev['bad'],
            [[_stamp(t), size, count] for t, size, count in ev['listings']],
            [[_stamp(t), kind, removed, error.__name__ if error else None, mismatch, adds]
             for t, kind, removed, error, mismatch, adds in ev['ops']],
            [[_stamp(t), call, server] for t, call, server in ev['calls']],
            [[_stamp(t), k, n, b, tok] for t, k, n, b, tok in ev.get('surface', [])]]
    if not _allowed(rows) or not _clean(rows):
        raise ValueError('not names and sizes')
    return zlib.compress(json.dumps(rows).encode('ascii'), 1)


def _unpack(blob):
    rows = json.loads(zlib.decompress(blob))
    if not _allowed(rows):
        raise ValueError('not names and sizes')
    bad, listings, ops, calls, surface = rows
    return {'bad': bad, 'error': False,
            'listings': [(_when(t), size, count) for t, size, count in listings],
            'ops': [(_when(t), kind, removed, None, mismatch, adds)
                    for t, kind, removed, _error, mismatch, adds in ops],
            'calls': [(_when(t), call, server) for t, call, server in calls],
            'surface': [(_when(t), k, n, b, tok) for t, k, n, b, tok in surface]}


class _Foreign(OSError):
    def __str__(self):
        return 'not a plain file of ours, left alone'



def _files(folder):
    return [Path(folder) / (NAME + suffix) for suffix in ('',) + _SIDECARS]


def _mine(st):
    """A plain file with one name, owned by this user (Windows has no owner here)."""
    return (stat_module.S_ISREG(st.st_mode) and st.st_nlink == 1
            and (not hasattr(os, 'geteuid') or st.st_uid == os.geteuid()))


def _has_mark(path, st, dir_fd=None):
    """True when the file at `path` is still `st` and its header carries MARK."""
    fd = os.open(str(path), os.O_RDONLY | _NOFOLLOW | getattr(os, 'O_BINARY', 0), dir_fd=dir_fd)
    try:
        now, head = os.fstat(fd), os.read(fd, 100)
    finally:
        os.close(fd)
    return ((now.st_dev, now.st_ino) == (st.st_dev, st.st_ino) and head.startswith(_MAGIC)
            and int.from_bytes(head[68:72], 'big') == MARK)


def _marked(path, dir_fd=None):
    """The lstat of the records file when it is positively ours, None when it
    is absent, raises _Foreign for anything else. Only reads."""
    try:
        st = os.lstat(str(path), dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    if not _mine(st) or not _has_mark(path, st, dir_fd):
        raise _Foreign
    return st


def _sidecars_mine(folder):
    for path in _files(folder)[1:]:
        try:
            if not _mine(os.lstat(path)):
                return False
        except FileNotFoundError:
            continue
    return True


def _private(folder):
    """A real folder that only this user can change."""
    return _private_st(os.lstat(folder))


def _private_st(st):
    return (stat_module.S_ISDIR(st.st_mode)
            and (not hasattr(os, 'geteuid') or (st.st_uid == os.geteuid() and not st.st_mode & 0o022)))


def _owned(folder, skipped):
    """The files at these names that are ours; anything else goes to `skipped`.
    Sidecars count only beside a records file that carries the mark."""
    files = [path for path in _files(folder) if os.path.lexists(path)]
    if not files:
        return []
    try:
        ours = _marked(files[0]) is not None and files[0] == _files(folder)[0] and _sidecars_mine(folder)
    except (OSError, _Foreign):
        ours = False
    if not ours:
        skipped.extend(files)
        return []
    return files[1:] + files[:1]  # sidecars first: the records file vouches for them


def stored(facade, this_install_only=False, inside=(), skipped=None):
    """Every records file of ours on disk, for purge and cleanup. A sandboxed
    data dir never reaches into the real installs; files under `inside` are left
    out. Entries that are not ours are added to `skipped` and never returned."""
    only = this_install_only or facade._daemon_snapshot_sandboxed()
    folders = [facade.SNAPSHOT_DIR] if only else facade._daemon_identity_snapshot_dirs(False)
    found = []
    for folder in folders:
        if not any(parent in Path(folder).parents or parent == Path(folder) for parent in inside):
            found += _owned(folder, skipped if skipped is not None else [])
    return found


def unlink(path):
    """Delete one of ours, checked again just before: the folder is private,
    the records file carries the mark, and the target is a plain file of ours. A
    sidecar goes only beside a marked records file, and the records file only once
    its sidecars are gone. The checks and the delete go through one handle on the
    folder, so a folder swapped in after the checks is never touched. Windows has
    no such handle: there the checks are made by path just before the delete."""
    path = Path(path)
    folder = path.parent
    if path not in _files(folder):
        raise _Foreign
    dfd = os.open(str(folder), os.O_RDONLY | os.O_DIRECTORY | _NOFOLLOW) if _AT else None
    try:
        def at(name):
            return name if dfd is not None else str(folder / name)
        if not _private_st(os.fstat(dfd) if dfd is not None else os.lstat(folder)):
            raise _Foreign
        if _marked(at(NAME), dfd) is None:
            raise _Foreign  # a sidecar of no marked records file is not ours to judge
        if path.name == NAME:
            for suffix in _SIDECARS:
                try:
                    os.lstat(at(NAME + suffix), dir_fd=dfd)
                except FileNotFoundError:
                    continue
                raise OSError(errno.ENOTEMPTY, 'its -wal, -shm or -journal is still there, left alone')
        elif not _mine(os.lstat(at(path.name), dir_fd=dfd)):
            raise _Foreign
        os.unlink(at(path.name), dir_fd=dfd)
    finally:
        if dfd is not None:
            os.close(dfd)


def _drop(path, st):
    """Unlink a temp name of ours if it still is `st`."""
    try:
        now = os.lstat(path)
        if (now.st_dev, now.st_ino) == (st.st_dev, st.st_ino):
            os.unlink(path)
    except OSError:
        pass


def _create(folder):
    """Give the records name a new, empty, marked file. The file is built
    owner-only under a temp name in the same folder and then linked to the name
    only if the name is absent, so the name never holds a file without the mark.
    If the name was taken meanwhile, that file is left as it is. Windows: rename,
    which there never replaces an existing name."""
    temp = Path(folder) / f'.{NAME}.{os.urandom(8).hex()}.tmp'
    fd = os.open(str(temp), os.O_RDWR | os.O_CREAT | os.O_EXCL | _NOFOLLOW | getattr(os, 'O_BINARY', 0), 0o600)
    try:
        made = os.fstat(fd)
        if hasattr(os, 'fchmod'):
            os.fchmod(fd, 0o600)
    finally:
        os.close(fd)
    try:
        conn = sqlite3.connect(str(temp), timeout=0.5, isolation_level=None)
        try:
            conn.execute('PRAGMA journal_mode=MEMORY')  # no sidecar beside the temp name
            conn.execute('BEGIN')
            conn.execute(f'PRAGMA application_id={MARK}')
            conn.execute(_SCHEMA)
            conn.execute('COMMIT')
        finally:
            conn.close()
        st = os.lstat(temp)
        if (st.st_dev, st.st_ino) != (made.st_dev, made.st_ino) or not _mine(st) or not _has_mark(temp, st):
            raise _Foreign
        try:
            (os.rename if os.name == 'nt' else os.link)(str(temp), str(_files(folder)[0]))
        except FileExistsError:
            pass  # someone else's creation won; the caller checks what is there
    finally:
        _drop(temp, made)


def _sweep(folder):
    """Remove temp files of ours that a crashed creation left: at once when it
    is still linked to the marked records file (a crash between link and cleanup,
    which leaves the records file with two names), otherwise when older than a
    minute and empty or marked. Anything else at a temp name stays."""
    try:
        main = os.lstat(_files(folder)[0])
    except OSError:
        main = None
    for entry in os.scandir(folder):
        if not _TEMP.match(entry.name):
            continue
        try:
            st = os.lstat(entry.path)  # scandir's own stat has no file id on Windows
            if (not stat_module.S_ISREG(st.st_mode)
                    or hasattr(os, 'geteuid') and st.st_uid != os.geteuid()):
                continue
            linked = main is not None and (main.st_dev, main.st_ino) == (st.st_dev, st.st_ino)
            stale = time.time() - st.st_mtime > _TEMP_STALE_S
            if linked and _has_mark(entry.path, st) or stale and (not st.st_size or _has_mark(entry.path, st)):
                _drop(entry.path, st)
        except OSError:
            continue


def purge_candidates(facade, inside):
    """Purge rows (path, label, details) for our files outside `inside`; what is
    not ours is reported and left out."""
    skipped = []
    found = stored(facade, inside=inside, skipped=skipped)
    for path in skipped:
        print(f"Skipped (not Token Optimizer's, left alone): {path}")
    return [(path, str(path), []) for path in found]


def delete(path):
    """True when `path` is at a records-file name and was unlinked as a plain
    file of ours; False when it is not such a name. Raises _Foreign (an
    OSError) for anything else there: a folder at that name is never emptied."""
    if not any(Path(path) == candidate for candidate in _files(Path(path).parent)):
        return False
    unlink(path)
    return True


def remove(facade, this_install_only, dry_run):
    """Delete them, with one line each (a dry run only prints)."""
    skipped = []
    for path in stored(facade, this_install_only, skipped=skipped):
        try:
            if not dry_run:
                unlink(path)
            print(f"  {'Would delete' if dry_run else 'Deleted'}: {path}")
        except OSError as exc:
            print(f"  Could not delete {path}: {exc}")
    for path in skipped:
        print(f"  Skipped (not Token Optimizer's): {path}")


class Cache:
    """One command's view of the stored records. Never raises."""

    def __init__(self, data_dir, source):
        self.conn, self.new, self.used, self.rebuilt = None, [], set(), False
        self.skipped = []  # names at our path that are not ours, left alone
        self.folder = Path(data_dir)
        try:
            self.code = _code(source)
        except OSError:
            return
        self._open()

    def _open(self):
        path = _files(self.folder)[0]
        try:
            # Read-only checks first: nothing is changed unless all pass.
            if not _private(self.folder) or not _sidecars_mine(self.folder):
                raise _Foreign
            _sweep(self.folder)
            try:
                before = _marked(path)
            except _Foreign:  # another process is between its link and its cleanup
                _sweep(self.folder)
                before = _marked(path)
            if before is None:
                _create(self.folder)
                before = _marked(path)
                if before is None:
                    raise FileNotFoundError(path)
            fd = os.open(str(path), os.O_RDWR | _NOFOLLOW)
            try:
                ours = os.fstat(fd)
                if not _mine(ours) or (ours.st_dev, ours.st_ino) != (before.st_dev, before.st_ino):
                    raise _Foreign
                # Owner-only before SQLite opens it; its -wal and -shm copy the mode.
                # Windows has no fchmod and its files take the folder's ACL.
                if hasattr(os, 'fchmod'):
                    os.fchmod(fd, 0o600)
            finally:
                os.close(fd)  # before SQLite locks it: closing later would drop its locks
            self.conn = sqlite3.connect(str(path), timeout=0.5)
            # SQLite opens the name again. Read first, and write only when the name
            # still is the file opened above.
            schema = self._schema()
            now = os.lstat(path)
            if not _mine(now) or (now.st_dev, now.st_ino) != (ours.st_dev, ours.st_ino):
                raise _Foreign
            if self.conn.execute('PRAGMA application_id').fetchone()[0] != MARK:
                raise _Foreign
            self.conn.execute('PRAGMA journal_mode=WAL')
            if schema != [_SCHEMA]:
                raise sqlite3.DatabaseError('not the records table')
        except (OSError, sqlite3.Error, _Foreign) as exc:
            if isinstance(exc, _Foreign):
                self.skipped = [p for p in _files(self.folder) if os.path.lexists(p)] or [path]
            self._failed(exc)

    def _schema(self):
        return [row[0] for row in self.conn.execute('SELECT sql FROM sqlite_master WHERE sql IS NOT NULL')]

    def _failed(self, exc):
        """A corrupt file of ours is deleted and started again, once. Being
        locked out or short of space is not corruption, and a file that is not
        positively ours is never touched."""
        self.close()
        if self.rebuilt or not (isinstance(exc, sqlite3.DatabaseError)
                                and not isinstance(exc, sqlite3.OperationalError)):
            return
        self.rebuilt = True
        skipped = []
        try:
            for path in _owned(self.folder, skipped):
                unlink(path)
        except (OSError, _Foreign):
            return
        if skipped:
            self.skipped = skipped
            return
        self._open()

    def seen(self, source):
        """Mark a transcript as still listed, however its record was found."""
        self.used.add(_key(source))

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

    def finish(self, complete, since_ns=None):
        """Save what was read. After a full pass, forget a file no longer listed
        only when the window asked for it (stamped at or after since_ns): one
        outside the window may still be there for a longer window."""
        if self.conn is None:
            return
        if self.new:
            self._write()
        if complete and self.conn is not None:
            try:
                stale = [(p,) for p, mtime_ns in self.conn.execute('SELECT path, mtime_ns FROM records')
                         if p not in self.used and (since_ns is None or mtime_ns >= since_ns)]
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
