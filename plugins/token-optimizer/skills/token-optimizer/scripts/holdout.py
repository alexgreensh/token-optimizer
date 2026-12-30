#!/usr/bin/env python3
"""Token Optimizer - control-group (holdout) assignment. OFF unless asked.

``TOKEN_OPTIMIZER_HOLDOUT=<share>`` (0 to 1, default 0) puts that share of
sessions in a control arm. The plugin dispatcher stops before running any
intervention. Explicit paired jobs use the same gate with a randomized order
within matched pairs. Only the offline pilot command scores or prices jobs.

Rules:
  * Unset, empty, zero, negative, non-numeric, above 1 or NaN all mean OFF.
    A bad value never turns the experiment on.
  * Assignment is deterministic from the session id (sha256 bucket), so a
    session lands in the same arm in every hook process.
  * When the share is 0 nothing is read or written: no database, no files.
  * When on, the first assignment is stored (``holdout_sessions``) and the
    stored arm wins afterwards, so changing the share mid-session cannot move
    a session between arms.
  * Sessions with no usable id are never assigned (treated as treatment).

The direct Bash script retains its passive opportunity log. See docs/holdout.md
for the dispatcher boundary and the opt-in trial protocol.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime
from pathlib import Path
from _measure import holdout_fallback

ENV = "TOKEN_OPTIMIZER_HOLDOUT"
OFF, CONTROL, TREATMENT = "off", "control", "treatment"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS holdout_sessions (
    session_uuid TEXT PRIMARY KEY,
    arm TEXT NOT NULL,
    share REAL NOT NULL,
    assigned_at TEXT NOT NULL
);
"""
_UUID_PAT = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)


def share(env=None) -> float:
    """The configured control share, or 0.0 (off) for anything unusable."""
    raw = (env if env is not None else os.environ).get(ENV, "")
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(value) or value <= 0.0 or value > 1.0:
        return 0.0
    return value


def _canonical_session(session_id):
    # Only rollout aliases are interchangeable. Do not sanitize opaque IDs
    # into collisions or load the Codex adapter on ordinary hooks.
    if isinstance(session_id, str) and session_id.startswith("rollout-"):
        from codex_session import _safe_session_id
        candidate = _safe_session_id(session_id)
        if _UUID_PAT.fullmatch(candidate):
            return candidate
    return session_id


def bucket(session_id: str) -> float:
    """Stable position in [0, 1) for a session id."""
    session_id = _canonical_session(session_id)
    digest = hashlib.sha256(("holdout:" + session_id).encode("utf-8", errors="replace")).digest()
    return int.from_bytes(digest[:8], "big") / float(1 << 64)


def decide(session_id, share_value=None) -> str:
    """Pure arm decision for a share: ``control``, ``treatment`` or ``off``."""
    s = share() if share_value is None else share_value
    if not s or s <= 0.0:
        return OFF
    if not isinstance(session_id, str) or not session_id.strip() or session_id == "unknown":
        return TREATMENT
    return CONTROL if bucket(session_id) < s else TREATMENT


