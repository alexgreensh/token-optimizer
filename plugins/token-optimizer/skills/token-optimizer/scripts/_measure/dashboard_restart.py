"""The one gate in front of everything that can stop the dashboard.

Several sessions, each on its own plugin version, share one dashboard job. Two
rules keep them from fighting over it:

1. Installs are ranked (current install first, then version). Only the higher
   rank replaces the other, so two versions can never swap it back and forth.
2. A dashboard that is slow or still starting is alive. It is left alone, and a
   dead one is started without the "kill first" flag.

Every stop and start is written to ``dashboard-restarts.jsonl`` with its reason.
"""
from __future__ import annotations

import json
import re
import sys

LOG_NAME = "dashboard-restarts.jsonl"
LOG_MAX_BYTES = 64 * 1024
LOG_KEEP = 200
STATE_NAME = ".dashboard-restart-state.json"
START_GRACE_S = 60
HUNG_CHECKS = 3
HUNG_AFTER_S = 15 * 60
UPDATE = "update "
MAX_TRIES = 3
TRIES_WINDOW_S = 24 * 60 * 60

_VERSION_LINE = re.compile(r'^TOKEN_OPTIMIZER_DAEMON_VERSION = "([^"]*)"', re.M)
_OWNER_LINE = re.compile(r"^MEASURE_PY_FALLBACK = (.+)$", re.M)
# Releases up to this one rewrite the script whenever their own version line is
# not in it, and restart the job. Their sessions stay open after an update.
_LAST_REWRITER = (5, 13, 88)
_FIRST_REWRITER_PATCH = 50


def version_key(text):
    """Total order over version strings; a final release beats its pre-release."""
    text = str(text or "").strip()
    match = re.match(r"[0-9]+(?:\.[0-9]+)*", text)
    if not match:
        return ((), 0, "")
    suffix = text[match.end():]
    return (tuple(int(p) for p in match.group().split(".")), 0 if suffix else 1, suffix)


def _install_is_current(m, measure_py):
    """False when that install is gone or Claude Code has replaced it."""
    try:
        path = m.Path(measure_py)
        return path.is_file() and not (path.parents[3] / ".orphaned_at").exists()
    except (OSError, IndexError, TypeError, ValueError):
        return True


def _our_rank(m):
    path = m.Path(m.__file__).resolve()
    return (_install_is_current(m, path), version_key(m.TOKEN_OPTIMIZER_VERSION))


def _script(m, path):
    """(version, rank) of a generated dashboard script, or None when absent."""
    try:
        text = m.Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    found = _VERSION_LINE.search(text)
    version, current = (found.group(1) if found else ""), True
    owner = _OWNER_LINE.search(text)
    if owner:
        import ast
        try:
            current = _install_is_current(m, ast.literal_eval(owner.group(1).strip()))
        except (ValueError, SyntaxError):
            pass
    return version, (current, version_key(version))


def _script_paths(m):
    return {m.SNAPSHOT_DIR / "dashboard-server.py",
            m.RUNTIME_DIR / "_backups" / "token-optimizer" / "dashboard-server.py"}


def outranked(m, paths=None):
    """True when a script on disk belongs to an install that ranks above ours."""
    ours = _our_rank(m)
    found = [_script(m, p) for p in (_script_paths(m) if paths is None else paths)]
    return any(s and s[0] != m.TOKEN_OPTIMIZER_VERSION and s[1] > ours for s in found)


def refresh_due(m, paths):
    """True when a script on disk is older than ours and none ranks above it.

    Only Claude Code reaches settle(), so for Codex an update that was cut off there is
    found here, and the caller then goes through the whole refresh again.
    """
    if outranked(m, paths):
        return False
    found = [s for s in (_script(m, p) for p in paths) if s]
    if any(s[0] != m.TOKEN_OPTIMIZER_VERSION for s in found):
        return True
    if not found or m.detect_runtime() == "claude":
        return False
    state, served = inspect(m, timeout=1)  # answers at once when nothing is running
    return state == "ours" and served not in ("", None, m.TOKEN_OPTIMIZER_VERSION)


def quiet_lines(m):
    """Comment lines that stop sessions of older releases from rewriting the
    script: they look for their own version line anywhere in the text."""
    ours = version_key(m.TOKEN_OPTIMIZER_VERSION)
    major, minor, last = _LAST_REWRITER
    names = [f"{major}.{minor}.{p}" for p in range(_FIRST_REWRITER_PATCH, last + 1)]
    return "\n".join(["# Open sessions of older releases look for their line and then leave this file alone."]
                     + [f'# TOKEN_OPTIMIZER_DAEMON_VERSION = "{n}"' for n in names if version_key(n) < ours])


