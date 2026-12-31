"""Coordinate historical report work across processes sharing a state directory."""

import contextlib
import errno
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
# While someone waits at a terminal, a process works this long before it starts to rest.
# Only the first build after an update on a large history needs more than a few seconds of it.
WAITED_CPU_SECONDS = 600
TELL_AFTER_SECONDS = 5
# The worker after a session is cut off after 20 seconds of wall time. Rests and the
# slowest cores used them up before anything was counted, at every session end.
WORKER_CPU_SECONDS = 20
# Bump only for changed extraction rules. A release alone must not expire history.
INPUT_VERSION = 1
_active = ContextVar("report_work", default=None)
_reading = ContextVar("report_reader", default=None)
_hook = ContextVar("report_hook", default=False)
_process = ContextVar("report_process", default=(None, None))
_MARKER = re.compile(
    r"(?:once-(?:ensure-health|compact-restore-new-session|quality-cache-force)"
    r"|prompt-cache|resumable|quality-cache|quality-resume)-[a-zA-Z0-9_-]{1,160}\.json"
)


@contextlib.contextmanager
def single_flight(state, *, wait=False):
    """Keep the lock inode stable. Only the claimed dashboard child waits."""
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
                while True:
                    try:
                        msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK if wait else msvcrt.LK_NBLCK, 1)
                        break
                    except OSError as error:
                        if not wait or error.errno not in (errno.EACCES, errno.EDEADLK):
                            raise
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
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
                    # Windows listings report 0 links for every file: ask the file itself.
                    if (stat.S_ISREG(info.st_mode) and info.st_mtime < cutoff
                            and os.lstat(entry.path).st_nlink == 1):
                        os.unlink(entry.path)
                        removed += 1
                except OSError:
                    continue
    except OSError:
        pass
    return removed


def _give_way():
    """Everything the person does goes first. False in a process that is not ours alone."""
    # Never lower the priority of an embedding host or a long-lived server.
    if Path(sys.argv[0]).name != "measure.py" or "--serve" in sys.argv:
        return False
    try:
        os.nice(max(0, 15 - os.nice(0)))
    except (AttributeError, OSError):
        pass
    return True


def _someone_waits():
    """A real terminal or --user (a person, through Claude or a link), and a command that
    talks. Hooks, pipes and quiet runs have nobody waiting."""
    try:
        return ("--user" in sys.argv or sys.stderr.isatty()) and not {"--quiet", "-q"} & set(sys.argv)
    except (AttributeError, OSError, ValueError):
        return False


def _say_working(work):
    """One line on a terminal when a report takes long, and one when it starts to rest."""
    if getattr(work, "told", True) or time.monotonic() - work.started < TELL_AFTER_SECONDS:
        return
    work.told = True
    try:
        if _someone_waits():
            print("  Reading your history. This can take a few minutes, longest the first time after an update."
                  if getattr(work, "brisk", False) else "  Still reading your history. "
                  "It now rests in between so your computer stays cool.", file=sys.stderr, flush=True)
    except (AttributeError, OSError, ValueError):
        pass  # no usable terminal: the report matters more than the line


def checkpoint():
    """End a CPU slice between files. Resume the iterator after cooling off."""
    work = _active.get()
    if not work:
        return
    if getattr(work, "page", False):
        from . import dashboard_publish
        dashboard_publish.checkpoint(work.facade)
    brisk = getattr(work, "brisk", False)
    if brisk:
        _say_working(work)
    if time.process_time() >= work.deadline:
        if brisk:
            work.brisk = work.told = False
        _say_working(work)
        time.sleep(REST_SECONDS)
        work.deadline = time.process_time() + CPU_SECONDS


# What a price depends on besides the tables of counted_pricing_v5.
_PRICE_RULES = ("DATED_PRICES", "ANTHROPIC_LONG_CONTEXT_INPUT_THRESHOLD", "OPENAI_LONG_CONTEXT_INPUT_THRESHOLD",
                "GEMINI_LONG_CONTEXT_INPUT_THRESHOLD")
SETTLED_S = 3600
SIDECHAIN_RULES = 1  # raise it with every change to trends._classify_jsonl_is_sidechain


