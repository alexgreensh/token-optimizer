"""Bound the detached dashboard self-heal so it can never run away.

The self-heal child rebuilds the dashboard after a hook-path regen ran out of
time. On very large histories that rebuild used to run for tens of minutes and
grow to several GB, pushing the machine into swap. The child now:
  * runs at lower CPU priority,
  * exits itself once it passes a wall-clock or peak-memory ceiling,
  * leaves a backoff marker so hooks stop relaunching it for a day.
A history too big for one round is finished in several: a round that ran out of
time but stored results it did not have before is followed by the next one after
15 minutes. After 4 rounds in 24 hours it rests for a day like any other stop.
A user-opened dashboard is not affected: only the background heal is bounded.
"""
import json
import os
import re
import sqlite3
import sys
import threading
import time

BACKOFF_NAME = "dashboard.heal.backoff"
HANDOVER_NAME = "dashboard.heal.handover"
RESULTS_NAME = "report-inputs.db"
MAX_ROUNDS = 4
ROUND_WINDOW_SECONDS = 24 * 3600
RETRY_SECONDS = 15 * 60
_MARKER = re.compile(r"[^\n]{1,200}\nround \d+ of \d+\nstarted((?: \d{1,12}){1,%d})\nwait (\d{1,6})\n" % MAX_ROUNDS)
_round = {}
# Reports work 0.4 of each second and rest (report_work), so this is 600 s of work.
_DEFAULT_MAX_SECONDS = 1500
_DEFAULT_MAX_MB = 1536
_DEFAULT_BACKOFF_SECONDS = 24 * 3600
_POLL_SECONDS = 2.0


def _env_number(name, default):
    try:
        value = float(os.environ.get(name, ""))
    except ValueError:
        return default
    return value if value > 0 else default


def max_seconds():
    return _env_number("TOKEN_OPTIMIZER_SELFHEAL_MAX_SECONDS", _DEFAULT_MAX_SECONDS)


def max_mb():
    return _env_number("TOKEN_OPTIMIZER_SELFHEAL_MAX_MB", _DEFAULT_MAX_MB)


def backoff_seconds():
    return _env_number("TOKEN_OPTIMIZER_SELFHEAL_BACKOFF_SECONDS", _DEFAULT_BACKOFF_SECONDS)


def peak_rss_mb():
    """Peak resident memory of this process in MB, or None where unknown."""
    try:
        import resource
    except ImportError:  # Windows: the wall-clock cap still applies.
        return None
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # macOS reports bytes, Linux reports kilobytes.
    return peak / (1024 * 1024) if sys.platform == "darwin" else peak / 1024


def backoff_active(snapshot_dir, now=None):
    marker = snapshot_dir / BACKOFF_NAME
    try:
        age = (time.time() if now is None else now) - marker.stat().st_mtime
    except OSError:
        return False
    # File clocks can run a moment ahead of time.time() (seen on Windows).
    return -60 <= age < min(_read_marker(snapshot_dir)[1], backoff_seconds())


def _read_marker(snapshot_dir):
    """(start times of the recent rounds, seconds to wait). Anything but a whole
    marker of this version is the full rest, without rounds."""
    try:
        with open(snapshot_dir / BACKOFF_NAME, encoding="utf-8") as fh:
            found = _MARKER.fullmatch(fh.read(1000))
    except (OSError, ValueError):
        found = None
    if not found:
        return [], backoff_seconds()
    soon = int(found[2]) == RETRY_SECONDS
    return [int(at) for at in found[1].split()], RETRY_SECONDS if soon else backoff_seconds()


def _results(snapshot_dir):
    """(kind, source, stamp) of every stored result, or None when unreadable."""
    path = snapshot_dir / RESULTS_NAME
    if not path.exists():
        return []
    try:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1.0)
        try:
            return conn.execute("SELECT kind,source,stamp FROM inputs").fetchall()
        finally:
            conn.close()
    except (OSError, sqlite3.Error):
        return None


def _stored_new(snapshot_dir, before, since):
    """Did this round store a result about a file that last changed before the
    first round? A session in use gives a new result every time: no progress."""
    if before is None:
        return False
    for row in _results(snapshot_dir) or ():
        if hash(row) in before:
            continue
        try:
            if json.loads(row[2])[1][0] / 1e9 < since:
                return True
        except (ValueError, TypeError, LookupError):
            continue  # not a result about a file
    return False


