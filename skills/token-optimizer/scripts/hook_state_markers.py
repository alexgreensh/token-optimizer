"""Immediate, SQLite-free atomic state markers for hook decisions (Speed Step 5).

Lets hot-path hooks read and publish reset generations, recent edit markers,
and ordered subagent counts in <0.5 ms without opening SQLite or draining an
unbounded backlog.

Every write uses a private directory (0o700), exclusive temp file creation
(O_CREAT | O_EXCL, 0o600), and atomic os.replace(). Readers fail safe.
Python 3.9 compatible, stdlib-only.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

_MAX_TRACKED_EDITS = 256
_MAX_MARKER_BYTES = 65_536


def read_stdin_json(max_bytes: int = 65536) -> dict:
    """Bounded non-blocking POSIX stdin JSON reader (0.5s idle, 5s total).

    Matches ``hook_io.read_stdin_hook_input`` bounds without importing
    ``runtime_env``, ``pathlib``, or ``typing`` on hot hook paths.
    """
    import select
    try:
        fd = sys.stdin.fileno()
    except Exception:
        return {}
    if os.isatty(fd):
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


def sqlite_file_uri(path: Path, mode: str = "ro") -> str:
    """Build a percent-encoded ``file:`` URI for SQLite without importing urllib.request/ssl."""
    from urllib.parse import quote

    resolved = os.path.realpath(str(path))
    if os.name == "nt":
        resolved = resolved.replace("\\", "/")
        if not resolved.startswith("/"):
            resolved = "/" + resolved
    return "file://" + quote(resolved, safe="/:") + f"?mode={mode}"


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
        os.replace(tmp, path)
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
    durable: bool = False,
) -> int:
    """Atomically advance the session's reset generation without SQLite."""
    path = reset_marker_path(snapshot_dir, session_id)
    if path is None:
        return 0
    current = read_reset_generation(snapshot_dir, session_id)
    next_gen = max(current, int(min_gen)) + 1
    _atomic_write_json(
        path,
        {"v": 1, "gen": next_gen, "ts": time.time(), "reason": str(reason)[:32]},
        durable=durable,
    )
    return next_gen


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


def fast_runtime_home(runtime: Optional[str] = None) -> Path:
    """Resolve the active runtime config home without importing runtime_env."""
    env = os.environ
    rt = (runtime or env.get("TOKEN_OPTIMIZER_RUNTIME", "")).strip().lower()
    home = env.get("HOME") or os.path.expanduser("~")
    if rt == "codex":
        raw = env.get("CODEX_HOME", "").strip()
        return Path(os.path.expanduser(raw)) if (raw and os.path.isabs(os.path.expanduser(raw))) else Path(home) / ".codex"
    if rt == "cursor":
        raw = env.get("TOKEN_OPTIMIZER_CURSOR_HOME", "").strip() or env.get("CURSOR_HOME", "").strip()
        return Path(os.path.expanduser(raw)) if (raw and os.path.isabs(os.path.expanduser(raw))) else Path(home) / ".cursor"
    if rt == "antigravity":
        raw = env.get("TOKEN_OPTIMIZER_ANTIGRAVITY_HOME", "").strip()
        return Path(os.path.expanduser(raw)) if (raw and os.path.isabs(os.path.expanduser(raw))) else Path(home) / ".gemini"
    if rt in ("", "claude"):
        raw = env.get("CLAUDE_CONFIG_DIR", "").strip()
        return Path(os.path.expanduser(raw)) if (raw and os.path.isabs(os.path.expanduser(raw))) else Path(home) / ".claude"
    # Exotic / other hosts: delegate to canonical runtime_env.
    from runtime_env import runtime_home
    return runtime_home()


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


def fast_snapshot_dir(runtime: Optional[str] = None) -> Path:
    """Resolve snapshot dir without importing plugin_env/runtime_env."""
    env = os.environ
    for k in ("TOKEN_OPTIMIZER_SNAPSHOT_DIR",):
        raw = env.get(k, "").strip()
        if raw:
            return Path(os.path.expanduser(raw))
    for k in ("CLAUDE_PLUGIN_DATA", "TOKEN_OPTIMIZER_PLUGIN_DATA"):
        raw = env.get(k, "").strip()
        if raw:
            return Path(os.path.expanduser(raw)) / "snapshots"
    return fast_runtime_home(runtime) / "token-optimizer" / "snapshots"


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
