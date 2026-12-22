#!/usr/bin/env python3
"""Generalized archive capacity reservation and active-session pointer retention.

Protects every delivered recovery key (Bash, Read, built-in Grep/Glob, MCP) for
its promised active-session lifetime without reusing the MCP key format for
unrelated content. Unreferenced silent archives remain reclaimable under age
and aggregate file/byte caps. Under capacity pressure, existing delivered
pointers stay intact and new results are delivered raw.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat as stat_mod
import time
from pathlib import Path
from typing import Any, Callable, Optional, Tuple

from refetch_fingerprint import (
    ARGS_HASH_KEY,
    matches_archive,
    pinned_key,
    read_archive,
    unique_location,
)

RETENTION_HOURS_DEFAULT = 168  # A resumed conversation still points at its copies.
RETENTION_MAX_FILES_DEFAULT = 1000
RETENTION_MAX_BYTES_DEFAULT = 104_857_600  # 100 MiB
ACTIVE_GRACE_SECONDS_DEFAULT = 86_400
CLEANUP_INTERVAL_SECONDS_DEFAULT = 60
LOCK_SWEEP_STALE_SECONDS = 10.25
RECLAIM_SWEEP_STALE_SECONDS = 300.0

_KEY_RE = re.compile(r"^[a-zA-Z0-9_][a-zA-Z0-9_-]{0,127}\Z")
_PROTECTED_PREFIXES = (
    b'{"protected": true,',
    b'{"protected":true,',
    b'{"protected": true}',
    b'{"protected":true}',
)
_UNPROTECTED_PREFIXES = (
    b'{"protected": false,',
    b'{"protected":false,',
    b'{"protected": false}',
    b'{"protected":false}',
)
_UNSET = object()
_MAX_READ_ENTRY_BYTES = 8 * 1024 * 1024
_SMALL_JSON_CHECK_BYTES = 262_144


def LeaseLock(*args: Any, **kwargs: Any) -> Any:
    """Loaded on first use: most hook calls never need a lock from here."""
    from hook_runtime import LeaseLock as _LeaseLock
    return _LeaseLock(*args, **kwargs)


def int_env(name: str, default: int) -> int:
    """Read a non-negative integer from the environment without heavy imports."""
    try:
        value = int(os.environ.get(name, str(default)))
        return value if value >= 0 else default
    except (TypeError, ValueError):
        return default


def effective_snapshot_dir(default_dir: Path) -> Path:
    """Resolve the active snapshot dir, honoring per-call env overrides."""
    if os.environ.get("TOKEN_OPTIMIZER_SNAPSHOT_DIR", "").strip():
        from plugin_env import resolve_snapshot_dir
        return resolve_snapshot_dir()
    return default_dir


def archive_tree_usage(session_dir: Path) -> Tuple[int, int]:
    """Return (regular-file count, bytes) without following symlinks."""
    files = 0
    total_bytes = 0
    for root, dirnames, filenames in os.walk(session_dir, followlinks=False):
        root_path = Path(root)
        dirnames[:] = [
            name for name in dirnames
            if not (root_path / name).is_symlink()
        ]
        for name in filenames:
            path = root_path / name
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                files += 1
                total_bytes += os.lstat(path).st_size
            except OSError:
                continue
    return files, total_bytes


def sweep_stale_lock_candidates(
    archive_root: Path,
    *,
    lock_stale_s: float = LOCK_SWEEP_STALE_SECONDS,
    reclaim_stale_s: float = RECLAIM_SWEEP_STALE_SECONDS,
) -> None:
    """Best-effort sweep of orphan lease candidate and reclaim artifacts."""
    locks_dir = archive_root / ".locks"
    try:
        entries = list(locks_dir.iterdir())
    except (OSError, ValueError):
        return
    now = time.time()
    candidate_cutoff = now - lock_stale_s
    reclaim_cutoff = now - reclaim_stale_s
    for entry in entries:
        if ".lease.candidate-" in entry.name:
            cutoff = candidate_cutoff
        elif ".lease.reclaim-" in entry.name:
            cutoff = reclaim_cutoff
        else:
            continue
        try:
            if entry.is_dir():
                continue
            if entry.stat().st_mtime < cutoff:
                entry.unlink()
        except OSError:
            pass


def mark_session_active(session_dir: Path) -> None:
    """Refresh the bounded activity heartbeat used by aggregate cleanup."""
    marker = session_dir / ".active"
    try:
        if marker.is_symlink():
            return
        marker.touch(mode=0o600, exist_ok=True)
        os.chmod(marker, 0o600)
    except OSError:
        pass


def session_is_active(session_dir: Path) -> bool:
    """True while the session's .active heartbeat is within active grace."""
    grace = int_env(
        "TOKEN_OPTIMIZER_ARCHIVE_ACTIVE_GRACE_SECONDS",
        ACTIVE_GRACE_SECONDS_DEFAULT,
    )
    try:
        marker = session_dir / ".active"
        return (
            not marker.is_symlink()
            and marker.is_file()
            and time.time() - os.lstat(marker).st_mtime <= grace
        )
    except OSError:
        return True


