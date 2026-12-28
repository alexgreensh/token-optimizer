#!/usr/bin/env python3
"""Token Optimizer — Google Antigravity hook bridge.

One fast, fail-open entry point for the four wired Antigravity lifecycle
events, registered via ``~/.gemini/config/plugins/token-optimizer/hooks.json``:

  session-start   -> continuity restore
  pre-invocation  -> context nudge
  pre-tool-use    -> bash output compression (run_command only)
  stop            -> detached rollup + dashboard regeneration

Design contract (R15): every handler exits 0 and emits EITHER one JSON object
or nothing, on any error, malformed stdin, oversize stdin (over 4 MB), or a
missing dependency. Consent-gated (R20): without the install record in
``~/.gemini/token-optimizer/config.json`` every handler no-ops to ``{}``.

Hot-path imports stay stdlib + the copied payload modules (runtime_env,
bash_hook, spawn_utils). ``measure.py`` is never imported here — the Stop hook
locates it through the ``measure-path`` locator written by the installer (KTD5,
the Hermes installer precedent).
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path, PurePath

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

if getattr(sys.flags, "utf8_mode", 0) and __name__ == "__main__":
    def enforce_utf8_io() -> None:
        pass
else:
    try:
        from utf8_io import enforce_utf8_io  # noqa: PLC0415
    except Exception:  # pragma: no cover

        def enforce_utf8_io() -> None:
            pass


_HEX_DASH = frozenset("0123456789abcdef-")


def _is_valid_conversation_id(value: str) -> bool:
    return bool(value) and len(value) <= 64 and all(ch in _HEX_DASH for ch in value)

_STDIN_MAX_BYTES = 4 * 1024 * 1024  # 4 MB (R15)
_RESTORE_MAX_BYTES = 16 * 1024  # 16 KB (R11)
_FIELD_MAX_CHARS = 200  # R22 per-field cap
_NUDGE_STATE_TTL_SECONDS = 7 * 86400
_ROLLUP_LEASE_SECONDS = 30
_SESSION_START_HOOK_CONFIG_KEY = "antigravity_session_start_hook_installed"

_SURFACES = ("antigravity-cli", "antigravity", "antigravity-ide")

_SCRIPT_DIR = Path(__file__).resolve().parent
_MEASURE_LOCATOR = _SCRIPT_DIR / "measure-path"


_IS_MAIN = __name__ == "__main__"


def _antigravity_home_fast() -> Path:
    if _IS_MAIN:
        raw = os.environ.get("TOKEN_OPTIMIZER_ANTIGRAVITY_HOME", "").strip()
        if not raw:
            fallback = Path(os.environ.get("HOME") or os.path.expanduser("~")) / ".gemini"
            if not fallback.is_symlink():
                return fallback
    from runtime_env import antigravity_home
    return antigravity_home()


def _to_dir(home: Path) -> Path:
    return home / "token-optimizer"


def _consent_ok(home: Path) -> bool:
    """True when the installer recorded data consent and no `consent --reset` ended it."""
    config_path = _to_dir(home) / "config.json"
    try:
        if not config_path.is_file():
            return False
        cfg = json.loads(config_path.read_text(encoding="utf-8"))
        return bool(isinstance(cfg, dict) and cfg.get("antigravity_consent")
                    and cfg.get("enterprise_consent_shown") is not False)
    except (OSError, json.JSONDecodeError, ValueError):
        return False


def _clean_field(value, max_chars: int = _FIELD_MAX_CHARS) -> str:
    """Printable-only, single-line, length-capped text (R22)."""
    text = str(value or "")
    text = "".join(ch if ch == " " or ch.isprintable() else " " for ch in text)
    return " ".join(text.split())[:max_chars]


def _read_payload() -> dict | None:
    """Read the hook JSON payload from stdin with a 4 MB cap."""
    try:
        data = sys.stdin.buffer.read(_STDIN_MAX_BYTES + 1)
    except (OSError, AttributeError):
        return None
    if not data:
        return {}
    if len(data) > _STDIN_MAX_BYTES:
        return None
    try:
        obj = json.loads(data.decode("utf-8", errors="replace"))
    except (json.JSONDecodeError, ValueError):
        return None
    return obj if isinstance(obj, dict) else None


# agy requires a PreToolUse reply to carry "decision" and treats a reply
# without one as deny, which blocked every run_command. "ask" defers to the
# user's own permission mode, so a no-op stays a no-op.
_PRE_TOOL_PASS = {"decision": "ask"}


def _pre_tool_reply(out) -> dict:
    if isinstance(out, dict) and out.get("decision"):
        return out
    return dict(_PRE_TOOL_PASS)


def _emit(obj: dict) -> None:
    """Write exactly one JSON object to stdout."""
    try:
        sys.stdout.write(json.dumps(obj))
        sys.stdout.flush()
    except (OSError, ValueError):
        pass


# ---------------------------------------------------------------------------
# SessionStart and PreInvocation
# ---------------------------------------------------------------------------


# What the restore may put in front of the model (to86-p366c). The file holds
# a conversation title, a folder path and a model name; all are free text a
# hostile title, repo or file can control, and injectSteps.systemMessage
# reaches the model at system level. So NO string read from the file is ever
# emitted, the model name included. The only restore text is one fixed
# sentence, sent only when the previous session in this folder ended without
# a clean shutdown; a clean previous session injects nothing. The working dir
# is read only to gate the restore to the same folder.
_WORKING_DIR_PREFIX = "- Working dir:"  # older files; read during the transition
_WORKSPACE_ID_PREFIX = "- Workspace id:"
_INCOMPLETE_LINE = "- NOTE: that session ended without a clean shutdown (crash/kill)."
_RESTORE_INCOMPLETE_TEXT = (
    "[Token Optimizer] The previous session in this folder ended without a "
    "clean shutdown; its work may be unfinished."
)


def _read_restore_text(home: Path) -> str | None:
    restore_path = _to_dir(home) / "restore-context.md"
    try:
        if (
            not restore_path.is_file()
            or restore_path.stat().st_size > _RESTORE_MAX_BYTES
        ):
            return None
        content = restore_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return content or None


def workspace_id(raw_path) -> str | None:
    """A one-way id of a normalized workspace, enough to test it for equality.

    The restore file stores this instead of the path, so a credential in a
    folder name is never copied to disk; None when the path cannot be pinned.
    """
    norm = _norm_workspace_path(raw_path) if isinstance(raw_path, str) else None
    return None if norm is None else _workspace_digest(norm)


def _workspace_digest(norm: PurePath) -> str:
    import hashlib  # noqa: PLC0415

    return hashlib.sha256(("antigravity-workspace\0" + str(norm)).encode("utf-8", "surrogatepass")).hexdigest()


def _parse_restore(content: str) -> dict:
    """Parse the restore file as untrusted input into typed fields.

    Known lines only; every other line (header, the older ``- Topic:`` and
    ``- Model:``, anything an attacker appended) is ignored. ``workspace_id``
    (or the older ``working_dir``) gates the restore and is never emitted.
    ``incomplete`` is True only for the exact NOTE line the writer produces.
    """
    rec: dict = {"working_dir": None, "workspace_id": None, "incomplete": False}
    for line in str(content or "").splitlines():
        if rec["workspace_id"] is None and line.startswith(_WORKSPACE_ID_PREFIX):
            ident = line[len(_WORKSPACE_ID_PREFIX):].strip().lower()
            if len(ident) == 64 and all(ch in "0123456789abcdef" for ch in ident):
                rec["workspace_id"] = ident
            continue
        if rec["working_dir"] is None and line.startswith(_WORKING_DIR_PREFIX):
            wd = _clean_field(line[len(_WORKING_DIR_PREFIX):])
            rec["working_dir"] = wd or None
            continue
        if line.rstrip("\r") == _INCOMPLETE_LINE:
            rec["incomplete"] = True
    return rec


def _restore_reply(home: Path, payload: dict) -> dict:
    """The restore injection for this payload, or ``{}`` (fail closed).

    Injects the one fixed sentence only when the previous session ended
    without a clean shutdown AND the workspace matches; otherwise nothing.
    """
    content = _read_restore_text(home)
    if not content:
        return {}
    rec = _parse_restore(content)
    if rec.get("incomplete") is not True:
        return {}
    if rec.get("workspace_id"):
        if not _workspace_id_matches(rec["workspace_id"], payload):
            return {}
    elif not _workspace_matches(rec.get("working_dir"), payload):
        return {}
    return _inject_system_message(_RESTORE_INCOMPLETE_TEXT)


def _inject_system_message(message: str) -> dict:
    return {
        "injectSteps": [
            {"systemMessage": {"systemMessage": message}},
        ]
    }


def _norm_workspace_path(raw_path: str) -> Path | None:
    """Normalize a workspace path or ``file:`` URI for comparison.

    Returns None (no match possible, fail closed) for anything that cannot be
    pinned to an absolute local path: relative paths, non-local ``file://host``
    URIs, or unparseable text. ``~`` and a literal ``$HOME``/``${HOME}`` prefix
    expand to the real home, and doubled slashes collapse, so ``$HOME//proj``,
    ``~//proj`` and ``/home/u/proj`` compare equal.
    """
    text = str(raw_path or "").strip()
    if not text:
        return None
    if text[:5].lower() == "file:":
        try:
            from urllib.parse import unquote, urlsplit
            parts = urlsplit(text)
        except ValueError:
            return None
        if parts.netloc and parts.netloc.lower() != "localhost":
            return None
        text = unquote(parts.path)
    else:
        for prefix in ("${HOME}", "$HOME"):
            if text == prefix or text.startswith(prefix + "/") or text.startswith(prefix + "\\"):
                text = "~" + text[len(prefix):]
                break
        if text == "~" or text.startswith("~/") or text.startswith("~\\"):
            text = os.path.expanduser(text)
            if text.startswith("~"):
                return None
    if os.name == "nt" and len(text) >= 3 and text[0] in ("/", "\\") and text[2] == ":":
        text = text[1:]
    if not text or not os.path.isabs(text):
        return None
    try:
        resolved = Path(text).resolve(strict=False)
        return Path(os.path.normcase(str(resolved)))
    except (OSError, RuntimeError, ValueError):
        return Path(os.path.normcase(os.path.normpath(text)))


def _broad_dirs() -> set[Path]:
    """Directories too broad to act as an ancestor match (root, home)."""
    out: set[Path] = set()
    for raw in ("/", os.path.expanduser("~")):
        norm = _norm_workspace_path(raw)
        if norm is not None:
            out.add(norm)
    return out


def _is_broad_dir(path: PurePath, broad: set) -> bool:
    """A filesystem root (posix ``/``, a Windows drive, a UNC share root:
    any path that is its own parent) or a listed broad dir such as $HOME."""
    return path == path.parent or path in broad


def _restore_matches_workspace(message: str, payload: dict) -> bool:
    """Fail closed: only inject restore context when the workspace matches.

    A match is the same directory, or the current workspace sitting inside
    the restored one (the agent was opened in a subfolder of the previous
    project). The reverse is NOT a match: a session opened in ``$HOME`` or
    ``/`` must not receive the continuity of every project beneath it, and a
    restore recorded at ``$HOME`` or a filesystem root only matches exactly.
    """
    return _workspace_matches(_parse_restore(message).get("working_dir"), payload)


def _workspace_matches(raw_wd, payload: dict) -> bool:
    restore_wd = _norm_workspace_path(raw_wd) if isinstance(raw_wd, str) else None
    if restore_wd is None:
        return False

    candidates = _payload_workspaces(payload)
    if not candidates:
        return False

    restore_is_broad = _is_broad_dir(restore_wd, _broad_dirs())
    for cand in candidates:
        if restore_wd == cand:
            return True
        if restore_is_broad:
            continue
        try:
            if cand.is_relative_to(restore_wd):
                return True
        except ValueError:
            continue
    return False


def _payload_workspaces(payload: dict) -> list[Path]:
    """The normalized folders a hook payload names (cwd, workspacePaths)."""
    candidates: list[Path] = []
    if isinstance(payload, dict):
        cwd = payload.get("cwd")
        if isinstance(cwd, str) and cwd.strip():
            norm = _norm_workspace_path(cwd)
            if norm is not None:
                candidates.append(norm)
        ws_paths = payload.get("workspacePaths")
        if isinstance(ws_paths, list):
            for entry in ws_paths:
                if isinstance(entry, str) and entry.strip():
                    norm = _norm_workspace_path(entry)
                    if norm is not None:
                        candidates.append(norm)
    return candidates


def _workspace_id_matches(ident: str, payload: dict) -> bool:
    """_workspace_matches for a stored id: the same folder, or one inside it.

    Each candidate and its ancestors are hashed the same way; an ancestor
    that is a broad dir (root, home) matches only exactly, as with a path.
    """
    broad = _broad_dirs()
    for cand in _payload_workspaces(payload):
        for index, path in enumerate([cand, *cand.parents]):
            if index and _is_broad_dir(path, broad):
                continue
            if _workspace_digest(path) == ident:
                return True
    return False


def handle_session_start(payload: dict) -> dict:
    try:
        home = _antigravity_home_fast()
    except Exception:
        return {}
    return _restore_reply(home, payload)


def _session_start_hook_installed(home: Path) -> bool:
    config_path = _to_dir(home) / "config.json"
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return False
    return bool(
        isinstance(config, dict)
        and config.get(_SESSION_START_HOOK_CONFIG_KEY)
    )


def _surface_dir_for_transcript(home: Path, transcript_path) -> Path | None:
    """Resolve the surface directory containing Antigravity's nested transcript."""
    try:
        transcript = Path(str(transcript_path))
        if not transcript.is_absolute():
            return None
        root = home.resolve(strict=False)
        transcript = transcript.resolve(strict=False)
        for surface in _SURFACES:
            surf = root / surface
            if not surf.is_dir() or surf.is_symlink():
                continue
            resolved_surface = surf.resolve(strict=False)
            try:
                resolved_surface.relative_to(root)
                transcript.relative_to(resolved_surface)
            except ValueError:
                continue
            return surf
    except (OSError, RuntimeError, ValueError):
        return None
    return None


