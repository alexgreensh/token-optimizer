#!/usr/bin/env python3
"""Hermes hook bridge for Token Optimizer.

Thin shim that locates measure.py and shells into its subcommands (rollup,
summary, dashboard) on behalf of the Hermes plugin hooks and slash command.

Design mirrors codex_hook_bridge.py:
- Resolves measure.py via __file__ → scripts/ sibling, not hardcoded paths.
- Captures errors quietly and returns safe empty strings instead of raising.
- Never imports Hermes modules.

Assumption: this file lives in the same directory as measure.py (the scripts/
directory inside the Token Optimizer repo, or the same directory as __init__.py
in the Hermes install tree).  That directory is:
  ~/.hermes/plugins/token-optimizer/   (installed)
  skills/token-optimizer/scripts/      (repo checkout)

Either way, Path(__file__).parent / "measure.py" resolves correctly.
"""

from __future__ import annotations

import functools
import json
import logging
import os
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from runtime_env import runtime_home
from spawn_utils import spawn_detached

# Dashboard port constant — single source of truth.
try:
    from hermes_doctor import DASHBOARD_PORT  # noqa: PLC0415
except Exception:
    DASHBOARD_PORT = 24844

logger = logging.getLogger(__name__)

# Windows: a console-subsystem child (python.exe, or an npm .cmd shim hosted by
# cmd.exe) allocates and flashes a console window unless the parent passes
# CREATE_NO_WINDOW. getattr -> 0 on POSIX, where creationflags=0 is an
# accepted no-op (CPython only rejects creationflags != 0 off-Windows).
# Fire-and-forget spawns go through spawn_utils.spawn_detached instead, whose
# DETACHED_PROCESS already suppresses console creation.
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# ---------------------------------------------------------------------------
# measure.py location
# ---------------------------------------------------------------------------

_SCRIPTS_DIR = Path(__file__).parent.resolve()
_MEASURE_PY = _SCRIPTS_DIR / "measure.py"

# v5.X.Y: the installer does NOT copy measure.py into the plugin dir
# (version-drift risk). Instead it writes a one-line "measure-path" locator
# next to this bridge, naming the canonical measure.py in the checkout. We read
# it after the sibling check, before the hardcoded fallbacks.
_MEASURE_LOCATOR = _SCRIPTS_DIR / "measure-path"

# Fallback search paths if the primary location is missing (e.g. the bridge
# is bundled into the install tree but measure.py is in the repo checkout).
_FALLBACK_PATHS: list[Path] = [
    runtime_home() / "skills" / "token-optimizer" / "scripts" / "measure.py",
    Path.home() / ".hermes" / "plugins" / "token-optimizer" / "measure.py",
]


_SENTINEL = object()  # "not yet resolved" marker for the locate cache
_locate_measure_py_cache: Path | None | object = _SENTINEL

# v5.11.1: emit the "measure.py not found - rollups paused" warning at
# most once per process so a paused install doesn't spam the Hermes terminal.
_rollup_missing_warned = False


def _locate_measure_py() -> Path | None:
    """Return the path to measure.py, or None if not found.

    Result is cached ONLY on success.  A None (measure.py not present at
    probe time) is NOT cached so subsequent calls retry the filesystem stat —
    important during install when the file may not yet exist.
    """
    global _locate_measure_py_cache
    if isinstance(_locate_measure_py_cache, Path):
        # v5.11.1: verify the cached path still exists before returning it.
        # A measure.py that was moved/deleted after first resolution would
        # otherwise have us shell to a dead path forever; one cheap stat per
        # call re-resolves it instead.
        if _locate_measure_py_cache.is_file():
            return _locate_measure_py_cache
        _locate_measure_py_cache = _SENTINEL
    if _MEASURE_PY.is_file():
        _locate_measure_py_cache = _MEASURE_PY
        return _MEASURE_PY
    # Locator file written by hermes_install.py. Tolerate any read/parse
    # failure — a missing or garbage locator must never raise here.
    try:
        if _MEASURE_LOCATOR.is_file():
            located = Path(_MEASURE_LOCATOR.read_text(encoding="utf-8").strip())
            if located.is_file():
                _locate_measure_py_cache = located
                return located
    except (OSError, ValueError):
        pass
    for candidate in _FALLBACK_PATHS:
        if candidate.is_file():
            _locate_measure_py_cache = candidate
            return candidate
    logger.warning(
        "[hermes_hook_bridge] measure.py not found at %s or fallback paths. "
        "Rollup/summary/dashboard will be skipped.",
        _MEASURE_PY,
    )
    # Do NOT cache None — allow retry on next call.
    return None


