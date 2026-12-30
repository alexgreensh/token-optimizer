"""Immediate, SQLite-free atomic state markers for hook decisions (Speed Step 5).

Lets hot-path hooks read and publish reset generations, recent edit markers,
and ordered subagent counts in <0.5 ms without opening SQLite or draining an
unbounded backlog.

Every write uses a private directory (0o700), exclusive temp file creation
(O_CREAT | O_EXCL, 0o600), and atomic os.replace(). Readers fail safe.
Python 3.9 compatible, stdlib-only.
"""
from __future__ import annotations

import errno
import json
import os
import sys
import time
from pathlib import Path

_MAX_TRACKED_EDITS = 256
_MAX_MARKER_BYTES = 65_536
_SAFE_MARKETPLACE_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._-")


class _SafeMarketRe:
    @staticmethod
    def match(value: str) -> bool:
        return bool(value) and all(ch in _SAFE_MARKETPLACE_CHARS for ch in value)


_SAFE_MARKETPLACE_NAME = _SafeMarketRe()


# Claude Code documents these as the tool_use_id prefixes of a call made by Code Mode
# code. The REPL call that runs the code has neither.
SCRIPT_CALL_PREFIXES = ("repl_", "toolu_cc_")


def is_script_call(payload: dict) -> bool:
    """True when a Code Mode script made this tool call, not the model."""
    return str(payload.get("tool_use_id") or "").startswith(SCRIPT_CALL_PREFIXES)


def without_script_result(payload: dict) -> dict:
    """The payload with no result in it when a script made the call (#401).

    The result goes to a variable in the script. Shortening it hands the script wrong
    data, and the model never holds it, so it is neither "already in context" nor a
    saving. Removed here, before any handler, so none can rewrite, save or count it.
    Removed, not emptied: an empty result reads as "this tool's answer changed".
    The call itself still counts: an edit made by a script must drop the cached read.
    """
    if not is_script_call(payload):
        return payload
    kept = {key: value for key, value in payload.items() if key not in ("tool_response", "error")}
    result = payload.get("tool_response")
    # That the call failed still counts as activity.
    if payload.get("error") or (isinstance(result, str) and failed_text(result)):
        kept["script_call_failed"] = True
    return kept


_FAILURE_WORDS = ("error", "Error", "ERROR", "FAIL", "panic",
                  "exception", "Exception", "traceback", "Traceback")


def failed_text(text: str) -> bool:
    """Whether a tool's output reads like a failure. Finds what context_intel._ERROR_RE finds."""
    return len(text) >= 10 and any(word in text[:20_000] for word in _FAILURE_WORDS)


def read_stdin_json(max_bytes: int = 65536) -> dict:
    """Bounded non-blocking stdin JSON reader (0.5s idle, 5s total).

    Matches ``hook_io.read_stdin_hook_input`` bounds without importing
    ``runtime_env``, ``pathlib``, or ``typing`` on hot hook paths.
    """
    # The dispatcher may have read stdin already (local A/B trial, empty_compaction).
    ahead = getattr(sys.modules.get("hook_io"), "_prefetched", None)
    if ahead is not None:
        return dict(ahead)
    import select
    try:
        fd = sys.stdin.fileno()
    except Exception:
        return {}
    if os.isatty(fd):
        return {}
    if sys.platform == "win32":
        # select() takes only sockets there and refuses the hook's pipe.
        try:
            from hook_io import _read_stdin_windows
            obj = json.loads(_read_stdin_windows(max_bytes=max_bytes))
            return obj if isinstance(obj, dict) else {}
        except (ImportError, ValueError):
            return {}
    chunks = []
    total = 0
    cap = max_bytes + 1
    end_total = time.monotonic() + 5.0
    while total < cap:
        rem = end_total - time.monotonic()
        if rem <= 0:
            break
        wait = min(0.5, rem)
        try:
            r, _, _ = select.select([fd], [], [], wait)
        except OSError:
            break
        if not r:
            break
        try:
            part = os.read(fd, min(65536, cap - total))
        except OSError:
            break
        if not part:
            break
        chunks.append(part)
        total += len(part)
    if not chunks or total > max_bytes:
        return {}
    try:
        obj = json.loads(b"".join(chunks).decode("utf-8", errors="replace"))
        return obj if isinstance(obj, dict) else {}
    except ValueError:
        return {}