def _live_fill(surface_dir: Path, conversation_id: str) -> float | None:
    try:
        from antigravity_state import read_live_conversation
    except Exception:
        return None
    db = surface_dir / "conversations" / f"{conversation_id}.db"
    session = read_live_conversation(db)
    if session is None:
        return None
    return session.get("last_fill")


def _current_fill_from_payload(home: Path, payload: dict) -> float | None:
    conversation_id = str(payload.get("conversationId") or "")
    if not _is_valid_conversation_id(conversation_id):
        return None
    surface_dir = _surface_dir_for_transcript(home, payload.get("transcriptPath") or "")
    if surface_dir is None:
        return None
    return _live_fill(surface_dir, conversation_id)


def _nudge_state_path(home: Path, conversation_id: str) -> Path:
    return _to_dir(home) / "nudge-state" / f"{conversation_id}.json"


def _nudge_already_sent(home: Path, conversation_id: str, threshold: str) -> bool:
    path = _nudge_state_path(home, conversation_id)
    try:
        if not path.is_file():
            return False
        state = json.loads(path.read_text(encoding="utf-8"))
        return bool(isinstance(state, dict) and state.get(threshold))
    except (OSError, json.JSONDecodeError, ValueError):
        return False


_WIN_THREAD_LOCK = None