# ---------------------------------------------------------------------------
# Active Hermes profile home
# ---------------------------------------------------------------------------
#
# One Hermes process can serve several profiles (gateway.multiplex_profiles,
# cron ticking every profile's jobs, the desktop app). Hermes binds the profile
# a hook runs for with a context-local override that
# hermes_constants.get_hermes_home() reads; os.environ["HERMES_HOME"] keeps
# naming the LAUNCH profile. Every child below therefore gets the active
# profile's home in HERMES_HOME, so it reads that profile's state.db and writes
# that profile's trends.db, checkpoints, archive and read cache. Outside Hermes
# (or on a Hermes without the override) this is the env var, as before.

_HERMES_ENV = {"TOKEN_OPTIMIZER_RUNTIME": "hermes", "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}


def active_hermes_home() -> str:
    """Home of the Hermes profile the current hook runs for ("" = default)."""
    try:
        from hermes_constants import get_hermes_home  # noqa: PLC0415

        home = get_hermes_home()
        if home:
            return str(Path(home).expanduser())
    except Exception:
        pass
    return os.environ.get("HERMES_HOME", "").strip()


def _child_env(**extra: str) -> dict:
    """Environment for a child engine process, pinned to the active profile."""
    env = {**os.environ, **_HERMES_ENV, **extra}
    home = active_hermes_home()
    if home:
        env["HERMES_HOME"] = home
    return env


# ---------------------------------------------------------------------------
# Internal subprocess helper
# ---------------------------------------------------------------------------

def _run_measure(args: list[str], *, capture_output: bool = True, timeout: int = 30) -> str:
    """Run `python3 measure.py <args>` and return stdout as a string.

    On any error returns an empty string without raising.
    """
    measure_py = _locate_measure_py()
    if measure_py is None:
        return ""
    cmd = [sys.executable, str(measure_py)] + args
    try:
        result = subprocess.run(
            cmd,
            capture_output=capture_output,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=_child_env(),
            creationflags=_NO_WINDOW,
        )
        if result.returncode != 0 and result.stderr:
            logger.debug(
                "[hermes_hook_bridge] measure.py %s exited %d: %s",
                args[0] if args else "",
                result.returncode,
                result.stderr[:200],
            )
        return (result.stdout or "").strip() if capture_output else ""
    except subprocess.TimeoutExpired:
        logger.debug("[hermes_hook_bridge] measure.py %s timed out", args[0] if args else "")
        return ""
    except Exception as exc:
        logger.debug("[hermes_hook_bridge] measure.py %s error: %s", args[0] if args else "", exc)
        return ""


# ---------------------------------------------------------------------------
# Public API (called by hermes/__init__.py hooks and command handlers)
# ---------------------------------------------------------------------------

def run_rollup(
    session_id: str = "", platform: str = "hermes", reason: str = "",
    context_tokens: int | None = None,
    skills: dict | None = None,
) -> None:
    """Write a session rollup to TO's trends.db.

    Detach once. The dashboard must wait for collection or its own database
    writes can cause the collector to defer the final skill counts.

    Never raises; errors are logged at DEBUG level only.
    """
    if not session_id:
        return
    measure_py = _locate_measure_py()
    if measure_py is None:
        # v5.11.1: a missing measure.py silently pauses rollups, which is
        # easy to miss. Surface it once to stderr with a remediation pointer.
        global _rollup_missing_warned
        if not _rollup_missing_warned:
            _rollup_missing_warned = True
            print(
                "[Token Optimizer] measure.py not found - rollups paused. "
                "Run hermes-doctor to diagnose.",
                file=sys.stderr,
            )
        return
    cmd = [sys.executable, str(Path(__file__).resolve()), "hermes-rollup",
           "--session", session_id]
    if platform:
        cmd += ["--platform", platform]
    if reason:
        cmd += ["--reason", reason]
    if context_tokens is not None and context_tokens > 0:
        cmd += ["--context-tokens", str(int(context_tokens))]
    if skills:
        try:
            cmd += ["--skills-json", json.dumps(skills, ensure_ascii=True)]
        except (TypeError, ValueError):
            pass
    try:
        _proc = spawn_detached(
            cmd,
            env=_child_env(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception as exc:
        logger.debug("[hermes_hook_bridge] run_rollup Popen error: %s", exc)
        return
    if _proc is None:
        logger.warning("[hermes_hook_bridge] run_rollup spawn_detached returned None")


def _finish_rollup(args: list[str]) -> None:
    """Run only in the detached worker. A busy database returns exit 0."""
    measure_py = _locate_measure_py()
    if measure_py is None:
        return
    deadline = time.monotonic() + 60
    for delay in (0, 0.1, 0.4):
        if delay:
            time.sleep(delay)
        remaining = int(deadline - time.monotonic())
        if remaining < 1:
            return
        output = _run_measure(args, timeout=remaining)
        if "History is busy. Collection deferred." not in output:
            break
    else:
        return
    try:
        spawn_detached(
            [sys.executable, str(measure_py), "dashboard", "--quiet"],
            env=_child_env(TOKEN_OPTIMIZER_INTERACTIVE="1"),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception as exc:
        logger.debug("[hermes_hook_bridge] run_rollup dashboard regen error: %s", exc)


def run_summary(session_id: str = "") -> str:
    """Return a text summary for the current or specified session.

    Shells to: python3 measure.py hermes-summary [--session <id>]

    Returns the summary string or an empty string on error.
    """
    args = ["hermes-summary"]
    if session_id:
        args += ["--session", session_id]
    return _run_measure(args, capture_output=True, timeout=15)


def run_dashboard(session_id: str = "", port: int = DASHBOARD_PORT) -> None:
    """Open / serve the Token Optimizer dashboard on the given port.

    Shells to: python3 measure.py dashboard [--port <port>]

    This is a long-running command; we launch it without capturing output and
    without waiting, so the CLI handler returns immediately.
    """
    measure_py = _locate_measure_py()
    if measure_py is None:
        print("[Token Optimizer] measure.py not found; cannot open dashboard.")
        return
    args = [sys.executable, str(measure_py), "dashboard", "--port", str(port)]
    if session_id:
        args += ["--session", session_id]
    try:
        _proc = spawn_detached(
            args,
            env=_child_env(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception as exc:
        logger.debug("[hermes_hook_bridge] dashboard launch error: %s", exc)
        print(f"[Token Optimizer] Could not open dashboard: {exc}")
        return
    if _proc is None:
        logger.warning("[hermes_hook_bridge] run_dashboard spawn_detached returned None")
        print("[Token Optimizer] Could not open dashboard: spawn failed")


# ---------------------------------------------------------------------------
# Per-tool engines and session continuity (parity with Claude Code / Codex)
# ---------------------------------------------------------------------------
#
# The plugin runs in the Hermes process. Every engine call below runs in a
# short child process (the same scripts Claude Code's hooks run), so a slow or
# broken engine can never stall or crash Hermes. All helpers fail open: they
# return None / "" on any problem and the caller keeps the original output.

def scripts_dir() -> Path | None:
    """Directory holding measure.py and the engine scripts, or None."""
    measure_py = _locate_measure_py()
    return measure_py.parent if measure_py is not None else None


def _run_json(cmd: list[str], payload: dict, timeout: float) -> str:
    """Run ``cmd`` with ``payload`` as JSON on stdin; return stdout ("" on failure)."""
    try:
        data = json.dumps(payload, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return ""
    try:
        result = subprocess.run(
            cmd,
            input=data,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=max(0.1, float(timeout)),
            env=_child_env(),
            creationflags=_NO_WINDOW,
        )
    except subprocess.TimeoutExpired:
        logger.debug("[hermes_hook_bridge] %s timed out", cmd[1:3])
        return ""
    except Exception as exc:
        logger.debug("[hermes_hook_bridge] %s error: %s", cmd[1:3], exc)
        return ""
    return result.stdout or ""


def _last_json_object(text: str) -> dict | None:
    for line in reversed((text or "").strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict):
                return obj
    return None


def run_tool_hooks(event: str, payload: dict, timeout: float = 8.0) -> dict | None:
    """Run ``hermes_tool_hooks.py <event>`` on a Claude-Code-shaped payload.

    Returns the normalized result dict, or None when nothing applies or on any
    failure (missing script, timeout, bad output).
    """
    sdir = scripts_dir()
    if sdir is None:
        return None
    script = sdir / "hermes_tool_hooks.py"
    if not script.is_file():
        return None
    out = _run_json([sys.executable, str(script), event], payload, timeout)
    return _last_json_object(out)


def redaction_patterns(timeout: float = 10.0) -> list[str]:
    """Credential regexes for Hermes's redactor, loaded under the Hermes runtime."""
    res = run_tool_hooks("redaction-patterns", {}, timeout=timeout)
    pats = res.get("patterns") if isinstance(res, dict) else None
    return [p for p in (pats or []) if isinstance(p, str)]


def run_measure_context(args: list[str], payload: dict, timeout: float = 10.0) -> str:
    """Run a measure.py hook subcommand and return its additionalContext text.

    Used for ``compact-restore`` and ``prompt-continuity``, which read a hook
    payload on stdin and answer with a hookSpecificOutput envelope.
    """
    measure_py = _locate_measure_py()
    if measure_py is None:
        return ""
    out = _run_json([sys.executable, str(measure_py), *args], payload, timeout)
    obj = _last_json_object(out)
    if not obj:
        return ""
    hso = obj.get("hookSpecificOutput")
    ctx = hso.get("additionalContext") if isinstance(hso, dict) else None
    return ctx.strip() if isinstance(ctx, str) else ""


def run_turn_context(payload: dict, timeout: float = 10.0) -> dict | None:
    """Run ``measure.py hermes-turn-context``: continuity pointer, prior-session
    hint and lean-output nudge for one Hermes turn, in one child process."""
    measure_py = _locate_measure_py()
    if measure_py is None:
        return None
    out = _run_json([sys.executable, str(measure_py), "hermes-turn-context"], payload, timeout)
    obj = _last_json_object(out)
    return obj if isinstance(obj, dict) else None


def spawn_checkpoint(
    session_id: str, trigger: str, *, fill_pct: float | None = None, cwd: str | None = None,
) -> bool:
    """Write a checkpoint for a Hermes session in the background.

    Fire-and-forget ``measure.py hermes-checkpoint``; returns True when the
    child was started. Never blocks the Hermes turn.
    """
    if not session_id or not trigger:
        return False
    measure_py = _locate_measure_py()
    if measure_py is None:
        return False
    cmd = [sys.executable, str(measure_py), "hermes-checkpoint", "--quiet",
           "--session", str(session_id), "--trigger", str(trigger)]
    if fill_pct is not None:
        cmd += ["--fill-pct", f"{float(fill_pct):.1f}"]
    if cwd:
        cmd += ["--cwd", str(cwd)]
    try:
        proc = spawn_detached(
            cmd,
            env=_child_env(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception as exc:
        logger.debug("[hermes_hook_bridge] spawn_checkpoint error: %s", exc)
        return False
    return proc is not None


def run_command_text(args: list[str], timeout: int = 20) -> str:
    """Run a read-only measure.py command for the slash command; return stdout."""
    return _run_measure(list(args), capture_output=True, timeout=timeout)


def to_claude_payload(
    tool_name: str,
    args: Any,
    *,
    session_id: str,
    tool_call_id: str = "",
    result: Any = None,
    cwd: str = "",
) -> list[dict]:
    """Translate a Hermes tool call into Claude-Code-shaped hook payloads.

    One Hermes call can map to several (a multi-file patch), so a list is
    returned. Tool output, when given, goes in ``tool_response``.
    """
    if tool_name.startswith("mcp__"):
        from adapter_mcp import immutable
        if not immutable(tool_name):
            return []
    try:
        from hermes_session import hermes_tool_to_claude
    except Exception:
        return []
    out = []
    for cc_name, cc_input in hermes_tool_to_claude(tool_name, args):
        payload: dict = {
            "hook_event_name": "PostToolUse" if result is not None else "PreToolUse",
            "tool_name": cc_name,
            "session_id": session_id,
            "tool_use_id": tool_call_id,
        }
        # The transcript mapper defaults missing arguments to {}. Only a
        # supplied dict can establish that two MCP calls had the same input.
        if not cc_name.startswith("mcp__") or isinstance(args, dict):
            payload["tool_input"] = cc_input
        if cwd:
            payload["cwd"] = cwd
        if result is not None:
            payload["tool_response"] = result
        out.append(payload)
    return out


# ---------------------------------------------------------------------------
# Hook delivery evidence
# ---------------------------------------------------------------------------
# register() succeeding says nothing about whether the host later calls the
# callbacks. Each registered hook is wrapped so the process counts its own calls
# and leaves a small heartbeat in Token Optimizer's folder of the active Hermes home;
# hermes_doctor reads both and drives one real invoke_hook call through the host.
# DELIVERY_PROBE_TOOL is the doctor's synthetic tool name: counted in-process,
# never written to the file. The heartbeat holds no path or user name: only a
# short hash of the Hermes home key, the Python version and per-hook counts.

DELIVERY_PROBE_TOOL = "token_optimizer_doctor_probe"
DELIVERY_FILE = "token-optimizer/hook-delivery.json"  # relative to the Hermes home
LEGACY_DELIVERY_FILE = ".token-optimizer-hook-delivery.json"  # PR #374 drafts wrote this; cleanup only
_DELIVERY_WRITE_GAP = 15.0
# Real calls, per canonical Hermes home key: one host process can serve several
# profiles, and a call under one home is no evidence for another. Throttled per
# home too. Synthetic doctor-probe calls go to _DELIVERY_PROBES only.
_DELIVERY: dict[str, dict[str, dict[str, Any]]] = {}
_DELIVERY_PROBES: dict[str, dict[str, Any]] = {}
_DELIVERY_LAST_WRITE: dict[str, float] = {}
_DELIVERY_LOCK = threading.Lock()


_HOME_HASHES: dict[str, str] = {}
_HOME_KEYS: dict[str, str] = {}
_TMP_SEQ = iter(range(1 << 62))
_REPARSE_POINT = 0x400  # FILE_ATTRIBUTE_REPARSE_POINT: junctions and other Windows links
_DIR_FD_OK = (hasattr(os, "O_DIRECTORY") and hasattr(os, "O_NOFOLLOW")
              and {os.open, os.rename, os.unlink} <= os.supports_dir_fd)  # replace and stat share it


def home_hash(key: Any) -> str:
    """Short, stable hash of a Hermes home key: comparable, not reversible to a path."""
    key = str(key)
    found = _HOME_HASHES.get(key)
    if found is None:
        import hashlib  # noqa: PLC0415

        found = _HOME_HASHES[key] = hashlib.sha256(key.encode("utf-8", "surrogatepass")).hexdigest()[:12]
    return found


def home_hash_forms(home: Path) -> set[str]:
    """Every home hash a delivery record for this home may carry. The host's
    hermes_home_key is os.path.normcase(resolve(home)), lowercased on Windows, and
    falls back to the raw path when hermes_constants is not importable; a doctor
    process cannot import it either, so each spelling counts raw and normcased."""
    forms = [home, home.expanduser()]
    try:
        forms.append(home.resolve())
    except OSError:
        pass
    keys = {str(p) for p in forms} | {os.path.normcase(str(p)) for p in forms}
    return {home_hash(k) for k in keys}


def _is_link(st: os.stat_result) -> bool:
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & _REPARSE_POINT)


def open_delivery_dir(home: Path, create: bool = False) -> int | None:
    """A handle on Token Optimizer's folder in this Hermes home, for writes and cleanup
    that cannot be redirected: None when it is absent (and create is False), a symlink,
    a Windows junction or other reparse point, or not a folder. On POSIX an fd opened
    O_NOFOLLOW and matched to the lstat; -1 where dir_fd is unsupported (Windows), so
    the caller uses paths inside the verified folder."""
    folder = home / Path(DELIVERY_FILE).parent
    try:
        st = os.lstat(folder)
    except FileNotFoundError:
        if not create:
            return None
        try:
            os.mkdir(folder, 0o700)
        except FileExistsError:  # another hook or process made it first
            pass
        st = os.lstat(folder)
    if _is_link(st) or not stat.S_ISDIR(st.st_mode):
        return None
    if not _DIR_FD_OK:
        return -1
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    held = os.fstat(fd)
    if (held.st_dev, held.st_ino) != (st.st_dev, st.st_ino):  # swapped after the lstat
        os.close(fd)
        return None
    return fd


def _in_dir(fd: int, home: Path, name: str) -> tuple[str, dict]:
    """(path argument, dir_fd keyword) for a name inside the folder open_delivery_dir checked."""
    if fd >= 0:
        return name, {"dir_fd": fd}
    return str(home / Path(DELIVERY_FILE).parent / name), {}


def _write_delivery(home: Path, payload: dict) -> None:
    """Atomic, private write: a temp name unique per process, thread and call, created
    O_EXCL with mode 0600 (never follows a planted file), all relative to a verified
    handle on the folder, never through a symlinked or junctioned folder."""
    fd = open_delivery_dir(home, create=True)
    if fd is None:
        return
    try:
        tmp, kw = _in_dir(fd, home, ".hook-delivery-{}-{}-{}.tmp".format(
            os.getpid(), threading.get_ident(), next(_TMP_SEQ)))
        target, _ = _in_dir(fd, home, Path(DELIVERY_FILE).name)
        out = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600, **kw)
        try:
            try:
                os.write(out, json.dumps(payload).encode("utf-8"))
            finally:
                os.close(out)
            # A symlinked target is safe: replace swaps the link itself, never its target.
            if kw:
                os.replace(tmp, target, src_dir_fd=fd, dst_dir_fd=fd)
            else:
                os.replace(tmp, target)
        finally:
            try:
                os.unlink(tmp, **kw)
            except OSError:
                pass
    finally:
        if fd >= 0:
            os.close(fd)


def clear_delivery_file(home: Path) -> bool:
    """Remove this home's heartbeat through a verified folder handle. Never follows a
    linked folder into another profile. True when a file was removed."""
    fd = open_delivery_dir(home)
    if fd is None:
        return False
    try:
        name, kw = _in_dir(fd, home, Path(DELIVERY_FILE).name)
        try:
            mode = os.stat(name, follow_symlinks=False, **kw).st_mode
        except FileNotFoundError:
            return False
        if stat.S_ISDIR(mode):
            return False
        os.unlink(name, **kw)
        return True
    finally:
        if fd >= 0:
            os.close(fd)


def _home_key(home: Path) -> str:
    raw = str(home)
    key = _HOME_KEYS.get(raw)
    if key is None:
        try:
            from hermes_constants import hermes_home_key  # noqa: PLC0415

            key = str(hermes_home_key(home))
        except Exception:
            key = raw
        _HOME_KEYS[raw] = key
    return key


def delivery_counts(home: Any = None) -> dict[str, dict[str, Any]]:
    """In-process real-call counters for one Hermes home (the active one by default)."""
    raw = home if home is not None else active_hermes_home()
    return _DELIVERY.get(_home_key(Path(raw)), {}) if raw else {}


def _note_delivery(hook: str, tool_name: Any = "") -> None:
    """Count one host call of a hook and refresh the heartbeat. Never raises."""
    try:
        now = time.time()
        if tool_name == DELIVERY_PROBE_TOOL:  # the doctor's synthetic call: never a real call
            with _DELIVERY_LOCK:
                entry = _DELIVERY_PROBES.setdefault(hook, {"calls": 0, "last": 0.0})
                entry["calls"] += 1
                entry["last"] = now
            return
        raw = active_hermes_home()
        home = Path(raw) if raw else None
        if home is None or not home.is_dir():
            return
        key = _home_key(home)
        with _DELIVERY_LOCK:
            counters = _DELIVERY.setdefault(key, {})
            entry = counters.setdefault(hook, {"calls": 0, "last": 0.0})
            entry["calls"] += 1
            entry["last"] = now
            if now - _DELIVERY_LAST_WRITE.get(key, 0.0) < _DELIVERY_WRITE_GAP and entry["calls"] != 1:
                return
            _DELIVERY_LAST_WRITE[key] = now
            snapshot = {name: dict(value) for name, value in counters.items()}
        _write_delivery(home, {"python": sys.version.split()[0], "home_hash": home_hash(key),
                               "hooks": snapshot})
    except Exception as exc:
        logger.debug("[token-optimizer] delivery note failed: %s", exc)


# These only drop what is held for a session, so they run after an opt-out too (uncounted).
_DROP_ONLY_HOOKS = frozenset({"on_session_reset", "on_session_delete"})


def _opted_out() -> bool:
    """True when `consent --reset` was run for the profile this hook runs for."""
    try:
        from plugin_env import runtime_opted_out  # noqa: PLC0415

        raw = active_hermes_home()
        own = raw and raw != os.environ.get("HERMES_HOME", "").strip()
        return runtime_opted_out("hermes", Path(raw) if own else None)
    except Exception:
        return False


def counted_hook(name: str, callback: Any) -> Any:
    """Wrap a hook callback so every host call is counted, and skipped after an
    opt-out. Keeps its signature, and stays a coroutine function when the callback is one."""
    import inspect  # noqa: PLC0415

    if inspect.iscoroutinefunction(callback):
        @functools.wraps(callback)
        async def _counted_async(*args: Any, **kwargs: Any) -> Any:
            off = _opted_out()
            if not off or kwargs.get("tool_name") == DELIVERY_PROBE_TOOL:
                _note_delivery(name, kwargs.get("tool_name"))
            return None if off and name not in _DROP_ONLY_HOOKS else await callback(*args, **kwargs)

        return _counted_async

    @functools.wraps(callback)
    def _counted(*args: Any, **kwargs: Any) -> Any:
        off = _opted_out()
        if not off or kwargs.get("tool_name") == DELIVERY_PROBE_TOOL:
            _note_delivery(name, kwargs.get("tool_name"))
        return None if off and name not in _DROP_ONLY_HOOKS else callback(*args, **kwargs)

    return _counted


if __name__ == "__main__":
    if sys.argv[1:2] == ["hermes-rollup"]:
        _finish_rollup(sys.argv[1:])
        sys.exit(0)
    try:
        from utf8_io import enforce_utf8_io
        enforce_utf8_io()
    except Exception:
        pass
    # Quick smoke test: locate measure.py and print status.
    p = _locate_measure_py()
    if p:
        print(f"[OK] measure.py found at {p}")
    else:
        print("[WARN] measure.py not found")
        sys.exit(1)
