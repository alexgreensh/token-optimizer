"""Check at the source that an archived tool result was really replaced.

The archive hook returns a trimmed replacement and logs "replaced" right
away. Whether the host honoured the replacement only shows later, in the
session transcript: the tool_result there is either the pointer or the full
output. Some host versions ignored the replacement for months while the
ledger kept claiming the saving, and nothing warned.

``record`` notes each replacement as pending. A worker runs ``verify`` after a later hook
call in the same session, reads back the tool_result for pending calls from
the transcript tail, and stores a verdict: ``pointer`` (the saving is real) or
``full`` (it is not; the counted view leaves that ledger row out). ``health``
raises a warning when the newest MIN_STREAK verdicts are all ``full``.

Hook hot path: stdlib only, bounded reads, never raises.
"""
import json
import os
import sqlite3
import stat
from datetime import datetime
from pathlib import Path

TABLE = "archive_verifications"
MIN_STREAK = 3
TAIL_BYTES = 16 * 1024 * 1024
INLINE_BYTES = 32 * 1024
EXPIRE_SECONDS = 86400
MARKER = "Full result archived"
_SCHEMA = ("CREATE TABLE IF NOT EXISTS " + TABLE + " (tool_use_id TEXT, session_id TEXT, event_id INTEGER, "
           "tool_name TEXT, original_chars INTEGER, pointer_chars INTEGER, transcript_path TEXT, "
           "logged_at TEXT, verdict TEXT, checked_at TEXT, PRIMARY KEY(session_id, tool_use_id))")


def _connect(trends_db, timeout=0):
    conn = sqlite3.connect(str(trends_db), timeout=timeout)
    conn.execute("PRAGMA busy_timeout=%d" % int(timeout * 1000))
    conn.execute(_SCHEMA)
    return conn


def record(trends_db, session_id, tool_use_id, tool_name, original_chars, pointer_chars, transcript_path, detail):
    """Note a logged replacement as pending verification. Never raises."""
    if not (session_id and tool_use_id and transcript_path):
        return
    conn = None
    try:
        conn = _connect(trends_db)
        row = conn.execute("SELECT max(id) FROM savings_events WHERE event_type IN ('tool_archive','builtin_grep','builtin_glob') AND session_id=? AND detail=?",
                           (session_id, detail)).fetchone()
        conn.execute("INSERT OR IGNORE INTO " + TABLE + " (tool_use_id, session_id, event_id, tool_name, original_chars, "
                     "pointer_chars, transcript_path, logged_at) VALUES (?,?,?,?,?,?,?,?)",
                     (tool_use_id, session_id, row[0] if row else None, tool_name, int(original_chars),
                      int(pointer_chars), str(transcript_path), datetime.now().isoformat()))
        conn.commit()
    except Exception:
        pass
    finally:
        if conn is not None:
            conn.close()


def _tail_results(path, wanted, inline=False, budget=None):
    """{tool_use_id: result text length, has pointer marker} from the transcript tail."""
    found = {}
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            return found
        size = info.st_size
        limit = INLINE_BYTES if inline else TAIL_BYTES
        if budget is not None:
            limit = min(limit, budget)
        if inline and size > limit:
            return None
        if size > limit:
            stream.seek(size - limit)
            limit -= len(stream.readline(limit))
        ids = [t.encode() for t in wanted]
        while limit:
            line = stream.readline(limit)
            if not line:
                break
            limit -= len(line)
            if b'"tool_result"' not in line or not any(t in line for t in ids):
                continue
            try:
                record = json.loads(line)
            except (ValueError, RecursionError):
                continue
            msg = record.get("message") if isinstance(record, dict) else None
            content = msg.get("content") if isinstance(msg, dict) else None
            for block in content if isinstance(content, list) else []:
                if not isinstance(block, dict) or block.get("type") != "tool_result":
                    continue
                key = block.get("tool_use_id")
                if not isinstance(key, str) or key not in wanted:
                    continue
                value = block.get("content")
                if isinstance(value, list):
                    value = "\n".join(b.get("text", "") for b in value if isinstance(b, dict) and b.get("type") == "text")
                if isinstance(value, str):
                    found[key] = (len(value), MARKER in value)
    return found