def _acquire_file_lock(lock_path: Path):
    """Acquire an exclusive lock on lock_path. Returns (fd, thread_lock) or None on OSError."""
    global _WIN_THREAD_LOCK
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    except OSError:
        return None
    try:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_EX)
        return (fd, None)
    except ImportError:
        if _WIN_THREAD_LOCK is None:
            import threading
            _WIN_THREAD_LOCK = threading.Lock()
        _WIN_THREAD_LOCK.acquire()
        return (fd, _WIN_THREAD_LOCK)
    except OSError:
        try:
            os.close(fd)
        except OSError:
            pass
        return None


def _release_file_lock(handle) -> None:
    if handle is None:
        return
    fd, tlock = handle
    if tlock is not None:
        try:
            tlock.release()
        except RuntimeError:
            pass
    else:
        try:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_UN)
        except Exception:
            pass
    try:
        os.close(fd)
    except OSError:
        pass


def _atomic_write_nudge_json(path: Path, state: dict) -> None:
    tmp = str(path.parent / f".nudge.{os.getpid()}.{os.urandom(6).hex()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(json.dumps(state).encode("utf-8"))
        os.replace(tmp, str(path))
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _claim_nudge(home: Path, conversation_id: str, threshold: str) -> bool:
    """Atomically check-and-record a nudge threshold under flock.

    Returns True iff this caller claimed the threshold and persisted it.
    Returns False if already sent or if persistence failed (fail-closed so a
    read-only directory never triggers a repeating nudge on every prompt).
    """
    _sweep_nudge_state(home)
    path = _nudge_state_path(home, conversation_id)
    handle = _acquire_file_lock(path.parent / f".{path.name}.lock")
    if handle is None:
        return False
    try:
        state: dict = {}
        try:
            if path.is_file():
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    state = loaded
        except (OSError, json.JSONDecodeError, ValueError):
            state = {}
        if state.get(threshold):
            return False
        state[threshold] = True
        try:
            _atomic_write_nudge_json(path, state)
        except OSError:
            return False
        return True
    finally:
        _release_file_lock(handle)


def _record_nudge(home: Path, conversation_id: str, threshold: str) -> bool:
    return _claim_nudge(home, conversation_id, threshold)


def _sweep_nudge_state(home: Path) -> None:
    ndir = _to_dir(home) / "nudge-state"
    try:
        if not ndir.is_dir():
            return
        cutoff = time.time() - _NUDGE_STATE_TTL_SECONDS
        for p in ndir.glob("*.json"):
            try:
                if p.stat().st_mtime < cutoff:
                    p.unlink()
            except OSError:
                continue
    except OSError:
        pass


def _invocation_num(payload: dict) -> int | None:
    """invocationNum as an int; 0 is a real value, not "missing"."""
    raw = payload.get("invocationNum") if isinstance(payload, dict) else None
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str) and raw.strip().isdigit():
        return int(raw.strip())
    return None