def arm(session_id, snapshot_dir=None, env=None, *, hook=False) -> str:
    """The arm this session is in. Stored on first sight when the holdout is on.

    Returns ``off`` without touching disk when the share is 0. Fail-open: a
    ledger that cannot be read or written falls back to the pure decision.
    """
    s = share(env)
    if s <= 0.0:
        return OFF
    session_id = _canonical_session(session_id)
    decided = decide(session_id, s)
    if not usable_id(session_id):
        return decided
    sid = session_id if _UUID_PAT.fullmatch(session_id) else str(uuid.UUID(_digest(session_id)[:32]))
    conn = None
    directory = None
    try:
        if snapshot_dir is None:
            from plugin_env import resolve_snapshot_dir
            snapshot_dir = resolve_snapshot_dir()
        directory = Path(snapshot_dir)
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        conn = sqlite3.connect(str(directory / "trends.db"), timeout=0.003 if hook else 0.05)
        conn.executescript(_SCHEMA)
        row = conn.execute("SELECT arm FROM holdout_sessions WHERE session_uuid = ?", (sid,)).fetchone()
        if row and row[0] in (CONTROL, TREATMENT):
            if not hook:
                holdout_fallback.sweep(directory, conn)
            return row[0]
        pending = holdout_fallback.claim(directory, sid, decided, s, timeout=0.003 if hook else 0.25)
        if pending:
            decided, s, assigned_at = pending
        elif hook:
            # Another recorder owns the stripe. The deterministic assignment
            # still applies while its first record is being published.
            return decided
        else:
            assigned_at = datetime.now().isoformat()
        conn.execute("INSERT OR IGNORE INTO holdout_sessions (session_uuid, arm, share, assigned_at) "
                     "VALUES (?, ?, ?, ?)", (sid, decided, s, assigned_at))
        conn.commit()
        row = conn.execute("SELECT arm FROM holdout_sessions WHERE session_uuid = ?", (sid,)).fetchone()
        if not hook:
            holdout_fallback.sweep(directory, conn)
        return row[0] if row and row[0] in (CONTROL, TREATMENT) else decided
    except Exception:
        if directory is not None:
            try:
                pending = holdout_fallback.claim(directory, sid, decided, s, timeout=0.003 if hook else 0.25)
                return pending[0] if pending else decided
            except (OSError, ValueError):
                pass
        return CONTROL if hook else decided
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def is_control(session_id, snapshot_dir=None, env=None) -> bool:
    if _dispatch_arm is not None and snapshot_dir is None and env is None:
        return _dispatch_arm == CONTROL
    return arm(session_id, snapshot_dir, env) == CONTROL