def _read_entry_bytes(path: Path, limit: int = _MAX_READ_ENTRY_BYTES) -> Optional[bytes]:
    """Bounded no-follow read of a regular file."""
    try:
        st = os.lstat(path)
        if not stat_mod.S_ISREG(st.st_mode) or st.st_size > limit:
            return None
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(path), flags)
        with os.fdopen(fd, "rb") as fh:
            raw = fh.read(limit + 1)
        return raw if len(raw) <= limit else None
    except OSError:
        return None


def classify_entry_protection(path: Path) -> str:
    """Classify an existing archive file as 'protected', 'unprotected', or 'unknown'.

    Fail-safe: any transient open/read error, non-regular file, symlink,
    oversized entry, or malformed JSON returns 'unknown' so callers never
    overwrite or prune an entry whose protection could not be verified.
    """
    if pinned_key(path.stem):
        return "protected"
    try:
        st = os.lstat(path)
        if not stat_mod.S_ISREG(st.st_mode):
            return "unknown"
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(path), flags)
        with os.fdopen(fd, "rb") as fh:
            head = fh.read(2048)
            stripped = head.lstrip()
            if stripped.startswith(_PROTECTED_PREFIXES):
                return "protected"
            if st.st_size > _SMALL_JSON_CHECK_BYTES and stripped.startswith(_UNPROTECTED_PREFIXES):
                return "unprotected"
            cap = _SMALL_JSON_CHECK_BYTES if st.st_size <= _SMALL_JSON_CHECK_BYTES else _MAX_READ_ENTRY_BYTES
            if st.st_size > cap:
                return "unknown"
            raw = head + fh.read(cap - len(head) + 1)
            if len(raw) > cap:
                return "unknown"
            try:
                data = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
                return "unknown" if b'"protected"' in raw else "unprotected"
            if not isinstance(data, dict):
                return "unprotected"
            return "protected" if data.get("protected") is True else "unprotected"
    except Exception:
        return "unknown"


def is_protected_entry(path: Path) -> bool:
    """True when ``path`` is verified as a protected recovery entry."""
    return classify_entry_protection(path) == "protected"


def _read_entry_json(path: Path) -> Optional[dict]:
    """Bounded no-follow read of an existing archive entry JSON."""
    raw = _read_entry_bytes(path, _MAX_READ_ENTRY_BYTES)
    if raw is None:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _existing_entry_valid_for_consumer(
    entry_path: Path,
    data: dict,
    safe_response: str,
    *,
    tool_name: str,
    truncated: bool = False,
    expected_runtime: Optional[str] = None,
    expected_host_key: Optional[str] = None,
    expected_args_hash: Any = _UNSET,
) -> bool:
    """Reuse the consumer's full identity and integrity validation."""
    if (
        not isinstance(data, dict)
        or data.get("response") != safe_response
        or bool(data.get("truncated")) != bool(truncated)
        or data.get("tool_name") != tool_name
    ):
        return False
    key = entry_path.stem
    sid = entry_path.parent.name
    if pinned_key(key):
        runtime = (
            expected_runtime
            or os.environ.get("TOKEN_OPTIMIZER_RUNTIME", "").strip()
            or data.get("runtime")
        )
        if not runtime or not matches_archive(data, key, sid, runtime):
            return False
        if expected_host_key is not None and data.get("host_key") != expected_host_key:
            return False
        if expected_args_hash is not _UNSET and data.get(ARGS_HASH_KEY) != expected_args_hash:
            return False
        try:
            read_archive(entry_path, key)
        except Exception:
            return False
        return True
    if not matches_archive(data, key, sid, expected_runtime or data.get("runtime")):
        return False
    if data.get("session_id", sid) != sid:
        return False
    digest = data.get("response_sha256") or data.get("content_sha256")
    if digest and digest != hashlib.sha256(safe_response.encode("utf-8")).hexdigest():
        return False
    if (
        data.get("chars", len(safe_response)) != len(safe_response)
        and not data.get("truncated")
        and not (
            data.get("archived_from") == "PostToolUse"
            and ("[REDACTED" in safe_response or " REDACTED:" in safe_response)
        )
    ):
        return False
    return True