LANGUAGE_LABELS = {
    ".py": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".md": "markdown",
    ".json": "json",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".toml": "toml",
}


def detect_language_fast(file_path: str) -> str:
    """Extension-based language label matching structure_map.detect_structure_language."""
    _, ext = os.path.splitext(str(file_path))
    return LANGUAGE_LABELS.get(ext.lower(), "unknown")


_URI_SAFE_BYTES = frozenset(
    b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_.~:/"
)


def sqlite_file_uri(path: Path, mode: str = "ro") -> str:
    """Build a percent-encoded ``file:`` URI for SQLite without importing urllib.parse/ipaddress."""
    resolved = os.path.realpath(str(path))
    if os.name == "nt":
        resolved = resolved.replace("\\", "/")
        if not resolved.startswith("/"):
            resolved = "/" + resolved
    raw = resolved.encode("utf-8", "surrogatepass")
    if all(b in _URI_SAFE_BYTES for b in raw):
        encoded = resolved
    else:
        encoded = "".join(chr(b) if b in _URI_SAFE_BYTES else f"%{b:02X}" for b in raw)
    return "file://" + encoded + f"?mode={mode}"


def _safe_sid(session_id: str) -> str:
    raw = str(session_id or "").strip()
    if not raw:
        return ""
    cleaned = "".join(c for c in raw if c.isalnum() or c in "-_")
    return cleaned[:128]


def markers_dir(snapshot_dir: Path, session_id: str) -> Optional[Path]:
    sid = _safe_sid(session_id)
    if not sid:
        return None
    return Path(snapshot_dir) / "session-store" / f"{sid}.markers"


def _fsync_dir(directory: Path) -> None:
    """Fsync parent directory on POSIX so atomic rename survives power loss."""
    if os.name != "posix":
        return
    try:
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
        dfd = os.open(str(directory), flags)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass


_POSIX = os.name == "posix"
_WINDOWS_WAIT_S = 0.1  # a write takes a few ms, and all hooks together get 200


def lock_fd(fd: int) -> bool:
    """Exclusive lock on an open file, for as long as it stays open.

    False on Windows when somebody else held it for all of _WINDOWS_WAIT_S or the
    disk has no locks: the caller goes on without it, a hook must not hang.
    """
    if _POSIX:
        import fcntl
        fcntl.flock(fd, fcntl.LOCK_EX)
        return True
    import msvcrt
    end = time.monotonic() + _WINDOWS_WAIT_S
    while True:
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            return True
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EDEADLK) or time.monotonic() >= end:
                return False
            time.sleep(0.0005)  # systems stretch short sleeps, 5 ms became 40


def unlock_fd(fd: int) -> None:
    try:
        if _POSIX:
            import fcntl
            fcntl.flock(fd, fcntl.LOCK_UN)
        else:
            import msvcrt
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    except OSError:
        pass


def replace_file(src, dst) -> None:
    """os.replace. Windows refuses while another process reads dst, for a few milliseconds."""
    for wait in () if _POSIX else (0.002, 0.01, 0.05):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            time.sleep(wait)
    os.replace(src, dst)


class _marker_lock:
    """Serialize read-modify-write on a marker file."""

    def __init__(self, lock_path: Path):
        self._lock_path = lock_path
        self._fd = None

    def __enter__(self):
        self._lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = None
        try:
            fd = os.open(str(self._lock_path), os.O_CREAT | os.O_RDWR, 0o600)
            lock_fd(fd)
        except OSError:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
                fd = None
        self._fd = fd
        return self

    def __exit__(self, exc_type, exc, tb):
        fd = self._fd
        self._fd = None
        if fd is not None:
            unlock_fd(fd)
            try:
                os.close(fd)
            except OSError:
                pass
        return False