# One module_runner process handles one event. A nested Bash hook must use
# the same decision even if the host exported a different child session id.
_dispatch_arm = None
JOB_ENV = "TOKEN_OPTIMIZER_HOLDOUT_JOB"
FEATURES = ("all", "mcp", "bash", "read")
_TRIAL_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    job TEXT PRIMARY KEY, cohort TEXT NOT NULL, block TEXT NOT NULL,
    pair_id TEXT NOT NULL, arm TEXT NOT NULL, runtime TEXT NOT NULL,
    feature TEXT NOT NULL, tool TEXT NOT NULL, partial INTEGER NOT NULL,
    elapsed_ms INTEGER, running INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'unknown', evidence TEXT, crossover INTEGER NOT NULL DEFAULT 0,
    requested INTEGER NOT NULL DEFAULT 0, executed INTEGER NOT NULL DEFAULT 0,
    eligible INTEGER NOT NULL DEFAULT 0, owner INTEGER,
    UNIQUE(pair_id, arm)
);
CREATE INDEX IF NOT EXISTS trial_cohort ON jobs(cohort,block);
CREATE TABLE IF NOT EXISTS sessions (sid TEXT PRIMARY KEY, job TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS trial_sessions ON sessions(job);
CREATE TABLE IF NOT EXISTS requests (request TEXT PRIMARY KEY, job TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS paused (
    runtime TEXT, feature TEXT, tool TEXT, job TEXT NOT NULL, reason TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY(runtime,feature,tool)
);
"""


def usable_id(value):
    return isinstance(value, str) and value.strip() not in ("", "unknown")


def _digest(*values):
    return hashlib.sha256(json.dumps(values, ensure_ascii=True).encode("ascii")).hexdigest()


def trial_path():
    from hook_io import trial_file
    return Path(trial_file())


def _connect(path, *, hook=False):
    if hook:
        # Never initialize or migrate a database on the blocking hook path.
        db = sqlite3.connect(path.absolute().as_uri() + "?mode=rw", uri=True, timeout=0.003)
    else:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        db = sqlite3.connect(str(path), timeout=2)
    db.row_factory = sqlite3.Row
    return db


def _overlap(db, runtime, feature, tool):
    return db.execute(
        "SELECT 1 FROM paused WHERE active=1 AND runtime=? AND "
        "(feature='all' OR ?='all' OR (feature=? AND (tool='' OR ?='' OR tool=?))) LIMIT 1",
        (runtime, feature, feature, tool, tool)).fetchone() is not None


def _killed(row):
    """True when a job marked running has no living runner, so nothing will ever end it."""
    from hook_bg_queue import _pid_alive
    # No owner: a version that did not record one started it.
    return not ("owner" in row.keys() and row["owner"] and _pid_alive(row["owner"]))


def start_job(name, *, project, family, model, effort, context, feature, tool="",
              partial=False, runtime="claude", block=None):
    """Assign before the host starts, without exposing the next arm to the user."""
    from _measure.holdout_report import MIN_SESSIONS
    import secrets

    if runtime != "claude" or feature not in FEATURES:
        raise ValueError("Unsupported experiment runtime or feature")
    if not all(usable_id(v) for v in (name, project, family, model, effort, context)):
        raise ValueError("Missing matching information")
    if (feature == "mcp" and not re.fullmatch(r"mcp__.+__.+", tool)) or (feature != "mcp" and tool):
        raise ValueError("Use --tool mcp__server__name for MCP trials only")
    job = _digest(name)
    tool = _digest(tool) if tool else ""
    cohort = _digest(project, runtime, model, effort, family, context, feature, tool, partial)
    block = block or "%04d-W%02d" % datetime.now().isocalendar()[:2]
    with closing(_connect(trial_path())) as db, db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript(_TRIAL_SCHEMA)
        db.execute("BEGIN IMMEDIATE")
        if "owner" not in {column["name"] for column in db.execute("PRAGMA table_info(jobs)")}:
            db.execute("ALTER TABLE jobs ADD COLUMN owner INTEGER")
        previous = db.execute("SELECT * FROM jobs WHERE job=?", (job,)).fetchone()
        if _overlap(db, runtime, feature, tool):
            raise ValueError("Feature paused by a local trial")
        if previous:
            if previous["cohort"] != cohort or previous["evidence"] is not None or (
                    previous["running"] and not _killed(previous)):
                raise ValueError("Job already running, scored, or has different matching information")
            # Still running here means killed: its lost time can never count as a clean result.
            db.execute("UPDATE jobs SET partial=MAX(partial,running), running=1, owner=? WHERE job=?",
                       (os.getpid(), job))
        else:
            pending = db.execute(
                "SELECT pair_id,arm FROM jobs WHERE cohort=? AND block=? GROUP BY pair_id "
                "HAVING COUNT(*)=1 ORDER BY MIN(rowid) LIMIT 1", (cohort, block)).fetchone()
            if pending:
                pair_id = pending["pair_id"]
                assigned = CONTROL if pending["arm"] == TREATMENT else TREATMENT
            else:
                count = db.execute("SELECT COUNT(DISTINCT pair_id) FROM jobs WHERE cohort=?",
                                   (cohort,)).fetchone()[0]
                if count >= MIN_SESSIONS:
                    raise ValueError("Fixed trial window closed")
                pair_id = uuid.uuid4().hex
                assigned = secrets.choice((CONTROL, TREATMENT))
            db.execute("INSERT INTO jobs(job,cohort,block,pair_id,arm,runtime,feature,tool,partial,owner) "
                       "VALUES (?,?,?,?,?,?,?,?,?,?)",
                       (job, cohort, block, pair_id, assigned, runtime, feature, tool, int(partial), os.getpid()))
        return job


def end_run(job, elapsed_ms):
    with closing(_connect(trial_path())) as db, db:
        cursor = db.execute("UPDATE jobs SET running=0, owner=NULL, elapsed_ms=COALESCE(elapsed_ms,0)+? "
                            "WHERE job=? AND running=1", (elapsed_ms, job))
        if cursor.rowcount != 1:
            raise ValueError("No running job")


def _feature(payload):
    tool = payload.get("tool_name")
    if isinstance(tool, str) and tool.startswith("mcp__"):
        return "mcp", _digest(tool)
    if tool in ("Bash", "PowerShell"):
        return "bash", ""
    if tool == "Read":
        return "read", ""
    return "other", ""


def _trial_skip(db, job, runtime, payload, sid):
    feature, tool = _feature(payload)
    paused = _overlap(db, runtime, feature, tool)
    if not job:
        return paused
    row = db.execute("SELECT * FROM jobs WHERE job=?", (job,)).fetchone()
    if not row or not row["running"]:
        return True
    scoped = row["feature"] == "all" or (feature == row["feature"] and tool == row["tool"])
    crossed = (runtime != row["runtime"] or not usable_id(sid) or (scoped and paused)
               or bool(share()))
    if usable_id(sid):
        key = _digest(sid)
        owner = db.execute("SELECT job FROM sessions WHERE sid=?", (key,)).fetchone()
        if not owner:
            db.execute("INSERT OR IGNORE INTO sessions VALUES (?,?)", (key, job))
            owner = db.execute("SELECT job FROM sessions WHERE sid=?", (key,)).fetchone()
        crossed |= owner["job"] != job
    # These are hook observations, not proof of delivery or acceptance.
    event = payload.get("hook_event_name")
    requested = int(scoped and feature == "mcp" and event == "PreToolUse")
    executed = int(scoped and feature == "mcp" and event == "PostToolUse")
    first_eligible = scoped and not row["eligible"]
    if crossed or requested or executed or first_eligible:
        db.execute("UPDATE jobs SET crossover=MAX(crossover,?), requested=requested+?, "
                   "executed=executed+?,eligible=MAX(eligible,?) WHERE job=?",
                   (int(crossed), requested, executed, int(first_eligible), job))
    return crossed or row["crossover"] or row["arm"] == CONTROL or not scoped


def mark_partial(job):
    """Flag a skipped trial observation without waiting for SQLite."""
    if job and re.fullmatch("[a-f0-9]{64}", job):
        try:
            trial_path().with_name(job + ".partial").touch(mode=0o600)
        except OSError:
            # A failed evidence write must still let the host run its tool.
            pass


def bypass_hook(payload):
    """True means exit silently before importing any intervention code."""
    global _dispatch_arm
    sid = (payload.get("parent_session_id") or payload.get("session_id")
           or os.environ.get("CLAUDE_SESSION_ID") or os.environ.get("CODEX_THREAD_ID"))
    job = os.environ.get(JOB_ENV)
    if not job and share():
        if not usable_id(sid):
            return True
        _dispatch_arm = arm(sid, hook=True)
        if _dispatch_arm == CONTROL:
            return True
    path = trial_path()
    if not job and not path.with_suffix(".paused").is_file():
        return False
    try:
        runtime = os.environ.get("TOKEN_OPTIMIZER_RUNTIME") or "claude"
        with closing(_connect(path, hook=True)) as db, db:
            return _trial_skip(db, job, runtime, payload, sid)
    except (sqlite3.Error, OSError):
        # A busy recorder cannot justify transforming an unknown arm. Mark
        # missing exposure outside SQLite so the report cannot claim a win.
        mark_partial(job)
        # A pause marker also protects ordinary hooks. Leave the original
        # tool call untouched until the ledger can confirm its scope.
        return True


# Optional user-confirmed evidence. In particular a PostToolUse event alone
# does not establish that the model received, used or accepted the result.
CONFIRMATIONS = ("required", "denied", "delivered", "expanded", "retried", "accepted", "fresh")


def _pause_reason(on, off):
    from _measure.holdout_report import usd_difference

    if on.get("crossover"):
        return None
    if on["status"] in ("dropped", "blocked"):
        return "required tool " + on["status"]
    if (not off or off.get("crossover") or off["status"] != "success"
            or on["partial"] or off["partial"]):
        return None
    if on["status"] in ("abandoned", "timeout", "failure"):
        return "lost completion"
    if on["status"] != "success":
        return None
    if on.get("tokens") is not None and off.get("tokens") is not None and on["tokens"] > off["tokens"]:
        return "higher paired tokens"
    if (on.get("usd") is not None and off.get("usd") is not None
            and usd_difference(off["usd"], on["usd"]) < 0):
        return "higher paired usd"
    return None


def finish_job(name, status, paths=(), *, facade=None, **counts):
    """Seal the job, debit all requests and persist any protective pause atomically."""
    from _measure import holdout_report
    if status not in holdout_report.OUTCOMES:
        raise ValueError("Invalid outcome")
    if any(key not in CONFIRMATIONS or type(value) is not int or value < 0 for key, value in counts.items()):
        raise ValueError("Invalid tool evidence")
    if status == "success" and counts.get("accepted", 0) < counts.get("required", 0):
        raise ValueError("Success requires acceptance of all required results")
    job = _digest(name)
    path = trial_path()
    if not path.is_file():
        raise ValueError("No local trial")
    evidence, requests, sessions = holdout_report.read_usage(paths, facade, include_aliases=True)
    evidence.update(counts)
    with closing(_connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        current = db.execute("SELECT * FROM jobs WHERE job=?", (job,)).fetchone()
        if not current or current["evidence"] is not None or (current["running"] and not _killed(current)):
            raise ValueError("Job missing, running or already scored")
        seen = {r[0] for r in db.execute("SELECT sid FROM sessions WHERE job=?", (job,))}
        if sessions and not sessions.issubset(seen):
            raise ValueError("Transcript does not belong to this trial job")
        if paths and (not sessions or not seen.issubset(sessions)):
            raise ValueError("Include the complete session and all retries")
        if status == "success" and paths and not requests:
            raise ValueError("Success needs provider usage or an explicitly unmeasured job")
        partial = (current["partial"] or current["running"] or path.with_name(job + ".partial").exists()
                   or not seen or not current["eligible"] or evidence["tokens"] is None
                   or not evidence.get("first_model"))
        if current["feature"] == "mcp" and status == "success":
            partial |= not current["executed"] or not counts.get("accepted")
        try:
            db.executemany("INSERT INTO requests VALUES (?,?)", ((key, job) for key in requests))
        except sqlite3.IntegrityError as exc:
            raise ValueError("A request was already counted in another job") from exc
        owner = "owner=NULL," if "owner" in current.keys() else ""  # a store from before the column
        db.execute(f"UPDATE jobs SET running=0,{owner}status=?,evidence=?,partial=? WHERE job=?",
                   (status, json.dumps(evidence, allow_nan=False), int(partial), job))
        pair = {}
        for row in db.execute("SELECT * FROM jobs WHERE pair_id=?", (current["pair_id"],)):
            item = dict(row)
            item.update(json.loads(item.pop("evidence") or "{}"))
            pair[item["arm"]] = item
        on, off = pair.get(TREATMENT), pair.get(CONTROL)
        if on and off and on.get("first_model") and off.get("first_model") and on["first_model"] != off["first_model"]:
            db.execute("UPDATE jobs SET partial=1 WHERE pair_id=?", (current["pair_id"],))
            on["partial"] = off["partial"] = 1
        reason = _pause_reason(on, off) if on else None
        if on and on["job"] != job and on["status"] in ("dropped", "blocked"):
            # This outcome was already evaluated when the treatment closed.
            # Scoring its control later must not undo a manual restoration.
            reason = None
        if reason:
            # Publish the cheap dispatcher hint before commit. A stale hint
            # only costs a lookup. The transaction remains authoritative.
            path.with_suffix(".paused").touch(mode=0o600)
            db.execute("INSERT INTO paused VALUES (?,?,?,?,?,1) ON CONFLICT(runtime,feature,tool) "
                       "DO UPDATE SET job=excluded.job, reason=excluded.reason, active=1",
                       (on["runtime"], on["feature"], on["tool"], on["job"], reason))
        return reason


def restore(cohort):
    """Undo just the named pause, retaining its evidence."""
    path = trial_path()
    if not path.is_file() or not re.fullmatch("[0-9a-f]{12}", cohort):
        raise ValueError("Use the trial ID shown by --pairs")
    with closing(_connect(path)) as db, db:
        changed = db.execute("UPDATE paused SET active=0 WHERE active=1 AND job IN "
                             "(SELECT job FROM jobs WHERE substr(cohort,1,12)=?)", (cohort,))
        if changed.rowcount != 1:
            raise ValueError("No unique active pause for that trial")


def shadow_bash(command: str, stdout: str, exit_code: int | None) -> None:
    """Control arm: record what compression would have removed. Emits nothing,
    archives nothing, writes no coverage-funnel row. Fail-open."""
    try:
        from coverage_funnel import classify_result
        verdict = classify_result(command, stdout, is_error=bool(exit_code))
        if verdict["gate"] != "compressed":
            return
        from compression_log import log_compression_event
        from credential_patterns import redact_credentials as _redact
        log_compression_event(
            feature=("build_output_compress" if verdict["reason"] == "build_output"
                     else "bash_compress_pipeline"),
            session_id=os.environ.get("CLAUDE_SESSION_ID", ""),
            command_pattern=_redact(command)[:100],
            original_tokens=verdict["tokens"],
            compressed_tokens=max(0, verdict["tokens"] - verdict["removed"]),
            quality_preserved=True, verified=False, tier="opportunity",
            detail="holdout_control",
        )
    except Exception:
        pass