def entry_conflict_status(
    entry_path: Path,
    safe_response: str,
    *,
    tool_name: str,
    truncated: bool = False,
    runtime: Optional[str] = None,
    host_key: Optional[str] = None,
    args_hash: Any = _UNSET,
) -> str:
    """Classify an existing archive path before any write.

    Returns one of:
      - ``"none"``: path does not exist.
      - ``"unsafe"``: symlink, non-regular file, or hard-linked entry.
      - ``"unknown"``: unreadable or unverified entry; preserve and decline.
      - ``"unreferenced"``: verified non-protected entry (safe to replace).
      - ``"identical_protected"``: existing protected entry passing full
        consumer validation for the same response.
      - ``"conflict_protected"``: existing protected entry that differs or
        fails consumer validation. Never overwrite.
    """
    try:
        st = os.lstat(entry_path)
    except FileNotFoundError:
        return "none"
    except OSError:
        return "unsafe"
    if not stat_mod.S_ISREG(st.st_mode) or getattr(st, "st_nlink", 1) > 1:
        return "unsafe"
    prot = classify_entry_protection(entry_path)
    if prot == "unknown":
        return "unknown"
    if prot == "unprotected":
        return "unreferenced"
    data = _read_entry_json(entry_path)
    if data is not None and _existing_entry_valid_for_consumer(
        entry_path,
        data,
        safe_response,
        tool_name=tool_name,
        truncated=truncated,
        expected_runtime=runtime,
        expected_host_key=host_key,
        expected_args_hash=args_hash,
    ):
        return "identical_protected"
    return "conflict_protected"


def serialize_entry(
    meta: dict,
    safe_response: str,
    *,
    protected: bool,
    is_mcp: bool = False,
) -> str:
    """Serialize an archive entry, placing ``protected`` first for O(1) checks."""
    if is_mcp:
        return json.dumps({**meta, "response": safe_response})
    payload: dict[str, Any] = {"protected": bool(protected)}
    for k, v in meta.items():
        if k != "protected":
            payload[k] = v
    payload["response"] = safe_response
    return json.dumps(payload)


def _same_dir(a: Path, b: Optional[Path]) -> bool:
    if b is None:
        return False
    try:
        return a.samefile(b)
    except OSError:
        return a == b


def prune_session_entries(
    session_dir: Path,
    *,
    cutoff: Optional[float] = None,
    files_needed: int = 0,
    bytes_needed: int = 0,
    drop_index_fn: Optional[Callable[[Path, Any], None]] = None,
) -> None:
    """Prune oldest unreferenced entries without evicting any protected pointer."""
    entries: list[tuple[float, Path, int]] = []
    try:
        candidates = list(session_dir.glob("*.json"))
    except OSError:
        return
    for path in candidates:
        try:
            if pinned_key(path.stem) or path.is_symlink() or not path.is_file():
                continue
            st = os.lstat(path)
            entries.append((st.st_mtime, path, st.st_size))
        except OSError:
            continue
    entries.sort(key=lambda item: item[0])
    removed_files = 0
    removed_bytes = 0
    evicted = []
    for mtime, path, size in entries:
        expired = cutoff is not None and mtime < cutoff
        needed = (
            removed_files < max(0, files_needed)
            or removed_bytes < max(0, bytes_needed)
        )
        if not expired and not needed:
            continue
        # Never prune protected or unreadable/unknown entries while active.
        if classify_entry_protection(path) != "unprotected":
            continue
        try:
            path.unlink()
            evicted.append((path.stem,))
            removed_files += 1
            removed_bytes += size
        except OSError:
            continue
    if not evicted:
        return
    if drop_index_fn is not None:
        drop_index_fn(session_dir, evicted)

    manifest = session_dir / "manifest.jsonl"
    try:
        if manifest.is_symlink() or not manifest.is_file():
            return
        retained = {path.stem for path in session_dir.glob("*.json")}
        lines: list[str] = []
        for line in manifest.read_text(encoding="utf-8").splitlines():
            try:
                record = json.loads(line)
                if record.get("tool_use_id") in retained:
                    lines.append(line)
            except (TypeError, json.JSONDecodeError):
                continue
        if not lines:
            manifest.unlink()
            return
        import tempfile
        fd, tmp_path = tempfile.mkstemp(
            prefix=".manifest.", suffix=".tmp", dir=str(session_dir), text=True
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write("\n".join(lines) + "\n")
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, manifest)
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
    except (OSError, ValueError):
        pass


