#!/usr/bin/env python3
"""Zero-loss post-compaction file re-read guide (hook hot path).

After compaction clears the model's context and read_cache's file_reads table,
models frequently re-read large unchanged files whole (costing arrival + every
carried turn for the rest of the epoch). This module closes that gap with zero
quality loss via two layers:
  Layer 1 (Restore-time, default ON, 0 extra turns): injects a compact,
    deterministic `## Working File Ranges` block into `compact_restore` pointing
    the model at exact pre-compact edited/read ranges (`Read(offset, limit)`).
  Layer 2 (PreToolUse Read steer, default OFF, opt-in via
    `TOKEN_OPTIMIZER_POSTCOMPACT_REREAD_STEER=on` or `config.json`
    `postcompact_reread_steer_mode: "on"`): corrected best case is 0.05-0.08%
    of bill and a PreToolUse deny/steer can cost an extra turn, so steering is
    strictly opt-in while zero-extra-turn restore hints stay on. When opted in,
    steers ONCE and never blocks an insistent second whole-file Read.

Explicit State Machine (SNAPSHOT_DIR/postcompact-reread/<sha256(sid)>.json):
  Session states:
    ABSENT, POSTCOMPACT_ACTIVE, FAILED_CLOSED
  Session transitions:
    ABSENT             -> POSTCOMPACT_ACTIVE | FAILED_CLOSED
    POSTCOMPACT_ACTIVE -> POSTCOMPACT_ACTIVE | FAILED_CLOSED
    FAILED_CLOSED      -> POSTCOMPACT_ACTIVE

  Per-file states (inside POSTCOMPACT_ACTIVE):
    ELIGIBLE, STEERED_ONCE, RANGED_FOLLOWED, INSISTED_FULL, WIDENED_FULL,
    PASSTHROUGH_CHANGED, PASSTHROUGH_SMALL, RESOLVED_ESTIMATED, RESOLVED_ZERO
  Per-file transitions:
    ELIGIBLE            -> STEERED_ONCE | RANGED_FOLLOWED | PASSTHROUGH_CHANGED | PASSTHROUGH_SMALL
    STEERED_ONCE        -> RANGED_FOLLOWED | INSISTED_FULL | PASSTHROUGH_CHANGED | RESOLVED_ESTIMATED | RESOLVED_ZERO
    RANGED_FOLLOWED     -> RANGED_FOLLOWED | WIDENED_FULL | PASSTHROUGH_CHANGED | RESOLVED_ESTIMATED | RESOLVED_ZERO
    INSISTED_FULL       -> PASSTHROUGH_CHANGED | RESOLVED_ZERO
    WIDENED_FULL        -> PASSTHROUGH_CHANGED | RESOLVED_ZERO
    PASSTHROUGH_CHANGED -> RESOLVED_ZERO
    PASSTHROUGH_SMALL   -> RESOLVED_ZERO

Invariants:
  - Nothing unredacted reaches disk: keys are sha256(path); display_path passes
    credential_patterns.redact_credentials before persistence; zero file content.
  - At-most-once steer per (session, epoch, file): STEERED_ONCE -> INSISTED_FULL
    always allows the full Read untouched.
  - Never steers changed files (mtime_ns + size_bytes stat check) or ranged Reads.
  - Atomic temp+fsync+replace+dir-fsync under single-writer flock; monotonic generation.
  - Pure Python 3.9 stdlib; zero SQLite imports on the hot path.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import tempfile
from typing import Any, Mapping, Optional, Sequence

LABEL = "Post-compact re-read guide"
PILOT_LABEL = "Post-compact re-read guide"
EVENT_TYPE = "postcompact_reread_guided"
SUMMARY_KEY = "postcompact_reread_savings"
ORIGIN = "postcompact_reread"
CONFIG_MODE_KEY = "postcompact_reread_guide_mode"
ENV_MODE_KEY = "TOKEN_OPTIMIZER_POSTCOMPACT_REREAD_GUIDE"
CONFIG_STEER_MODE_KEY = "postcompact_reread_steer_mode"
ENV_STEER_MODE_KEY = "TOKEN_OPTIMIZER_POSTCOMPACT_REREAD_STEER"
STATE_DIR_NAME = "postcompact-reread"
NOT_MEASURED = "not measured yet"

# Session states
SESSION_ABSENT = "ABSENT"
SESSION_ACTIVE = "POSTCOMPACT_ACTIVE"
SESSION_FAILED_CLOSED = "FAILED_CLOSED"
VALID_SESSION_STATES = frozenset({SESSION_ABSENT, SESSION_ACTIVE, SESSION_FAILED_CLOSED})
ALLOWED_SESSION_TRANSITIONS: dict[str, frozenset[str]] = {
    SESSION_ABSENT: frozenset({SESSION_ACTIVE, SESSION_FAILED_CLOSED}),
    SESSION_ACTIVE: frozenset({SESSION_ACTIVE, SESSION_FAILED_CLOSED}),
    SESSION_FAILED_CLOSED: frozenset({SESSION_ACTIVE}),
}

# Per-file states
FILE_ELIGIBLE = "ELIGIBLE"
FILE_STEERED_ONCE = "STEERED_ONCE"
FILE_RANGED_FOLLOWED = "RANGED_FOLLOWED"
FILE_INSISTED_FULL = "INSISTED_FULL"
FILE_WIDENED_FULL = "WIDENED_FULL"
FILE_PASSTHROUGH_CHANGED = "PASSTHROUGH_CHANGED"
FILE_PASSTHROUGH_SMALL = "PASSTHROUGH_SMALL"
FILE_RESOLVED_ESTIMATED = "RESOLVED_ESTIMATED"
FILE_RESOLVED_ZERO = "RESOLVED_ZERO"

VALID_FILE_STATES = frozenset({
    FILE_ELIGIBLE, FILE_STEERED_ONCE, FILE_RANGED_FOLLOWED, FILE_INSISTED_FULL, FILE_WIDENED_FULL,
    FILE_PASSTHROUGH_CHANGED, FILE_PASSTHROUGH_SMALL, FILE_RESOLVED_ESTIMATED, FILE_RESOLVED_ZERO,
})
ALLOWED_FILE_TRANSITIONS: dict[str, frozenset[str]] = {
    FILE_ELIGIBLE: frozenset({FILE_STEERED_ONCE, FILE_RANGED_FOLLOWED, FILE_PASSTHROUGH_CHANGED, FILE_PASSTHROUGH_SMALL, FILE_RESOLVED_ZERO}),
    FILE_STEERED_ONCE: frozenset({FILE_RANGED_FOLLOWED, FILE_INSISTED_FULL, FILE_PASSTHROUGH_CHANGED, FILE_RESOLVED_ESTIMATED, FILE_RESOLVED_ZERO}),
    FILE_RANGED_FOLLOWED: frozenset({FILE_RANGED_FOLLOWED, FILE_WIDENED_FULL, FILE_PASSTHROUGH_CHANGED, FILE_RESOLVED_ESTIMATED, FILE_RESOLVED_ZERO}),
    FILE_INSISTED_FULL: frozenset({FILE_PASSTHROUGH_CHANGED, FILE_RESOLVED_ZERO}),
    FILE_WIDENED_FULL: frozenset({FILE_PASSTHROUGH_CHANGED, FILE_RESOLVED_ZERO}),
    FILE_PASSTHROUGH_CHANGED: frozenset({FILE_RESOLVED_ZERO}),
    FILE_PASSTHROUGH_SMALL: frozenset({FILE_RESOLVED_ZERO}),
    FILE_RESOLVED_ESTIMATED: frozenset(), FILE_RESOLVED_ZERO: frozenset(),
}

# Thresholds calibrated from break-even extra-turn cost math
MIN_HINT_TOKENS = 2000           # Minimum file size to list in compact_restore Working File Ranges
MIN_STEER_TOKENS = 2500          # Break-even floor for PreToolUse steer on code / ranged files
MIN_HOST_RESTORED_TOKENS = 1000  # Floor when exact file is already in host_restored_files
NONCODE_STEER_FLOOR = 6000       # Higher floor for large unchanged non-code files without outline
RANGE_PAD_LINES = 40             # Context padding lines around pre-compact working spans
MAX_RANGE_FRACTION = 0.60        # Never steer to a range that is already >60% of the file
MAX_OUTLINE_RATIO = 0.33         # Outline must be <=33% of file tokens
MAX_TRACKED_FILES = 32           # Cap per-session ledger size (< 8 KB JSON)
MAX_RESTORE_HINT_FILES = 6       # Max files listed in compact_restore Working File Ranges
MAX_RESTORE_HINT_CHARS = 750     # Char cap for Working File Ranges restore block
MAX_LINE_COUNT_BYTES = 2 * 1024 * 1024
_TAIL_READ_BYTES = 131_072

_CODE_SUFFIXES = frozenset({
    ".py", ".pyi", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts", ".cts",
    ".go", ".rs", ".java", ".kt", ".kts", ".swift", ".c", ".cc", ".cpp", ".cxx",
    ".h", ".hh", ".hpp", ".cs", ".rb", ".php", ".sh", ".bash", ".zsh", ".sql",
})
_MEDIA_OR_BINARY_SUFFIXES = frozenset({
    ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff",
    ".heic", ".heif", ".ico", ".svg", ".pdf", ".zip", ".gz", ".tar", ".tgz",
    ".7z", ".rar", ".mp3", ".mp4", ".mov", ".wav", ".ogg", ".flac", ".avi",
    ".woff", ".woff2", ".ttf", ".otf", ".exe", ".dll", ".so", ".dylib",
    ".pyc", ".sqlite", ".db", ".parquet", ".xlsx", ".xls", ".docx", ".pptx",
})
_HOST_FILE_ATT_TYPES = frozenset({"compact_file_reference", "post_compact_file", "restored_file"})
_MODIFIED_LINE_RE = re.compile(
    r"^\s*[-*]\s+(.+?)(?:\s+\((?:lines?\s*)?(\d+)(?:\s*-\s*(\d+))?\))?(?:\s+\[[^\]]+\])?\s*$",
    re.IGNORECASE,
)


class InvalidTransitionError(ValueError):
    """Raised when a session or file state transition violates the explicit state machine."""


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="surrogatepass")).hexdigest()


def path_key_for(file_path: str) -> str:
    """Stable privacy-safe lookup key for a resolved file path."""
    try:
        resolved = str(Path(file_path).resolve())
    except OSError:
        resolved = str(file_path)
    return _sha256_hex(resolved)[:32]


def _estimate_tokens(text: str) -> int:
    if not text:
        return 0
    try:
        from token_estimate import estimate_host_billed_tokens
        return int(estimate_host_billed_tokens(text))
    except Exception:
        non_ascii = sum(1 for ch in text if ord(ch) > 127)
        return max(1, int(math.ceil((len(text) - non_ascii) / 3.3 + non_ascii)))


def _estimate_tokens_from_bytes(size_bytes: int) -> int:
    return max(1, int(math.ceil(size_bytes / 3.3))) if size_bytes > 0 else 0


def _redact_path(path_str: str) -> str:
    """Redact credentials before any path string reaches disk. Returns '' on refusal."""
    if not path_str:
        return ""
    try:
        from credential_patterns import redact_credentials
        cleaned = redact_credentials(str(path_str))
        if not isinstance(cleaned, str):
            return ""
        # Prefer compact basename or trailing 2 segments to minimize path exposure.
        p = Path(cleaned)
        parts = p.parts
        if len(parts) >= 2:
            return "/".join(parts[-2:])
        return p.name
    except Exception:
        return ""


def _count_lines_fast(file_path: str, size_bytes: int) -> int:
    if size_bytes <= 0:
        return 0
    if size_bytes > MAX_LINE_COUNT_BYTES:
        return max(1, size_bytes // 45)
    try:
        with open(file_path, "rb") as fh:
            data = fh.read(MAX_LINE_COUNT_BYTES)
        n = data.count(b"\n")
        return n + (0 if data.endswith(b"\n") else 1) if data else 0
    except OSError:
        return max(1, size_bytes // 45)


def _merge_ranges(
    ranges: Sequence[Sequence[int]],
    *,
    pad: int = 0,
    max_line: int = 10**7,
) -> list[list[int]]:
    cleaned: list[tuple[int, int]] = []
    for rng in ranges:
        if not isinstance(rng, (list, tuple)) or len(rng) < 2:
            continue
        try:
            a, b = int(rng[0]), int(rng[1])
        except (TypeError, ValueError):
            continue
        if a <= 0 and b <= 0:
            continue  # [0, 0] is whole-file marker, not a working range
        start = max(1, a - pad)
        end = max(start, b + pad)
        if max_line > 0:
            end = min(max_line, end)
        cleaned.append((start, end))
    if not cleaned:
        return []
    cleaned.sort()
    merged: list[list[int]] = [[cleaned[0][0], cleaned[0][1]]]
    for a, b in cleaned[1:]:
        if a <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return merged


def _ranges_line_count(ranges: Sequence[Sequence[int]]) -> int:
    return sum(max(0, int(r[1]) - int(r[0]) + 1) for r in ranges if len(r) >= 2)


def _ranges_from_read_cache(ranges_seen: Any) -> list[list[int]]:
    """Convert read_cache ranges_seen [[offset, limit], ...] into 1-based [start, end] spans."""
    out: list[list[int]] = []
    if not isinstance(ranges_seen, list):
        return out
    for rng in ranges_seen:
        if not isinstance(rng, (list, tuple)) or len(rng) < 2:
            continue
        try:
            off, lim = int(rng[0] or 0), int(rng[1] or 0)
        except (TypeError, ValueError):
            continue
        if off <= 0 and lim <= 0:
            continue
        start = max(1, off)
        end = start + max(1, lim) - 1 if lim > 0 else start + 199
        out.append([start, end])
    return _merge_ranges(out)


def _fsync_dir(path: Path) -> None:
    if os.name != "posix":
        return
    try:
        dfd = os.open(str(path), os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass


def _atomic_write_json(target: Path, payload: Mapping[str, Any]) -> bool:
    """Crash-consistent write: mkstemp(0o600) + flush + fsync + replace + dir fsync."""
    tmp_path: Optional[Path] = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n"
        fd, tmp_str = tempfile.mkstemp(dir=str(target.parent), prefix=f".{target.name}.", suffix=".tmp")
        tmp_path = Path(tmp_str)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                if hasattr(os, "fchmod"):
                    os.fchmod(fh.fileno(), 0o600)
                fh.write(raw)
                fh.flush()
                os.fsync(fh.fileno())
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        os.replace(str(tmp_path), str(target))
        tmp_path = None
        _fsync_dir(target.parent)
        return True
    except OSError:
        return False
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _parse_on_off(raw: Any) -> Optional[str]:
    if isinstance(raw, bool): return "on" if raw else "off"
    if isinstance(raw, str) and raw.strip():
        low = raw.strip().lower()
        if low in ("0", "false", "off", "no", "disabled"): return "off"
        if low in ("1", "true", "on", "yes", "enabled"): return "on"
    return None


def _read_config_key(snapshot_dir: Optional[Path], key: str) -> Any:
    cfg_path = (Path(snapshot_dir) / "config.json") if snapshot_dir is not None else None
    if cfg_path and cfg_path.is_file() and not cfg_path.is_symlink():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(cfg, dict) and key in cfg: return cfg.get(key)
        except (OSError, ValueError): pass
    return None


def resolved_mode(config_flag: Any = None, *, snapshot_dir: Optional[Path] = None, env: Optional[Mapping[str, str]] = None) -> str:
    """Layer 1 restore-time hints: default 'on' (0 extra turns); opt out via env/config."""
    source = os.environ if env is None else env
    for cand in (source.get(ENV_MODE_KEY), config_flag, _read_config_key(snapshot_dir, CONFIG_MODE_KEY)):
        parsed = _parse_on_off(cand)
        if parsed is not None: return parsed
    return "on"


def resolved_steer_mode(config_flag: Any = None, *, snapshot_dir: Optional[Path] = None, env: Optional[Mapping[str, str]] = None) -> str:
    """Layer 2 PreToolUse steer: default 'off' (opt-in; 0.05-0.08% ceiling vs extra-turn risk)."""
    if resolved_mode(snapshot_dir=snapshot_dir, env=env) != "on": return "off"
    source = os.environ if env is None else env
    for cand in (source.get(ENV_STEER_MODE_KEY), config_flag, _read_config_key(snapshot_dir, CONFIG_STEER_MODE_KEY)):
        parsed = _parse_on_off(cand)
        if parsed is not None: return parsed
    return "off"


# ---------------------------------------------------------------------------
# Explicit State Machine Storage
# ---------------------------------------------------------------------------

def _state_dir(snapshot_dir: Path) -> Path:
    return Path(snapshot_dir) / STATE_DIR_NAME


def state_path_for(snapshot_dir: Path, session_id: str) -> Path:
    return _state_dir(snapshot_dir) / f"{_sha256_hex(str(session_id))}.json"


def has_active_ledger(snapshot_dir: Path, session_id: str) -> bool:
    """O(1) fast-path check (~0.05 ms) so non-compacted sessions pay zero overhead."""
    if not session_id or session_id == "unknown":
        return False
    try:
        return state_path_for(snapshot_dir, session_id).is_file()
    except OSError:
        return False


def validate_session_transition(prev_state: str, next_state: str, prev_gen: int, new_gen: int) -> None:
    if prev_state not in VALID_SESSION_STATES or next_state not in VALID_SESSION_STATES:
        raise InvalidTransitionError(f"unknown session state: {prev_state!r} -> {next_state!r}")
    if next_state not in ALLOWED_SESSION_TRANSITIONS[prev_state]:
        raise InvalidTransitionError(f"illegal session transition: {prev_state} -> {next_state}")
    if new_gen <= prev_gen:
        raise InvalidTransitionError(f"generation rollback: {prev_gen} -> {new_gen}")


def validate_file_transition(prev_state: str, next_state: str) -> None:
    if prev_state not in VALID_FILE_STATES or next_state not in VALID_FILE_STATES:
        raise InvalidTransitionError(f"unknown file state: {prev_state!r} -> {next_state!r}")
    if next_state not in ALLOWED_FILE_TRANSITIONS[prev_state]:
        raise InvalidTransitionError(f"illegal file transition: {prev_state} -> {next_state}")


@contextmanager
def _session_lock(snapshot_dir: Path, session_id: str):
    lock_dir = _state_dir(snapshot_dir) / ".locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_file = lock_dir / f"{_sha256_hex(str(session_id))}.lock"
    fd = None
    try:
        fd = os.open(str(lock_file), os.O_CREAT | os.O_RDWR, 0o600)
        if os.name == "posix":
            import fcntl  # noqa: PLC0415
            fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        if fd is not None:
            try:
                if os.name == "posix":
                    import fcntl  # noqa: PLC0415
                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass


def read_ledger(snapshot_dir: Path, session_id: str) -> dict[str, Any]:
    """Read per-session ledger. Missing -> ABSENT; corrupt/symlink/invalid -> FAILED_CLOSED."""
    path = state_path_for(snapshot_dir, session_id)
    try:
        if path.is_symlink():
            return {"state": SESSION_FAILED_CLOSED, "generation": 0, "reason": "symlink", "files": {}}
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(str(path), flags)
        except FileNotFoundError:
            return {"state": SESSION_ABSENT, "generation": 0, "files": {}}
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict) or data.get("state") not in VALID_SESSION_STATES:
            return {"state": SESSION_FAILED_CLOSED, "generation": 0, "reason": "invalid_schema", "files": {}}
        gen = data.get("generation")
        if not isinstance(gen, int) or isinstance(gen, bool) or gen < 0:
            return {"state": SESSION_FAILED_CLOSED, "generation": 0, "reason": "bad_generation", "files": {}}
        files = data.get("files")
        if not isinstance(files, dict):
            return {"state": SESSION_FAILED_CLOSED, "generation": 0, "reason": "bad_files", "files": {}}
        for entry in files.values():
            if not isinstance(entry, dict) or entry.get("file_state") not in VALID_FILE_STATES:
                return {"state": SESSION_FAILED_CLOSED, "generation": 0, "reason": "bad_file_state", "files": {}}
        return data
    except (OSError, ValueError, TypeError):
        return {"state": SESSION_FAILED_CLOSED, "generation": 0, "reason": "unreadable", "files": {}}


# ---------------------------------------------------------------------------
# Pre-Compaction Snapshot & Restore-Time Range Merge
# ---------------------------------------------------------------------------

def _extract_transcript_tail_hints(transcript_path: Optional[Any], *, max_bytes: int = _TAIL_READ_BYTES) -> dict[str, Any]:
    """Bounded O(1) tail read of transcript for edit/read working ranges & host-restored files."""
    out: dict[str, Any] = {
        "boundary_key": "", "boundary_ts": "", "model": "", "host_restored_keys": set(),
        "ranges_by_key": {}, "edited_keys": set(), "prefix_tokens": 0,
    }
    if not transcript_path:
        return out
    try:
        p = Path(transcript_path)
        if p.is_symlink() or not p.is_file():
            return out
        size = p.stat().st_size
        if size <= 0:
            return out
        with p.open("rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
                fh.readline()
            raw_lines = fh.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return out

    records: list[dict[str, Any]] = []
    for line in raw_lines:
        s = line.strip()
        if s.startswith("{"):
            try:
                rec = json.loads(s)
                if isinstance(rec, dict):
                    records.append(rec)
            except ValueError:
                pass

    last_boundary_idx = -1
    for idx, rec in enumerate(records):
        rtype = rec.get("type")
        if rtype == "system" and rec.get("subtype") == "compact_boundary":
            last_boundary_idx = idx
            b_uuid, b_ts = str(rec.get("uuid") or "").strip(), str(rec.get("timestamp") or "").strip()
            out["boundary_key"] = _sha256_hex(f"cb:{b_uuid or b_ts or size}")[:16]
            out["boundary_ts"] = b_ts
        elif rtype == "assistant" and isinstance(rec.get("message"), dict):
            msg = rec["message"]
            if isinstance(msg.get("model"), str) and msg["model"].strip():
                out["model"] = msg["model"].strip()
            usage = msg.get("usage")
            if isinstance(usage, dict):
                pt = int(usage.get("input_tokens") or 0) + int(usage.get("cache_read_input_tokens") or 0) + int(usage.get("cache_creation_input_tokens") or 0)
                if pt > 0:
                    out["prefix_tokens"] = pt
            for blk in (msg.get("content") if isinstance(msg.get("content"), list) else ()):
                if not isinstance(blk, dict) or blk.get("type") != "tool_use":
                    continue
                tname, inp = str(blk.get("name") or ""), blk.get("input")
                if not isinstance(inp, dict):
                    continue
                fp = inp.get("file_path") or inp.get("path")
                if not isinstance(fp, str) or not fp.strip():
                    continue
                pk = path_key_for(fp)
                if tname in ("Edit", "MultiEdit", "Write", "NotebookEdit"):
                    out["edited_keys"].add(pk)
                elif tname == "Read":
                    try:
                        off, lim = int(inp.get("offset") or 0), int(inp.get("limit") or 0)
                    except (TypeError, ValueError):
                        off, lim = 0, 0
                    if off > 0 or lim > 0:
                        start = max(1, off)
                        out["ranges_by_key"].setdefault(pk, []).append([start, start + max(1, lim) - 1 if lim > 0 else start + 199])

    if last_boundary_idx >= 0:
        for rec in records[last_boundary_idx + 1:]:
            if rec.get("type") == "attachment" and isinstance(rec.get("attachment"), dict):
                att = rec["attachment"]
                if str(att.get("type") or "").strip().lower() in _HOST_FILE_ATT_TYPES:
                    for key in ("file_path", "path", "filename"):
                        val = att.get(key)
                        if isinstance(val, str) and val.strip():
                            out["host_restored_keys"].add(path_key_for(val))
    return out


def _make_file_entry(
    pk: str, resolved: str, mtime_ns: int, size_bytes: int, tok_est: int,
    total_lines: int, ranges: list[list[int]], was_edited: bool, host_restored: bool, ts_iso: str,
) -> dict[str, Any]:
    return {
        "path_key": pk, "display_path": _redact_path(resolved), "ext": Path(resolved).suffix.lower(),
        "mtime_ns": mtime_ns, "size_bytes": size_bytes, "tokens_est": tok_est,
        "total_lines": total_lines, "working_ranges": ranges, "was_edited": was_edited,
        "host_restored": host_restored, "file_state": FILE_ELIGIBLE, "steer_strategy": "",
        "steer_tokens": 0, "via": "", "cumulative_ranged_tokens": 0, "ranged_calls": 0,
        "last_tool_use_id": "", "recorded_at": ts_iso,
    }


def _make_session_record(
    sid: str, gen: int, bkey: str, bts: str, model: str, prefix_tokens: int, ts_iso: str, files: dict[str, Any],
) -> dict[str, Any]:
    return {
        "version": 1, "state": SESSION_ACTIVE, "generation": gen, "session_id": sid,
        "session_hash": _sha256_hex(sid)[:16], "boundary_key": bkey, "boundary_ts": bts,
        "model": model, "prefix_tokens": int(prefix_tokens or 0), "recorded_at": ts_iso, "files": files,
    }


def snapshot_from_store(
    snapshot_dir: Path, session_id: str, store: Any,
    *, transcript_path: Optional[Any] = None, now_iso: Optional[str] = None,
) -> dict[str, Any]:
    """Freeze pre-compact file records into POSTCOMPACT_ACTIVE BEFORE file_reads is cleared."""
    sid = str(session_id or "").strip()
    if not sid or sid == "unknown":
        return {"state": SESSION_FAILED_CLOSED, "generation": 0, "files": {}}
    target = state_path_for(snapshot_dir, sid)
    if target.is_symlink():
        return {"state": SESSION_FAILED_CLOSED, "generation": 0, "files": {}}

    file_entries: dict[str, Any] = {}
    edited_paths: set[str] = set()
    if store is not None:
        try:
            file_entries = store.get_all_file_entries() or {}
        except Exception:
            file_entries = {}
        try:
            if hasattr(store, "get_edited_files"):
                edited_paths = {str(Path(p).resolve()) for p in (store.get_edited_files() or ())}
        except Exception:
            edited_paths = set()

    thints = _extract_transcript_tail_hints(transcript_path)
    ts_iso = now_iso or datetime.now(timezone.utc).isoformat()
    ranked = sorted(
        file_entries.items(),
        key=lambda kv: (float(kv[1].get("last_access") or 0.0), int(kv[1].get("size_bytes") or 0)),
        reverse=True,
    )[:MAX_TRACKED_FILES]

    fresh_files: dict[str, dict[str, Any]] = {}
    for raw_path, entry in ranked:
        if not raw_path or not isinstance(entry, dict):
            continue
        try:
            resolved = str(Path(raw_path).resolve())
            if Path(resolved).suffix.lower() in _MEDIA_OR_BINARY_SUFFIXES:
                continue
            st = os.stat(resolved)
        except OSError:
            continue
        mtime_ns = int(entry.get("mtime_ns") or st.st_mtime_ns)
        size_bytes = int(entry.get("size_bytes") or st.st_size)
        if mtime_ns != st.st_mtime_ns or size_bytes != st.st_size:
            if resolved in edited_paths:
                mtime_ns, size_bytes = st.st_mtime_ns, st.st_size
            else:
                continue
        pk = path_key_for(resolved)
        tok_est = max(int(entry.get("tokens_est") or 0), _estimate_tokens_from_bytes(size_bytes))
        total_lines = _count_lines_fast(resolved, size_bytes)
        ranges = _ranges_from_read_cache(entry.get("ranges_seen"))
        if pk in thints["ranges_by_key"]:
            ranges = _merge_ranges(ranges + thints["ranges_by_key"][pk], max_line=total_lines)
        fresh_files[pk] = _make_file_entry(
            pk, resolved, mtime_ns, size_bytes, tok_est, total_lines, ranges,
            (resolved in edited_paths) or (pk in thints["edited_keys"]),
            pk in thints["host_restored_keys"], ts_iso,
        )

    with _session_lock(snapshot_dir, sid):
        prev = read_ledger(snapshot_dir, sid)
        prev_state = str(prev.get("state") or SESSION_ABSENT)
        prev_gen = int(prev.get("generation") or 0)
        prev_files = prev.get("files") if isinstance(prev.get("files"), dict) else {}

        if not fresh_files and prev_state == SESSION_ACTIVE and prev_files:
            changed = False
            merged_files = {k: dict(v) for k, v in prev_files.items()}
            for pk in thints["host_restored_keys"]:
                if pk in merged_files and not merged_files[pk].get("host_restored"):
                    merged_files[pk]["host_restored"] = True
                    changed = True
            new_bkey = thints["boundary_key"] or str(prev.get("boundary_key") or "")
            if new_bkey and new_bkey != str(prev.get("boundary_key") or ""):
                changed = True
            if not changed:
                return prev
            new_gen = prev_gen + 1
            validate_session_transition(prev_state, SESSION_ACTIVE, prev_gen, new_gen)
            updated = dict(
                prev, generation=new_gen, boundary_key=new_bkey,
                boundary_ts=thints["boundary_ts"] or str(prev.get("boundary_ts") or ""),
                model=thints["model"] or str(prev.get("model") or ""),
                prefix_tokens=thints["prefix_tokens"] or int(prev.get("prefix_tokens") or 0),
                files=merged_files,
            )
            return updated if _atomic_write_json(target, updated) else {"state": SESSION_FAILED_CLOSED, "generation": prev_gen, "files": {}}

        if not fresh_files:
            return prev

        bkey = thints["boundary_key"] or _sha256_hex(f"snap:{sid}:{prev_gen + 1}:{sorted(fresh_files)}")[:16]
        if prev_state == SESSION_ACTIVE and str(prev.get("boundary_key") or "") == bkey:
            return prev

        new_gen = prev_gen + 1
        validate_session_transition(prev_state, SESSION_ACTIVE, prev_gen, new_gen)
        record = _make_session_record(
            sid, new_gen, bkey, thints["boundary_ts"], thints["model"], thints["prefix_tokens"], ts_iso, fresh_files,
        )
        return record if _atomic_write_json(target, record) else {"state": SESSION_FAILED_CLOSED, "generation": prev_gen, "files": {}}


def merge_checkpoint_ranges_and_format_hints(
    snapshot_dir: Path, *, session_id: Optional[str], checkpoint_body: str,
    host_restored_files: Sequence[str] = (), boundary_key: str = "", boundary_ts: str = "", model: str = "",
) -> str:
    """Layer 1: merge checkpoint Modified Files ranges into ledger & emit compact restore hints."""
    if not session_id or resolved_mode(snapshot_dir=snapshot_dir) != "on":
        return ""
    sid = str(session_id).strip()
    if not sid or sid == "unknown":
        return ""

    cp_ranges: dict[str, tuple[str, list[list[int]]]] = {}
    in_mod = False
    for raw in str(checkpoint_body or "").splitlines():
        s = raw.strip()
        if s.startswith("## "):
            in_mod = (s[3:].strip().lower() == "modified files")
            continue
        if not in_mod or not s.startswith(("-", "*")):
            continue
        m = _MODIFIED_LINE_RE.match(raw)
        if not m or not m.group(1).strip():
            continue
        fp = m.group(1).strip()
        rngs = [[int(m.group(2)), max(int(m.group(2)), int(m.group(3) or m.group(2)))]] if m.group(2) else []
        cp_ranges[path_key_for(fp)] = (fp, rngs)

    host_keys = {path_key_for(p) for p in (host_restored_files or ()) if p}
    ts_iso = datetime.now(timezone.utc).isoformat()

    with _session_lock(snapshot_dir, sid):
        prev = read_ledger(snapshot_dir, sid)
        prev_state = str(prev.get("state") or SESSION_ABSENT)
        if prev_state == SESSION_FAILED_CLOSED:
            return ""
        prev_gen = int(prev.get("generation") or 0)
        files: dict[str, dict[str, Any]] = {
            k: dict(v) for k, v in (prev.get("files") or {}).items() if isinstance(v, dict)
        }
        changed = False

        for pk, (raw_fp, rngs) in cp_ranges.items():
            if pk in files:
                cur_r = files[pk].get("working_ranges") or []
                merged_r = _merge_ranges(list(cur_r) + rngs, max_line=int(files[pk].get("total_lines") or 10**7))
                if merged_r != cur_r:
                    files[pk]["working_ranges"] = merged_r
                    files[pk]["was_edited"] = True
                    changed = True
            else:
                try:
                    resolved = str(Path(raw_fp).resolve())
                    if Path(resolved).suffix.lower() in _MEDIA_OR_BINARY_SUFFIXES:
                        continue
                    st = os.stat(resolved)
                except OSError:
                    continue
                total_lines = _count_lines_fast(resolved, st.st_size)
                files[pk] = _make_file_entry(
                    pk, resolved, st.st_mtime_ns, st.st_size, _estimate_tokens_from_bytes(st.st_size),
                    total_lines, _merge_ranges(rngs, max_line=total_lines), True, pk in host_keys, ts_iso,
                )
                changed = True

        for pk in host_keys:
            if pk in files and not files[pk].get("host_restored"):
                files[pk]["host_restored"] = True
                changed = True

        if changed and files:
            new_gen = prev_gen + 1
            validate_session_transition(prev_state, SESSION_ACTIVE, prev_gen, new_gen)
            bkey = boundary_key or str(prev.get("boundary_key") or _sha256_hex(f"cp:{sid}:{new_gen}")[:16])
            record = _make_session_record(
                sid, new_gen, bkey, boundary_ts or str(prev.get("boundary_ts") or ""),
                model or str(prev.get("model") or ""), int(prev.get("prefix_tokens") or 0),
                str(prev.get("recorded_at") or ts_iso), files,
            )
            _atomic_write_json(state_path_for(snapshot_dir, sid), record)

    candidates: list[tuple[int, str, str]] = []
    for entry in files.values():
        tok, dpath = int(entry.get("tokens_est") or 0), str(entry.get("display_path") or "").strip()
        if not dpath:
            continue
        tlines, wr = int(entry.get("total_lines") or 0), entry.get("working_ranges") or []
        if entry.get("host_restored") and tok >= MIN_HOST_RESTORED_TOKENS:
            candidates.append((-tok, dpath, f"- {dpath} (~{tok:,} tok): unchanged copy already restored by compaction"))
        elif wr and tok >= MIN_HINT_TOKENS and tlines > 0:
            padded = _merge_ranges(wr, pad=RANGE_PAD_LINES, max_line=tlines)
            if padded and (_ranges_line_count(padded) / float(tlines)) <= MAX_RANGE_FRACTION:
                first_a, first_b = padded[0]
                span_desc = ", ".join(f"L{a}-{b}" for a, b in wr[:3])
                candidates.append((-tok, dpath, f"- {dpath} (~{tok:,} tok, {tlines} lines): active {span_desc} -> Read(offset={first_a}, limit={first_b - first_a + 1})"))

    if not candidates:
        return ""
    candidates.sort()
    out_lines = [
        "## Working File Ranges",
        "Use ranged Read(offset, limit) for large pre-compact files instead of re-reading them whole:",
    ]
    used_chars = sum(len(x) + 1 for x in out_lines)
    for _, _, ln in candidates[:MAX_RESTORE_HINT_FILES]:
        if used_chars + len(ln) + 1 > MAX_RESTORE_HINT_CHARS:
            break
        out_lines.append(ln)
        used_chars += len(ln) + 1
    return "\n".join(out_lines) if len(out_lines) > 2 else ""


# ---------------------------------------------------------------------------
# Layer 2: PreToolUse(Read) Zero-Loss Soft Steering
# ---------------------------------------------------------------------------

_FAST_DEF_RE = re.compile(
    r"^(?:[ \t]{0,4})(?:(?:async\s+)?(?:def|class)\s+[A-Za-z_]\w*|"
    r"(?:export\s+)?(?:default\s+)?(?:async\s+)?(?:function|class|interface|type)\s+[A-Za-z_]\w*|"
    r"(?:pub\s+)?(?:fn|struct|enum|trait|impl|func)\s+(?:\([^)]*\)\s*)?[A-Za-z_]\w*)"
)


def _build_code_outline(file_path: str, max_chars: int) -> Optional[str]:
    """Zero-import <1ms outline of top-level/class definitions with line ranges."""
    try:
        st = os.stat(file_path)
        if st.st_size <= 0 or st.st_size > MAX_LINE_COUNT_BYTES:
            return None
        lines = Path(file_path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    defs = [(i, (ln.strip()[:93].rstrip() + "..." if len(ln.strip()) > 96 else ln.strip()))
            for i, ln in enumerate(lines, start=1) if _FAST_DEF_RE.match(ln)]
    if not defs:
        return None
    total, out, used = len(lines), [], 0
    for i, (ln_no, sig) in enumerate(defs):
        end_ln = (defs[i + 1][0] - 1) if i + 1 < len(defs) else total
        row = f"L{ln_no}-{max(ln_no, end_ln)}  {sig}"
        if used + len(row) + 1 > max_chars:
            out.append(f"... (+{len(defs) - i} more definitions)")
            break
        out.append(row); used += len(row) + 1
    return "\n".join(out) if out else None


def _build_steer_payload(
    file_path: str,
    entry: Mapping[str, Any],
    *,
    max_context_chars: int,
) -> Optional[dict[str, Any]]:
    """Build zero-loss steering message for an eligible large unchanged post-compact re-read."""
    tok_est = int(entry.get("tokens_est") or 0)
    tlines = int(entry.get("total_lines") or 0)
    ext = str(entry.get("ext") or Path(file_path).suffix.lower())
    if ext in _MEDIA_OR_BINARY_SUFFIXES:
        return None
    name = str(entry.get("display_path") or Path(file_path).name)
    wr = entry.get("working_ranges") or []
    is_code = ext in _CODE_SUFFIXES

    # Strategy 1: exact unchanged file already restored by host compaction
    if entry.get("host_restored") and tok_est >= MIN_HOST_RESTORED_TOKENS:
        reason = (
            f"{name} (~{tok_est:,} tok) is unchanged and was already restored by compaction. "
            "Use Read(offset, limit) for specific lines, Edit directly, or re-issue Read for the full file."
        )
        ctx_lines = [
            f"[Token Optimizer] Post-compact re-read guide: {name} (~{tok_est:,} tok, {tlines} lines) "
            "is byte-identical to the copy restored by compaction in this epoch.",
        ]
        if wr and tlines > 0:
            padded = _merge_ranges(wr, pad=RANGE_PAD_LINES, max_line=tlines)
            if padded:
                a, b = padded[0]
                ctx_lines.append(f"Pre-compact working range: Read(offset={a}, limit={b - a + 1}).")
        ctx_lines.append("Re-issue Read with no offset/limit if you still need the full file.")
        context = "\n".join(ctx_lines)
        return {"strategy": "host_restored", "reason": reason, "context": context}

    # Strategy 2: pre-compact working ranges cover a focused slice (<= 60% of file)
    if wr and tok_est >= MIN_STEER_TOKENS and tlines > 0:
        padded = _merge_ranges(wr, pad=RANGE_PAD_LINES, max_line=tlines)
        if padded and (_ranges_line_count(padded) / float(tlines)) <= MAX_RANGE_FRACTION:
            a, b = padded[0]
            lim = b - a + 1
            suggestions = ", ".join(f"Read(offset={x}, limit={y - x + 1})" for x, y in padded[:3])
            reason = (
                f"{name} (~{tok_est:,} tok, {tlines} lines) is unchanged since before compaction. "
                f"Use {suggestions} for your working range, or re-issue Read for the full file."
            )
            ctx_lines = [
                f"[Token Optimizer] Post-compact re-read guide for {name} (~{tok_est:,} tok, {tlines} lines, unchanged):",
                f"Suggested ranged read: {suggestions}",
                "Re-issue Read with no offset/limit if you need the entire file.",
            ]
            if is_code:
                rem = max_context_chars - sum(len(x) + 1 for x in ctx_lines) - 40
                if rem >= 220:
                    outline = _build_code_outline(file_path, min(1100, rem))
                    if outline:
                        ctx_lines.append("")
                        ctx_lines.append("Outline (line ranges):")
                        ctx_lines.append(outline)
            context = "\n".join(ctx_lines)
            if len(context) <= max_context_chars:
                return {"strategy": "working_range", "reason": reason, "context": context}

    # Strategy 3: large unchanged code file -> outline with exact line numbers
    if is_code and tok_est >= MIN_STEER_TOKENS:
        header = (
            f"[Token Optimizer] Post-compact re-read guide for {name} (~{tok_est:,} tok, {tlines} lines, unchanged).\n"
            "Use Read(offset, limit) on the target symbol range below, or re-issue Read for the full file:"
        )
        rem = max_context_chars - len(header) - 20
        if rem >= 220:
            outline = _build_code_outline(file_path, rem)
            if outline:
                context = f"{header}\n{outline}"
                out_tok = _estimate_tokens(context)
                if out_tok <= int(tok_est * MAX_OUTLINE_RATIO) and len(context) <= max_context_chars:
                    reason = (
                        f"{name} (~{tok_est:,} tok) is unchanged since before compaction; "
                        "outline shown so you can Read(offset, limit). Re-issue Read for the full file."
                    )
                    return {"strategy": "code_outline", "reason": reason, "context": context}

    return None


def check_pretool_read(
    snapshot_dir: Path, *, session_id: str, file_path: str, offset: int, limit: int,
    mode: str, tool_use_id: str = "", max_context_chars: int = 2400,
) -> Optional[dict[str, Any]]:
    """PreToolUse(Read) entrypoint: zero-loss soft steer on large unchanged post-compact re-reads."""
    try:
        if not has_active_ledger(snapshot_dir, session_id) or resolved_mode(snapshot_dir=snapshot_dir) != "on":
            return None
        pk, tuid = path_key_for(file_path), str(tool_use_id or "").strip()

        with _session_lock(snapshot_dir, session_id):
            data = read_ledger(snapshot_dir, session_id)
            if data.get("state") != SESSION_ACTIVE:
                return None
            files = data.get("files")
            if not isinstance(files, dict) or pk not in files:
                return None
            entry = dict(files[pk])
            fstate = str(entry.get("file_state") or "")
            if fstate not in VALID_FILE_STATES or (tuid and str(entry.get("last_tool_use_id") or "") == tuid):
                return None

            def _commit(updated_entry: dict[str, Any]) -> bool:
                prev_gen = int(data.get("generation") or 0)
                new_gen = prev_gen + 1
                validate_session_transition(SESSION_ACTIVE, SESSION_ACTIVE, prev_gen, new_gen)
                new_files = dict(files)
                new_files[pk] = updated_entry
                return _atomic_write_json(state_path_for(snapshot_dir, session_id), dict(data, generation=new_gen, files=new_files))

            def _transition_allow(next_st: str) -> None:
                validate_file_transition(fstate, next_st)
                entry["file_state"], entry["last_tool_use_id"] = next_st, tuid
                _commit(entry)

            try:
                st = os.stat(file_path)
            except OSError:
                return None
            if int(entry.get("mtime_ns") or 0) != st.st_mtime_ns or int(entry.get("size_bytes") or 0) != st.st_size:
                if fstate != FILE_PASSTHROUGH_CHANGED and FILE_PASSTHROUGH_CHANGED in ALLOWED_FILE_TRANSITIONS[fstate]:
                    _transition_allow(FILE_PASSTHROUGH_CHANGED)
                return None

            if offset > 0 or limit > 0:
                if fstate in (FILE_ELIGIBLE, FILE_STEERED_ONCE, FILE_RANGED_FOLLOWED):
                    validate_file_transition(fstate, FILE_RANGED_FOLLOWED)
                    tlines = max(1, int(entry.get("total_lines") or 1))
                    ftok = int(entry.get("tokens_est") or _estimate_tokens_from_bytes(st.st_size))
                    slice_lines = limit if limit > 0 else max(1, tlines - max(0, offset - 1))
                    slice_tok = min(ftok, max(40, int(math.ceil(ftok * (slice_lines / float(tlines))))))
                    if not entry.get("via"):
                        entry["via"] = "pretool_steer" if fstate == FILE_STEERED_ONCE else "restore_hint"
                    entry["file_state"] = FILE_RANGED_FOLLOWED
                    entry["cumulative_ranged_tokens"] = int(entry.get("cumulative_ranged_tokens") or 0) + slice_tok
                    entry["ranged_calls"] = int(entry.get("ranged_calls") or 0) + 1
                    entry["last_tool_use_id"] = tuid
                    _commit(entry)
                return None

            if fstate == FILE_STEERED_ONCE:
                _transition_allow(FILE_INSISTED_FULL)
                return None
            if fstate == FILE_RANGED_FOLLOWED:
                _transition_allow(FILE_WIDENED_FULL)
                return None
            if fstate != FILE_ELIGIBLE or mode in ("warn", "shadow") or resolved_steer_mode(snapshot_dir=snapshot_dir) != "on":
                return None

            payload = _build_steer_payload(file_path, entry, max_context_chars=max_context_chars)
            if payload is None:
                _transition_allow(FILE_PASSTHROUGH_SMALL)
                return None
            steer_tok = _estimate_tokens(payload["reason"]) + _estimate_tokens(payload["context"])
            if steer_tok >= int(int(entry.get("tokens_est") or 0) * 0.45):
                _transition_allow(FILE_PASSTHROUGH_SMALL)
                return None

            validate_file_transition(FILE_ELIGIBLE, FILE_STEERED_ONCE)
            entry.update(
                file_state=FILE_STEERED_ONCE, steer_strategy=payload["strategy"],
                steer_tokens=steer_tok, via="pretool_steer", last_tool_use_id=tuid,
            )
            if not _commit(entry):
                return None
            return {"reason": payload["reason"], "context": payload["context"], "strategy": payload["strategy"], "steer_tokens": steer_tok}
    except Exception:
        return None


# Lazy off-hot-path facades so hot-path callers stay SQLite-free.
def resolve(*a, **kw):
    import postcompact_reread_savings as _p; return _p.resolve(*a, **kw)  # noqa: E702,PLC0415

def summarize_from_db(*a, **kw):
    import postcompact_reread_savings as _p; return _p.summarize_from_db(*a, **kw)  # noqa: E702,PLC0415

def pilot_entry(*a, **kw):
    import postcompact_reread_savings as _p; return _p.pilot_entry(*a, **kw)  # noqa: E702,PLC0415

def format_pilot_line(*a, **kw):
    import postcompact_reread_savings as _p; return _p.format_pilot_line(*a, **kw)  # noqa: E702,PLC0415

def print_savings_line(*a, **kw):
    import postcompact_reread_savings as _p; return _p.print_savings_line(*a, **kw)  # noqa: E702,PLC0415