def _fallback_restore(home: Path, payload: dict, invocation_num: int) -> dict:
    conversation_id = str(payload.get("conversationId") or "")
    has_id = _is_valid_conversation_id(conversation_id)
    if has_id and _nudge_already_sent(home, conversation_id, "restore"):
        return {}
    reply = _restore_reply(home, payload)
    if not reply:
        return {}
    if has_id:
        if not _claim_nudge(home, conversation_id, "restore"):
            return {}  # already sent or cannot record: do not risk a repeat injection
    return reply


def handle_pre_invocation(payload: dict) -> dict:
    try:
        home = _antigravity_home_fast()
    except Exception:
        return {}

    invocation_num = _invocation_num(payload)
    if invocation_num in (0, 1) and not _session_start_hook_installed(home):
        restored = _fallback_restore(home, payload, invocation_num)
        if restored:
            return restored

    fill = _current_fill_from_payload(home, payload)
    try:
        if fill is None or not (0.0 <= fill <= 1.0):
            return {}
    except (TypeError, ValueError):
        return {}

    conversation_id = str(payload.get("conversationId") or "")

    if fill >= 0.85:
        if not _claim_nudge(home, conversation_id, "85"):
            return {}
        return _inject_system_message(
            "[Token Optimizer] Context is above 85% full. Prefer small, focused "
            "changes; start a fresh conversation soon to avoid truncation."
        )
    if fill >= 0.70:
        if not _claim_nudge(home, conversation_id, "70"):
            return {}
        return _inject_system_message(
            "[Token Optimizer] Context is above 70% full. Keep prompts tight."
        )
    return {}