def _next_wait(snapshot_dir, reason, now=None):
    """(round starts within the window, seconds until hooks may try again)."""
    now = time.time() if now is None else now
    began = int(_round.get("began", now))
    starts = [at for at in _read_marker(snapshot_dir)[0] if now - at < ROUND_WINDOW_SECONDS]
    starts = (starts + [began])[-MAX_ROUNDS:]
    again = (reason.startswith("time") and len(starts) < MAX_ROUNDS
             and _stored_new(snapshot_dir, _round.get("before"), min(starts)))
    return starts, RETRY_SECONDS if again else int(backoff_seconds())


def _page_stamp(page):
    try:
        info = os.stat(page)
        return info.st_mtime_ns, info.st_size
    except (OSError, TypeError):
        return None


def finished(snapshot_dir, page):
    """The build returned a page. When it handed back the old one (another report
    was running, or it was just written) the rounds so far still count."""
    if _page_stamp(page) != _round.get("page"):
        clear_backoff(snapshot_dir)


def clear_backoff(snapshot_dir):
    try:
        (snapshot_dir / BACKOFF_NAME).unlink()
    except OSError:
        pass


def _write_backoff(snapshot_dir, reason):
    tmp = None
    try:
        import tempfile
        starts, wait = _next_wait(snapshot_dir, reason)
        snapshot_dir.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(snapshot_dir), prefix=".heal-backoff-", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("%s\nround %d of %d\nstarted %s\nwait %d\n" % (
                reason, len(starts), MAX_ROUNDS, " ".join(map(str, starts)), wait))
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp, str(snapshot_dir / BACKOFF_NAME))
        tmp = None
    except OSError:
        pass
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass


def after_page(facade):
    """The session-end worker built a page. It has seconds, so it reads little of an
    old history: the background build reads the rest of the last 30 days."""
    from . import archive_proof, booked_correction, lean_resume_receivers, price_catchup, report_work, session_effect
    left = session_effect.take_left()
    if left is None:
        return  # the page was fresh enough and nothing was counted
    conn = facade._open_trends_db_readonly(timeout=1.0)
    try:
        left += archive_proof.open_sessions(conn, (facade.datetime.now() - facade.timedelta(days=30)).isoformat())
        left += not booked_correction.receipt(conn).get("done")
        left += price_catchup.open_sessions(facade, conn)
        left += lean_resume_receivers.open_sessions(conn)
    finally:
        conn.close()
    report_work.after_release(lambda: hand_over(facade, left))


def hand_over(facade, left, now=None):
    """Start the background build when sessions are left over. What it cannot settle
    must not start it forever: again only once fewer are left than the last time,
    and 15 minutes later, or after a day."""
    now, path = int(time.time() if now is None else now), facade.SNAPSHOT_DIR / HANDOVER_NAME
    try:
        before, at = map(int, path.read_text(encoding="ascii").split())
        if 0 <= now - at < ROUND_WINDOW_SECONDS and (left >= before or now - at < RETRY_SECONDS):
            return False
    except (OSError, ValueError):
        pass  # never handed over
    if not left:
        return False
    try:
        path.write_text("%d %d" % (left, now), encoding="ascii")
    except OSError:
        return False  # without the note it could not stop
    if facade._spawn_detached_dashboard_selfheal(force=True):
        return True
    try:
        path.unlink()  # one is running or resting: nothing was handed over
    except OSError:
        pass  # then the next one waits a day
    return False


def check(snapshot_dir, started, now=None, rss_mb=None):
    """Return the reason to stop, or None. Split out so tests need no thread."""
    elapsed = (time.monotonic() if now is None else now) - started
    rss = peak_rss_mb() if rss_mb is None else rss_mb
    if rss is not None and rss > max_mb():  # first: only a stop for time may retry soon
        return "memory %dMB > %dMB" % (rss, max_mb())
    if elapsed > max_seconds():
        return "time %ds > %ds" % (elapsed, max_seconds())
    return None


def start(snapshot_dir, page=None, exit_fn=os._exit):
    """Arm the ceilings for this process. Call once, in the self-heal child only."""
    try:
        os.nice(10)
    except (AttributeError, OSError):
        pass
    started = time.monotonic()
    rows = _results(snapshot_dir)
    _round.update(began=time.time(), page=_page_stamp(page),
                  before=None if rows is None else {hash(row) for row in rows})
    del rows

    def watch():
        while True:
            time.sleep(_POLL_SECONDS)
            reason = check(snapshot_dir, started)
            if reason:
                _write_backoff(snapshot_dir, reason)
                exit_fn(3)
                return

    thread = threading.Thread(target=watch, name="to-selfheal-guard", daemon=True)
    thread.start()
    return thread
