"""Check at the source that an archived tool result was really replaced.

The archive hook returns a trimmed replacement and logs "replaced" right
away. Whether the host honoured the replacement only shows later, in the
session transcript: the tool_result there is either the pointer or the full
output. Some host versions ignored the replacement for months while the
ledger kept claiming the saving, and nothing warned.

``record`` notes each replacement as pending. ``verify`` runs on a later hook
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
            stream.readline()
        for line in stream.read(limit).splitlines() if inline else stream:
            if b'"tool_result"' not in line or not any(t.encode() in line for t in wanted):
                continue
            try:
                record = json.loads(line)
            except ValueError:
                continue
            content = (record.get("message") or {}).get("content") if isinstance(record, dict) else None
            for block in content if isinstance(content, list) else []:
                if not isinstance(block, dict) or block.get("type") != "tool_result" or block.get("tool_use_id") not in wanted:
                    continue
                value = block.get("content")
                if isinstance(value, list):
                    value = "\n".join(b.get("text", "") for b in value if isinstance(b, dict) and b.get("type") == "text")
                if isinstance(value, str):
                    found[block["tool_use_id"]] = (len(value), MARKER in value)
    return found


def verdict_for(length, has_marker, original_chars, pointer_chars):
    if has_marker or abs(length - pointer_chars) <= max(100, pointer_chars * 0.1):
        return "pointer"
    if length >= 0.9 * original_chars:
        return "full"
    return None


def _judge(conn, session_id, limit, inline=False, host_id=None):
    # A pending row may belong to an abandoned transcript. Share one byte
    # budget across paths, newest first, or target the exact re-fetch.
    target = " AND tool_use_id=?" if host_id is not None else ""
    args = (session_id, host_id, limit) if target else (session_id, limit)
    rows = conn.execute("SELECT tool_use_id, original_chars, pointer_chars, transcript_path FROM " + TABLE +
                        " WHERE session_id=? AND verdict IS NULL" + target +
                        " ORDER BY logged_at DESC, rowid DESC LIMIT ?", args).fetchall()
    by_path = {}
    for host, _, _, path in rows:
        by_path.setdefault(path, set()).add(host)
    remaining = INLINE_BYTES if inline else TAIL_BYTES
    found = {}
    deferred = False
    for path, wanted in by_path.items():
        try:
            size = os.stat(path).st_size
            if not size:
                continue
            if inline and size > remaining:
                deferred = True
                continue
            if not remaining:
                break
            budget = min(size, remaining)
            remaining -= budget
            results = _tail_results(path, wanted, inline=inline, budget=budget)
            if results is None:
                deferred = True
            else:
                found.update(results)
        except (OSError, TypeError, ValueError):
            continue
    now = datetime.now().isoformat()
    judged = 0
    for tool_use_id, original, pointer, _ in rows:
        if tool_use_id not in found:
            continue
        verdict = verdict_for(*found[tool_use_id], original, pointer)
        if verdict:
            judged += conn.execute("UPDATE " + TABLE + " SET verdict=?, checked_at=? "
                                   "WHERE session_id=? AND tool_use_id=? AND verdict IS NULL",
                                   (verdict, now, session_id, tool_use_id)).rowcount
    return None if deferred else judged


def track_mcp(conn, event_id, session_id, archive_id, host_id, tool, original, pointer, transcript):
    """Use the savings transaction. The transcript only knows the host ID."""
    conn.execute(_SCHEMA)
    conn.execute("CREATE TABLE IF NOT EXISTS archive_verification_keys (session_id TEXT, archive_id TEXT, "
                 "tool_use_id TEXT, PRIMARY KEY(session_id, archive_id))")
    conn.execute("CREATE INDEX IF NOT EXISTS archive_pending ON archive_verifications "
                 "(session_id, logged_at) WHERE verdict IS NULL")
    try:
        deferred = _judge(conn, session_id, 8, inline=True) is None
    except (OSError, TypeError, ValueError):
        deferred = False
    inserted = conn.execute("INSERT OR IGNORE INTO " + TABLE + " (tool_use_id,session_id,event_id,tool_name,"
                            "original_chars,pointer_chars,transcript_path,logged_at) VALUES (?,?,?,?,?,?,?,?)",
                            (host_id, session_id, event_id, tool, original, pointer,
                             str(transcript), datetime.now().isoformat()))
    # Never transfer an earlier verdict to a different result with a reused ID.
    if inserted.rowcount:
        conn.execute("INSERT INTO archive_verification_keys VALUES (?,?,?)", (session_id, archive_id, host_id))
    return deferred


def defer(trends_db, session_id):
    """A large transcript belongs outside the runner's buffered stdout path."""
    import subprocess
    import sys
    from spawn_utils import spawn_detached
    spawn_detached([sys.executable, str(Path(__file__).resolve()), str(trends_db), session_id],
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def verify(trends_db, session_id, limit=50):
    """Judge pending replacements of this session from its transcript. Never raises."""
    if not session_id:
        return 0
    conn = None
    judged = 0
    try:
        conn = _connect(trends_db)
        judged = _judge(conn, session_id, limit)
        conn.commit()
    except Exception:
        return 0
    finally:
        if conn is not None:
            conn.close()
    return judged


def health(conn, min_streak=MIN_STREAK):
    """{'status': ok|warning|unknown, ...} from the newest verdicts."""
    try:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)).fetchone():
            return {"status": "unknown", "verified": 0, "full": 0, "full_streak": 0}
        rows = conn.execute("SELECT verdict, checked_at FROM " + TABLE + " WHERE verdict IS NOT NULL "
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


def view_filter(alias):
    """SQL clause leaving out archive rows whose transcript kept the full result."""
    return ("NOT EXISTS (SELECT 1 FROM main." + TABLE + " w WHERE w.event_id=" + alias
            + ".id AND w.verdict='full')")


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
    verify(*sys.argv[1:3])