def _prune_with_optional_lock(
    archive_root: Path, session_dir: Path, *, is_held: bool,
    lock_cls: Any, lock_path_fn: Callable[[Path, str], Path],
    cutoff: Optional[float] = None, files_needed: int = 0, bytes_needed: int = 0,
    drop_index_fn: Optional[Callable[[Path, Any], None]] = None,
) -> bool:
    lock = None
    if not is_held:
        lock = lock_cls(lock_path_fn(archive_root, session_dir.name), acquire_timeout=0, durable=False)
        if not lock.acquire():
            return False
    try:
        prune_session_entries(
            session_dir, cutoff=cutoff, files_needed=files_needed,
            bytes_needed=bytes_needed, drop_index_fn=drop_index_fn,
        )
        return True
    finally:
        if lock is not None:
            lock.release()


def cleanup_old_archives(
    *,
    max_age_hours: Optional[int] = None, skip_session_id: Optional[str] = None,
    usage: Optional[list[int]] = None,
    archive_roots_fn: Callable[[], list[Path]],
    lock_path_fn: Callable[[Path, str], Path],
    sanitize_sid_fn: Callable[[Optional[str]], str],
    usage_fn: Callable[[Path], Tuple[int, int]] = archive_tree_usage,
    drop_index_fn: Optional[Callable[[Path, Any], None]] = None,
    lock_cls: Any = LeaseLock, held_session_dir: Optional[Path] = None,
    lock_stale_s: float = LOCK_SWEEP_STALE_SECONDS,
    reclaim_stale_s: float = RECLAIM_SWEEP_STALE_SECONDS,
    headroom_files: int = 0, headroom_bytes: int = 0,
) -> int:
    """Delete expired archives and enforce aggregate file/byte caps."""
    if max_age_hours is None:
        max_age_hours = int_env("TOKEN_OPTIMIZER_ARCHIVE_RETENTION_HOURS", RETENTION_HOURS_DEFAULT)
    max_files = int_env("TOKEN_OPTIMIZER_ARCHIVE_RETENTION_MAX_FILES", RETENTION_MAX_FILES_DEFAULT)
    max_bytes = int_env("TOKEN_OPTIMIZER_ARCHIVE_RETENTION_MAX_BYTES", RETENTION_MAX_BYTES_DEFAULT)
    hf, hb = max(0, int(headroom_files or 0)), max(0, int(headroom_bytes or 0))
    can_fit = (not max_files or hf <= max_files) and (not max_bytes or hb <= max_bytes)
    eff_max_files = max(0, max_files - (hf if can_fit else 0)) if max_files > 0 else 0
    eff_max_bytes = max(0, max_bytes - (hb if can_fit else 0)) if max_bytes > 0 else 0
    cutoff = time.time() - (max_age_hours * 3600)
    removed = 0
    skip_sid = sanitize_sid_fn(skip_session_id) if skip_session_id else None
    sessions: list[tuple[float, Path, Path, int, int, bool]] = []
    for archive_root in archive_roots_fn():
        if not archive_root.exists() or archive_root.is_symlink():
            continue
        sweep_stale_lock_candidates(archive_root, lock_stale_s=lock_stale_s, reclaim_stale_s=reclaim_stale_s)
        try:
            candidates = list(archive_root.iterdir())
        except OSError:
            continue
        for session_dir in candidates:
            if session_dir.name.startswith(".") or session_dir.is_symlink() or not session_dir.is_dir():
                continue
            is_held = _same_dir(session_dir, held_session_dir)
            protected = is_held or (skip_sid is not None and session_dir.name == skip_sid) or session_is_active(session_dir)
            try:
                mtime = os.lstat(session_dir).st_mtime
                if protected:
                    _prune_with_optional_lock(
                        archive_root, session_dir, is_held=is_held, lock_cls=lock_cls,
                        lock_path_fn=lock_path_fn, cutoff=cutoff, drop_index_fn=drop_index_fn,
                    )
                elif mtime < cutoff:
                    lock = lock_cls(lock_path_fn(archive_root, session_dir.name), acquire_timeout=0, durable=False)
                    if lock.acquire():
                        try:
                            if not session_is_active(session_dir):
                                import shutil
                                shutil.rmtree(session_dir, ignore_errors=True)
                                if not session_dir.exists():
                                    if drop_index_fn is not None:
                                        drop_index_fn(session_dir, None)
                                    removed += 1
                                    continue
                        finally:
                            lock.release()
                file_count, byte_count = usage_fn(session_dir)
                sessions.append((mtime, archive_root, session_dir, file_count, byte_count, protected))
            except OSError:
                pass
    total_files = sum(item[3] for item in sessions)
    total_bytes = sum(item[4] for item in sessions)
    for _mtime, archive_root, session_dir, file_count, byte_count, protected in sorted(sessions, key=lambda i: i[0]):
        if not ((max_files > 0 and total_files > eff_max_files) or (max_bytes > 0 and total_bytes > eff_max_bytes)):
            break
        if protected:
            before_files, before_bytes = usage_fn(session_dir)
            if _prune_with_optional_lock(
                archive_root, session_dir, is_held=_same_dir(session_dir, held_session_dir),
                lock_cls=lock_cls, lock_path_fn=lock_path_fn,
                files_needed=max(0, total_files - eff_max_files) if max_files > 0 else 0,
                bytes_needed=max(0, total_bytes - eff_max_bytes) if max_bytes > 0 else 0,
                drop_index_fn=drop_index_fn,
            ):
                after_files, after_bytes = usage_fn(session_dir)
                total_files -= max(0, before_files - after_files)
                total_bytes -= max(0, before_bytes - after_bytes)
            continue
        lock = lock_cls(lock_path_fn(archive_root, session_dir.name), acquire_timeout=0, durable=False)
        if not lock.acquire():
            continue
        try:
            if session_is_active(session_dir):
                continue
            import shutil
            shutil.rmtree(session_dir, ignore_errors=True)
            if not session_dir.exists():
                if drop_index_fn is not None:
                    drop_index_fn(session_dir, None)
                removed += 1
                total_files -= file_count
                total_bytes -= byte_count
        except OSError:
            pass
        finally:
            lock.release()
    if usage is not None:
        usage[:] = [total_files, total_bytes]
    return removed


