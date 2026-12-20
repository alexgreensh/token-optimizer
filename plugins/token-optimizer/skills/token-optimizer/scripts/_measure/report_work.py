"""Coordinate historical report work across processes sharing a state directory."""

import contextlib
import functools
import hashlib
import json
import os
import re
import sqlite3
import stat
import sys
import time
import zlib
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path

from . import _compat


CPU_SECONDS = 0.4
REST_SECONDS = 0.6
# Bump only for changed extraction rules. A release alone must not expire history.
INPUT_VERSION = 1
_active = ContextVar("report_work", default=None)
_hook = ContextVar("report_hook", default=False)
_MARKER = re.compile(
    r"(?:once-(?:ensure-health|compact-restore-new-session|quality-cache-force)"
    r"|prompt-cache|resumable|quality-cache)-[a-zA-Z0-9_-]{1,160}\.json"
)


@contextlib.contextmanager
def single_flight(state):
    """Never queue a second scan behind a current one. Keep the lock inode stable."""
    state = Path(state)
    try:
        state.mkdir(parents=True, exist_ok=True)
        handle = (state / "report-work.lock").open("a+b")
    except OSError:
        yield False
        return
    with handle:
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield False
        else:
            yield True


def fingerprint(path):
    stat = Path(path).stat()
    return stat.st_mtime_ns, stat.st_size, stat.st_ino


def prune(directory, days, now=None):
    """One flat scan. Preserve retention opt-out, links and unrelated state."""
    removed = 0
    if days <= 0 or Path(directory).is_symlink() or (Path(directory) / ".DO-NOT-DELETE").exists():
        return removed
    cutoff = (time.time() if now is None else now) - days * 86400
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                checkpoint()
                if not _MARKER.fullmatch(entry.name):
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                    if stat.S_ISREG(info.st_mode) and info.st_mtime < cutoff and info.st_nlink == 1:
                        os.unlink(entry.path)
                        removed += 1
                except OSError:
                    continue
    except OSError:
        pass
    return removed


def _background():
    # Never lower the priority of an embedding host or a long-lived server.
    if Path(sys.argv[0]).name != "measure.py" or "--serve" in sys.argv:
        return
    try:
        os.nice(max(0, 15 - os.nice(0)))
    except (AttributeError, OSError):
        pass
    if sys.platform == "darwin":
        try:
            import ctypes
            ctypes.CDLL(None).pthread_set_qos_class_self_np(0x09, 0)  # QOS_CLASS_BACKGROUND
        except (OSError, AttributeError):
            pass


def checkpoint():
    """End a CPU slice between files. Resume the iterator after cooling off."""
    work = _active.get()
    if work and time.process_time() >= work.deadline:
        time.sleep(REST_SECONDS)
        work.deadline = time.process_time() + CPU_SECONDS


class Pass:
    def __init__(self, facade):
        self.deadline = time.process_time() + CPU_SECONDS
        self.facade = facade
        self.db = None
        self.after_release = contextlib.ExitStack()
        self.version = (INPUT_VERSION, getattr(facade, "_USAGE_PARSER_VERSION", 0), time.tzname, os.environ.get("TZ"))
        self.price_key = None

    def connect(self):
        # Independent of trends.db. A killed atomic rebuild can reuse all
        # completed parses without publishing a partial session or claim.
        path = self.facade.SNAPSHOT_DIR / "report-inputs.db"
        if path.is_symlink():
            return
        try:
            os.close(os.open(path, os.O_CREAT | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600))
            self.db = sqlite3.connect(path, timeout=0.1, isolation_level=None)
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=NORMAL")
            self.db.execute("CREATE TABLE IF NOT EXISTS inputs (kind TEXT, source BLOB, stamp TEXT, "
                            "value BLOB, PRIMARY KEY(kind,source)) WITHOUT ROWID")
        except (OSError, sqlite3.Error):
            if self.db:
                self.db.close()
            self.db = None

    def prices(self):
        if self.price_key is None:
            m = self.facade
            tier = m._load_pricing_tier()
            self.price_key = (tier, hashlib.sha256(repr(m.PRICING_TIERS).encode()).hexdigest(),
                              os.environ.get("TOKEN_OPTIMIZER_PRICING_AS_OF"))
        return self.price_key


@contextlib.contextmanager
def hook_only():
    token = _hook.set(True)
    try:
        yield
    finally:
        _hook.reset(token)


def explicit_hook():
    if _hook.get() or Path(sys.argv[0]).name in ("sessionstart_runner.py", "stop_runner.py",
                                                "userpromptsubmit_runner.py", "posttooluse_runner.py"):
        return True
    if os.environ.get("TOKEN_OPTIMIZER_INTERACTIVE", "").strip().lower() in ("1", "true", "on", "yes"):
        return False
    if "--hook" in sys.argv or os.environ.get("TOKEN_OPTIMIZER_HOOK", "").strip().lower() in ("1", "true", "on", "yes"):
        return True
    # Fossil SessionEnd commands pipe JSON but carry no hook marker.
    return (Path(sys.argv[0]).name == "measure.py" and len(sys.argv) > 1
            and sys.argv[1] in ("collect", "dashboard") and "--quiet" in sys.argv
            and "--rebuild" not in sys.argv and "--serve" not in sys.argv
            and _compat.facade()._running_under_hook())


