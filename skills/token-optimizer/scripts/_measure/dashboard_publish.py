"""Publish complete dashboard documents, including early savings updates."""

import contextlib
import json
import os
import re
import tempfile
import time
from functools import lru_cache

from hook_provenance import _exclusive

from . import page_at_once


WAIT_ENV = "TOKEN_OPTIMIZER_DASHBOARD_REPORT_WAIT"
SINCE_ENV = "TOKEN_OPTIMIZER_DASHBOARD_REQUESTED_AT"


def request_refresh(facade, days):
    """A separate waiter can follow a holder that is itself a self-heal child."""
    from . import dashboard_history

    try:
        with _exclusive(facade.SNAPSHOT_DIR / "dashboard.report-wait.lock", timeout=0) as vacant:
            if not vacant:
                return True
        since = str(time.time()) if days is None else ""
        if days is None:
            days = dashboard_history.selected_days(facade.RUNTIME_DIR, facade.TRENDS_DB)
        env = dict(os.environ, TOKEN_OPTIMIZER_INTERACTIVE="1", TOKEN_OPTIMIZER_DASHBOARD_SELFHEAL="1")
        env[WAIT_ENV], env[SINCE_ENV] = "1", since
        for key in ("TOKEN_OPTIMIZER_HOOK", "TOKEN_OPTIMIZER_HOOK_STARTED_WALL"):
            env.pop(key, None)
        facade.subprocess.Popen(
            [facade.sys.executable, facade.__file__, "dashboard", "--quiet", "--force", "--days", str(days)],
            stdin=facade.subprocess.DEVNULL, stdout=facade.subprocess.DEVNULL,
            stderr=facade.subprocess.DEVNULL, close_fds=True,
            env=env, start_new_session=os.name != "nt",
            creationflags=(getattr(facade.subprocess, "DETACHED_PROCESS", 0) | facade._NO_WINDOW),
        )
    except (OSError, ValueError):
        return False
    return True


def worth_waiting(facade, quiet):
    """Background refreshes queue only for a missing or outdated page. Otherwise each
    session that ends during a report would start another full one."""
    return not quiet or not facade.DASHBOARD_PATH.is_file() or needs_headline(facade)


def already_answered(facade):
    """The report we waited for published a full, current page after the request."""
    since = os.environ.get(SINCE_ENV)
    try:
        return bool(since) and facade.DASHBOARD_PATH.stat().st_mtime >= float(since) and not needs_headline(facade)
    except (OSError, ValueError):
        return False


class Superseded(BaseException):
    """Unwind a report past fail-open handlers without swallowing hook timeouts."""


@lru_cache(maxsize=4)
def _installed_entries(home, fingerprint):
    from install_reconcile import _active_cache_entries

    return _active_cache_entries(home)


def checkpoint(facade):
    from .dashboard_restart import version_key

    home = getattr(facade, "CLAUDE_DIR", None)
    if home is None:
        return
    try:
        stat = (home / "plugins" / "installed_plugins.json").stat()
    except OSError:
        return
    mine = version_key(facade.TOKEN_OPTIMIZER_VERSION)
    for entry in _installed_entries(home, (stat.st_ino, stat.st_mtime_ns, stat.st_size)):
        if (version_key(entry["version"]) > mine
                and (entry["skill_dir"] / "scripts" / "measure.py").is_file()):
            raise Superseded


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
              'Savings updated. The other sections still show data from the previous build '
              'and are refreshing.</div><!--/to-headline-->')
    body, close, suffix = (prefix + marker + payload + tail[end:]).rpartition("</body>")
    return body + banner + close + suffix if close else None


def publish_headline(facade, savings):
    try:
        prior = facade.DASHBOARD_PATH.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return False
    page = headline_page(prior, savings)
    return bool(page and publish(facade, page, partial=True))


def publish(facade, page, *, partial=False):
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
                facade._write_dashboard_meta_atomic(facade._dashboard_meta_path(path), partial=partial)
                wrote = True
        except OSError:
            continue
        finally:
            if tmp:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
    return wrote