class Pass:
    def __init__(self, facade, worker=False):
        spent = time.process_time()  # of the whole process: several reports share the time
        self.brisk = spent < WAITED_CPU_SECONDS and _someone_waits()
        self.deadline = (WAITED_CPU_SECONDS if self.brisk
                         else spent + (WORKER_CPU_SECONDS if worker else CPU_SECONDS))
        self.started, self.told = time.monotonic(), False
        self.facade = facade
        self.db = None
        self.page = False  # inside generate_standalone_dashboard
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
            self._drop_unredacted()
        except (OSError, sqlite3.Error):
            if self.db:
                self.db.close()
            self.db = None

    def _drop_unredacted(self):
        """Builds before 5.13.89's release kept prompt excerpts as typed, under
        the kind 'coach'. Overwrite them instead of only unlinking the pages."""
        if self.db.execute("SELECT 1 FROM inputs WHERE kind='coach' LIMIT 1").fetchone():
            self.db.execute("PRAGMA secure_delete=ON")
            self.db.execute("DELETE FROM inputs WHERE kind='coach'")
            self.db.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def prices(self):
        if self.price_key is None:
            m = self.facade
            tier = m._load_pricing_tier()
            from .counted_pricing_v5 import PRICE_TABLES
            tables = [getattr(m, name, None) for name in ("PRICING_TIERS", *PRICE_TABLES, *_PRICE_RULES)]
            self.price_key = (tier, hashlib.sha256(repr(tables).encode()).hexdigest(),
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
    # A quiet collect with redirected stdin is also a normal batch command.
    # Its dispatcher already bounds legacy hook invocations with HookDeadline.
    return (Path(sys.argv[0]).name == "measure.py" and len(sys.argv) > 1
            and sys.argv[1] == "dashboard" and "--quiet" in sys.argv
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


def active():
    """Providers enter once at their public entry point and retain their identity."""
    return _active.get() is not None


def making_page():
    """Only a pass that went through `_page` can be stopped for a newer version."""
    return _active.get() is not None and getattr(_active.get(), "page", True)


def building():
    """The report, collect or worker this process is in, by its outermost name."""
    return getattr(_active.get(), "name", None)


def current():
    return _active.get()


def after_release(callback):
    """Run it once this report has let go of its lock, or a new report would give up at once."""
    _active.get().after_release.callback(callback)


def inventory_start(pid):
    """Reuse the inventory for this lookup only, including nested report calls."""
    current, started = _process.get()
    return started if current == pid else None


def session_versions(m, sessions):
    """Share version matches across dashboard opens, never PID reuse."""
    work = _active.get()
    db = work.db if work else None
    source = hashlib.sha256(os.fsencode(m.CLAUDE_DIR)).digest()
    previous = getattr(m, "_session_versions", {}).get(source, {})
    # Keep only the latest inventory per profile in the existing report DB.
    if db is not None:
        try:
            row = db.execute("SELECT value FROM inputs WHERE kind='live-versions' AND source=? "
                             "AND stamp='1'", (source,)).fetchone()
            if row:
                saved = json.loads(row[0])
                if isinstance(saved, dict):
                    previous = saved
        except (sqlite3.Error, ValueError, TypeError):
            pass
    current = {}
    now = time.time()
    for session in sessions:
        pid, started = session["pid"], session.get("started")
        if not started:
            session["version"] = m._find_session_version_for_pid(pid)
            continue
        key = str(pid)
        entry = previous.get(key)
        # A new process can appear before its first transcript. Retry misses
        # on the same cadence as the project stat cache.
        if not (isinstance(entry, list) and len(entry) == 3 and entry[0] == started
                and (isinstance(entry[1], str) or
                     (entry[1] is None and isinstance(entry[2], (int, float))
                      and 0 <= now - entry[2] < m._PROJECT_JSONL_STAT_TTL))):
            token = _process.set((pid, started))
            try:
                entry = [started, m._find_session_version_for_pid(pid), now]
            finally:
                _process.reset(token)
        session["version"] = entry[1]
        current[key] = entry
    m._session_versions = {source: current}
    if db is not None and current != previous:
        try:
            db.execute("INSERT OR REPLACE INTO inputs VALUES ('live-versions',?,'1',?)",
                       (source, json.dumps(current)))
        except (sqlite3.Error, TypeError, ValueError):
            pass


def invoke(domain, name, *args, **kwargs):
    """Re-enter the provider under the lock, without calling a patched export twice."""
    provider = _compat.facade()._measure_providers[domain]
    return guarded(getattr(provider, name))(*args, **kwargs)


@contextlib.contextmanager
def report_lock(m, name):
    from . import dashboard_publish
    # An explicit settings install persists instructions based on the last
    # week's trends. Let a concurrent flush publish them before that read.
    # Hooks and competing scans always make a single nonblocking attempt.
    install = (name == "_collect_trends_from_db" and sys.argv[1:2] == ["compact-instructions"]
               and "--install" in sys.argv and "--dry-run" not in sys.argv)
    deadline = time.monotonic() + 2 if install else None
    if name == "generate_standalone_dashboard" and dashboard_publish.waiting():
        with single_flight(m.SNAPSHOT_DIR, wait=True) as held:
            build = held and not dashboard_publish.already_answered(m)
            if build:
                dashboard_publish.building()
            yield build
        return
    while True:
        with single_flight(m.SNAPSHOT_DIR) as held:
            if held or deadline is None or time.monotonic() >= deadline:
                yield held
                return
        time.sleep(0.025)


def guarded(operation):
    """All nested readers share one lock, CPU clock and private input index."""
    @functools.wraps(operation)
    def run(*args, **kwargs):
        name = operation.__name__
        if _active.get() is not None:
            if name == "generate_standalone_dashboard" and not making_page():
                return _page(_active.get(), operation, args, kwargs)
            return operation(*args, **kwargs)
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
        work = Pass(m, worker)
        work.name = name
        dashboard = name == "generate_standalone_dashboard"
        if dashboard:
            outcome.update(replaced=False, requested=False)
        from . import dashboard_publish
        with work.after_release, report_lock(m, name) as held:
            if not held:
                if worker:
                    with hook_only():
                        return operation(*args, **kwargs)
                if dashboard and not dashboard_publish.waiting():
                    quiet = kwargs.get("quiet", args[1] if len(args) > 1 else None)
                    requested = dashboard_publish.request_refresh(m, kwargs.get("days", args[0] if args else None), quiet)
                    outcome["requested"] = requested
                    if not quiet:
                        print(_busy_line(m.DASHBOARD_PATH, requested), file=sys.stderr)
                return _defer(m, name)
            # Not the background class of macOS: it made the same work about three times as slow. The rests keep it cool.
            _give_way()
            token = _active.set(work)
            try:
                work.connect()
                if name in ("collect_sessions", "generate_standalone_dashboard"):
                    m._cleanup_quality_cache()
                return _page(work, operation, args, kwargs) if dashboard else operation(*args, **kwargs)
            finally:
                _active.reset(token)
                if work.db:
                    work.db.close()
    return run


def _page(work, operation, args, kwargs):
    """Make the page, unless a newer version makes it. Whatever else this process has
    to do, such as the notes of a session that ends, goes on after that."""
    from . import dashboard_publish
    m, work.page = work.facade, True
    try:
        dashboard_publish.checkpoint(m)
        return operation(*args, **kwargs)
    except dashboard_publish.Superseded as newer:
        outcome["replaced"] = True
        if not kwargs.get("quiet", args[1] if len(args) > 1 else None):
            print(f"  {'Token Optimizer ' + str(newer) if newer.args else 'A newer Token Optimizer'} is installed, and this session still runs {m.TOKEN_OPTIMIZER_VERSION}. "
                  "Restart the session, then run the dashboard command again.", file=sys.stderr)
        return _defer(m, operation.__name__)
    finally:
        work.page = False


# The last page build of this process: a newer version stopped it, or it waits for another report.
outcome = {"replaced": False, "requested": False}


def _busy_line(page, requested):
    """What a person reads when their dashboard has to wait for a running report."""
    followup = "The dashboard refresh has been requested." if requested else "The dashboard refresh could not be started."
    try:
        built = datetime.fromtimestamp(page.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
    except OSError:
        return f"Another report is being built right now, so there is no page yet. {followup}"
    return (f"Another report is being built right now. This is the last page, from {built}: {page}\n"
            f"{followup}")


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


def cacheable(name):
    return active() and _reading.get() != name


def read(name, filepath):
    def compute():
        token = _reading.set(name)
        try:
            domain = "quality_archive" if name == "_session_stale_waste_tokens" else "sessions"
            return getattr(m._measure_providers[domain], name)(filepath)
        finally:
            _reading.reset(token)

    m = _compat.facade()
    extra = m._use_codex_session_adapter(filepath)
    if name in ("_parse_session_jsonl", "_extract_skills_and_agents_from_subagent"):
        from . import usage_evidence
        extra = (extra, usage_evidence.inventory_generation(m))
    return cached(name, filepath, compute, extra,
                  priced=name == "parse_session_turns",
                  valid=lambda v: v is not None and not (isinstance(v, dict) and v.get("incomplete")))


def sidechain(m, path, max_lines):
    """Whether a transcript is a delegated one. The answer of an unchanged file is kept."""
    if m._sidechain_path_reason(path):
        return True
    return cached("sidechain", path, lambda: list(m._classify_jsonl_is_sidechain(path, max_lines=max_lines)),
                  extra=(SIDECHAIN_RULES, max_lines), valid=lambda v: v[0] is not None)[0]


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


def settled(rows):
    """The sessions nothing was written to for an hour: their findings are kept, while
    a growing session is read in full for every page. All rows when none is that quiet."""
    return [row for row in rows if row[1] < time.time() - SETTLED_S] or rows


def detectors(path, parsed, run):
    configuration = hashlib.sha256(parsed["claude_md_content"].encode()).hexdigest()
    return cached("detectors", path, lambda: run(parsed), configuration, priced=True)


def cached_quality(m, path):
    return cached("dashboard-quality", path, lambda: dashboard_quality(m, path),
                  extra=(m.detect_runtime(), m.detect_context_window()), valid=bool)


def cached_advice(m, path):
    return cached("compact-advice", path, lambda: m._advice_session_data(path),
                  valid=lambda data: not data.get("unreadable"))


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


def group_stamp(m, path, *, require_complete=False):
    """A copy or delegated file can change without touching its parent."""
    from . import transcript_stream
    try:
        files = [path, *m._session_copy_files(path), *m._session_subagent_files(path)]
        # Completing a pending index during a scan does not change the source.
        # Only a cache hit requires that all indexes are already complete.
        if require_complete and any(transcript_stream.needs_resume(p) for p in files):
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
        return bool(row[0]) and row[0] == group_stamp(m, path, require_complete=True)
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