# ---------------------------------------------------------------------------
# PreToolUse
# ---------------------------------------------------------------------------


def handle_pre_tool_use(payload: dict) -> dict:
    if os.name == "nt":
        return {}
    if os.environ.get("TOKEN_OPTIMIZER_BASH_COMPRESS", "").strip() == "0":
        return {}

    tool_call = payload.get("toolCall")
    if not isinstance(tool_call, dict):
        return {}
    if tool_call.get("name") != "run_command":
        return {}
    args = tool_call.get("args")
    if not isinstance(args, dict):
        return {}
    command = args.get("CommandLine")
    if not isinstance(command, str) or not command:
        return {}

    try:
        import bash_hook as _bash_hook
    except Exception:
        return {}

    if len(command) > 16000 or _bash_hook._has_dangerous_chars(command):
        return {}
    if not _bash_hook._is_whitelisted(command):
        return {}

    from adapter_bash_compress import build_command
    rewritten = build_command("antigravity", command, payload.get("sessionId"))
    if not rewritten:
        return {}
    # decision "ask" defers to the user's permission mode + "always allow" cache
    # (R13); we never emit allow/permissionOverrides or forward model fields.
    return {"decision": "ask", "overwrite": {"CommandLine": rewritten}}


# ---------------------------------------------------------------------------
# Stop
# ---------------------------------------------------------------------------