def _within_caps(files: int, size: int) -> bool:
    cap = int_env("TOKEN_OPTIMIZER_ARCHIVE_RETENTION_MAX_FILES", RETENTION_MAX_FILES_DEFAULT)
    limit = int_env("TOKEN_OPTIMIZER_ARCHIVE_RETENTION_MAX_BYTES", RETENTION_MAX_BYTES_DEFAULT)
    return (not cap or files <= cap) and (not limit or size <= limit)


def _run_cleanup_for_usage(
    cleanup_fn: Callable[..., int], session_id: str, usage: list[int],
    held_session_dir: Optional[Path], headroom_files: int = 0, headroom_bytes: int = 0,
) -> None:
    kwargs: dict[str, Any] = {"skip_session_id": session_id, "usage": usage}
    if held_session_dir is not None:
        kwargs["held_session_dir"] = held_session_dir
    if headroom_files or headroom_bytes:
        kwargs["headroom_files"] = headroom_files
        kwargs["headroom_bytes"] = headroom_bytes
    try:
        cleanup_fn(**kwargs)
        return
    except TypeError:
        pass
    if held_session_dir is not None:
        try:
            cleanup_fn(skip_session_id=session_id, usage=usage, held_session_dir=held_session_dir)
            return
        except TypeError:
            pass
    cleanup_fn(skip_session_id=session_id, usage=usage)


def _eval_need(
    reserve: Optional[Tuple[int, int]],
    existing_files: int,
    existing_bytes: int,
    need_fn: Optional[Callable[[], Tuple[int, int, int, int]]],
) -> Tuple[int, int, int, int]:
    if need_fn is not None:
        return need_fn()
    assert reserve is not None
    return reserve[0], reserve[1], existing_files, existing_bytes


