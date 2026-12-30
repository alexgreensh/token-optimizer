"""Durable, idempotent background job queue and coalesced worker (Speed Step 5).

Extends the session-store spool pattern to cover generic background work
(deferred SQLite clears, savings/accounting writes, session rollups, and
session-store spool drains) under one coalesced lease-locked worker.

Contract guarantees:
- Bounded, versioned (v=1) JSON records carrying runtime, session_id,
  generation, seq, event_id, kind, payload, and ts.
- Private directories (0o700), exclusive temp creation (O_CREAT | O_EXCL, 0o600),
  atomic os.replace() publication, and optional fsync for durable savings jobs.
- Receipt-based consumer deduplication (SQLite ``bg_job_receipts`` table):
  a crash between DB commit and file unlink leaves exactly ONE ledger entry.
- Single coalesced worker per snapshot dir via lease file + PID liveness
  (no per-event fork storm).
- Saturation fallback (> HIGH_WATER pending jobs) and explicit cloud/sandbox
  synchronous fallback (when a detached worker cannot outlive an ephemeral VM).
- Consent/opt-out guard on analytics/savings consumers.
- Python 3.9 compatible.
"""
from __future__ import annotations

import json
import os
import sys
import time
from itertools import islice
from pathlib import Path

QUEUE_VERSION = 1
HIGH_WATER = 32
MAX_RECORD_BYTES = 262_144
WORKER_LEASE_SECONDS = 30.0
WORKER_MAX_RUN_SECONDS = 15.0
WORKER_IDLE_PASSES = 6  # about 3 seconds of growing waits
HOOK_FALLBACK_BUDGET_S = 0.04
ABANDONED_WRITING_AGE_S = 86_400.0
WORKER_HUNG_SECONDS = 600.0  # nobody can take the lock from a worker that hangs, so it ends itself
LEASE_WRITE_GRACE_S = 2.0  # a new lease is empty until its owner writes the pid
STUCK_JOB_AGE_S = 86_400.0  # a job still raising after a day is set aside as failed
FINISHED_KEEP_S = 30 * 86_400.0  # failed jobs and savings receipts


def _queue_dir(snapshot_dir: Path) -> Path:
    return Path(snapshot_dir) / "session-store" / ".bg-queue"


def _lease_path(snapshot_dir: Path) -> Path:
    return Path(snapshot_dir) / "session-store" / ".bg-worker.lease"


def _is_ephemeral_vm() -> bool:
    """True when a detached worker may vanish with the VM (cloud/Cowork)."""
    env = os.environ
    if not (
        env.get("CLAUDE_CODE_REMOTE", "").strip()
        or env.get("CLAUDE_CODE_REMOTE_SESSION_ID", "").strip()
        or env.get("CLAUDE_CODE_CONTAINER_ID", "").strip()
        or env.get("CLAUDE_CODE_IS_COWORK", "").strip()
        or env.get("TOKEN_OPTIMIZER_REMOTE_HOST", "").strip()
        or env.get("TOKEN_OPTIMIZER_CLOUD_KIT_VERSION", "").strip()
    ):
        re_mod = sys.modules.get("runtime_env")
        if re_mod is None:
            return False
        try:
            return bool(re_mod.is_claude_code_cloud() or re_mod.is_cowork())
        except Exception:
            return False
    try:
        from runtime_env import is_claude_code_cloud, is_cowork
        return bool(is_claude_code_cloud() or is_cowork())
    except Exception:
        return bool(
            env.get("CLAUDE_CODE_REMOTE", "").strip().lower() in ("1", "true", "yes", "on")
            or env.get("CLAUDE_CODE_REMOTE_SESSION_ID", "").strip()
        )


def _consent_allows(runtime: str) -> bool:
    """True when the runtime has not opted out via consent --reset."""
    try:
        from plugin_env import runtime_opted_out
        if runtime_opted_out(runtime or "claude"):
            return False
    except Exception:
        pass
    try:
        from runtime_env import runtime_home_for
        cfg_path = runtime_home_for(runtime or "claude") / "token-optimizer" / "config.json"
        if cfg_path.is_file():
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(cfg, dict):
                if cfg.get("v5_welcome_shown") is False or cfg.get("enterprise_consent_shown") is False:
                    return False
    except Exception:
        pass
    return True


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        from _measure.lease_candidate_cleanup import owner_is_gone
        return not owner_is_gone(pid)
    except Exception:
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False