def request_drain(m):
    """Start an already claimed child only after it can take the report lock."""
    work = _active.get()
    if not work:
        return m._spawn_upgrade_drain()

    def launch():
        if not m._spawn_upgrade_drain():
            m._upgrade_drain_release_lock()

    work.after_release.callback(launch)
    return True


def guarded(operation):
    """All nested readers share one lock, CPU clock and private input index."""
    @functools.wraps(operation)
    def run(*args, **kwargs):
        if _active.get() is not None:
            return operation(*args, **kwargs)
        name = operation.__name__
        m = args[0] if name == "_history" else _compat.facade()
        if name == "_history" and not hasattr(m, "SNAPSHOT_DIR"):
            return operation(*args, **kwargs)
        worker = name == "_run_session_end_flush_worker"
        if explicit_hook():
            if worker:
                return operation(*args, **kwargs)  # checkpoint only
            if name == "generate_standalone_dashboard":
                days = kwargs.get("days", args[0] if args else None)
                m._arm_dashboard_selfheal_on_timeout(days=days)
                m._spawn_detached_dashboard_selfheal(days=days, force=kwargs.get(
                    "force", args[2] if len(args) > 2 else False))
            return _defer(m, name)
        work = Pass(m)
        with work.after_release, single_flight(m.SNAPSHOT_DIR) as held:
            if not held:
                if worker:
                    with hook_only():
                        return operation(*args, **kwargs)
                return _defer(m, name)
            _background()
            token = _active.set(work)
            try:
                work.connect()
                if name in ("collect_sessions", "generate_standalone_dashboard"):
                    m._cleanup_quality_cache()
                return operation(*args, **kwargs)
            finally:
                _active.reset(token)
                if work.db:
                    work.db.close()
    return run


def _defer(m, name):
    if name == "_history":
        return {"gap_sessions": []}
    if name == "_backfill_is_sidechain":
        return 0, 0
    if name == "_backfill_reported_token_usage":
        return 0
    if name == "_recompute_session_tokens":
        return 0, 0, 0
    if name in ("keepwarm_forecast", "compact_advice"):
        return {"available": False, "refresh_pending": True}
    if name in ("collect_sessions", "_backfill_session_metrics", "_backfill_daily_usage"):
        return 0
    if name in ("generate_dashboard", "generate_standalone_dashboard") and m.DASHBOARD_PATH.is_file():
        return str(m.DASHBOARD_PATH)
    if name == "_counted_backfill_all":
        return {"pending_sessions": 1, "marker_backfill_done": False}
    if name == "_update_counted_cumulative":
        return {"pending_sessions": 1, "sessions_walked": 0, "rows_written": 0}
    if name == "_counted_marker_backfill":
        return {"done": False, "files_scanned": 0, "rows_written": 0}
    if name == "_live_savings_payload":
        return {"ok": False, "refresh_pending": True}
    if name in ("_get_cache_ttl_waste", "_get_merged_savings",
                "_dashboard_savings_data", "_counted_window_summary"):
        return {"available": False, "refresh_pending": True}
    if name == "keepwarm_backfill":
        raise RuntimeError("Report refresh already active or deferred from a hook")
    if name in ("full_report", "savings_report", "usage_trends"):
        print("Report refresh deferred. Try again after the current pass.", file=sys.stderr)
    return None


def _encode(value):
    if isinstance(value, datetime):
        return {"@datetime": value.isoformat()}
    if isinstance(value, set):
        return {"@set": sorted(value)}
    raise TypeError


def _decode(value):
    if len(value) == 1 and "@datetime" in value:
        return datetime.fromisoformat(value["@datetime"])
    if len(value) == 1 and "@set" in value:
        return set(value["@set"])
    return value


def cached(kind, path, compute, extra=None, priced=False, valid=None):
    """Store derived values only. Never stamp an evolving or incomplete input."""
    work = _active.get()
    if not work:
        return compute()
    checkpoint()
    if work.db is None:
        return compute()
    from . import transcript_stream
    if transcript_stream.needs_resume(path):
        return compute()
    try:
        before = fingerprint(path)
        key = (kind, hashlib.sha256(os.fsencode(os.path.abspath(path))).digest())
        stamp = json.dumps((work.version, before, extra, work.prices() if priced else None))
        row = work.db.execute("SELECT value FROM inputs WHERE kind=? AND source=? AND stamp=?",
                              (*key, stamp)).fetchone()
        if row:
            try:
                value = json.loads(zlib.decompress(row[0]), object_hook=_decode)
                if before == fingerprint(path) and (valid is None or valid(value)):
                    return value
            except (ValueError, TypeError, zlib.error):
                pass  # Replace a damaged entry after a successful read.
    except (ValueError, TypeError, OSError, sqlite3.Error, zlib.error):
        return compute()
    value = compute()
    try:
        if (valid is None or valid(value)) and before == fingerprint(path) and not transcript_stream.needs_resume(path):
            payload = json.dumps(value, default=_encode, separators=(",", ":"), allow_nan=False)
            work.db.execute("INSERT OR REPLACE INTO inputs VALUES (?,?,?,?)",
                            (*key, stamp, zlib.compress(payload.encode(), 1)))
    except (ValueError, TypeError, OSError, sqlite3.Error):
        pass
    return value