def cleanup_archives_if_due(
    session_id: str,
    *,
    reserve: Optional[Tuple[int, int]] = None,
    existing_files: int = 0,
    existing_bytes: int = 0,
    snapshot_dir: Path,
    cleanup_fn: Callable[..., int],
    atomic_write_fn: Callable[[Path, Any], None],
    lock_cls: Any = LeaseLock,
    held_session_dir: Optional[Path] = None,
    need_fn: Optional[Callable[[], Tuple[int, int, int, int]]] = None,
    publish_fn: Optional[Callable[[], bool]] = None,
) -> bool:
    """Hold the aggregate cleanup lease across capacity reservation and publication."""
    interval = int_env(
        "TOKEN_OPTIMIZER_ARCHIVE_CLEANUP_INTERVAL_SECONDS",
        CLEANUP_INTERVAL_SECONDS_DEFAULT,
    )
    snap = effective_snapshot_dir(snapshot_dir)
    try:
        snap.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError:
        return False
    reserving = reserve is not None or need_fn is not None
    marker = snap / ".archive-cleanup.last"
    lock_kwargs: dict[str, Any] = {"acquire_timeout": 0, "durable": False}
    if reserving:
        lock_kwargs["cohort_throttle"] = False
        lock_kwargs["reclaim_released"] = True
    lock = lock_cls(snap / ".archive-cleanup.lease", **lock_kwargs)
    if not lock.acquire():
        return False
    try:
        usage: list[int] = []
        stamp = 0.0
        from_cache = False
        try:
            if not marker.is_symlink() and marker.is_file() and marker.stat().st_size < 256:
                loaded_stamp, files, size = json.loads(marker.read_bytes())
                if (
                    0 <= time.time() - loaded_stamp < interval
                    and type(files) is int and files >= 0
                    and type(size) is int and size >= 0
                ):
                    stamp = loaded_stamp
                    usage = [files, size]
                    from_cache = True
        except (OSError, ValueError, TypeError):
            pass
        if not usage:
            stamp = time.time()
            hf = hb = 0
            if reserving:
                rf, rb, ef, eb = _eval_need(reserve, existing_files, existing_bytes, need_fn)
                hf = max(0, rf - max(0, ef))
                hb = max(0, rb - max(0, eb))
            _run_cleanup_for_usage(
                cleanup_fn, session_id, usage, held_session_dir, hf, hb
            )
            if not usage:
                return False
        elif not reserving:
            return True

        accepted = True
        if reserving:
            rf, rb, ef, eb = _eval_need(reserve, existing_files, existing_bytes, need_fn)
            delta_files = max(0, rf - max(0, ef))
            delta_bytes = max(0, rb - max(0, eb))
            cand_files = usage[0] + delta_files
            cand_bytes = usage[1] + delta_bytes
            accepted = _within_caps(cand_files, cand_bytes)
            if not accepted and from_cache:
                usage = []
                stamp = time.time()
                _run_cleanup_for_usage(
                    cleanup_fn, session_id, usage, held_session_dir,
                    delta_files, delta_bytes,
                )
                if not usage:
                    return False
                rf, rb, ef, eb = _eval_need(reserve, existing_files, existing_bytes, need_fn)
                delta_files = max(0, rf - max(0, ef))
                delta_bytes = max(0, rb - max(0, eb))
                cand_files = usage[0] + delta_files
                cand_bytes = usage[1] + delta_bytes
                accepted = _within_caps(cand_files, cand_bytes)
            if accepted:
                if publish_fn is not None and not publish_fn():
                    atomic_write_fn(marker, [stamp, *usage])
                    return False
                usage = [cand_files, cand_bytes]
        atomic_write_fn(marker, [stamp, *usage])
        return accepted
    except (OSError, ValueError, TypeError):
        return False
    finally:
        lock.release()


def _rollback_entry(entry_path: Path, prior_bytes: Optional[bytes], had_prior: bool) -> None:
    try:
        if had_prior and prior_bytes is not None:
            import tempfile
            fd, tmp_path = tempfile.mkstemp(
                prefix=f".{entry_path.name}.", suffix=".rb", dir=str(entry_path.parent)
            )
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(prior_bytes)
                os.chmod(tmp_path, 0o600)
                os.replace(tmp_path, entry_path)
            except Exception:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
        else:
            entry_path.unlink()
    except OSError:
        pass