def _locate_measure_py() -> Path | None:
    if _MEASURE_LOCATOR.is_file():
        try:
            located = Path(_MEASURE_LOCATOR.read_text(encoding="utf-8").strip())
            if located.is_file():
                return located
        except (OSError, ValueError):
            pass
    sibling = _SCRIPT_DIR / "measure.py"
    if sibling.is_file():
        return sibling
    return None


def _rollup_lease_is_fresh(home: Path) -> bool:
    lease = _to_dir(home) / "rollup.lease"
    try:
        if not lease.exists():
            return False
        return (time.time() - lease.stat().st_mtime) < _ROLLUP_LEASE_SECONDS
    except OSError:
        return False


def _rollup_lease_held(home: Path) -> bool:
    return _rollup_lease_is_fresh(home)


def _touch_rollup_lease(home: Path) -> bool:
    """Touch the rollup lease; False when the write failed (degraded dir)."""
    lease = _to_dir(home) / "rollup.lease"
    try:
        lease.parent.mkdir(parents=True, exist_ok=True)
        lease.touch()
        return True
    except OSError:
        return False


def _claim_rollup_lease(home: Path) -> bool:
    """Atomically check-and-touch the rollup lease under an exclusive lock."""
    handle = _acquire_file_lock(_to_dir(home) / ".rollup.lease.lock")
    if handle is None:
        return False
    try:
        if _rollup_lease_is_fresh(home):
            return False
        return _touch_rollup_lease(home)
    finally:
        _release_file_lock(handle)