def _pending_count_at_least(directory: Path, threshold: int) -> bool:
    try:
        with os.scandir(directory) as entries:
            count = 0
            for entry in entries:
                if entry.name.endswith(".pending"):
                    count += 1
                    if count >= threshold:
                        return True
    except OSError:
        return False
    return False


def _fsync_dir(directory: Path) -> None:
    """Fsync parent directory on POSIX so durable atomic rename survives power loss."""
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


def publish_job(
    snapshot_dir: Path,
    kind: str,
    payload: dict[str, Any],
    *,
    runtime: str = "claude",
    session_id: str = "",
    generation: int = 0,
    seq: int = 0,
    event_id: Optional[str] = None,
    durable: bool = False,
    spawn_worker: bool = True,
    allow_inline_drain: bool = False,
) -> Optional[str]:
    """Publish one versioned job atomically and optionally poke the worker.

    Returns the unique ``event_id`` on success. Raises ``OSError`` if disk I/O
    fails (surface saturation/disk-full rather than silently dropping savings).
    """
    qdir = _queue_dir(snapshot_dir)
    qdir.mkdir(parents=True, exist_ok=True, mode=0o700)
    eid = event_id or os.urandom(16).hex()
    record = {
        "v": QUEUE_VERSION,
        "id": eid,
        "runtime": str(runtime or "claude")[:32],
        "session_id": str(session_id or "")[:128],
        "generation": int(generation),
        "seq": int(seq),
        "kind": str(kind)[:64],
        "payload": payload,
        "ts": time.time(),
    }
    raw = json.dumps(record, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(raw) > MAX_RECORD_BYTES:
        raise ValueError(f"background job exceeds {MAX_RECORD_BYTES} bytes ({len(raw)})")

    tmp = qdir / f"{eid}.{os.getpid()}.writing"
    pending = qdir / f"{eid}.pending"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
            fh.flush()
            if durable:
                os.fsync(fh.fileno())
        os.replace(tmp, pending)
        if durable:
            _fsync_dir(qdir)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise

    # Separate publication from draining: never drain inline when spawn_worker=False
    # unless caller explicitly opts in with allow_inline_drain=True (or ephemeral VM
    # requires synchronous durability before VM teardown).
    if _is_ephemeral_vm() and (spawn_worker or allow_inline_drain):
        budget = HOOK_FALLBACK_BUDGET_S if os.environ.get("TOKEN_OPTIMIZER_HOOK_STARTED_WALL") else 2.0
        if _claim_worker_lease(snapshot_dir):
            try:
                drain_queue(snapshot_dir, budget_seconds=budget)
            finally:
                _release_worker_lease(snapshot_dir)
    elif allow_inline_drain and _pending_count_at_least(qdir, HIGH_WATER):
        budget = HOOK_FALLBACK_BUDGET_S if os.environ.get("TOKEN_OPTIMIZER_HOOK_STARTED_WALL") else 2.0
        if _claim_worker_lease(snapshot_dir):
            try:
                drain_queue(snapshot_dir, budget_seconds=budget)
            finally:
                _release_worker_lease(snapshot_dir)
        if spawn_worker:
            ensure_worker(snapshot_dir)
    elif spawn_worker:
        ensure_worker(snapshot_dir)
    return eid


_worker_locks: dict[str, int] = {}


def _claim_worker_lease(snapshot_dir: Path) -> bool:
    """Become the one worker, without waiting.

    The system holds the lock for exactly as long as its owner lives, so no claimer has to
    judge whether a lease is stale. The lease file tells producers a worker is running, and
    keeps out a worker of an older version, or any other where the disk has no locks.
    """
    from hook_provenance import _acquire, _unlock
    lpath = _lease_path(snapshot_dir)
    lpath.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = _acquire(lpath.with_name(".bg-worker.lock"), 0, busy=False, nofollow=True)
    if fd is False:
        return False
    claimed = False
    try:
        claimed = _claim_lease_file(lpath)
        if claimed and fd is not None:
            _worker_locks[str(lpath)] = fd
    finally:
        if fd is not None and not claimed:
            _unlock(fd)
            os.close(fd)
    return claimed


def _claim_lease_file(lpath: Path) -> bool:
    now = time.time()
    for _ in range(2):
        try:
            fd = os.open(str(lpath), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            try:
                st = lpath.stat()
                text = lpath.read_text(encoding="utf-8", errors="replace").strip()
                parts = text.split()
                owner_pid = int(parts[0]) if parts and parts[0].isdigit() else 0
                age = now - st.st_mtime
                if age < WORKER_LEASE_SECONDS and owner_pid > 0 and _pid_alive(owner_pid):
                    return False
                if not text and age < LEASE_WRITE_GRACE_S:
                    return False
                _remove_stale_lease(lpath, text)
            except OSError:
                return False
            continue
        except OSError:
            return False
        try:
            os.write(fd, f"{os.getpid()} {now:.3f}\n".encode("ascii"))
        finally:
            os.close(fd)
        return True
    return False


def _remove_stale_lease(lpath: Path, seen: str) -> None:
    """Take away the lease that was read as stale, never one that replaced it since."""
    aside = lpath.with_name(f"{lpath.name}.{os.getpid()}.stale")
    os.replace(lpath, aside)
    try:
        if aside.read_text(encoding="utf-8", errors="replace").strip() != seen:
            os.link(aside, lpath)
    finally:
        aside.unlink()


def _renew_worker_lease(snapshot_dir: Path) -> None:
    """Restart the lease's age before each pass."""
    lpath = _lease_path(snapshot_dir)
    try:
        if lpath.read_text(encoding="utf-8", errors="replace").startswith(f"{os.getpid()} "):
            os.utime(lpath)
    except OSError:
        pass


def _worker_lease_active(snapshot_dir: Path) -> bool:
    lpath = _lease_path(snapshot_dir)
    try:
        st = lpath.stat()
        if time.time() - st.st_mtime >= WORKER_LEASE_SECONDS:
            return False
        text = lpath.read_text(encoding="utf-8", errors="replace").strip()
        parts = text.split()
        owner_pid = int(parts[0]) if parts and parts[0].isdigit() else 0
        return owner_pid > 0 and _pid_alive(owner_pid)
    except OSError:
        return False


def _release_worker_lease(snapshot_dir: Path) -> None:
    lpath = _lease_path(snapshot_dir)
    try:
        text = lpath.read_text(encoding="utf-8", errors="replace").strip()
        if text.startswith(f"{os.getpid()} "):
            lpath.unlink()
    except OSError:
        pass
    fd = _worker_locks.pop(str(lpath), None)
    if fd is not None:
        from hook_provenance import _unlock
        _unlock(fd)
        os.close(fd)


def ensure_worker(snapshot_dir: Path) -> bool:
    """Start at most ONE coalesced detached worker for ``snapshot_dir``.

    Returns True if a worker is already active or was spawned, False on spawn failure.
    """
    if _worker_lease_active(snapshot_dir):
        return True
    try:
        from spawn_utils import spawn_detached
    except ImportError:
        return False
    script = str(Path(__file__).resolve())
    py = sys.executable or "python3"
    if os.name == "nt" and "\\windowsapps\\" not in py.replace("/", "\\").lower():
        twin = os.path.join(os.path.dirname(py), "pythonw.exe")
        if os.path.isfile(twin):
            py = twin
    env = {**os.environ}
    env.pop("TOKEN_OPTIMIZER_HOOK_STARTED_WALL", None)
    argv = [py, "-S", "-I", "-X", "utf8", script, "drain", str(snapshot_dir)]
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
                os.posix_spawn(py, argv, env, file_actions=actions, setsid=True)
                return True
            finally:
                os.close(devnull)
        except (OSError, AttributeError, TypeError):
            pass
    import subprocess
    proc = spawn_detached(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
        close_fds=(os.name != "nt"),
    )
    return proc is not None


# ---------------------------------------------------------------------------
# Idempotent job execution (SQLite receipts guarantee exactly-once commit)
# ---------------------------------------------------------------------------

def _open_receipt_db(db_path: Path, timeout: float = 0.05) -> Any:
    import sqlite3
    db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    conn = sqlite3.connect(str(db_path), timeout=timeout)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS bg_job_receipts ("
            "id TEXT PRIMARY KEY, "
            "kind TEXT NOT NULL, "
            "committed_at REAL NOT NULL)"
        )
    except BaseException:
        conn.close()
        raise
    return conn


def _apply_savings_job(snapshot_dir: Path, record: dict[str, Any], *,
                       on_before_commit: Optional[Callable[[], None]] = None,
                       on_after_commit: Optional[Callable[[], None]] = None) -> bool:
    """Commit one durable savings_events row with receipt deduplication."""
    if not _consent_allows(record.get("runtime", "claude")):
        return True  # drop safely when consent is disabled
    import sqlite3
    payload = record.get("payload") or {}
    trends_db = Path(snapshot_dir) / "trends.db"
    conn = None
    try:
        conn = _open_receipt_db(trends_db, timeout=0.05)
        conn.execute(
            "CREATE TABLE IF NOT EXISTS savings_events ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "timestamp TEXT NOT NULL, "
            "event_type TEXT NOT NULL, "
            "tokens_saved INTEGER NOT NULL DEFAULT 0, "
            "cost_saved_usd REAL NOT NULL DEFAULT 0.0, "
            "session_id TEXT DEFAULT '', "
            "detail TEXT DEFAULT '')"
        )
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            "INSERT OR IGNORE INTO bg_job_receipts (id, kind, committed_at) VALUES (?, ?, ?)",
            (record["id"], record["kind"], time.time()),
        )
        if cur.rowcount:
            conn.execute(
                "INSERT INTO savings_events "
                "(timestamp, event_type, tokens_saved, cost_saved_usd, session_id, detail) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    str(payload.get("timestamp") or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())),
                    str(payload.get("event_type") or "unknown"),
                    int(payload.get("tokens_saved") or 0),
                    float(payload.get("cost_saved_usd") or 0.0),
                    str(record.get("session_id") or ""),
                    str(payload.get("detail") or ""),
                ),
            )
        if on_before_commit is not None:
            on_before_commit()
        conn.commit()
        if on_after_commit is not None:
            on_after_commit()
        return True
    except sqlite3.OperationalError as exc:
        if "locked" in str(exc).lower() or "busy" in str(exc).lower():
            return False
        raise
    finally:
        if conn is not None:
            conn.close()


