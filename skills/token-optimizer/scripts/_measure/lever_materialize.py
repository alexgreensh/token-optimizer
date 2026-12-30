"""Durable, crash-safe, idempotent background materialization for Levers 2, 3, 5 and 6.

Runs strictly off blocking hook hot paths (only inside the detached
`session-end-flush-worker`, `collect_sessions`, and `session_store_spool.drain_collect`).

Explicit state machine per durable job (`job_id`):
  WRITING   -> `<job_id>.<pid>.writing` (temp file created O_EXCL 0600, fsync'd).
               Invisible to drainers. Dead-PID orphans are swept on drain.
  PENDING   -> `<job_id>.pending` (published atomically via os.replace + dir fsync).
               Ready for materialization into `trends.db`.
  APPLIED   -> Single SQLite BEGIN IMMEDIATE transaction writes Lever 2
               (`unused_setup_trim`) + Lever 3 (`cache_ttl_policy_estimated`,
               `cache_break_avoided_estimated`) via `INSERT OR IGNORE` on
               `backfill_key` AND inserts a `lever_materialize_receipts` row
               with `state='APPLIED'`, then commits once.
  CLEANED   -> `<job_id>.pending` unlinked + dir fsync after commit.
               Crash between commit and unlink recovers cleanly on next drain:
               receipt prevents re-work and `pending` is unlinked.
  CANCELED  -> Missing/empty/unreadable transcript (after session end) records
               terminal receipt `state='CANCELED'` and unlinks `.pending` so
               no job can wedge the queue forever (liveness).
  FAILED    -> Corrupt JSON or repeated non-transient errors (>= MAX_ATTEMPTS)
               atomically move the job to `<job_id>.failed` + stderr notice
               (fail loudly, never silent drop). Transient SQLite busy/locked
               errors roll back and leave `.pending` intact for the next drain.

Python 3.9+ stdlib only.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
from typing import Any, Mapping, Optional, Sequence

from . import _compat, lever_savings, listing_trim, shared_prefix_savings, skill_bodies, skill_listing_savings, tool_loading, structural_ledger, trim_truth
from .lease_candidate_cleanup import owner_is_gone

QUEUE_DIR_NAME = "lever-materialize.queue"
OPEN_IDLE_S = 300  # an open session is counted once it pauses this long after a turn
OPEN_WAIT_S = 1800  # and at the latest this long after a turn it was not counted for
MAX_ATTEMPTS = 5
SCHEMA_VERSION = 1

STATE_WRITING = "WRITING"
STATE_PENDING = "PENDING"
STATE_APPLIED = "APPLIED"
STATE_CLEANED = "CLEANED"
STATE_CANCELED = "CANCELED"
STATE_FAILED = "FAILED"
VALID_STATES = frozenset({
    STATE_WRITING, STATE_PENDING, STATE_APPLIED,
    STATE_CLEANED, STATE_CANCELED, STATE_FAILED,
})


def queue_dir(snapshot_dir: Path) -> Path:
    return Path(snapshot_dir) / "session-store" / QUEUE_DIR_NAME


def _fsync_dir(directory: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        fd = os.open(str(directory), flags)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _atomic_write_json(dest: Path, payload: Mapping[str, Any], *, tmp_name: Optional[str] = None) -> None:
    """Crash-consistent write: O_EXCL temp -> write -> flush -> fsync -> replace -> dir fsync."""
    directory = dest.parent
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    raw = (json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
    tmp = directory / (tmp_name or f".{dest.name}.{os.getpid()}.{os.urandom(6).hex()}.writing")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(str(tmp), str(dest))
        _fsync_dir(directory)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def ensure_receipt_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS lever_materialize_receipts ("
        "job_id TEXT PRIMARY KEY, "
        "state TEXT NOT NULL, "
        "session_uuid TEXT, "
        "completed_at TEXT NOT NULL, "
        "detail TEXT)"
    )


def _file_fingerprint(path: Optional[Path]) -> tuple[str, int, int]:
    if path is None:
        return ("", 0, 0)
    try:
        resolved = str(Path(path).resolve())
        st = Path(path).stat()
        return (resolved, int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        return (str(path), 0, 0)


def make_job_id(
    session_uuid: str,
    transcript_path: Optional[Path],
    *,
    is_subagent: bool = False,
    fingerprint: Optional[tuple[str, int, int]] = None,
) -> str:
    resolved, mtime_ns, size = fingerprint if fingerprint is not None else _file_fingerprint(transcript_path)
    raw = json.dumps(
        [str(session_uuid or ""), resolved, bool(is_subagent), int(mtime_ns), int(size)],
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:32]


def enqueue_session(
    snapshot_dir: Path,
    *,
    session_uuid: str,
    transcript_path: Optional[Path] = None,
    project: str = "",
    is_subagent: bool = False,
    trigger: str = "end",
) -> Optional[str]:
    """Durably enqueue one session for Lever 2 & 3 materialization.

    Idempotent: re-enqueuing the same session + transcript fingerprint produces
    the same `job_id` and atomically replaces the identical `.pending` file.
    Returns `job_id`, or None if neither `session_uuid` nor `transcript_path` is set.
    """
    sid = str(session_uuid or "").strip()
    tp = Path(transcript_path) if transcript_path else None
    if not sid and tp is None:
        return None
    if not sid and tp is not None:
        sid = tp.stem
    qdir = queue_dir(snapshot_dir)
    if qdir.is_symlink():
        return None
    fp = _file_fingerprint(tp)
    job_id = make_job_id(sid, tp, is_subagent=is_subagent, fingerprint=fp)
    pending = qdir / f"{job_id}.pending"
    payload = {
        "schema_version": SCHEMA_VERSION,
        "state": STATE_PENDING,
        "job_id": job_id,
        "session_uuid": sid,
        "transcript_path": fp[0] if tp is not None else "",
        "mtime_ns": fp[1],
        "size": fp[2],
        "project": str(project or ""),
        "is_subagent": bool(is_subagent),
        "trigger": str(trigger or "end"),
        "enqueued_at": datetime.now(timezone.utc).isoformat(),
        "attempts": 0,
    }
    tmp_name = f"{job_id}.{os.getpid()}.writing"
    _atomic_write_json(pending, payload, tmp_name=tmp_name)
    return job_id


def _at_turn_end(facade) -> bool:
    argv = getattr(facade.sys, "argv", ()) or ()
    return "--trigger" in argv and "stop" in argv


def queue_collected(facade, *, session_uuid: str, transcript_path: Path, project: str, is_subagent: bool) -> None:
    """Queue the session a collect has just read, or leave a note that it still has to be counted.

    The collect after a turn reads the open session seconds after its last line. Counting it
    after every turn would read long transcripts again and again, but no later collect opens
    an unchanged file, so without the note a session left open would never be counted.
    """
    snap, now = Path(facade.SNAPSHOT_DIR), float(facade.time.time())
    fields = {"session_uuid": str(session_uuid or ""), "project": str(project or ""), "is_subagent": bool(is_subagent)}
    qdir = queue_dir(snap)
    name = hashlib.sha256(str(Path(transcript_path).resolve()).encode("utf-8")).hexdigest()[:32]
    note = qdir / f"{name}.waiting"
    if not _at_turn_end(facade) or now - Path(transcript_path).stat().st_mtime >= OPEN_IDLE_S:
        enqueue_session(snap, transcript_path=transcript_path, trigger="collect", **fields)
        if not qdir.is_symlink():
            note.unlink(missing_ok=True)
        return
    if qdir.is_symlink() or note.exists():  # the first note's time stays: it says how long the session has waited
        return
    _atomic_write_json(note, {**fields, "transcript_path": str(transcript_path), "since": now},
                       tmp_name=f"{name}.{os.getpid()}.writing")


def queue_waiting(facade) -> int:
    """Queue the noted sessions that paused for five minutes or have waited for half an hour."""
    snap, now, queued = Path(facade.SNAPSHOT_DIR), float(facade.time.time()), 0
    qdir = queue_dir(snap)
    if qdir.is_symlink() or not qdir.is_dir():
        return queued
    at_turn_end = _at_turn_end(facade)
    for note in sorted(qdir.glob("*.waiting")):
        try:
            job = json.loads(note.read_text(encoding="utf-8"))
            path, since = Path(job["transcript_path"]), float(job["since"])
            fields = {key: job[key] for key in ("session_uuid", "project", "is_subagent")}
            paused = now - path.stat().st_mtime
        except (OSError, ValueError, KeyError, TypeError):
            note.unlink(missing_ok=True)  # the transcript is gone or the note is damaged: nothing left to wait for
            continue
        if at_turn_end and paused < OPEN_IDLE_S and 0 <= now - since < OPEN_WAIT_S:
            continue
        enqueue_session(snap, transcript_path=path, trigger="collect", **fields)
        note.unlink(missing_ok=True)
        queued += 1
    return queued


def parse_flush_args(args: Sequence[str]) -> dict[str, str]:
    """Extract trigger, session_id, transcript_path, cwd from session-end-flush args."""
    out: dict[str, str] = {}
    items = list(args or ())
    flag_map = {
        "--trigger": "trigger",
        "--session-id": "session_id",
        "--transcript-path": "transcript_path",
        "--cwd": "cwd",
    }
    i = 0
    while i < len(items):
        key = flag_map.get(str(items[i]))
        if key and i + 1 < len(items):
            out[key] = str(items[i + 1])
            i += 2
            continue
        i += 1
    return out


def enqueue_from_flush_args(facade, args: Sequence[str]) -> Optional[str]:
    """Enqueue an ended session from `session-end-flush-worker` CLI args.

    Runs only for `--trigger end` (or when `--session-id` / `--transcript-path`
    is supplied on end), never for mid-session `--trigger stop`.
    """
    parsed = parse_flush_args(args)
    if parsed.get("trigger", "").lower() != "end":
        return None
    sid = parsed.get("session_id", "").strip()
    tp_raw = parsed.get("transcript_path", "").strip()
    tp: Optional[Path] = Path(tp_raw) if tp_raw else None
    if tp is None and sid:
        tp = _find_transcript_for_session(facade, sid)
    if not sid and tp is not None:
        try:
            sid = str(facade._canonical_session_uuid(tp) or tp.stem)
        except Exception:
            sid = tp.stem
    if not sid and tp is None:
        return None
    if sid:
        try:
            import cache_ttl_launch as _ctl
            _ctl.bind_from_env(Path(facade.SNAPSHOT_DIR), session_id=sid, env=os.environ)
        except Exception:
            pass
    # Credits are stored under Claude's folder name for the project, not the raw path.
    cwd = parsed.get("cwd", "")
    project = tp.parent.name if tp is not None else (structural_ledger.encode_project(cwd) if cwd else "")
    return enqueue_session(
        Path(facade.SNAPSHOT_DIR),
        session_uuid=sid,
        transcript_path=tp,
        project=project,
        is_subagent=False,
        trigger="end",
    )


def _find_transcript_for_session(facade, session_uuid: str) -> Optional[Path]:
    if not session_uuid:
        return None
    try:
        files = facade._find_all_jsonl_files(7) or ()
    except Exception:
        return None
    for item in files:
        try:
            path = Path(item[0])
            if path.stem == session_uuid or facade._canonical_session_uuid(path) == session_uuid:
                return path
        except Exception:
            continue
    return None


def _resolve_ttl_action(
    facade,
    *,
    is_subagent: bool,
    session_start_epoch: Optional[float],
    session_uuid: str = "",
) -> tuple[Optional[str], float, Optional[str]]:
    """Resolve active Lever 3 TTL policy action strictly from TO-applied proof.

    Returns `(ttl_policy_action_or_None, default_ttl_seconds, cohort_or_None)`.
    Credits `cohort_5m` ONLY when a verified TO launch receipt proves TO set
    `CLAUDE_CODE_PROMPT_CACHE_TTL=5m` for `session_uuid` in a bounded cohort,
    and `subagent_1h` ONLY when TO's subagent-cache marker is `"set"`. Never
    credits global or user-set main-session lifetimes.
    """
    import cache_ttl_launch
    import cache_ttl_policy

    runtime = "claude"
    try:
        runtime = str(facade.detect_runtime() or "claude")
    except Exception:
        pass
    billing = "subscription"
    try:
        billing = str(facade.keepwarm_billing_mode() or "subscription")
    except Exception:
        pass
    settings_path = getattr(facade, "SETTINGS_PATH", None)
    controls = cache_ttl_policy.resolve_ttl_controls(
        env=os.environ,
        user_settings_path=Path(settings_path) if settings_path else None,
        billing_mode=billing,
        runtime=runtime,
    )
    default_ttl_s = (
        cache_ttl_policy.TTL_5M_SECONDS
        if controls.get("main_ttl") == "5m"
        else cache_ttl_policy.TTL_1H_SECONDS
    )
    if runtime != "claude":
        return None, default_ttl_s, None
    if is_subagent:
        if controls.get("settings_state") != "ok" or controls.get("force_5m_active"):
            return None, cache_ttl_policy.TTL_5M_SECONDS, None
        marker = None
        try:
            marker = facade._subagent_cache_read_marker()
        except Exception:
            marker = None
        if isinstance(marker, dict) and marker.get("state") == "set":
            set_ep = lever_savings._parse_iso_epoch(marker.get("set_at") or marker.get("applied_at"))
            if set_ep is None or session_start_epoch is None or session_start_epoch >= set_ep:
                return "subagent_1h", cache_ttl_policy.TTL_1H_SECONDS, None
        return None, cache_ttl_policy.TTL_5M_SECONDS, None

    if session_uuid:
        rec = cache_ttl_launch.get_applied_launch_for_session(Path(facade.SNAPSHOT_DIR), session_uuid)
        if rec is not None:
            return "cohort_5m", cache_ttl_policy.TTL_5M_SECONDS, str(rec["cohort"])
    return None, default_ttl_s, None


def _cleanup_orphan_writing(entry) -> None:
    parts = entry.name.split(".")
    if len(parts) < 3 or parts[-1] != "writing":
        return
    pid_str = parts[-2]
    if not pid_str.isdigit():
        return
    try:
        if entry.is_file(follow_symlinks=False) and owner_is_gone(int(pid_str)):
            os.unlink(entry.path)
    except OSError:
        pass


def _fail_loudly(qdir: Path, pending: Path, job_id: str, reason: str, raw_payload: Any = None) -> None:
    failed = qdir / f"{job_id}.failed"
    record = {
        "schema_version": SCHEMA_VERSION,
        "state": STATE_FAILED,
        "job_id": job_id,
        "failed_at": datetime.now(timezone.utc).isoformat(),
        "reason": str(reason)[:500],
        "payload": raw_payload if isinstance(raw_payload, dict) else None,
    }
    try:
        _atomic_write_json(failed, record)
    except OSError:
        # Keep the original job until the failure record can be published.
        reason += " (could not save failure record; pending job retained)"
    else:
        try:
            pending.unlink()
            _fsync_dir(qdir)
        except OSError:
            pass
    try:
        sys.stderr.write(f"[Token Optimizer] lever_materialize job {job_id} failed: {reason}\n")
    except OSError:
        pass


def _record_terminal_receipt(
    conn: sqlite3.Connection,
    *,
    job_id: str,
    state: str,
    session_uuid: str,
    detail: Mapping[str, Any],
) -> None:
    ensure_receipt_schema(conn)
    conn.execute(
        "INSERT OR IGNORE INTO lever_materialize_receipts "
        "(job_id, state, session_uuid, completed_at, detail) VALUES (?, ?, ?, ?, ?)",
        (
            job_id,
            state,
            session_uuid,
            datetime.now(timezone.utc).isoformat(),
            json.dumps(detail, sort_keys=True, separators=(",", ":")),
        ),
    )


def own_turns(facade, conn: sqlite3.Connection, session_uuid: str, turns: Sequence[Mapping[str, Any]]) -> list:
    """Turns this session paid for. A forked session's transcript starts with a copy of its
    parent's requests; each request is credited to the first session that claims it."""
    conn.execute("CREATE TABLE IF NOT EXISTS lever_request_claims ("
                 "request_hash INTEGER PRIMARY KEY, session_uuid TEXT NOT NULL)")
    mine = []
    for turn in turns:
        key = turn.get("request_id") if isinstance(turn, Mapping) else None
        if key:
            digest = facade._stable_hash63(str(key))
            conn.execute("INSERT OR IGNORE INTO lever_request_claims VALUES (?, ?)", (digest, session_uuid))
            owner = conn.execute(
                "SELECT session_uuid FROM lever_request_claims WHERE request_hash = ?", (digest,)).fetchone()
            if owner is None or owner[0] != session_uuid:
                continue
        mine.append(turn)
    return mine