def session_reader(operation):
    @functools.wraps(operation)
    def read(filepath, *args, **kwargs):
        def compute():
            return operation(filepath, *args, **kwargs)

        if not _active.get() or args or kwargs:
            return compute()
        m = _compat.facade()
        return cached(operation.__name__, filepath, compute, m._use_codex_session_adapter(filepath),
                      priced=operation.__name__ == "parse_session_turns",
                      valid=lambda v: v is not None and not (isinstance(v, dict) and v.get("incomplete")))
    return read


def first_usage(m, path):
    with open(path, encoding="utf-8", errors="replace") as stream:
        for line in stream:
            try:
                message = json.loads(line)["message"]
                if isinstance(message, dict) and "usage" in message:
                    return m._context_token_count(m._context_usage(message["usage"]))
            except (ValueError, KeyError, TypeError):
                continue


def codex_context(path):
    with path.open("rb") as handle:
        size = handle.seek(0, os.SEEK_END)
        handle.seek(max(0, size - 1_000_000))
        lines = handle.read().decode("utf-8", errors="replace").splitlines()
    for line in reversed(lines[-2000:]):
        try:
            payload = json.loads(line)["payload"]
            if payload.get("type") == "token_count":
                value = int(payload["info"]["model_context_window"])
                if value > 0:
                    return value
        except (ValueError, KeyError, TypeError, AttributeError):
            continue


def detectors(path, parsed, run):
    configuration = hashlib.sha256(parsed["claude_md_content"].encode()).hexdigest()
    return cached("detectors", path, lambda: run(parsed), configuration, priced=True)


def dashboard_quality(m, path):
    data = m._parse_jsonl_for_quality(path)
    if not data:
        return None
    result = m.compute_quality_score(data)
    result.update(total_messages=len(data["messages"]), decisions_found=len(data["decisions"]),
                  runtime=m.detect_runtime(), runtime_label=m.runtime_name_for_humans(),
                  session_file=Path(path).name)
    if data.get("estimated"):
        result["estimated"] = True
    return result


def group_stamp(m, path):
    """A copy or delegated file can change without touching its parent."""
    from . import transcript_stream
    try:
        files = [path, *m._session_copy_files(path), *m._session_subagent_files(path)]
        if any(transcript_stream.needs_resume(p) for p in files):
            return None
        return json.dumps(sorted((str(p), *fingerprint(p)) for p in files))
    except OSError:
        return None


def prepare_index(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS report_sources (path TEXT PRIMARY KEY, "
                 "collected TEXT, stamp TEXT) WITHOUT ROWID")


def pending_migrations(conn):
    """Normal ledger access should never have to acquire the scan lock."""
    pending = {"sidechain_classifier_v2_done", "reported_token_backfill_done"}
    try:
        pending.difference_update(row[0] for row in conn.execute(
            "SELECT key FROM token_optimizer_meta WHERE key IN (?,?)", tuple(pending)))
    except sqlite3.OperationalError:
        pass  # Before the first migration the metadata table need not exist.
    return pending


def remember(conn, path, collected, stamp):
    # Same transaction as session_log and its aliases. A rollback must put
    # the file back in the queue, even if its parsed facts survived.
    conn.execute("INSERT OR REPLACE INTO report_sources VALUES (?,?,?)",
                 (str(path), collected, stamp))


def indexed(m, conn, path, collected):
    try:
        row = conn.execute("SELECT stamp FROM report_sources WHERE path=? AND collected=?",
                           (str(path), collected)).fetchone()
    except sqlite3.OperationalError:
        return None  # database from before the file index
    if row is not None:
        return bool(row[0]) and row[0] == group_stamp(m, path)
    return None


def metric_candidates(conn, cutoff, limit):
    """A single call has no gap. Don't let those rows consume every batch."""
    conn.execute("CREATE TABLE IF NOT EXISTS report_metrics (path TEXT PRIMARY KEY, stamp TEXT)")
    rows = conn.execute("""
        SELECT jsonl_path, collected_at, cache_ttl_scanned, stamp
          FROM session_log LEFT JOIN report_metrics ON path=jsonl_path
         WHERE date >= ? AND (IFNULL(cache_ttl_scanned,0)=0
               OR avg_call_gap_seconds IS NULL OR max_call_gap_seconds IS NULL
               OR p95_call_gap_seconds IS NULL
               OR (quality_score IS NULL AND IFNULL(quality_grade,'') != '?'))
         ORDER BY date DESC, collected_at DESC""", (cutoff,))
    result = []
    for path, collected, scanned, previous in rows:
        if limit >= 0 and len(result) >= limit:
            break
        try:
            stamp = json.dumps((collected, fingerprint(path)))
        except (OSError, TypeError, ValueError):
            continue
        if not scanned or previous != stamp:
            result.append((path, stamp))
    return result
