#!/usr/bin/env python3
"""Generalized archive capacity reservation and active-session pointer retention.

Protects every delivered recovery key (Bash, Read, built-in Grep/Glob, MCP) for
its promised active-session lifetime without reusing the MCP key format for
unrelated content. Unreferenced silent archives remain reclaimable under age
and aggregate file/byte caps. Under capacity pressure, existing delivered
pointers stay intact and new results are delivered raw.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat as stat_mod
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Optional, Tuple

from hook_runtime import LeaseLock
from plugin_env import resolve_snapshot_dir
from refetch_fingerprint import pinned_key, unique_location

RETENTION_HOURS_DEFAULT = 24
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
_MAX_READ_ENTRY_BYTES = 8 * 1024 * 1024
_SMALL_JSON_CHECK_BYTES = 262_144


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


def is_protected_entry(path: Path) -> bool:
    """True for every delivered recovery key (MCP pinned or marked protected).

    Protected non-MCP entries are serialized with ``"protected": true`` as the
    first JSON key, so detection is O(1) and cannot be spoofed by content
    inside the ``"response"`` field.
    """
    try:
        if pinned_key(path.stem):
            return True
        st = os.lstat(path)
        if not stat_mod.S_ISREG(st.st_mode):
            return False
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(path), flags)
        try:
            with os.fdopen(fd, "rb") as fh:
                head = fh.read(2048)
                stripped = head.lstrip()
                if stripped.startswith(_PROTECTED_PREFIXES):
                    return True
                if st.st_size <= _SMALL_JSON_CHECK_BYTES:
                    rest = fh.read(_SMALL_JSON_CHECK_BYTES - len(head) + 1)
                    raw = head + rest
                    if b'"protected"' not in raw:
                        return False
                    data = json.loads(raw.decode("utf-8"))
                    return isinstance(data, dict) and data.get("protected") is True
                resp_pos = head.find(b'"response"')
                if resp_pos > 0:
                    prefix = head[:resp_pos]
                    if b'"protected": true' in prefix or b'"protected":true' in prefix:
                        return True
        except Exception:
            return False
    except OSError:
        return False
    return False


def _read_entry_json(path: Path) -> Optional[dict]:
    """Bounded no-follow read of an existing archive entry JSON."""
    try:
        st = os.lstat(path)
        if not stat_mod.S_ISREG(st.st_mode) or st.st_size > _MAX_READ_ENTRY_BYTES:
            return None
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(path), flags)
        with os.fdopen(fd, "rb") as fh:
            raw = fh.read(_MAX_READ_ENTRY_BYTES + 1)
        if len(raw) > _MAX_READ_ENTRY_BYTES:
            return None
        data = json.loads(raw.decode("utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def entry_conflict_status(
    entry_path: Path,
    safe_response: str,
    *,
    tool_name: str,
    truncated: bool = False,
) -> str:
    """Classify an existing archive path before any write.

    Returns one of:
      - ``"none"``: path does not exist.
      - ``"unsafe"``: symlink, non-regular file, or hard-linked entry.
      - ``"unreferenced"``: existing non-protected entry (safe to replace).
      - ``"identical_protected"``: existing protected entry with identical bytes.
      - ``"conflict_protected"``: existing protected entry with different bytes
        (or unreadable protected entry). Never overwrite.
    """
    try:
        st = os.lstat(entry_path)
    except FileNotFoundError:
        return "none"
    except OSError:
        return "unsafe"
    if not stat_mod.S_ISREG(st.st_mode) or getattr(st, "st_nlink", 1) > 1:
        return "unsafe"
    if not is_protected_entry(entry_path):
        return "unreferenced"
    data = _read_entry_json(entry_path)
    if (
        isinstance(data, dict)
        and data.get("response") == safe_response
        and bool(data.get("truncated")) == bool(truncated)
        and data.get("tool_name") == tool_name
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
    if protected and not is_mcp:
        payload: dict[str, Any] = {"protected": True}
        payload.update(meta)
        payload["response"] = safe_response
        return json.dumps(payload)
    return json.dumps({**meta, "response": safe_response})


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
        # Never prune any delivered recovery key while its session is active.
        if is_protected_entry(path):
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


def cleanup_old_archives(
    *,
    max_age_hours: Optional[int] = None,
    skip_session_id: Optional[str] = None,
    usage: Optional[list[int]] = None,
    archive_roots_fn: Callable[[], list[Path]],
    lock_path_fn: Callable[[Path, str], Path],
    sanitize_sid_fn: Callable[[Optional[str]], str],
    usage_fn: Callable[[Path], Tuple[int, int]] = archive_tree_usage,
    drop_index_fn: Optional[Callable[[Path, Any], None]] = None,
    lock_cls: Any = LeaseLock,
    held_session_dir: Optional[Path] = None,
    lock_stale_s: float = LOCK_SWEEP_STALE_SECONDS,
    reclaim_stale_s: float = RECLAIM_SWEEP_STALE_SECONDS,
) -> int:
    """Delete expired archives and enforce aggregate file/byte caps.

    Active sessions are never removed and their delivered recovery keys are
    never pruned. Unreferenced entries in active sessions and expired/excess
    inactive session directories remain reclaimable.
    """
    if max_age_hours is None:
        max_age_hours = int_env(
            "TOKEN_OPTIMIZER_ARCHIVE_RETENTION_HOURS",
            RETENTION_HOURS_DEFAULT,
        )
    max_files = int_env(
        "TOKEN_OPTIMIZER_ARCHIVE_RETENTION_MAX_FILES",
        RETENTION_MAX_FILES_DEFAULT,
    )
    max_bytes = int_env(
        "TOKEN_OPTIMIZER_ARCHIVE_RETENTION_MAX_BYTES",
        RETENTION_MAX_BYTES_DEFAULT,
    )
    cutoff = time.time() - (max_age_hours * 3600)
    removed = 0
    skip_sid = sanitize_sid_fn(skip_session_id) if skip_session_id else None
    sessions: list[tuple[float, Path, Path, int, int, bool]] = []
    for archive_root in archive_roots_fn():
        if not archive_root.exists() or archive_root.is_symlink():
            continue
        sweep_stale_lock_candidates(
            archive_root, lock_stale_s=lock_stale_s, reclaim_stale_s=reclaim_stale_s
        )
        try:
            candidates = list(archive_root.iterdir())
        except OSError:
            continue
        for session_dir in candidates:
            if session_dir.name.startswith("."):
                continue
            if session_dir.is_symlink() or not session_dir.is_dir():
                continue
            is_held = _same_dir(session_dir, held_session_dir)
            protected = (
                is_held
                or (skip_sid is not None and session_dir.name == skip_sid)
                or session_is_active(session_dir)
            )
            try:
                mtime = os.lstat(session_dir).st_mtime
                if protected:
                    if is_held:
                        prune_session_entries(
                            session_dir, cutoff=cutoff, drop_index_fn=drop_index_fn
                        )
                    else:
                        lock = lock_cls(
                            lock_path_fn(archive_root, session_dir.name),
                            acquire_timeout=0, durable=False,
                        )
                        if lock.acquire():
                            try:
                                prune_session_entries(
                                    session_dir, cutoff=cutoff, drop_index_fn=drop_index_fn
                                )
                            finally:
                                lock.release()
                elif mtime < cutoff:
                    lock = lock_cls(
                        lock_path_fn(archive_root, session_dir.name),
                        acquire_timeout=0, durable=False,
                    )
                    if lock.acquire():
                        try:
                            if not session_is_active(session_dir):
                                shutil.rmtree(session_dir, ignore_errors=True)
                                if not session_dir.exists():
                                    if drop_index_fn is not None:
                                        drop_index_fn(session_dir, None)
                                    removed += 1
                                    continue
                        finally:
                            lock.release()
                file_count, byte_count = usage_fn(session_dir)
                sessions.append((
                    mtime,
                    archive_root,
                    session_dir,
                    file_count,
                    byte_count,
                    protected,
                ))
            except OSError:
                pass
    total_files = sum(item[3] for item in sessions)
    total_bytes = sum(item[4] for item in sessions)
    for _mtime, archive_root, session_dir, file_count, byte_count, protected in sorted(
        sessions, key=lambda item: item[0]
    ):
        over_files = max_files > 0 and total_files > max_files
        over_bytes = max_bytes > 0 and total_bytes > max_bytes
        if not (over_files or over_bytes):
            break
        if protected:
            is_held = _same_dir(session_dir, held_session_dir)
            lock = None
            if not is_held:
                lock = lock_cls(
                    lock_path_fn(archive_root, session_dir.name),
                    acquire_timeout=0, durable=False,
                )
                if not lock.acquire():
                    continue
            try:
                before_files, before_bytes = usage_fn(session_dir)
                prune_session_entries(
                    session_dir,
                    files_needed=max(0, total_files - max_files) if max_files > 0 else 0,
                    bytes_needed=max(0, total_bytes - max_bytes) if max_bytes > 0 else 0,
                    drop_index_fn=drop_index_fn,
                )
                after_files, after_bytes = usage_fn(session_dir)
                total_files -= max(0, before_files - after_files)
                total_bytes -= max(0, before_bytes - after_bytes)
            finally:
                if lock is not None:
                    lock.release()
            continue
        lock = lock_cls(
            lock_path_fn(archive_root, session_dir.name),
            acquire_timeout=0, durable=False,
        )
        if not lock.acquire():
            continue
        try:
            if session_is_active(session_dir):
                continue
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
    cap = int_env(
        "TOKEN_OPTIMIZER_ARCHIVE_RETENTION_MAX_FILES",
        RETENTION_MAX_FILES_DEFAULT,
    )
    limit = int_env(
        "TOKEN_OPTIMIZER_ARCHIVE_RETENTION_MAX_BYTES",
        RETENTION_MAX_BYTES_DEFAULT,
    )
    return (not cap or files <= cap) and (not limit or size <= limit)


def _run_cleanup_for_usage(
    cleanup_fn: Callable[..., int],
    session_id: str,
    usage: list[int],
    held_session_dir: Optional[Path],
) -> None:
    if held_session_dir is not None:
        try:
            cleanup_fn(
                skip_session_id=session_id,
                usage=usage,
                held_session_dir=held_session_dir,
            )
            return
        except TypeError:
            pass
    cleanup_fn(skip_session_id=session_id, usage=usage)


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
) -> bool:
    """Rebase capacity reservations during scheduled sweeps; resweep on pressure."""
    interval = int_env(
        "TOKEN_OPTIMIZER_ARCHIVE_CLEANUP_INTERVAL_SECONDS",
        CLEANUP_INTERVAL_SECONDS_DEFAULT,
    )
    snap = effective_snapshot_dir(snapshot_dir)
    try:
        snap.mkdir(parents=True, exist_ok=True, mode=0o700)
    except OSError:
        return False
    marker = snap / ".archive-cleanup.last"
    lock_kwargs: dict[str, Any] = {"acquire_timeout": 0, "durable": False}
    if reserve is not None:
        lock_kwargs["cohort_throttle"] = False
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
            _run_cleanup_for_usage(cleanup_fn, session_id, usage, held_session_dir)
            if not usage:
                return False
        elif not reserve:
            return True

        accepted = True
        if reserve:
            res_files, res_bytes = reserve
            delta_files = res_files if from_cache else max(0, res_files - max(0, existing_files))
            delta_bytes = res_bytes if from_cache else max(0, res_bytes - max(0, existing_bytes))
            cand_files = usage[0] + delta_files
            cand_bytes = usage[1] + delta_bytes
            accepted = _within_caps(cand_files, cand_bytes)
            if not accepted and from_cache:
                # Reclaim any unreferenced/inactive entries before declining.
                usage = []
                stamp = time.time()
                _run_cleanup_for_usage(cleanup_fn, session_id, usage, held_session_dir)
                if not usage:
                    return False
                delta_files = max(0, res_files - max(0, existing_files))
                delta_bytes = max(0, res_bytes - max(0, existing_bytes))
                cand_files = usage[0] + delta_files
                cand_bytes = usage[1] + delta_bytes
                accepted = _within_caps(cand_files, cand_bytes)
            if accepted:
                usage = [cand_files, cand_bytes]
        atomic_write_fn(marker, [stamp, *usage])
        return accepted
    except (OSError, ValueError, TypeError):
        return False
    finally:
        lock.release()


def write_protected_entry(
    *,
    archive_dir: Path,
    session_id: str,
    key: str,
    meta: dict,
    safe_response: str,
    is_mcp: bool,
    snapshot_dir: Path,
    ensure_dir_fn: Callable[[Path], bool],
    lock_path_fn: Callable[[Path, str], Path],
    reserve_fn: Callable[..., bool],
    atomic_write_fn: Callable[[Path, Any], None],
    append_manifest_fn: Callable[[Path, dict], None],
    lock_cls: Any = LeaseLock,
    require_snapshot_parent: bool = False,
) -> bool:
    """Atomically reserve capacity, write, and verify a protected recovery entry.

    Returns True only when the entry is durably on disk, verified byte-for-byte,
    protected for the active session, and safe against same-ID overwrites.
    Returns False on any contention, collision, or capacity pressure so the
    caller delivers the result raw.
    """
    if not key or not _KEY_RE.fullmatch(key):
        return False
    if is_mcp and not pinned_key(key):
        return False
    if not is_mcp and pinned_key(key):
        return False
    if archive_dir.parent.is_symlink():
        return False
    session_lock = lock_cls(
        lock_path_fn(archive_dir.parent, session_id),
        acquire_timeout=0, cohort_throttle=False, durable=False,
    )
    if not session_lock.acquire():
        return False
    try:
        snap = effective_snapshot_dir(snapshot_dir)
        if require_snapshot_parent and archive_dir.parent.parent != snap:
            return False
        if not ensure_dir_fn(archive_dir):
            return False
        if not unique_location(archive_dir, key):
            return False
        entry_path = archive_dir / f"{key}.json"
        manifest_path = archive_dir / "manifest.jsonl"
        status = entry_conflict_status(
            entry_path,
            safe_response,
            tool_name=str(meta.get("tool_name") or ""),
            truncated=bool(meta.get("truncated")),
        )
        if status in ("unsafe", "conflict_protected"):
            return False
        if status == "identical_protected":
            mark_session_active(archive_dir)
            return session_is_active(archive_dir)

        existing_files = 0
        existing_bytes = 0
        if status == "unreferenced":
            try:
                existing_files = 1
                existing_bytes = os.lstat(entry_path).st_size
            except OSError:
                return False

        serialized = serialize_entry(meta, safe_response, protected=True, is_mcp=is_mcp)
        serialized_bytes = serialized.encode("utf-8")
        manifest_bytes = len((json.dumps(meta) + os.linesep).encode("utf-8"))
        missing_files = sum(
            not p.exists() for p in (entry_path, manifest_path, archive_dir / ".active")
        )
        reserve = (missing_files + existing_files, len(serialized_bytes) + manifest_bytes)
        if not reserve_fn(
            session_id,
            reserve=reserve,
            existing_files=existing_files,
            existing_bytes=existing_bytes,
            held_session_dir=archive_dir,
        ):
            return False

        mark_session_active(archive_dir)
        if not session_is_active(archive_dir):
            return False

        atomic_write_fn(entry_path, serialized)
        if (
            not entry_path.is_file()
            or entry_path.is_symlink()
            or entry_path.stat().st_size != len(serialized_bytes)
            or entry_path.read_bytes() != serialized_bytes
        ):
            return False
        append_manifest_fn(manifest_path, meta)
        return True
    except OSError:
        return False
    finally:
        session_lock.release()


def protect_existing_entry(
    entry_path: Path,
    *,
    session_id: str,
    key: str,
    tool_name: str,
    expected_response: str,
    snapshot_dir: Path,
) -> bool:
    """Reserve capacity and mark an existing verified archive entry as protected.

    Used when a built-in replacement emitter (Grep/Glob) runs against an
    already-written archive file. Fails open (returns False) on lock contention,
    conflict, or capacity pressure so the caller delivers raw output.
    """
    import archive_result as ar

    try:
        if not key or not _KEY_RE.fullmatch(key) or pinned_key(key):
            return False
        archive_dir = entry_path.parent
        if archive_dir.is_symlink() or archive_dir.parent.is_symlink():
            return False
        session_lock = ar.LeaseLock(
            ar._session_lock_path(archive_dir.parent, session_id),
            acquire_timeout=0, cohort_throttle=False, durable=False,
        )
        if not session_lock.acquire():
            return False
        try:
            if not unique_location(archive_dir, key):
                return False
            status = entry_conflict_status(
                entry_path, expected_response, tool_name=tool_name, truncated=False
            )
            if status in ("none", "unsafe", "conflict_protected"):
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
            existing_bytes = os.lstat(entry_path).st_size
            meta = {k: v for k, v in data.items() if k not in ("response", "protected")}
            serialized = serialize_entry(meta, expected_response, protected=True, is_mcp=False)
            serialized_bytes = serialized.encode("utf-8")
            missing_files = sum(not p.exists() for p in (archive_dir / ".active",))
            reserve = (missing_files + 1, len(serialized_bytes))
            snap = snapshot_dir
            if not cleanup_archives_if_due(
                session_id,
                reserve=reserve,
                existing_files=1,
                existing_bytes=existing_bytes,
                snapshot_dir=snap,
                cleanup_fn=ar.cleanup_old_archives,
                atomic_write_fn=ar._atomic_write_json,
                lock_cls=ar.LeaseLock,
                held_session_dir=archive_dir,
            ):
                return False
            mark_session_active(archive_dir)
            if not session_is_active(archive_dir):
                return False
            ar._atomic_write_json(entry_path, serialized)
            return (
                entry_path.is_file()
                and not entry_path.is_symlink()
                and entry_path.stat().st_size == len(serialized_bytes)
                and entry_path.read_bytes() == serialized_bytes
            )
        finally:
            session_lock.release()
    except Exception:
        return False