def _make_need_fn(
    entry_path: Path,
    archive_dir: Path,
    serialized_len: int,
    manifest_path: Optional[Path] = None,
    manifest_len: int = 0,
) -> Callable[[], Tuple[int, int, int, int]]:
    targets = (
        (entry_path, manifest_path, archive_dir / ".active")
        if manifest_path is not None
        else (entry_path, archive_dir / ".active")
    )

    def _need() -> Tuple[int, int, int, int]:
        ex_files = ex_bytes = 0
        try:
            st = os.lstat(entry_path)
            if stat_mod.S_ISREG(st.st_mode):
                ex_files, ex_bytes = 1, st.st_size
        except OSError:
            pass
        missing = sum(not p.exists() for p in targets)
        return missing + ex_files, serialized_len + manifest_len, ex_files, ex_bytes
    return _need


def _verified_on_disk(entry_path: Path, expected_bytes: bytes) -> bool:
    return (
        entry_path.is_file()
        and not entry_path.is_symlink()
        and entry_path.stat().st_size == len(expected_bytes)
        and entry_path.read_bytes() == expected_bytes
    )


def _write_entry_leased(
    *,
    archive_dir: Path,
    session_id: str,
    key: str,
    meta: dict,
    safe_response: str,
    protected: bool,
    is_mcp: bool,
    snapshot_dir: Path,
    ensure_dir_fn: Callable[[Path], bool],
    lock_path_fn: Callable[[Path, str], Path],
    reserve_fn: Callable[..., bool],
    atomic_write_fn: Callable[[Path, Any], None],
    append_manifest_fn: Callable[[Path, dict], None],
    lock_cls: Any = LeaseLock,
    require_snapshot_parent: bool = False,
    verify_fn: Optional[Callable[[Path], bool]] = None,
    on_skip_cleanup: Optional[Callable[[], Any]] = None,
) -> bool:
    if not key or not _KEY_RE.fullmatch(key):
        return False
    if is_mcp and (not protected or not pinned_key(key)):
        return False
    if not is_mcp and pinned_key(key):
        return False
    if archive_dir.parent.is_symlink():
        return False
    session_lock = lock_cls(
        lock_path_fn(archive_dir.parent, session_id),
        acquire_timeout=0, cohort_throttle=False, reclaim_released=True, durable=False,
    )
    if not session_lock.acquire():
        return False
    try:
        snap = effective_snapshot_dir(snapshot_dir)
        if require_snapshot_parent and archive_dir.parent.parent != snap:
            return False
        if not ensure_dir_fn(archive_dir):
            return False
        if protected and not unique_location(archive_dir, key):
            return False
        entry_path = archive_dir / f"{key}.json"
        manifest_path = archive_dir / "manifest.jsonl"
        prior_bytes: Optional[bytes] = None
        if protected:
            status = entry_conflict_status(
                entry_path, safe_response,
                tool_name=str(meta.get("tool_name") or ""),
                truncated=bool(meta.get("truncated")),
                runtime=meta.get("runtime"),
                host_key=meta.get("host_key") if is_mcp else None,
                args_hash=meta.get(ARGS_HASH_KEY) if is_mcp else _UNSET,
            )
            if status in ("unsafe", "unknown", "conflict_protected"):
                return False
            if status == "identical_protected":
                if verify_fn is not None:
                    try:
                        if not verify_fn(entry_path):
                            return False
                    except Exception:
                        return False
                mark_session_active(archive_dir)
                return session_is_active(archive_dir)
            if status == "unreferenced":
                prior_bytes = _read_entry_bytes(entry_path)
                if prior_bytes is None:
                    return False
        else:
            try:
                st = os.lstat(entry_path)
                if not stat_mod.S_ISREG(st.st_mode) or getattr(st, "st_nlink", 1) > 1:
                    return False
                if classify_entry_protection(entry_path) != "unprotected":
                    if on_skip_cleanup is not None:
                        try:
                            on_skip_cleanup()
                        except Exception:
                            pass
                    return False
            except FileNotFoundError:
                pass
            except OSError:
                return False

        serialized = serialize_entry(meta, safe_response, protected=protected, is_mcp=is_mcp)
        serialized_bytes = serialized.encode("utf-8")
        manifest_bytes = len((json.dumps(meta) + "\n").encode("utf-8"))
        need_fn = _make_need_fn(
            entry_path, archive_dir, len(serialized_bytes), manifest_path, manifest_bytes
        )
        rf, rb, ef, eb = need_fn()

        def _publish() -> bool:
            had_prior = entry_path.exists()
            if had_prior and classify_entry_protection(entry_path) != "unprotected":
                return False
            try:
                atomic_write_fn(entry_path, serialized)
                if protected:
                    if not _verified_on_disk(entry_path, serialized_bytes):
                        _rollback_entry(entry_path, prior_bytes, had_prior)
                        return False
                    if is_mcp:
                        read_archive(entry_path, key)
                    if verify_fn is not None and not verify_fn(entry_path):
                        _rollback_entry(entry_path, prior_bytes, had_prior)
                        return False
                    mark_session_active(archive_dir)
                    if not session_is_active(archive_dir):
                        _rollback_entry(entry_path, prior_bytes, had_prior)
                        return False
                else:
                    mark_session_active(archive_dir)
                append_manifest_fn(manifest_path, meta)
                return True
            except Exception:
                if protected:
                    _rollback_entry(entry_path, prior_bytes, had_prior)
                return False

        return bool(reserve_fn(
            session_id, reserve=(rf, rb), existing_files=ef, existing_bytes=eb,
            held_session_dir=archive_dir, need_fn=need_fn, publish_fn=_publish,
        ))
    except OSError:
        return False
    finally:
        session_lock.release()