def _apply_clear_session_reads_job(snapshot_dir: Path, record: dict[str, Any]) -> bool:
    """Physically delete pre-reset file_reads rows in SQLite after marker publish."""
    sid = str(record.get("session_id") or "")
    if not sid:
        return True
    scripts_dir = str(Path(__file__).resolve().parent)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    try:
        import sqlite3
        from session_store import SessionStore
    except ImportError:
        return True
    store = SessionStore(sid, snapshot_dir=Path(snapshot_dir))
    try:
        if store.db_path.exists():
            store._sync_marker_reset()
        return True
    except sqlite3.OperationalError as exc:
        if "locked" in str(exc).lower() or "busy" in str(exc).lower():
            return False
        return True
    finally:
        store.close()


def _apply_job(snapshot_dir: Path, record: dict[str, Any], **hooks: Any) -> bool:
    kind = record.get("kind")
    if kind == "savings_event":
        return _apply_savings_job(
            snapshot_dir,
            record,
            on_before_commit=hooks.get("on_before_commit"),
            on_after_commit=hooks.get("on_after_commit"),
        )
    if kind == "clear_session_reads":
        return _apply_clear_session_reads_job(snapshot_dir, record)
    if kind == "drain_spool":
        scripts_dir = str(Path(__file__).resolve().parent)
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        from _measure import session_store_spool
        session_store_spool.drain_collect(Path(snapshot_dir), seconds=0.5, max_sessions=8)
        return True
    if kind == "archive_native":
        if not _consent_allows(record.get("runtime", "claude")):
            return True
        payload = record.get("payload")
        if not isinstance(payload, dict):
            return True
        scripts_dir = str(Path(__file__).resolve().parent)
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import hook_io
        import archive_result
        prev = hook_io.read_stdin_hook_input
        prev_ar = archive_result.read_stdin_hook_input
        try:
            hook_io.read_stdin_hook_input = lambda *_a, **_k: dict(payload)
            archive_result.read_stdin_hook_input = hook_io.read_stdin_hook_input
            archive_result.archive_result(quiet=True)
        finally:
            hook_io.read_stdin_hook_input = prev
            archive_result.read_stdin_hook_input = prev_ar
        return True
    if kind == "ensure_health_maintenance":
        if not _consent_allows(record.get("runtime", "claude")):
            return True
        scripts_dir = str(Path(__file__).resolve().parent)
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        try:
            import _measure
            _measure.HOOK_IMPORT = True
        except ImportError:
            pass
        import measure
        try:
            measure._ensure_health_daemon_revive_first()
        except Exception:
            pass
        measure.run_ensure_health()
        return True
    if kind == "routing_inject":
        if not _consent_allows(record.get("runtime", "claude")):
            return True
        scripts_dir = str(Path(__file__).resolve().parent)
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        from _measure import routing_default
        routing_default.session_start(defer=False)
        return True
    if kind == "codemap_cleanup":
        scripts_dir = str(Path(__file__).resolve().parent)
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import codemap_hint
        codemap_hint.cleanup_old_indexes_daily()
        return True
    if kind == "session_end_flush":
        rt = str(record.get("runtime") or (record.get("payload") or {}).get("runtime") or "claude")
        if not _consent_allows(rt):
            return True
        scripts_dir = str(Path(__file__).resolve().parent)
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        payload = record.get("payload") or {}
        args = list(payload.get("args") or ())
        if not args:
            trig = str(payload.get("trigger") or "end")
            args = ["--trigger", trig, "--defer"]
            sid = str(payload.get("session_id") or record.get("session_id") or "").strip()
            tpath = str(payload.get("transcript_path") or "").strip()
            if sid:
                args.extend(["--session-id", sid])
            if tpath:
                args.extend(["--transcript-path", tpath])
        try:
            import _measure
            _measure.HOOK_IMPORT = True
        except ImportError:
            pass
        prev_rt = os.environ.get("TOKEN_OPTIMIZER_RUNTIME")
        os.environ["TOKEN_OPTIMIZER_RUNTIME"] = rt
        try:
            import measure
            measure._run_session_end_flush_worker(args, budget_seconds=15.0)
        finally:
            if prev_rt is None:
                os.environ.pop("TOKEN_OPTIMIZER_RUNTIME", None)
            else:
                os.environ["TOKEN_OPTIMIZER_RUNTIME"] = prev_rt
        return True
    if kind == "index_tool_output":
        if not _consent_allows(record.get("runtime", "claude")):
            return True
        payload = record.get("payload")
        if not isinstance(payload, dict):
            return True
        scripts_dir = str(Path(__file__).resolve().parent)
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        sid = str(payload.get("session_id") or record.get("session_id") or "").strip()
        if not sid:
            return True
        import sqlite3
        from session_store import SessionStore
        store = SessionStore(sid, snapshot_dir=Path(snapshot_dir), busy_timeout_ms=50)
        try:
            store.insert_tool_output(
                tool_use_id=str(payload.get("tool_use_id") or ""),
                tool_name=str(payload.get("tool_name") or ""),
                tool_type=str(payload.get("tool_type") or ""),
                command_or_path=payload.get("command_or_path"),
                output_hash=str(payload.get("output_hash") or ""),
                output_chars=int(payload.get("output_chars") or 0),
                output_tokens_est=int(payload.get("output_tokens_est") or 0),
                compressed_preview=payload.get("compressed_preview"),
                source_file_path=payload.get("source_file_path"),
                language=payload.get("language"),
                archived_from=str(payload.get("archived_from") or "PostToolUse"),
                output_text=payload.get("output_text"),
                truncated=int(payload.get("truncated") or 0),
            )
            return True
        except sqlite3.OperationalError as exc:
            if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                return False
            return True
        finally:
            store.close()
    if kind == "archive_verify_defer":
        if not _consent_allows(record.get("runtime", "claude")):
            return True
        payload = record.get("payload") or {}
        sid = str(payload.get("session_id") or record.get("session_id") or "").strip()
        scripts_dir = str(Path(__file__).resolve().parent)
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import archive_verify
        archive_verify.defer(Path(snapshot_dir) / "trends.db", sid)
        return True
    if kind == "archive_cleanup":
        payload = record.get("payload") or {}
        sid = str(payload.get("session_id") or record.get("session_id") or "").strip()
        scripts_dir = str(Path(__file__).resolve().parent)
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import archive_result
        try:
            archive_result._cleanup_archives_if_due(sid)
        except Exception:
            pass
        return True
    if kind == "posttool_intel":
        if not _consent_allows(record.get("runtime", "claude")):
            return True
        payload = record.get("payload")
        if not isinstance(payload, dict):
            return True
        scripts_dir = str(Path(__file__).resolve().parent)
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import context_intel
        context_intel.handle_post_tool_use(hook_input=payload)
        return True
    if kind == "coverage_funnel":
        if not _consent_allows(record.get("runtime", "claude")):
            return True
        payload = record.get("payload") or {}
        scripts_dir = str(Path(__file__).resolve().parent)
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        from coverage_funnel import record as _cf_record
        _cf_record(
            str(payload.get("gate") or ""),
            str(payload.get("reason") or ""),
            str(payload.get("pattern") or ""),
            int(payload.get("tokens") or 0),
            int(payload.get("removed") or 0),
            str(payload.get("session_id") or record.get("session_id") or ""),
            snapshot_dir=Path(snapshot_dir),
        )
        return True
    # Unknown job kind: fail loudly (never silently succeed).
    raise ValueError(f"unknown background job kind: {kind!r}")