def inspect(m, timeout=3):
    """(state, version) of the dashboard port.

    down: nothing listens. ours: it answered, version may be ''. unknown:
    something else answered. busy: a process holds the port but gave no usable
    answer in time, which is what a healthy dashboard on a loaded machine does.
    """
    import socket
    import urllib.error
    import urllib.request
    try:
        socket.create_connection(("127.0.0.1", m.DAEMON_PORT), timeout=timeout).close()
    except ConnectionRefusedError:
        return "down", None
    except OSError:
        return "busy", None
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{m.DAEMON_PORT}/api/health", timeout=timeout) as resp:
            data = json.loads(resp.read(2048).decode("utf-8", "replace"))
    except urllib.error.HTTPError as err:
        return ("busy" if err.code == 503 else "unknown"), None
    except ValueError:
        return "unknown", None
    except Exception:  # noqa: BLE001 -- timeout, reset, half answer: alive
        return "busy", None
    if isinstance(data, dict) and data.get("server") == "token-optimizer-daemon":
        return "ours", str(data.get("version") or "")
    return "unknown", None


def _call_path():
    names, frame = [], sys._getframe(1)
    while frame is not None:
        module = frame.f_globals.get("__name__", "")
        if module.startswith("_measure.") and module != __name__ and frame.f_code.co_name not in names:
            names.append(frame.f_code.co_name)
        frame = frame.f_back
    return " < ".join(names[:5])


def record(m, action, reason, **extra):
    """Append one line to the bounded restart log. Never raises."""
    try:
        path = m.DAEMON_LOG_DIR / LOG_NAME
        path.parent.mkdir(parents=True, exist_ok=True)
        entry = {"ts": int(m.time.time()), "time": m.time.strftime("%Y-%m-%d %H:%M:%S"),
                 "action": action, "reason": reason, "caller": _call_path(),
                 "command": " ".join(m.Path(a).name for a in sys.argv[:3])[:200],
                 "pid": m.os.getpid(), "ppid": m.os.getppid(),
                 "version": m.TOKEN_OPTIMIZER_VERSION, "install": str(m.Path(m.__file__).parent), **extra}
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry) + "\n")
        if path.stat().st_size > LOG_MAX_BYTES:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-LOG_KEEP // 2:]
            tmp = path.with_name(f".{LOG_NAME}.{m.os.getpid()}")
            tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
            m.os.replace(tmp, path)
    except Exception:  # noqa: BLE001 -- a log line must never break a hook
        pass


def _started_recently(m):
    try:
        last = json.loads((m.DAEMON_LOG_DIR / LOG_NAME).read_text(encoding="utf-8").splitlines()[-1])
        return 0 <= m.time.time() - float(last["ts"]) < START_GRACE_S
    except Exception:  # noqa: BLE001
        return False


def note_unresolved(m):
    """Remember an unfinished check: how long it lasts, and that an update may
    still be waiting. Returns (checks, seconds since the first)."""
    path, now = m.SNAPSHOT_DIR / STATE_NAME, m.time.time()
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        first, checks = float(state["first"]), int(state["checks"]) + 1
    except Exception:  # noqa: BLE001
        first, checks = now, 1
    try:
        path.write_text(json.dumps({"first": first, "checks": checks}), encoding="utf-8")
    except OSError:
        pass
    return checks, now - first


def _tried_enough(m):
    """True when this version replaced the job often today and the old one still
    serves: another try would only take a working dashboard down again."""
    try:
        lines = (m.DAEMON_LOG_DIR / LOG_NAME).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return False
    tries, since = 0, m.time.time() - TRIES_WINDOW_S
    for line in lines:
        try:
            entry = json.loads(line)
            tries += (entry["action"] == "replace" and entry["reason"].startswith(UPDATE)
                      and entry["version"] == m.TOKEN_OPTIMIZER_VERSION and float(entry["ts"]) >= since)
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
    return tries >= MAX_TRIES