def write_protected_entry(**kwargs: Any) -> bool:
    """Atomically reserve capacity, publish, and verify a protected recovery entry."""
    return _write_entry_leased(protected=True, **kwargs)


def write_unprotected_entry(**kwargs: Any) -> bool:
    """Reserve capacity and write an unreferenced (reclaimable) silent archive."""
    kwargs.setdefault("require_snapshot_parent", True)
    return _write_entry_leased(protected=False, is_mcp=False, **kwargs)


def protect_existing_entry(
    entry_path: Path,
    *,
    session_id: str,
    key: str,
    tool_name: str,
    expected_response: str,
    snapshot_dir: Path,
) -> bool:
    """Reserve capacity and mark an existing verified archive entry as protected."""
    import archive_result as ar

    try:
        if not key or not _KEY_RE.fullmatch(key) or pinned_key(key):
            return False
        archive_dir = entry_path.parent
        if archive_dir.is_symlink() or archive_dir.parent.is_symlink():
            return False
        session_lock = ar.LeaseLock(
            ar._session_lock_path(archive_dir.parent, session_id),
            acquire_timeout=0, cohort_throttle=False, reclaim_released=True, durable=False,
        )
        if not session_lock.acquire():
            return False
        try:
            if not unique_location(archive_dir, key):
                return False
            status = entry_conflict_status(
                entry_path, expected_response, tool_name=tool_name, truncated=False
            )
            if status in ("none", "unsafe", "unknown", "conflict_protected"):
                return False
            if status == "identical_protected":
                mark_session_active(archive_dir)
                return session_is_active(archive_dir)
            data = _read_entry_json(entry_path)
            if (
                not isinstance(data, dict)
                or data.get("response") != expected_response
                or data.get("tool_name") != tool_name
                or data.get("truncated")
            ):
                return False
            meta = {k: v for k, v in data.items() if k not in ("response", "protected")}
            serialized = serialize_entry(meta, expected_response, protected=True, is_mcp=False)
            serialized_bytes = serialized.encode("utf-8")
            need_fn = _make_need_fn(entry_path, archive_dir, len(serialized_bytes))

            def _publish() -> bool:
                try:
                    ar._atomic_write_json(entry_path, serialized)
                    if not _verified_on_disk(entry_path, serialized_bytes):
                        return False
                    mark_session_active(archive_dir)
                    return session_is_active(archive_dir)
                except Exception:
                    return False

            rf, rb, ef, eb = need_fn()
            return cleanup_archives_if_due(
                session_id, reserve=(rf, rb), existing_files=ef, existing_bytes=eb,
                snapshot_dir=snapshot_dir, cleanup_fn=ar.cleanup_old_archives,
                atomic_write_fn=ar._atomic_write_json, lock_cls=ar.LeaseLock,
                held_session_dir=archive_dir, need_fn=need_fn, publish_fn=_publish,
            )
        finally:
            session_lock.release()
    except Exception:
        return False