def _materialize_job_in_tx(
    facade,
    conn: sqlite3.Connection,
    job: Mapping[str, Any],
) -> tuple[str, dict[str, Any]]:
    """Run Lever 2 & Lever 3 materialization inside caller's SQLite transaction."""
    sid = str(job.get("session_uuid") or "").strip()
    tp_str = str(job.get("transcript_path") or "").strip()
    tp = Path(tp_str) if tp_str else _find_transcript_for_session(facade, sid)
    if tp is None or tp.is_symlink() or not tp.is_file():
        return STATE_CANCELED, {"reason": "missing_or_invalid_transcript"}

    turns = facade.parse_session_turns(tp) or []
    if not turns:
        return STATE_CANCELED, {"reason": "no_usage_turns"}

    turns = own_turns(facade, conn, sid, turns)
    if not turns:
        return STATE_CANCELED, {"reason": "requests_counted_in_another_session"}

    ts_vals = [
        x for x in (lever_savings._parse_iso_epoch(t.get("timestamp")) for t in turns if isinstance(t, Mapping))
        if x is not None
    ]
    sess_start = min(ts_vals) if ts_vals else None
    is_subagent = bool(job.get("is_subagent"))
    project = str(job.get("project") or "")
    if "/" in project or "\\" in project:      # queued by an older version with the raw path
        project = structural_ledger.encode_project(project)

    l2 = {"inserted": 0, "tokens_saved": 0, "cost_saved_usd": 0.0}
    l_shared = {"inserted": 0}
    l_skill = {"inserted": 0, "tokens_saved": 0, "cost_saved_usd": 0.0}
    if not is_subagent:
        try:
            from .setup_attachment_counter import read_transcript
            rec_rows = list(read_transcript(tp))
        except OSError:
            rec_rows = []
        trims = trim_truth.trims_that_hold(
            facade, structural_ledger.load_trims(facade.SNAPSHOT_DIR),
            trim_truth.servers_seen(rec_rows, turns), project, sess_start,
        )
        l2 = lever_savings.record_unused_setup_session(
            facade,
            conn,
            session_uuid=sid,
            turns=turns,
            project=project,
            session_start_epoch=sess_start,
            trims=trims,
            commit=False,
        )
        l_skill = skill_listing_savings.record_session(
            facade,
            conn,
            session_uuid=sid,
            turns=turns,
            transcript_records=rec_rows,
            commit=False,
        )
        l_shared = shared_prefix_savings.record_from_transcript(facade, conn, session_uuid=sid, path=tp)

    l5 = {"inserted": 0} if is_subagent else tool_loading.materialize(
        facade, conn, session_uuid=sid, transcript=tp, own_requests=[str(t.get("request_id")) for t in turns])
    l6 = {"inserted": 0} if is_subagent else listing_trim.materialize(facade, conn, session_uuid=sid, transcript=tp)
    l8 = {"inserted": 0} if is_subagent else skill_bodies.materialize(facade, conn, session_uuid=sid, transcript=tp)

    ttl_action, default_ttl_s, ttl_cohort = _resolve_ttl_action(
        facade, is_subagent=is_subagent, session_start_epoch=sess_start, session_uuid=sid,
    )
    l3 = lever_savings.record_cache_policy_session(
        facade,
        conn,
        session_uuid=sid,
        turns=turns,
        is_subagent=is_subagent,
        subagent_1h_active=(ttl_action == "subagent_1h") if is_subagent else None,
        ttl_policy_action=ttl_action,
        default_ttl_seconds=default_ttl_s,
        cohort=ttl_cohort,
        commit=False,
    )

    sub_inserted = sub_tools = 0
    if not is_subagent and hasattr(facade, "_find_subagent_jsonl_files"):
        try:
            sub_paths = list(facade._find_subagent_jsonl_files(tp) or ())
        except Exception:
            sub_paths = []
        for sub_path in sub_paths:
            sp = Path(sub_path)
            if sp.is_symlink() or not sp.is_file():
                continue
            sub_turns = facade.parse_session_turns(sp) or []
            if not sub_turns:
                continue
            sub_ts = [
                x for x in (lever_savings._parse_iso_epoch(t.get("timestamp")) for t in sub_turns if isinstance(t, Mapping))
                if x is not None
            ]
            sub_start = min(sub_ts) if sub_ts else sess_start
            sub_action, sub_ttl, sub_cohort = _resolve_ttl_action(
                facade, is_subagent=True, session_start_epoch=sub_start, session_uuid=f"{sid}:sub:{sp.stem}",
            )
            sub_res = lever_savings.record_cache_policy_session(
                facade,
                conn,
                session_uuid=f"{sid}:sub:{sp.stem}",
                turns=sub_turns,
                is_subagent=True,
                subagent_1h_active=(sub_action == "subagent_1h"),
                ttl_policy_action=sub_action,
                default_ttl_seconds=sub_ttl,
                cohort=sub_cohort,
                commit=False,
                include_cache_break=False,
            )
            sub_inserted += int(sub_res.get("inserted") or 0)
            sub_id = f"{sid}:sub:{sp.stem}"
            sub_tools += int(tool_loading.materialize_subagent(
                facade, conn, parent_uuid=sid, session_uuid=sub_id, transcript=sp,
                own_requests=[str(t.get("request_id")) for t in own_turns(facade, conn, sub_id, sub_turns)],
            ).get("inserted") or 0)

    return STATE_APPLIED, {
        "lever2_inserted": int(l2.get("inserted") or 0),
        "lever3_inserted": int(l3.get("inserted") or 0),
        "shared_prefix_inserted": int(l_shared.get("inserted") or 0),
        "skill_listing_inserted": int(l_skill.get("inserted") or 0),
        "invoked_shortened": list(l_skill.get("invoked_shortened") or ()),
        "subagent_inserted": sub_inserted,
        "tool_loading_inserted": int(l5.get("inserted") or 0) + sub_tools,
        "cohort_ttl_applied": bool(ttl_action == "cohort_5m" and int(l3.get("inserted") or 0) > 0),
        "listing_trim_inserted": int(l6.get("inserted") or 0),
        "skill_bodies_inserted": int(l8.get("inserted") or 0),
    }


