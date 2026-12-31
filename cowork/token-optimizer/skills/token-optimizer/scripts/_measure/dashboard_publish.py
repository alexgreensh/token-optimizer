"""Publish complete dashboard documents, including early savings updates."""

import contextlib
import json
import os
import re
import tempfile
import time
from contextvars import ContextVar
from functools import lru_cache

from hook_provenance import _exclusive

from . import page_at_once


WAIT_ENV = "TOKEN_OPTIMIZER_DASHBOARD_REPORT_WAIT"
WAIT_LOCK = "dashboard.report-wait.lock"
# One file for a person's request and one for a background request. Each is only ever
# replaced or taken whole, so neither can undo the other.
REQUEST = "dashboard.report-wait.json"
QUIET_REQUEST = "dashboard.report-wait.quiet.json"
REQUEST_LIFE_S = 3600
_request = None  # what the waiter in this process was asked for
_person = ContextVar("dashboard_asked_by_a_person", default=False)


class Superseded(BaseException):
    """Unwind a page build past fail-open handlers without swallowing hook timeouts."""


@contextlib.contextmanager
def by_person():
    """A quiet build is a background one, unless it runs in here: a page button is quiet too."""
    token = _person.set(True)
    try:
        yield
    finally:
        _person.reset(token)


def _temporary(facade, text=""):
    fd, tmp = tempfile.mkstemp(dir=facade.SNAPSHOT_DIR, prefix=".dash-", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
    return tmp


def _take(facade, since):
    """Remove the requests and return the one to serve, a person's first. `since` is when
    this waiter began: a request it waited for never gets too old, however long that took."""
    found = None
    for name in (REQUEST, QUIET_REQUEST):
        tmp = None
        try:
            if not (facade.SNAPSHOT_DIR / name).is_file():
                continue
            tmp = _temporary(facade)
            page_at_once.swap(str(facade.SNAPSHOT_DIR / name), tmp)  # taken before it is read
            with open(tmp, encoding="utf-8") as handle:
                asked = json.load(handle)
            if asked["at"] >= since - REQUEST_LIFE_S and int(asked["days"]) > 0:
                found = found or asked
        except (OSError, ValueError, KeyError, TypeError):
            continue
        finally:
            if tmp:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
    return found


def _put_back(facade, asked):
    """For the newer version, unless somebody asked again in the meantime."""
    tmp, text = None, json.dumps(asked)
    path = facade.SNAPSHOT_DIR / (QUIET_REQUEST if asked.get("quiet") else REQUEST)
    try:
        tmp = _temporary(facade, text)
        try:
            os.link(tmp, path)
        except FileExistsError:
            pass
        except OSError:  # a disk without hard links
            with open(path, "x", encoding="utf-8") as handle:
                handle.write(text)
    except OSError:
        pass
    finally:
        if tmp:
            with contextlib.suppress(OSError):
                os.unlink(tmp)


def queued(facade, timeout=0):
    """Is a rebuild waiting for the running report?"""
    with _exclusive(facade.SNAPSHOT_DIR / WAIT_LOCK, timeout=timeout) as vacant:
        return not vacant


def _start_waiter(facade, script, since="1"):
    """`since`: when the first waiter of a hand-over began, so the wait does not start again."""
    env = dict(os.environ, TOKEN_OPTIMIZER_INTERACTIVE="1", TOKEN_OPTIMIZER_DASHBOARD_SELFHEAL="1")
    env[WAIT_ENV] = str(since)
    for key in ("TOKEN_OPTIMIZER_HOOK", "TOKEN_OPTIMIZER_HOOK_STARTED_WALL"):
        env.pop(key, None)
    facade.subprocess.Popen(
        [facade.sys.executable, str(script), "dashboard", "--quiet", "--force"],
        stdin=facade.subprocess.DEVNULL, stdout=facade.subprocess.DEVNULL,
        stderr=facade.subprocess.DEVNULL, close_fds=True,
        env=env, start_new_session=os.name != "nt",
        creationflags=(getattr(facade.subprocess, "DETACHED_PROCESS", 0) | facade._NO_WINDOW),
    )


def request_refresh(facade, days, quiet=False):
    """Leave the request on disk, then make sure one process waits to serve it.

    The request is written before the look at the waiter, and the waiter lets go of its
    lock before it takes the request, so none is lost in between.
    """
    from . import dashboard_history, selfheal_guard

    quiet = bool(quiet) and not _person.get()
    if quiet:
        if facade.DASHBOARD_PATH.is_file() and not needs_headline(facade):
            return False  # each session that ends during a report would start another
        if selfheal_guard.backoff_active(facade.SNAPSHOT_DIR):
            return False
    tmp = None
    try:
        if days is None:
            days = dashboard_history.selected_days(facade.RUNTIME_DIR, facade.TRENDS_DB)
        facade.SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
        asked_at = time.time()
        tmp = _temporary(facade, json.dumps({"at": asked_at, "days": int(days), "quiet": quiet}))
        page_at_once.swap(tmp, str(facade.SNAPSHOT_DIR / (QUIET_REQUEST if quiet else REQUEST)))
        tmp = None
        # Another process may only be looking at the lock, which takes a moment.
        if not queued(facade, timeout=0.2):
            _start_waiter(facade, facade.__file__)
    except (OSError, ValueError, TypeError):
        return False
    finally:
        if tmp:
            with contextlib.suppress(OSError):
                os.unlink(tmp)
    if not quiet and not already_answered(facade, {"at": asked_at, "days": days}):
        page_at_once.waits(paths(facade))
    return True


def serve_request(facade):
    """The waiter: one at a time, behind the running report and any background build."""
    global _request
    from . import report_work, selfheal_guard

    began, handed_over = time.time(), False
    with contextlib.suppress(ValueError):
        since = float(os.environ.pop(WAIT_ENV, "1"))
        if 1 < since <= began:  # an older version waited first and passed its request on
            began, handed_over = since, True
    with _exclusive(facade.SNAPSHOT_DIR / WAIT_LOCK, timeout=1) as only:
        if not only:
            return None
        with report_work.single_flight(facade.SNAPSHOT_DIR, wait=True) as held:
            if not held:
                return None  # the lock cannot be used here
    # Free again, so a request that comes from now on gets a waiter of its own.
    if _hand_over(facade, began, handed_over):
        return None
    asked = _take(facade, began)
    if not asked:
        return None
    # The build lock comes before the report lock, as in every other background build.
    give_up = time.monotonic() + REQUEST_LIFE_S
    while True:
        with facade._dashboard_selfheal_build_lock() as mine:
            if mine:
                if already_answered(facade, asked) or (
                        asked.get("quiet") and selfheal_guard.backoff_active(facade.SNAPSHOT_DIR)):
                    return None
                _request = asked
                try:
                    out = facade.generate_standalone_dashboard(days=int(asked["days"]), quiet=True, force=True)
                finally:
                    _request = None
                if asked.get("started") and out:
                    selfheal_guard.finished(facade.SNAPSHOT_DIR, facade.DASHBOARD_PATH)
        if mine:
            if successor(facade):
                _put_back(facade, {key: asked[key] for key in ("at", "days", "quiet") if key in asked})
                _hand_over(facade, began, handed_over)
            return out
        if mine is None or time.monotonic() > give_up:
            return None
        time.sleep(1)


def _hand_over(facade, began, handed_over):
    """A newer version was installed while this one waited: its own waiter serves the request.
    Only once: two versions that each take the other for newer would start each other forever.
    A second update leaves the request on disk for the next busy rebuild."""
    newer = successor(facade)
    if not newer:
        return False
    if not handed_over and any((facade.SNAPSHOT_DIR / name).is_file() for name in (REQUEST, QUIET_REQUEST)):
        with contextlib.suppress(OSError, ValueError):
            _start_waiter(facade, newer["skill_dir"] / "scripts" / "measure.py", began)
    return True


def building():
    """The waiter has the report lock: from here on its time and memory are limited."""
    from . import selfheal_guard, _compat

    facade = _compat.facade()
    selfheal_guard.start(facade.SNAPSHOT_DIR, facade.DASHBOARD_PATH)
    _request["started"] = True


def waiting():
    return _request is not None


def already_answered(facade, asked=None):
    """A report published a full, current page for the same days after the request."""
    asked = asked or _request
    page = facade.DASHBOARD_PATH
    try:
        meta = json.loads(facade._dashboard_meta_path(page).read_text(encoding="utf-8"))
        return (meta.get("days") == int(asked["days"]) and page.stat().st_mtime >= asked["at"]
                and facade._dashboard_meta_is_fresh(meta))
    except (OSError, ValueError, UnicodeError, AttributeError):
        return False


@lru_cache(maxsize=4)
def _installed_entries(home, fingerprint):
    from install_reconcile import _active_cache_entries

    return _active_cache_entries(home)


def _data_dir(home, entry):
    return home / "plugins" / "data" / ("token-optimizer-" + entry["marketplace"]) / "data"


def _is_running(facade, script):
    """The list can name another version for the very files that run here, after a rollback
    of a local folder or with an unreadable manifest."""
    try:
        return os.path.samefile(script, facade.__file__)
    except (OSError, TypeError, ValueError):
        return False


def successor(facade):
    """The newer installed version that writes the same page, or None.
    Other tools keep their own page, which that version never renews."""
    from .dashboard_restart import version_key

    home = getattr(facade, "CLAUDE_DIR", None)
    if home is None or facade.detect_runtime() != "claude":
        return None
    try:
        stat = (home / "plugins" / "installed_plugins.json").stat()
    except OSError:
        return None
    newer = [entry for entry in _installed_entries(home, (stat.st_ino, stat.st_mtime_ns, stat.st_size))
             if version_key(entry["version"]) > version_key(facade.TOKEN_OPTIMIZER_VERSION)
             and _data_dir(home, entry) == facade.SNAPSHOT_DIR
             and (entry["skill_dir"] / "scripts" / "measure.py").is_file()
             and not _is_running(facade, entry["skill_dir"] / "scripts" / "measure.py")]
    return max(newer, key=lambda entry: version_key(entry["version"]), default=None)


def checkpoint(facade):
    """Stop a page build once a newer version is installed that writes the same page."""
    newer = successor(facade)
    if newer:
        raise Superseded(newer["version"])


def paths(facade):
    primary = facade.DASHBOARD_PATH
    mirror = facade.RUNTIME_DIR / "_backups" / "token-optimizer" / "dashboard.html"
    return (primary,) if primary == mirror else (primary, mirror)


def needs_headline(facade):
    page = facade.DASHBOARD_PATH
    try:
        meta = json.loads(facade._dashboard_meta_path(page).read_text(encoding="utf-8"))
        return page.is_file() and not facade._dashboard_meta_is_fresh(meta)
    except (OSError, ValueError, UnicodeError):
        return False


_DATA = "window.__TOKEN_DATA__ = "
_BANNER = re.compile(r'<!--to-headline-->.*?<!--/to-headline-->', re.S)
_WRITER = re.compile(r"\A<!--to-writer:([0-9A-Za-z.+-]+)-->")


def _newer_page(facade, path):
    from .dashboard_restart import version_key

    try:
        with path.open(encoding="ascii", errors="ignore") as handle:
            marker = _WRITER.match(handle.read(128))
    except OSError:
        marker = None
    return ((marker and version_key(marker[1]) > version_key(facade.TOKEN_OPTIMIZER_VERSION))
            or facade._dashboard_on_disk_is_newer(path))


def headline_page(page, savings):
    page = _BANNER.sub("", page_at_once._NOTE.sub(b"", page.encode("utf-8")).decode("utf-8"))
    prefix, marker, tail = page.partition(_DATA)
    if not marker or not page.rstrip().lower().endswith("</html>"):
        return None
    try:
        data, end = json.JSONDecoder().raw_decode(tail)
    except ValueError:
        return None
    if not isinstance(data, dict) or not tail[end:].startswith(";") or not isinstance(data.get("snapshot"), dict):
        return None
    data["savings"] = savings
    payload = json.dumps(data, ensure_ascii=True, default=str).replace("</", "<\\/")
    banner = ('<!--to-headline--><div role="status" style="position:fixed;bottom:0;left:0;'
              'right:0;z-index:9999;padding:12px;text-align:center;background:#222;color:#fff">'
              'Savings updated. The other sections still show data from the previous build.'
              '</div><!--/to-headline-->')
    body, close, suffix = (prefix + marker + payload + tail[end:]).rpartition("</body>")
    return body + banner + close + suffix if close else None


def publish_headline(facade, savings):
    try:
        prior = facade.DASHBOARD_PATH.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return False
    page = headline_page(prior, savings)
    if not (page and publish(facade, page, partial=True)):
        return False
    page_at_once.renewing()
    return True


def publish(facade, page, *, partial=False, days=None):
    version = str(facade.TOKEN_OPTIMIZER_VERSION)
    if re.fullmatch(r"[0-9A-Za-z.+-]+", version):
        page = f"<!--to-writer:{version}-->" + _WRITER.sub("", page, count=1)
    wrote = False
    for path in paths(facade):
        tmp = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".dash-", suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(page)
            if partial:
                page_at_once.sign(tmp)  # the open page moves on to the full one by itself

            with _exclusive(path.with_suffix(".publish.lock"), timeout=2) as held:
                if not held:
                    continue

                def still_current():
                    checkpoint(facade)
                    if _newer_page(facade, path):
                        raise Superseded
                    return True

                try:
                    page_at_once.swap(tmp, str(path), still_current)
                except Superseded:
                    checkpoint(facade)
                    if path == facade.DASHBOARD_PATH:
                        raise
                    continue
                tmp = None
                facade._write_dashboard_meta_atomic(facade._dashboard_meta_path(path), partial=partial, days=days)
                wrote = True
        except OSError:
            continue
        finally:
            if tmp:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
    return wrote