def verdict_for(length, has_marker, original_chars, pointer_chars):
    if not original_chars or not pointer_chars or not length:
        return None
    if length >= original_chars:
        return "full"
    if length == pointer_chars:
        return "pointer"
    if length >= 0.9 * original_chars:
        return "full"
    if has_marker:
        return "pointer"
    return None


def _pending(conn, session_id, limit, inline, host_id):
    target = " AND tool_use_id=?" if host_id is not None else ""
    args = (session_id, host_id, limit) if target else (session_id, limit)
    query = ("SELECT tool_use_id, original_chars, pointer_chars, transcript_path, logged_at "
             "FROM archive_verifications WHERE session_id=? AND verdict IS NULL" + target + " ORDER BY ")
    # A denial targets one host ID. Other inline checks prioritize recent deliveries.
    if inline or host_id is not None:
        return conn.execute(query + "logged_at DESC, rowid DESC LIMIT ?", args).fetchall()
    rows = conn.execute(query + "checked_at, logged_at DESC, rowid DESC LIMIT ?", args).fetchall()
    if len(rows) == limit and limit > 1:
        # Reserve part of a worker batch for the least recently attempted rows.
        oldest = conn.execute(query + "COALESCE(checked_at,logged_at), rowid LIMIT ?",
                              (session_id, limit // 2)).fetchall()
        rows = list(dict.fromkeys(oldest + rows))[:limit]
    return rows


def _judge(conn, session_id, limit, inline=False, host_id=None):
    rows = _pending(conn, session_id, limit, inline, host_id)
    paths = {}
    for key, _, _, path, _ in rows:
        paths.setdefault(path, set()).add(key)
    remaining = INLINE_BYTES if inline else TAIL_BYTES
    deferred = False
    now = datetime.now()
    updates = []
    for path, wanted in paths.items():
        try:
            size = os.stat(path).st_size
            budget = size if inline else min(size, TAIL_BYTES)
            if budget > remaining:
                # Rotate only files we attempted. A skipped file must not expire.
                deferred = True
                continue
            remaining -= budget
            found = _tail_results(path, wanted, inline=inline, budget=budget) if size else {}
            if found is None:
                deferred = True
                continue
        except (OSError, TypeError, ValueError, AttributeError):
            found = {}
        for key, original, pointer, source, logged in rows:
            if source != path:
                continue
            verdict = verdict_for(*found[key], original, pointer) if key in found else None
            if not verdict:
                if inline:
                    continue  # Only the worker can expire a pending result.
                try:
                    expired = now.timestamp() - datetime.fromisoformat(logged).timestamp() >= EXPIRE_SECONDS
                except (TypeError, ValueError, OverflowError, OSError):
                    expired = True
                if expired:
                    verdict = "unknown"
            updates.append((verdict, now.isoformat(), session_id, key))
    # Read all transcripts before taking a worker write lock.
    judged = 0
    for update in updates:
        changed = conn.execute("UPDATE archive_verifications SET verdict=?, checked_at=? "
                               "WHERE session_id=? AND tool_use_id=? AND verdict IS NULL", update).rowcount
        if update[0] in ("pointer", "full"):
            judged += changed
    return None if inline and deferred else judged


def track_mcp(conn, event_id, session_id, archive_id, host_id, tool, original, pointer, transcript):
    """Use the savings transaction. The transcript only knows the host ID."""
    conn.execute(_SCHEMA)
    conn.execute("CREATE TABLE IF NOT EXISTS archive_verification_keys (session_id TEXT, archive_id TEXT, "
                 "tool_use_id TEXT, PRIMARY KEY(session_id, archive_id))")
    conn.execute("CREATE INDEX IF NOT EXISTS archive_pending ON archive_verifications "
                 "(session_id, logged_at) WHERE verdict IS NULL")
    if os.environ.get("TOKEN_OPTIMIZER_HOOK_STARTED_WALL"):
        deferred = conn.execute("SELECT 1 FROM archive_verifications WHERE session_id=? "
                                "AND verdict IS NULL LIMIT 1", (session_id,)).fetchone() is not None
    else:
        deferred = _judge(conn, session_id, 8, inline=True) is None
    inserted = conn.execute("INSERT OR IGNORE INTO " + TABLE + " (tool_use_id,session_id,event_id,tool_name,"
                            "original_chars,pointer_chars,transcript_path,logged_at) VALUES (?,?,?,?,?,?,?,?)",
                            (host_id, session_id, event_id, tool, original, pointer,
                             str(transcript), datetime.now().isoformat()))
    # Never transfer an earlier verdict to a different result with a reused ID.
    if inserted.rowcount:
        conn.execute("INSERT INTO archive_verification_keys VALUES (?,?,?)", (session_id, archive_id, host_id))
    return deferred


def defer(trends_db, session_id):
    """Verify off the runner's buffered stdout path, regardless of transcript size."""
    import subprocess
    import sys
    from spawn_utils import spawn_detached
    spawn_detached([sys.executable, str(Path(__file__).resolve()), str(trends_db), session_id],
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def verify(trends_db, session_id, limit=50, *, worker=False):
    """Judge pending replacements of this session from its transcript. Never raises."""
    if not session_id:
        return 0
    conn = None
    judged = 0
    try:
        conn = _connect(trends_db)
        if not worker and os.environ.get("TOKEN_OPTIMIZER_HOOK_STARTED_WALL"):
            if conn.execute("SELECT 1 FROM archive_verifications WHERE session_id=? "
                            "AND verdict IS NULL LIMIT 1", (session_id,)).fetchone():
                defer(trends_db, session_id)
            return 0
        judged = _judge(conn, session_id, limit)
        conn.commit()
    except Exception:
        return 0
    finally:
        if conn is not None:
            conn.close()
    return judged


def reconcile(conn):
    """Catch up after ingestion, including the last result in a session."""
    if conn.in_transaction:
        return
    try:
        sessions = conn.execute(
            "SELECT session_id FROM archive_verifications WHERE verdict IS NULL "
            "GROUP BY session_id ORDER BY min(COALESCE(checked_at, logged_at)) LIMIT 8").fetchall()
        for (session,) in sessions:
            with conn:
                _judge(conn, session, 50)
    except sqlite3.Error:
        return


def health(conn, min_streak=MIN_STREAK):
    """{'status': ok|warning|unknown, ...} from the newest verdicts."""
    try:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)).fetchone():
            return {"status": "unknown", "verified": 0, "full": 0, "full_streak": 0}
        rows = conn.execute("SELECT verdict, checked_at FROM " + TABLE + " WHERE verdict IN ('pointer','full') "
                            "ORDER BY checked_at DESC, rowid DESC LIMIT 200").fetchall()
    except sqlite3.Error:
        return {"status": "unknown", "verified": 0, "full": 0, "full_streak": 0}
    streak = 0
    for verdict, _at in rows:
        if verdict != "full":
            break
        streak += 1
    full = sum(1 for v, _ in rows if v == "full")
    status = "unknown" if not rows else ("warning" if streak >= min_streak else "ok")
    out = {"status": status, "verified": len(rows), "full": full, "full_streak": streak,
           "last_checked": rows[0][1] if rows else None}
    if status == "warning":
        out["message"] = ("The last %d archived tool results stayed in full in the transcript: the host is not "
                          "applying archive replacements, and those savings are not counted." % streak)
    return out


def view_filter(alias, have_proof=True):
    """Only confirmed replacements earn credit. Older non-replacement ledgers have no proof table."""
    if not have_proof:
        return (f"({alias}.tokens_saved <= 0 OR ({alias}.event_type NOT IN ('builtin_grep','builtin_glob') "
                f"AND NOT ({alias}.event_type='tool_archive' AND COALESCE({alias}.detail,'') GLOB 'replaced *__*')))")
    return (f"({alias}.event_type NOT IN ('tool_archive','builtin_grep','builtin_glob') OR "
            f"{alias}.tokens_saved <= 0 OR ({alias}.id,{alias}.session_id) IN "
            f"(SELECT event_id,session_id FROM main.{TABLE} WHERE verdict='pointer'))")


def replacement_check(trends_db):
    """Health of archive replacements for the dashboard and audit. Never raises."""
    try:
        conn = sqlite3.connect(Path(trends_db).resolve().as_uri() + "?mode=ro", uri=True, timeout=1.0)
        try:
            return health(conn)
        finally:
            conn.close()
    except Exception:
        return {"status": "unknown", "verified": 0, "full": 0, "full_streak": 0}


if __name__ == "__main__":
    import sys
    verify(*sys.argv[1:3], worker=True)