def _atomic_write_json(path: Path, data: dict[str, Any], *, durable: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    nonce = os.urandom(8).hex()
    tmp = path.parent / f".{path.name}.{os.getpid()}.{nonce}.tmp"
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
            if durable:
                fh.flush()
                os.fsync(fh.fileno())
        replace_file(tmp, path)
        if durable:
            _fsync_dir(path.parent)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _read_json(path: Path) -> dict[str, Any]:
    try:
        st = path.stat()
        if st.st_size <= 0 or st.st_size > _MAX_MARKER_BYTES:
            return {}
        with path.open("rb") as fh:
            data = json.loads(fh.read().decode("utf-8", errors="replace"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


# ---------------------------------------------------------------------------
# Reset generation marker (PreCompact / CwdChanged / SessionStart compact)
# ---------------------------------------------------------------------------

def reset_marker_path(snapshot_dir: Path, session_id: str) -> Optional[Path]:
    mdir = markers_dir(snapshot_dir, session_id)
    return (mdir / "reset.gen") if mdir is not None else None


def read_reset_state(snapshot_dir: Path, session_id: str) -> dict[str, Any]:
    path = reset_marker_path(snapshot_dir, session_id)
    if path is None:
        return {}
    return _read_json(path)


def read_reset_generation(snapshot_dir: Path, session_id: str) -> int:
    data = read_reset_state(snapshot_dir, session_id)
    try:
        gen = int(data.get("gen", 0))
        return gen if gen >= 0 else 0
    except (ValueError, TypeError):
        return 0


def publish_reset_generation(
    snapshot_dir: Path,
    session_id: str,
    *,
    min_gen: int = 0,
    reason: str = "",
    scope: str = "reads",
    durable: bool = False,
) -> int:
    """Atomically and monotonically advance the session's reset generation without SQLite.

    Serialized via an exclusive sidecar lock so concurrent writers can never
    roll back a higher generation (e.g. 5 -> 6 -> 5). ``scope="context"``
    records that a full context reset (streaks, cached_content, command_outputs,
    hint_serves, shadow/active meta) is required at this generation.
    """
    path = reset_marker_path(snapshot_dir, session_id)
    if path is None:
        return 0
    with _marker_lock(path.parent / ".reset.gen.lock"):
        prev = _read_json(path)
        try:
            current = int(prev.get("gen", 0))
            if current < 0:
                current = 0
        except (ValueError, TypeError):
            current = 0
        try:
            prev_ctx = int(prev.get("context_gen", 0))
            if prev_ctx < 0:
                prev_ctx = 0
        except (ValueError, TypeError):
            prev_ctx = 0
        next_gen = max(current, int(min_gen)) + 1
        ctx_gen = next_gen if scope == "context" else prev_ctx
        _atomic_write_json(
            path,
            {
                "v": 1,
                "gen": next_gen,
                "context_gen": ctx_gen,
                "scope": "context" if scope == "context" else "reads",
                "ts": time.time(),
                "reason": str(reason)[:32],
            },
            durable=durable,
        )
        return next_gen


# ---------------------------------------------------------------------------
# Capture ordering generation (PreCompact / Stop / StopFailure)
# ---------------------------------------------------------------------------

def capture_marker_path(snapshot_dir: Path, session_id: str) -> Optional[Path]:
    mdir = markers_dir(snapshot_dir, session_id)
    return (mdir / "capture.gen") if mdir is not None else None


def read_capture_state(snapshot_dir: Path, session_id: str) -> dict[str, Any]:
    path = capture_marker_path(snapshot_dir, session_id)
    if path is None:
        return {}
    return _read_json(path)


def claim_capture_generation(
    snapshot_dir: Path,
    session_id: str,
    *,
    reason: str = "",
    durable: bool = False,
) -> int:
    """Atomically allocate a monotonically increasing capture ordering generation."""
    path = capture_marker_path(snapshot_dir, session_id)
    if path is None:
        return 0
    with _marker_lock(path.parent / ".capture.gen.lock"):
        prev = _read_json(path)
        try:
            issued = max(0, int(prev.get("issued", 0)))
        except (ValueError, TypeError):
            issued = 0
        try:
            committed = max(0, int(prev.get("committed", 0)))
        except (ValueError, TypeError):
            committed = 0
        next_gen = max(issued, committed) + 1
        _atomic_write_json(
            path,
            {
                "v": 1,
                "issued": next_gen,
                "committed": committed,
                "ts": time.time(),
                "reason": str(reason)[:32],
            },
            durable=durable,
        )
        return next_gen


def try_commit_capture_generation(
    snapshot_dir: Path,
    session_id: str,
    generation: int,
    *,
    durable: bool = False,
) -> bool:
    """Commit ``generation`` iff no strictly newer capture generation has committed.

    Returns False when a newer generation has already committed, preventing a
    slow async capture from superseding a newer checkpoint.
    """
    path = capture_marker_path(snapshot_dir, session_id)
    if path is None or generation <= 0:
        return True
    with _marker_lock(path.parent / ".capture.gen.lock"):
        prev = _read_json(path)
        try:
            issued = max(0, int(prev.get("issued", 0)))
        except (ValueError, TypeError):
            issued = 0
        try:
            committed = max(0, int(prev.get("committed", 0)))
        except (ValueError, TypeError):
            committed = 0
        if generation < committed:
            return False
        _atomic_write_json(
            path,
            {
                "v": 1,
                "issued": max(issued, generation),
                "committed": generation,
                "ts": time.time(),
                "reason": str(prev.get("reason") or "")[:32],
            },
            durable=durable,
        )
        return True


# ---------------------------------------------------------------------------
# Edit generation marker (PostToolUse Edit/Write/MultiEdit/NotebookEdit)
# ---------------------------------------------------------------------------

def edit_marker_path(snapshot_dir: Path, session_id: str) -> Optional[Path]:
    mdir = markers_dir(snapshot_dir, session_id)
    return (mdir / "edit.gen") if mdir is not None else None


def file_fingerprint(file_path: str) -> str:
    import hashlib
    return hashlib.sha256(str(file_path).encode("utf-8", "surrogatepass")).hexdigest()


def read_edit_state(snapshot_dir: Path, session_id: str) -> dict[str, Any]:
    path = edit_marker_path(snapshot_dir, session_id)
    if path is None:
        return {}
    return _read_json(path)


def publish_edit_marker(
    snapshot_dir: Path,
    session_id: str,
    file_path: str,
    *,
    fingerprint: Optional[str] = None,
    mtime_ns: Optional[int] = None,
    size_bytes: Optional[int] = None,
) -> int:
    """Atomically record an edit generation and path fingerprint without SQLite."""
    path = edit_marker_path(snapshot_dir, session_id)
    if path is None:
        return 0
    fp = fingerprint or file_fingerprint(file_path)
    with _marker_lock(path.parent / ".edit.gen.lock"):
        state = _read_json(path)
        try:
            gen = int(state.get("gen", 0)) + 1
        except (ValueError, TypeError):
            gen = 1
        edits = state.get("edits")
        if not isinstance(edits, dict):
            edits = {}
        entry: dict[str, Any] = {"gen": gen, "ts": time.time()}
        if mtime_ns is not None:
            entry["mtime_ns"] = int(mtime_ns)
        if size_bytes is not None:
            entry["size_bytes"] = int(size_bytes)
        edits[fp] = entry
        if len(edits) > _MAX_TRACKED_EDITS:
            # Keep the newest _MAX_TRACKED_EDITS fingerprints by generation.
            ordered = sorted(
                edits.items(),
                key=lambda kv: int(kv[1].get("gen", 0)) if isinstance(kv[1], dict) else 0,
            )
            edits = dict(ordered[-_MAX_TRACKED_EDITS:])
        _atomic_write_json(path, {"v": 1, "gen": gen, "ts": time.time(), "edits": edits})
        return gen


def get_edit_entry(snapshot_dir: Path, session_id: str, file_path: str) -> Optional[dict[str, Any]]:
    state = read_edit_state(snapshot_dir, session_id)
    edits = state.get("edits")
    if not isinstance(edits, dict):
        return None
    val = edits.get(file_fingerprint(file_path))
    return val if isinstance(val, dict) else None


def has_edit_since(snapshot_dir: Path, session_id: str, file_path: str, since_ts: float) -> bool:
    entry = get_edit_entry(snapshot_dir, session_id, file_path)
    if not entry:
        return False
    try:
        return float(entry.get("ts", 0.0)) >= float(since_ts)
    except (ValueError, TypeError):
        return False


# ---------------------------------------------------------------------------
# Ordered subagent counter state (incremental over append-only JSONL log)
# ---------------------------------------------------------------------------

def after_cut_line(path) -> str:
    """What to write before a new line: a line break when the last write was cut short.

    Without it the new record joins the broken one, and both are lost.
    """
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
                     | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return ""
    try:
        os.lseek(fd, -1, os.SEEK_END)
        return "" if os.read(fd, 1) == b"\n" else "\n"
    except OSError:  # empty, or not a file one can seek in
        return ""
    finally:
        os.close(fd)


def append_line(path: Path, line: bytes) -> None:
    """Add one line that writers at the same moment cannot overwrite. May raise OSError.

    O_APPEND does that on POSIX. On Windows it looks for the end first and writes afterwards;
    a handle with the append right alone leaves both to the system in one step.
    """
    if os.name == "nt":
        import _winapi
        import msvcrt
        append_only, share_all, open_or_create, normal = 0x4, 0x7, 4, 0x80
        handle = _winapi.CreateFile(str(path), append_only, share_all, 0, open_or_create, normal, 0)
        fd = msvcrt.open_osfhandle(handle, 0)
    else:
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, line)
    finally:
        os.close(fd)


def subagent_count_incremental(log_path: Path, state_path: Path) -> int:
    """Return open subagent count (max(0, starts - stops)) incrementally.

    Reads only newly appended bytes of ``log_path`` when inode/device match and
    the file has not shrunk; falls back to a full rescan on rotation/truncation
    or corrupt state. Never raises.
    """
    try:
        st = log_path.stat()
    except OSError:
        return 0
    state = _read_json(state_path)
    offset = 0
    starts = 0
    stops = 0
    try:
        if (
            state.get("v") == 1
            and state.get("dev") == st.st_dev
            and state.get("ino") == st.st_ino
            and 0 <= int(state.get("offset", -1)) <= st.st_size
        ):
            offset = int(state["offset"])
            starts = int(state.get("starts", 0))
            stops = int(state.get("stops", 0))
    except (ValueError, TypeError):
        offset = starts = stops = 0

    if offset < st.st_size:
        try:
            with log_path.open("rb") as fh:
                fh.seek(offset)
                chunk = fh.read()
        except OSError:
            return max(0, starts - stops)
        # Advance only through complete newline-terminated lines.
        last_nl = chunk.rfind(b"\n")
        if last_nl >= 0:
            complete = chunk[: last_nl + 1]
            offset += len(complete)
            for raw_line in complete.decode("utf-8", errors="replace").splitlines():
                raw_line = raw_line.strip()
                if not raw_line:
                    continue
                try:
                    rec = json.loads(raw_line)
                except ValueError:
                    continue
                if isinstance(rec, dict):
                    ev = rec.get("event")
                    if ev == "start":
                        starts += 1
                    elif ev == "stop":
                        stops += 1
        try:
            _atomic_write_json(
                state_path,
                {
                    "v": 1,
                    "dev": st.st_dev,
                    "ino": st.st_ino,
                    "offset": offset,
                    "starts": starts,
                    "stops": stops,
                },
            )
        except OSError:
            pass
    return max(0, starts - stops)


# ---------------------------------------------------------------------------
# Fast stdlib-only runtime / settings / flag resolution (avoids importing
# 1,887-line runtime_env.py + 626-line plugin_env.py on blocking hook paths).
# ---------------------------------------------------------------------------

_TRUTHY_FLAG_STRS = frozenset({"1", "true", "yes", "on"})
_FALSY_FLAG_STRS = frozenset({"0", "false", "no", "off"})


def _interpret_flag(value: object, env_truthy_value: Optional[str] = None) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        s = value.strip().lower()
        if env_truthy_value is not None:
            if s == env_truthy_value.strip().lower():
                return True
            if s in _FALSY_FLAG_STRS:
                return False
            return None
        if s in _TRUTHY_FLAG_STRS:
            return True
        if s in _FALSY_FLAG_STRS:
            return False
    return None


def _is_safe_plugin_subdir(candidate: Path, base: Path) -> bool:
    """Mirror plugin_env._is_safe_subdir: real directory strictly inside base, not symlink."""
    try:
        if not candidate.is_dir() or candidate.is_symlink():
            return False
        resolved = candidate.resolve(strict=True)
        base_resolved = base.resolve(strict=False)
        return resolved != base_resolved and resolved.is_relative_to(base_resolved)
    except (OSError, ValueError):
        return False


def _is_confined_under_home(candidate: Path, home_path: Path) -> bool:
    """Fast under-$HOME confinement check matching runtime_env._is_safe_home_dir."""
    try:
        if not candidate.is_absolute() or candidate.is_symlink():
            return False
        resolved = candidate.resolve(strict=False)
        home_resolved = home_path.resolve(strict=False)
        return resolved == home_resolved or resolved.is_relative_to(home_resolved)
    except (OSError, ValueError):
        return False


def fast_runtime_home(runtime: Optional[str] = None) -> Path:
    """Resolve the active runtime config home with canonical confinement parity.

    Delegates to ``runtime_env.runtime_home_for`` whenever a home override fails
    strict under-$HOME confinement or a default directory is a symlink, so no
    override can ever bypass canonical confinement.
    """
    env = os.environ
    rt = (runtime or env.get("TOKEN_OPTIMIZER_RUNTIME", "")).strip().lower() or "claude"
    home_str = env.get("HOME") or os.path.expanduser("~")
    home_path = Path(home_str)
    if rt == "codex":
        raw = env.get("CODEX_HOME", "").strip()
        if raw:
            cand = Path(os.path.expanduser(raw))
            if _is_confined_under_home(cand, home_path) and cand.is_dir():
                return cand.resolve(strict=False)
            from runtime_env import codex_home
            return codex_home()
        fallback = home_path / ".codex"
        if fallback.is_symlink():
            from runtime_env import codex_home
            return codex_home()
        return fallback
    if rt == "cursor":
        raw = env.get("TOKEN_OPTIMIZER_CURSOR_HOME", "").strip()
        if raw:
            cand = Path(os.path.expanduser(raw))
            if _is_confined_under_home(cand, home_path) and cand.is_dir():
                return cand.resolve(strict=False)
            from runtime_env import cursor_home
            return cursor_home()
        fallback = home_path / ".cursor"
        if fallback.is_symlink():
            from runtime_env import cursor_home
            return cursor_home()
        return fallback
    if rt == "antigravity":
        raw = env.get("TOKEN_OPTIMIZER_ANTIGRAVITY_HOME", "").strip()
        if raw:
            cand = Path(os.path.expanduser(raw))
            if _is_confined_under_home(cand, home_path) and cand.is_dir():
                return cand.resolve(strict=False)
            from runtime_env import antigravity_home
            return antigravity_home()
        fallback = home_path / ".gemini"
        if fallback.is_symlink():
            from runtime_env import antigravity_home
            return antigravity_home()
        return fallback
    if rt == "claude":
        raw = env.get("CLAUDE_CONFIG_DIR", "").strip()
        if raw:
            cand = Path(os.path.expanduser(raw))
            if _is_confined_under_home(cand, home_path) and cand.is_dir():
                return cand.resolve(strict=False)
            from runtime_env import claude_home
            return claude_home()
        fallback = home_path / ".claude"
        if fallback.is_symlink():
            from runtime_env import claude_home
            return claude_home()
        return fallback
    from runtime_env import runtime_home_for
    return runtime_home_for(rt)


def fast_settings_env_value(name: str, runtime: Optional[str] = None) -> str:
    """Read ``name`` from user settings.json 'env' block without importing runtime_env."""
    try:
        sp = fast_runtime_home(runtime) / "settings.json"
        if not sp.is_file():
            return ""
        data = json.loads(sp.read_text(encoding="utf-8"))
        env_block = data.get("env") if isinstance(data, dict) else None
        if isinstance(env_block, dict):
            val = env_block.get(name)
            if isinstance(val, str):
                return val.strip()
    except (OSError, ValueError, TypeError):
        pass
    return ""


def _registered_plugin_data_dirs_fast(rhome: Path) -> list[Path]:
    base = rhome / "plugins" / "data"
    reg_path = rhome / "plugins" / "installed_plugins.json"
    candidates: list[Path] = []
    try:
        if not reg_path.is_file() or reg_path.stat().st_size > 1_048_576:
            return candidates
        registry = json.loads(reg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return candidates
    plugins = registry.get("plugins") if isinstance(registry, dict) else None
    if not isinstance(plugins, dict):
        return candidates
    for key in plugins:
        if not isinstance(key, str) or not key.startswith("token-optimizer@"):
            continue
        marketplace = key.split("@", 1)[1]
        if not _SAFE_MARKETPLACE_NAME.match(marketplace):
            continue
        cand = base / f"token-optimizer-{marketplace}"
        if _is_safe_plugin_subdir(cand, base):
            candidates.append(cand)
    return sorted(set(candidates), key=lambda p: p.name)


def fast_snapshot_dir(runtime: Optional[str] = None) -> Path:
    """Resolve snapshot dir identically to ``plugin_env.resolve_snapshot_dir()``.

    Priority (matching plugin_env.py verbatim):
      1. TOKEN_OPTIMIZER_SNAPSHOT_DIR
      2. TOKEN_OPTIMIZER_PLUGIN_DATA (safe subdir under <rhome>/plugins/data) -> /data
      3. CLAUDE_PLUGIN_DATA (registered identity under <rhome>/plugins/data) -> /data
      4. installed_plugins.json registered identities -> first /data
      5. lexical glob <rhome>/plugins/data/token-optimizer-* -> first /data
      6. Legacy fallback: <rhome>/_backups/token-optimizer
    """
    env = os.environ
    override = env.get("TOKEN_OPTIMIZER_SNAPSHOT_DIR", "").strip()
    if override:
        return Path(os.path.expanduser(override))

    rt = (runtime or env.get("TOKEN_OPTIMIZER_RUNTIME", "")).strip().lower() or "claude"
    rhome = fast_runtime_home(rt)
    base = rhome / "plugins" / "data"

    # 1. Dedicated TOKEN_OPTIMIZER_PLUGIN_DATA (unconditional, but safe real subdir).
    dedicated = env.get("TOKEN_OPTIMIZER_PLUGIN_DATA", "").strip()
    if dedicated:
        try:
            resolved = Path(os.path.expanduser(dedicated)).resolve(strict=False)
        except (OSError, ValueError):
            resolved = None
        if resolved is not None and _is_safe_plugin_subdir(resolved, base):
            return resolved / "data"

    # 2. CLAUDE_PLUGIN_DATA (identity-checked against installed_plugins.json).
    if rt == "claude":
        claude_pd = env.get("CLAUDE_PLUGIN_DATA", "").strip()
        if claude_pd:
            try:
                resolved = Path(os.path.expanduser(claude_pd)).resolve(strict=False)
            except (OSError, ValueError):
                resolved = None
            if resolved is not None and _is_safe_plugin_subdir(resolved, base):
                registered = {p.resolve(strict=False) for p in _registered_plugin_data_dirs_fast(rhome)}
                if resolved in registered:
                    return resolved / "data"

    # 3. installed_plugins.json discovery.
    candidates = _registered_plugin_data_dirs_fast(rhome)

    # 4. Stable lexical glob fallback across token-optimizer-* data dirs.
    if not candidates:
        try:
            if base.is_dir():
                for p in base.glob("token-optimizer-*"):
                    if _is_safe_plugin_subdir(p, base):
                        candidates.append(p)
        except OSError:
            pass

    if candidates:
        candidates.sort(key=lambda p: p.name)
        return candidates[0] / "data"

    # 5. Legacy _backups/token-optimizer fallback (matches plugin_env._LEGACY_BACKUP_DIR).
    return rhome / "_backups" / "token-optimizer"


def fast_v5_flag(
    flag_name: str,
    env_var: str,
    *,
    default: bool,
    env_truthy_value: Optional[str] = None,
    runtime: Optional[str] = None,
) -> bool:
    """Lean equivalent of plugin_env.is_v5_flag_enabled for blocking hooks."""
    env = os.environ
    env_val = env.get(env_var)
    if env_val is not None:
        r = _interpret_flag(env_val, env_truthy_value=env_truthy_value)
        if r is not None:
            return r

    # Check user config first.
    cfg_paths = [fast_runtime_home(runtime) / "token-optimizer" / "config.json"]
    for pk in ("CLAUDE_PLUGIN_DATA", "TOKEN_OPTIMIZER_PLUGIN_DATA"):
        raw = env.get(pk, "").strip()
        if raw:
            cfg_paths.append(Path(os.path.expanduser(raw)) / "config" / "config.json")
            break
    for cfg_path in cfg_paths:
        try:
            if cfg_path.is_file():
                cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                if isinstance(cfg, dict) and flag_name in cfg:
                    r = _interpret_flag(cfg[flag_name], env_truthy_value=env_truthy_value)
                    if r is not None:
                        return r
        except (OSError, ValueError, TypeError):
            pass

    # Project config check if project config file exists.
    proj_dir = env.get("CLAUDE_PROJECT_DIR", "").strip()
    if proj_dir:
        pcfg = Path(proj_dir) / ".claude" / "token-optimizer.json"
        if pcfg.is_file():
            from plugin_env import is_v5_flag_enabled
            return is_v5_flag_enabled(
                flag_name, env_var, default=default, env_truthy_value=env_truthy_value
            )
    return default


# What a session's quality cache remembers across a refresh. A refresh builds a new record, so a
# field missing here is forgotten every two minutes: a once-per-session save then repeats all day.
QUALITY_CARRY_KEYS = (
    "_nudge_fill_pct_at_fire", "_nudge_fire_epoch", "_nudge_count", "_nudge_last_epoch",
    "_nudge_previous_score", "nudge_count", "last_nudge_time", "_fresh_nudge_fired",
    "_loop_warning_count", "progressive_bands_captured", "_last_fill_warn_level",
    "_last_tool_call_warn_level", "_warn_count", "_warn_last_epoch", "_warn_last_band",
    "_context_advisory_fired", "quality_thresholds_captured", "milestones_captured",
    "milestone_history", "edit_batch_marker", "last_checkpoint_epoch", "last_checkpoint_time",
    "last_checkpoint_trigger", "last_checkpoint_path", "last_checkpoint_fill_pct",
    "last_checkpoint_quality_score",
    "progressive_last_checkpoint", "progressive_capture_ms",
)


def checkpoint_cooldown_s() -> float:
    """Seconds between two automatic saves, as measure.py's _CHECKPOINT_COOLDOWN_SECONDS."""
    try:
        return float(int(os.environ.get("TOKEN_OPTIMIZER_CHECKPOINT_COOLDOWN_SECONDS", "90")))
    except ValueError:
        return 90.0


def checkpoint_cooldown_remaining(cache: dict, now: float, cooldown: Optional[float] = None) -> float:
    """Seconds until the next automatic save may run. Every hook route asks here."""
    last = cache.get("last_checkpoint_epoch")
    if not isinstance(last, (int, float)) or last <= 0:
        try:
            from datetime import datetime, timezone
            when = datetime.fromisoformat(str(cache.get("last_checkpoint_time") or "").replace("Z", "+00:00"))
            last = (when if when.tzinfo else when.replace(tzinfo=timezone.utc)).timestamp()
        except (ValueError, OverflowError, OSError):
            return 0.0
    return max(0.0, (checkpoint_cooldown_s() if cooldown is None else cooldown) - (now - float(last)))