def settle(m, system):
    """The dashboard answered. Finish an update that was cut off, or that an
    earlier check left because the dashboard was busy.

    Nothing has to be remembered for that: every script on disk is ours and
    another version serves. While a script is not ours the job is left alone,
    because a restart would start that same script again.
    """
    served = m._daemon_served_version()
    if served is None:
        return "noop-healthy"
    try:
        (m.SNAPSHOT_DIR / STATE_NAME).unlink()
    except OSError:
        pass
    if served == m.TOKEN_OPTIMIZER_VERSION:
        return "noop-healthy"
    found = [s for s in (_script(m, p) for p in _script_paths(m)) if s]
    if not found or any(s[0] != m.TOKEN_OPTIMIZER_VERSION for s in found):
        return "noop-healthy"
    if m._daemon_resurrection_blocked() is not None:
        return "noop-healthy"
    with m._daemon_install_lock(soft_fail=True) as acquired:
        # Without the lock another session is writing the script or restarting.
        return m._restart_dashboard_daemon(system) if acquired else "noop-healthy"


def _hung(m, checks, lasted, want):
    """Only the detached repair child may call it hung: enough earlier checks,
    and three patient ones now that still end in the same state."""
    if checks < HUNG_CHECKS or lasted < HUNG_AFTER_S or "daemon-revive" not in sys.argv:
        return False
    for _ in range(3):
        if inspect(m, timeout=10)[0] != want:
            return False
        m.time.sleep(5)
    return True


def decide(m, served):
    """('replace' | 'start', reason) or ('leave', status)."""
    state = "ours"
    if served is None:
        state, served = inspect(m)
    if state == "ours":
        if served == m.TOKEN_OPTIMIZER_VERSION:
            return "leave", "restarted"
        newer = version_key(served) > version_key(m.TOKEN_OPTIMIZER_VERSION)
        on_disk = [s[0] for s in (_script(m, p) for p in _script_paths(m)) if s]
        if outranked(m) or (newer and m.TOKEN_OPTIMIZER_VERSION not in on_disk):
            return "leave", "noop-newer"
        if _tried_enough(m):
            return "leave", "noop-throttled"
        return "replace", f"{UPDATE}{served or 'without version'} to {m.TOKEN_OPTIMIZER_VERSION}"
    if state == "unknown":
        return "replace", "the port answers, but not as this dashboard"
    checks, lasted = note_unresolved(m)
    if _hung(m, checks, lasted, state):
        return "replace", f"no answer in {checks} checks over {int(lasted // 60)} minutes"
    if state == "busy":
        return "leave", "noop-busy"
    if _started_recently(m):
        return "leave", "noop-starting"
    return "start", "not running"


def leave_running(m):
    """For the silent self-install: True when a live dashboard needs no restart."""
    state, version = inspect(m)
    if state == "ours":
        return version_key(version) >= version_key(m.TOKEN_OPTIMIZER_VERSION)
    return state == "busy"


def _wait_for_exit(m):
    """After the stop: 'current' when the service manager already brought the
    new version up, 'free' when the port is free, else 'held'."""
    for _ in range(6):
        state, version = inspect(m, timeout=1)
        if state == "down":
            return "free"
        if state == "ours" and version == m.TOKEN_OPTIMIZER_VERSION:
            return "current"
        m.time.sleep(0.5)
    # No answer may already be the new process starting: do not kill that one.
    return "free" if state == "busy" else "held"


def run_posix(m, system, action):
    """Start or replace the job once."""
    port = _wait_for_exit(m) if action == "replace" else "free"
    if port == "current":
        return
    if system == "Linux":
        m.subprocess.run(["systemctl", "--user", "restart" if action == "replace" else "start", m.SYSTEMD_UNIT_NAME],
                         capture_output=True, timeout=10, creationflags=m._NO_WINDOW)
        return
    domain = f"gui/{m.os.getuid()}"
    # launchd restarts a stopped job by itself. -k would kill that new process
    # again, so it is used only when the old one still holds the port.
    kill = ["-k"] if port == "held" else []
    try:
        result = m.subprocess.run(["launchctl", "kickstart", *kill, f"{domain}/{m.DAEMON_LABEL}"],
                                  capture_output=True, timeout=5, creationflags=m._NO_WINDOW)
    except m.subprocess.TimeoutExpired:
        return  # launchd has the request; the caller checks what is served
    if getattr(result, "returncode", 0) != 0 and m.PLIST_PATH.exists():
        m.subprocess.run(["launchctl", "bootstrap", domain, str(m.PLIST_PATH)],
                         capture_output=True, timeout=5, creationflags=m._NO_WINDOW)