def drain_queue(
    facade,
    conn: Optional[sqlite3.Connection] = None,
    *,
    snapshot_dir: Optional[Path] = None,
    limit: int = 32,
    deadline: Optional[float] = None,
) -> dict[str, int]:
    """Drain durable `.pending` Lever 2 & 3 materialization jobs into `trends.db`.

    Crash-safe and idempotent:
      - Dead-PID `.writing` orphans are cleaned first.
      - Each job runs inside a single `BEGIN IMMEDIATE` transaction with its
        `lever_materialize_receipts` row, followed by `.pending` unlink + dir fsync.
      - Transient SQLite busy/locked rolls back and leaves `.pending` for retry.
      - Replays after crash or duplicate enqueue insert 0 duplicate rows.
    """
    snap = Path(snapshot_dir) if snapshot_dir is not None else Path(facade.SNAPSHOT_DIR)
    qdir = queue_dir(snap)
    stats = {"applied": 0, "canceled": 0, "deduped": 0, "failed": 0, "deferred_locked": 0}
    if qdir.is_symlink() or not qdir.is_dir():
        return stats

    pending_paths: list[Path] = []
    try:
        with os.scandir(qdir) as entries:
            for entry in entries:
                if entry.name.endswith(".writing"):
                    _cleanup_orphan_writing(entry)
                    continue
                if entry.name.endswith(".pending") and entry.is_file(follow_symlinks=False):
                    pending_paths.append(qdir / entry.name)
    except OSError:
        return stats

    if not pending_paths:
        return stats
    pending_paths.sort(key=lambda p: p.name)
    if limit > 0:
        pending_paths = pending_paths[:limit]

    owned_conn = conn is None
    if owned_conn:
        try:
            conn = facade._init_trends_db()
        except (sqlite3.Error, OSError):
            stats["deferred_locked"] += len(pending_paths)
            return stats

    try:
        if conn.in_transaction:
            return stats
        try:
            ensure_receipt_schema(conn)
            lever_savings.ensure_schema(conn)
            skill_listing_savings.zero_unapplied_estimated_credits(conn, commit=False)
            conn.commit()
        except sqlite3.OperationalError as exc:
            conn.rollback()
            if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                stats["deferred_locked"] += len(pending_paths)
                return stats
            raise

        for idx, pending in enumerate(pending_paths):
            if idx > 0 and deadline is not None and time.monotonic() >= deadline:
                break
            job_id = pending.stem
            try:
                raw_text = pending.read_text(encoding="utf-8")
                job = json.loads(raw_text)
            except (OSError, ValueError) as exc:
                _fail_loudly(qdir, pending, job_id, f"corrupt_pending:{type(exc).__name__}")
                stats["failed"] += 1
                continue
            if (not isinstance(job, dict) or job.get("job_id") != job_id
                    or job.get("state") != STATE_PENDING):
                _fail_loudly(qdir, pending, job_id, "invalid_job_envelope", job)
                stats["failed"] += 1
                continue

            try:
                conn.execute("BEGIN IMMEDIATE")
                if not pending.is_file():
                    conn.rollback()
                    continue
                existing = conn.execute(
                    "SELECT state FROM lever_materialize_receipts WHERE job_id = ?",
                    (job_id,),
                ).fetchone()
                if existing is not None:
                    conn.rollback()
                    try:
                        pending.unlink()
                        _fsync_dir(qdir)
                    except OSError:
                        pass
                    stats["deduped"] += 1
                    continue

                state, detail = _materialize_job_in_tx(facade, conn, job)
                _record_terminal_receipt(
                    conn,
                    job_id=job_id,
                    state=state,
                    session_uuid=str(job.get("session_uuid") or ""),
                    detail=detail,
                )
                conn.commit()
                if state == STATE_APPLIED and detail.get("cohort_ttl_applied"):
                    try:
                        import cache_ttl_launch as _ctl
                        _sid = str(job.get("session_uuid") or "")
                        _rec = _ctl.get_applied_launch_for_session(snap, _sid)
                        if _rec is not None:
                            _ctl.mark_launch_credited(snap, launch_id=_rec["launch_id"], session_id=_sid)
                    except Exception:
                        pass
                try:
                    pending.unlink()
                    _fsync_dir(qdir)
                except FileNotFoundError:
                    pass
                except OSError:
                    # Committed with receipt; next drain will dedupe and unlink.
                    pass
                if state == STATE_APPLIED:
                    stats["applied"] += 1
                    if detail.get("invoked_shortened"):
                        try:
                            import skill_listing_policy as _slp  # noqa: PLC0415
                            _slp.record_recently_used_skills(snap, detail["invoked_shortened"])
                        except Exception:
                            pass
                else:
                    stats["canceled"] += 1
            except sqlite3.OperationalError as exc:
                if conn.in_transaction:
                    conn.rollback()
                if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                    stats["deferred_locked"] += 1
                    break
                attempts = int(job.get("attempts") or 0) + 1
                if attempts >= MAX_ATTEMPTS:
                    _fail_loudly(qdir, pending, job_id, f"sqlite_error:{exc}", job)
                    stats["failed"] += 1
                else:
                    try:
                        _atomic_write_json(pending, dict(job, attempts=attempts))
                    except OSError:
                        pass
            except Exception as exc:
                if conn.in_transaction:
                    conn.rollback()
                attempts = int(job.get("attempts") or 0) + 1
                if attempts >= MAX_ATTEMPTS:
                    _fail_loudly(qdir, pending, job_id, f"{type(exc).__name__}:{exc}", job)
                    stats["failed"] += 1
                else:
                    try:
                        _atomic_write_json(pending, dict(job, attempts=attempts))
                    except OSError:
                        pass
        if stats["applied"]:
            tool_loading.after_drain(facade, conn, deadline=deadline)
            listing_trim.after_drain(facade, conn, deadline=deadline)
            skill_bodies.after_drain(facade, conn)
    finally:
        if conn is not None and conn.in_transaction:
            conn.rollback()
        if owned_conn and conn is not None:
            conn.close()
    if stats["applied"] > 0:
        try:
            import skill_listing_policy as _slp  # noqa: PLC0415
            _slp.maybe_daily_apply(facade)
        except Exception:
            pass
    return stats


def drain_queue_from_snapshot(snapshot_dir: Path, *, deadline: Optional[float] = None, limit: int = 32) -> dict[str, int]:
    """Entry point for `session_store_spool.drain_collect` when only `snapshot_dir` is passed."""
    qdir = queue_dir(Path(snapshot_dir))
    if qdir.is_symlink() or not qdir.is_dir():
        return {"applied": 0, "canceled": 0, "deduped": 0, "failed": 0, "deferred_locked": 0}
    try:
        has_work = any(
            e.name.endswith((".pending", ".writing"))
            for e in os.scandir(qdir)
        )
    except OSError:
        return {"applied": 0, "canceled": 0, "deduped": 0, "failed": 0, "deferred_locked": 0}
    if not has_work:
        return {"applied": 0, "canceled": 0, "deduped": 0, "failed": 0, "deferred_locked": 0}
    facade = _compat.facade()
    return drain_queue(facade, snapshot_dir=Path(snapshot_dir), limit=limit, deadline=deadline)