def _spawn_coalesced_stop(measure_py: Path, env: dict, home: Path | None = None) -> bool:
    """Coalesce nudge-state sweep + rollup + dashboard into ONE detached process."""
    sweep_dir = str(_to_dir(home) / "nudge-state") if home is not None else ""
    code = (
        "import os, runpy, sys, time\n"
        "p = sys.argv[1]\n"
        "sdir = sys.argv[2] if len(sys.argv) > 2 else ''\n"
        "if sdir and os.path.isdir(sdir):\n"
        "    cut = time.time() - 604800\n"
        "    try:\n"
        "        for e in os.scandir(sdir):\n"
        "            if e.name.endswith('.json'):\n"
        "                try:\n"
        "                    if e.stat(follow_symlinks=False).st_mtime < cut:\n"
        "                        os.unlink(e.path)\n"
        "                except OSError:\n"
        "                    pass\n"
        "    except OSError:\n"
        "        pass\n"
        "d = os.path.dirname(os.path.abspath(p))\n"
        "sys.path[:] = [x for x in sys.path if x not in ('', '.')]\n"
        "if d not in sys.path:\n"
        "    sys.path.insert(0, d)\n"
        "for cmd in (['antigravity-rollup', '--quiet'], ['dashboard', '--quiet']):\n"
        "    try:\n"
        "        sys.argv = [p, *cmd]\n"
        "        runpy.run_path(p, run_name='__main__')\n"
        "    except SystemExit:\n"
        "        pass\n"
        "    except Exception:\n"
        "        pass\n"
    )
    py = sys.executable or "python3"
    argv = [py, "-S", "-I", "-X", "utf8", "-c", code, str(measure_py), sweep_dir]
    merged_env = {**env, "TOKEN_OPTIMIZER_INTERACTIVE": "1"}
    if os.name == "posix" and hasattr(os, "posix_spawn"):
        try:
            devnull = os.open(os.devnull, os.O_RDWR)
            try:
                actions = [
                    (os.POSIX_SPAWN_DUP2, devnull, 0),
                    (os.POSIX_SPAWN_DUP2, devnull, 1),
                    (os.POSIX_SPAWN_DUP2, devnull, 2),
                ]
                if devnull > 2:
                    actions.append((os.POSIX_SPAWN_CLOSE, devnull))
                os.posix_spawn(py, argv, merged_env, file_actions=actions, setsid=True)
                return True
            finally:
                os.close(devnull)
        except (OSError, AttributeError, TypeError):
            pass
    return False


def handle_stop(payload: dict) -> dict:
    try:
        home = _antigravity_home_fast()
    except Exception:
        return {}
    if _rollup_lease_held(home):
        return {}

    measure_py = _locate_measure_py()
    if measure_py is None:
        return {}

    if not _claim_rollup_lease(home):
        # Fail closed (the Cursor bridge's throttle-state rule, R12): on a
        # read-only/full data dir the lease can never be observed held, and
        # under concurrent stop hooks only one contender may claim the window.
        return {}

    env = {
        **os.environ,
        "TOKEN_OPTIMIZER_RUNTIME": "antigravity",
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
    }
    if _IS_MAIN and _spawn_coalesced_stop(measure_py, env, home):
        return {}

    try:
        import subprocess
        from spawn_utils import spawn_detached
    except Exception:
        return {}
    for cmd, extra in (
        (["antigravity-rollup", "--quiet"], {}),
        (["dashboard", "--quiet"], {"TOKEN_OPTIMIZER_INTERACTIVE": "1"}),
    ):
        try:
            spawn_detached(
                [sys.executable, str(measure_py), *cmd],
                env={**env, **extra},
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            pass
    return {}


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main(argv=None) -> int:
    try:
        enforce_utf8_io()
    except Exception:
        pass

    # Pinned here as well as in the hook command: the Windows command cannot
    # carry an env prefix, and the bridge must never process-scan to guess.
    os.environ.setdefault("TOKEN_OPTIMIZER_RUNTIME", "antigravity")

    event = ""
    if argv:
        event = argv[0]
    elif len(sys.argv) > 1:
        event = sys.argv[1]

    payload = _read_payload() or {}
    pre_tool = event == "pre-tool-use"

    try:
        home = _antigravity_home_fast()
    except Exception:
        if pre_tool:
            _emit(_pre_tool_reply({}))
        return 0

    try:
        if not _consent_ok(home):
            _emit(_pre_tool_reply({}) if pre_tool else {})
            return 0

        if event == "pre-invocation":
            out = handle_pre_invocation(payload)
        elif event == "session-start":
            out = handle_session_start(payload)
        elif pre_tool:
            out = _pre_tool_reply(handle_pre_tool_use(payload))
        elif event == "stop":
            out = handle_stop(payload)
        else:
            return 0
        _emit(out)
    except Exception:
        # Fail open: never break the Antigravity loop (R15). But never
        # silently: a hook that never fires is undiagnosable without a trace.
        # Guarded — a closed/full stderr must not turn fail-open into
        # fail-hung.
        try:
            import traceback
            traceback.print_exc(file=sys.stderr)
        except Exception:
            pass
        if pre_tool:
            _emit(_pre_tool_reply({}))
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:2]))