def _sweep_abandoned_writing(directory: Path, now: float) -> int:
    removed = 0
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if not entry.name.endswith(".writing"):
                    continue
                parts = entry.name.split(".")
                if len(parts) != 3 or not parts[1].isdigit():
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                    if now - st.st_mtime < ABANDONED_WRITING_AGE_S:
                        continue
                    if not _pid_alive(int(parts[1])):
                        os.unlink(entry.path)
                        removed += 1
                except OSError:
                    continue
    except OSError:
        pass
    return removed


def _mark_job_failed(path: Path, reason: str) -> None:
    """Move a permanently malformed or unknown .pending record to .failed terminal state."""
    failed = path.with_suffix(".failed")
    try:
        os.replace(path, failed)
    except OSError:
        try:
            path.unlink()
        except OSError:
            pass
    _write_note(path.with_suffix(".failed.err"), reason)


def _write_note(path: Path, text: str) -> None:
    """Best-effort small private file. A link planted at its name is not followed."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(path), flags, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(str(text)[:512])
    except OSError:
        pass


def drain_queue(
    snapshot_dir: Path,
    *,
    budget_seconds: float = 2.0,
    limit: int = 128,
    on_before_commit: Optional[Callable[[], None]] = None,
    on_after_commit: Optional[Callable[[], None]] = None,
) -> int:
    """Drain pending background jobs in timestamp/sequence order. Returns completed count."""
    qdir = _queue_dir(snapshot_dir)
    if not qdir.is_dir():
        return 0
    deadline = time.monotonic() + max(0.005, float(budget_seconds))
    pending: list[Path] = []
    try:
        with os.scandir(qdir) as entries:
            for entry in entries:
                if len(pending) >= limit:
                    break
                if entry.name.endswith(".pending") and entry.is_file(follow_symlinks=False):
                    pending.append(qdir / entry.name)
    except OSError:
        return 0

    completed = 0
    records: list[tuple[float, int, Path, dict[str, Any]]] = []
    for path in pending:
        try:
            rec = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(rec, dict) or rec.get("id") != path.stem:
                _mark_job_failed(path, "malformed record or id mismatch")
                continue
            if not isinstance(rec.get("payload"), dict):
                _mark_job_failed(path, "malformed payload: expected an object")
                continue
            records.append((float(rec.get("ts") or 0.0), int(rec.get("seq") or 0), path, rec))
        except (ValueError, TypeError) as exc:
            _mark_job_failed(path, f"malformed JSON: {exc}")
            continue
        except OSError:
            continue
    records.sort(key=lambda item: (item[0], item[1]))

    for idx, (_ts, _seq, path, rec) in enumerate(records):
        if idx > 0 and time.monotonic() >= deadline:
            break
        try:
            ok = _apply_job(
                snapshot_dir,
                rec,
                on_before_commit=on_before_commit,
                on_after_commit=on_after_commit,
            )
        except ValueError as exc:
            _mark_job_failed(path, str(exc))
            continue
        except Exception as exc:
            # Unexpected, so perhaps passing: keep it for a later worker, but let the rest run.
            reason = f"{type(exc).__name__}: {exc}"
            if time.time() - _ts >= STUCK_JOB_AGE_S:
                _mark_job_failed(path, reason)
            else:
                _write_note(qdir / ".last-error", f"{path.stem} {rec.get('kind')}: {reason}")
            continue
        if not ok:
            break
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        completed += 1

    _sweep_abandoned_writing(qdir, time.time())
    if not _pending_count_at_least(qdir, 1):  # a pending job still needs its receipt
        _sweep_finished(snapshot_dir, qdir, time.time())
    return completed


def _sweep_finished(snapshot_dir: Path, qdir: Path, now: float) -> None:
    """Drop failed jobs and savings receipts older than a month, at most once a day."""
    stamp = qdir / ".swept"
    try:
        if now - stamp.lstat().st_mtime < 86_400.0:
            return
    except OSError:
        pass
    _write_note(stamp, str(now))
    try:
        with os.scandir(qdir) as entries:
            for entry in entries:
                if entry.name.endswith((".failed", ".failed.err")) and now - entry.stat().st_mtime > FINISHED_KEEP_S:
                    os.unlink(entry.path)
    except OSError:
        pass
    trends_db = Path(snapshot_dir) / "trends.db"
    if not trends_db.is_file():
        return
    import sqlite3
    try:
        conn = _open_receipt_db(trends_db)
        try:
            with conn:
                conn.execute("DELETE FROM bg_job_receipts WHERE committed_at < ?", (now - FINISHED_KEEP_S,))
        finally:
            conn.close()
    except sqlite3.Error:
        pass


def _pending_names(snapshot_dir: Path) -> set[str]:
    try:
        with os.scandir(_queue_dir(snapshot_dir)) as entries:
            return {entry.name for entry in entries if entry.name.endswith(".pending")}
    except OSError:
        return set()


def _run_worker(snapshot_dir: Path) -> int:
    scripts_dir = str(Path(__file__).resolve().parent)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    end = time.monotonic() + WORKER_MAX_RUN_SECONDS
    idle = 0  # passes in a row that finished nothing
    tried: set[str] = set()
    while time.monotonic() < end:
        if not _claim_worker_lease(snapshot_dir):
            return 0
        try:
            while time.monotonic() < end:
                _renew_worker_lease(snapshot_dir)
                tried = _pending_names(snapshot_dir)
                done_q = drain_queue(
                    snapshot_dir,
                    budget_seconds=min(2.0, max(0.1, end - time.monotonic())),
                )
                try:
                    from _measure import session_store_spool
                    session_store_spool.drain_collect(snapshot_dir, seconds=0.5, max_sessions=8)
                except Exception:
                    pass
                if done_q == 0 and not _pending_count_at_least(_queue_dir(snapshot_dir), 1):
                    break
                idle = 0 if done_q else idle + 1
                if idle >= WORKER_IDLE_PASSES:
                    break
                if idle:
                    time.sleep(min(0.05 * 2 ** idle, 1.0))
        finally:
            _release_worker_lease(snapshot_dir)
        # Double-check AFTER releasing lease to close the race where a producer
        # publishes between the final empty check and lease release, observes our
        # active lease, and skips spawning a worker. Jobs that cannot finish now wait
        # for the next producer: retrying them here would spin for as long as they stay.
        # One published since the last pass has not been tried, so it gets its turn.
        left = _pending_names(snapshot_dir)
        if not left or (idle >= WORKER_IDLE_PASSES and left <= tried):
            break
        if left - tried:
            idle = 0
    else:
        if idle == 0 and _pending_count_at_least(_queue_dir(snapshot_dir), 1) and not _is_ephemeral_vm():
            ensure_worker(snapshot_dir)
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) >= 2 and args[0] == "drain":
        import threading
        watchdog = threading.Timer(WORKER_HUNG_SECONDS, os._exit, (1,))
        watchdog.daemon = True
        watchdog.start()
        return _run_worker(Path(args[1]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
