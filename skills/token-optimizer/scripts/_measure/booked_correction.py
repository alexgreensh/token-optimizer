"""One-time correction of savings that older versions booked and should not have.

Runs once per history, the first time a savings summary is built after the
upgrade. It re-checks three kinds of rows:

  followed nudges   Claude Code compacted the session by itself, so nobody
                    followed the nudge
  setup trims       the change was never proven ours, the file stopped loading,
                    the person put the thing back, or the session ran in a folder
                    whose name only starts the same
  long outputs      Claude Code hands a hook the first 30,000 characters of a
                    longer output and by itself shows the model only a short
                    preview, so shortening those 30,000 saved nothing

Nothing is deleted. A row that fails gets an entry in savings_voids with the
reason and the amount, and the counted views leave it out. A trim gets a dated
close record. undo() reverses both. A row that cannot be checked (its transcript
is gone) stays as it is and is counted as unchecked in the receipt.
"""
from __future__ import annotations

import json
import re
import sqlite3
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path

TABLE = "savings_voids"
META_KEY = "booked_correction_v1"
SCAN_SECONDS = 20.0                   # then what was found is stored; a page or report build goes on from there
REST_BYTES = 4 * 1024 * 1024
AUTO_COMPACTION = "Claude Code compacted this session by itself"
LONG_OUTPUT = "Claude Code stored this output and shows a preview by itself"
SHRINK = "compression:"               # event_type of a compression_events row in savings_voids
HOST_LIMIT = 30_000
PREVIEW_SINCE = (2, 1, 247)           # first Claude Code version seen to show the preview
_STORED_BASH = re.compile(r"[a-z0-9]{6,12}\.txt")      # other tools' stored results are named differently


def view_filter(alias):
    """Row ids can be reused after old rows are pruned, so type and time must match too."""
    return ("NOT EXISTS (SELECT 1 FROM main." + TABLE + " sv WHERE sv.event_id=" + alias + ".id AND sv.event_type="
            + alias + ".event_type AND sv.event_ts=" + alias + ".timestamp AND sv.restored_at IS NULL)")


def shrink_view_filter(alias):
    """The same for compression_events."""
    return (" AND NOT EXISTS (SELECT 1 FROM main." + TABLE + " sv WHERE sv.event_id=" + alias + ".id AND sv.event_type='"
            + SHRINK + "'||" + alias + ".feature AND sv.event_ts=" + alias + ".timestamp AND sv.restored_at IS NULL)")


def has_table(conn):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)).fetchone() is not None


def _ensure(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS " + TABLE + " (event_id INTEGER NOT NULL, event_type TEXT NOT NULL, "
                 "event_ts TEXT NOT NULL, tokens_saved INTEGER, cost_saved_usd REAL, reason TEXT NOT NULL, "
                 "voided_at TEXT NOT NULL, restored_at TEXT, PRIMARY KEY (event_id, event_type, event_ts))")
    conn.execute("CREATE TABLE IF NOT EXISTS token_optimizer_meta (key TEXT PRIMARY KEY, value TEXT)")


def receipt(conn):
    """What the correction did so far, or {}."""
    try:
        row = conn.execute("SELECT value FROM token_optimizer_meta WHERE key=?", (META_KEY,)).fetchone()
        value = json.loads(row[0]) if row else {}
    except (sqlite3.Error, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _lines(path):
    """The raw lines of a transcript, one in memory at a time, with the usual rests of a report."""
    from . import report_work
    read = REST_BYTES
    with open(path, "rb") as stream:
        for line in stream:
            read += len(line)
            if read >= REST_BYTES:
                report_work.checkpoint()
                read = 0
            yield line


def _now():
    from . import structural_ledger
    return structural_ledger.now_iso()


# ------------------------------------------------------------------ followed nudges

def _compacted_by_itself(path, action_ts):
    """True or False for the compaction at action_ts, None when nothing says."""
    from . import nudge_followthrough, report_work
    if not path or not Path(path).is_file():
        return None
    for n, row in enumerate(nudge_followthrough._rows(Path(path))):
        if n % 1000 == 0:
            report_work.checkpoint()
        if row.get("subtype") == "compact_boundary" and row.get("timestamp") == action_ts:
            return nudge_followthrough._automatic(row) if isinstance(row.get("compactMetadata"), dict) else None
    return False      # a /clear or a new session


def _nudges(conn):
    """([(event id, reason)], unchecked)"""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='nudge_events'").fetchone():
        return [], 0
    bad, unchecked = [], 0
    for event_id, path, action_ts in conn.execute(
            "SELECT savings_event_id, transcript_path, action_ts FROM nudge_events "
            "WHERE status='followed' AND savings_event_id IS NOT NULL").fetchall():
        try:
            auto = _compacted_by_itself(path, action_ts)
        except OSError:
            auto = None
        if auto:
            bad.append((event_id, AUTO_COMPACTION))
        unchecked += auto is None
    return bad, unchecked


# ------------------------------------------------------------------ setup trims

def _loaded_again(facade, conn, trim, since, deadline, unreadable):
    """Look for the first session after this trim that loaded the server it switched off, and close the
    trim there. Returns None when finished, or the file time to go on from when the deadline passed.
    A session that cannot be read is skipped and added to `unreadable`: it would fail every later build too."""
    from . import lever_savings, nudge_followthrough, setup_attachment_counter, trim_truth
    project = trim["scope"][len("project:"):]
    needle = ("mcp__" + trim_truth._norm(trim["item"]) + "__").encode("utf-8")
    paths = []
    for (raw,) in conn.execute("SELECT DISTINCT jsonl_path FROM session_log WHERE jsonl_path LIKE ?",
                               ("%" + project + "%",)):
        path = Path(raw)
        try:
            if path.parent.name == project and path.is_file() and path.stat().st_mtime > since:
                paths.append((path.stat().st_mtime, path))
        except OSError:
            unreadable.add(path.stem)
    for changed, path in sorted(paths):
        if time.monotonic() > deadline:
            return since
        try:
            if any(needle in line.lower() for line in _lines(path)):
                turns = facade.parse_session_turns(path) or []
                stamps = [lever_savings._parse_iso_epoch(t.get("timestamp")) for t in turns]
                stamps = [s for s in stamps + [nudge_followthrough._start(path)] if s is not None]
                seen = trim_truth.servers_seen(list(setup_attachment_counter.read_transcript(path)), turns)
                if stamps and not trim_truth.trims_that_hold(facade, [trim], seen, project, min(stamps)):
                    return None
        except OSError:
            unreadable.add(path.stem)
        since = changed
    return None


def _never_listed(trim):
    from . import trim_truth
    skill_md = Path(trim["evidence"]) / "SKILL.md" if trim["component"] == "skills" and trim["evidence"] else None
    return (skill_md is not None and trim["source"] == "audit_action" and int(trim["tokens_after"]) == 0
            and skill_md.is_file() and trim_truth.is_hidden(skill_md))


def _settle_trims(facade, conn, done, deadline):
    """Close what no longer holds, dated to when it stopped. Returns False when time ran out."""
    from . import structural_ledger as ledger
    scanned = done.setdefault("scanned", {})
    for trim in ledger.load_trims(facade.SNAPSHOT_DIR):
        if trim["reopened"]:
            continue
        if not trim["closed_at"] and _never_listed(trim):
            ledger.close_trim(facade.SNAPSHOT_DIR, trim["id"], trim["ts"], "skill was never listed")
        elif (trim["source"] == "apply_safe" and trim["component"] == "mcp_tools"
                and trim["scope"].startswith("project:") and scanned.get(trim["id"], 0) is not None):
            unreadable = set(done.get("unreadable", ()))
            scanned[trim["id"]] = _loaded_again(
                facade, conn, trim, scanned.get(trim["id"]) or trim["ts_epoch"], deadline, unreadable)
            done["unreadable"] = sorted(unreadable)
            if scanned[trim["id"]] is not None:
                return False
    return True


def _trim_rows(facade, conn):
    """Booked rows of a closed trim, for sessions that started at or after the close, and rows of sessions in another folder."""
    from . import structural_ledger as ledger, structural_value, trim_truth
    trims = {t["id"]: t for t in ledger.load_trims(facade.SNAPSHOT_DIR) if t["closed_at"] or t["scope"].startswith("tree:")}
    rows = conn.execute("SELECT id, session_uuid, detail FROM savings_events "
                        "WHERE event_type='unused_setup_trim'").fetchall() if trims else []
    bad, unchecked = [], 0
    sessions = structural_value.load_sessions(conn) if rows else {}
    for event_id, sid, detail in rows:
        try:
            trim = trims.get(json.loads(detail or "{}").get("trim_id"))
        except (ValueError, AttributeError):
            trim = None
        if trim is None:
            continue
        project, start, _foreign = sessions.get(structural_value._hash63(sid)) or ("", None, None)
        key = trim["scope"][len("tree:"):] if trim["scope"].startswith("tree:") else None
        if key and project.startswith(key + "-") and trim_truth.runs_below(key, project, str(facade.HOME)) is False:
            bad.append((event_id, "the session ran in another folder"))
            continue
        if not trim["closed_at"]:
            continue
        if trim["closed_epoch"] <= trim["ts_epoch"] or (start is not None and start >= trim["closed_epoch"]):
            bad.append((event_id, "setup change: " + str(trim["close_reason"])))
        unchecked += start is None and trim["closed_epoch"] > trim["ts_epoch"]
    return bad, unchecked


# ------------------------------------------------------------------ long outputs

def _epoch(stamp):
    return datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp()     # without a zone: local time


def _version(text):
    return tuple(int(n) for n in re.findall(r"\d+", str(text or ""))[:3])


def _bash_calls(path):
    """[(asked, answered, command)] for the Bash calls of one transcript whose Claude Code shows a preview."""
    asked, calls = {}, []
    for line in _lines(path):
        if b'"tool_use"' not in line and b'"tool_result"' not in line:
            continue
        try:
            row = json.loads(line)
            stamp, content = _epoch(row["timestamp"]), row["message"]["content"]
        except (ValueError, KeyError, TypeError, OverflowError, RecursionError):
            continue
        for block in content if isinstance(content, list) else ():
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use" and block.get("name") == "Bash":
                given = block.get("input")         # an odd shape is a call without a name: it proves nothing
                asked[str(block.get("id"))] = stamp, str(given.get("command") or "") if isinstance(given, dict) else ""
            elif block.get("type") == "tool_result" and str(block.get("tool_use_id")) in asked:
                start, command = asked.pop(str(block["tool_use_id"]))
                if _version(row.get("version")) >= PREVIEW_SINCE:
                    calls.append((start, stamp, " ".join(command.split())))
    return calls


def _stored_outputs(folder):
    """When each Bash output over the limit was stored for this session."""
    times = []
    for path in folder.glob("*.txt") if folder.is_dir() else ():
        if _STORED_BASH.fullmatch(path.name) and path.stat().st_size > HOST_LIMIT:
            if len(path.read_text(encoding="utf-8", errors="replace")) > HOST_LIMIT:
                times.append(path.stat().st_mtime)
    return times


def _long_outputs(facade, conn, done, deadline):
    """[event id] of shortened outputs that Claude Code had stored by itself. done["outputs"] is the last
    session looked at, True when all are; a row without that proof stays."""
    if done.get("outputs") is True or facade.detect_runtime() != "claude":
        return [], True
    try:
        rows = conn.execute(
            "SELECT id, timestamp, COALESCE(NULLIF(session_uuid,''), session_id), command_pattern FROM compression_events "
            "WHERE verified=1 AND original_tokens>compressed_tokens AND original_tokens BETWEEN ? AND ? "
            "AND COALESCE(command_pattern,'')<>'' AND COALESCE(NULLIF(session_uuid,''), session_id, '')<>''",
            (int(HOST_LIMIT / 3.3) - 5, int(HOST_LIMIT / 3.3) + 1)).fetchall()      # what 30,000 characters were booked as
    except sqlite3.OperationalError:
        return [], True                                        # a history without that table
    sessions = defaultdict(list)
    for row in rows:
        sessions[str(row[2])].append(row)
    files, bad = {}, []
    for path in (Path(facade.CLAUDE_DIR) / "projects").glob("*/*.jsonl") if sessions else ():
        files.setdefault(path.stem, path)
    for session in sorted(sessions):
        if session <= str(done.get("outputs") or "") or session not in files:
            continue
        if time.monotonic() > deadline:
            return bad, False
        try:
            base = files[session].with_suffix("")
            stored = _stored_outputs(base / "tool-results")
            calls = [call for path in (files[session], *base.glob("subagents/**/*.jsonl"))
                     for call in _bash_calls(path)] if stored else []
        except OSError:
            continue
        for event_id, stamp, _, pattern in sessions[session]:
            try:
                at = _epoch(stamp)
            except (ValueError, OverflowError):
                continue
            head = " ".join(str(pattern).split())[:20]
            running = [c for c in calls if c[0] - 1 <= at <= c[1] + 3 and head in c[2]]
            if len(running) == 1 and any(running[0][0] - 1 <= t <= running[0][1] + 3 for t in stored):
                bad.append(event_id)
        done["outputs"] = session
    done["outputs"] = True
    return bad, True


# ------------------------------------------------------------------ run and undo

def run_once(facade, conn=None):
    """Correct this history if that has not been done. Never raises; a failed pass is tried again next time.

    A page or report build goes on until it is done, storing every 20 seconds what it found, so a
    stopped one loses little. Everything else makes one such pass. Until the receipt says done the
    booked totals are too high and savings_story.costs_pending() says so."""
    from . import archive_proof, report_work
    owned = conn is None
    try:
        if owned:
            if not Path(facade.TRENDS_DB).exists():
                return {}
            conn = facade._init_trends_db()
        done = receipt(conn)
        if done.get("done") or conn.in_transaction:
            return done
        nudges = _nudges(conn)
        while True:
            before = dict(done.get("scanned") or {}), done.get("outputs")
            done = _run(facade, conn, done, nudges)
            stuck = before == (done.get("scanned") or {}, done.get("outputs"))
            if done["done"] or stuck or report_work.building() not in archive_proof.REPORTS:
                return done
    except Exception as exc:
        from . import nudge_followthrough
        nudge_followthrough._diagnostic(facade, exc)
        return {}
    finally:
        if owned and conn is not None:
            conn.close()


def _run(facade, conn, done, nudges):
    from . import structural_ledger as ledger, trim_truth
    before = {t["id"]: t["closed_at"] for t in ledger.load_trims(facade.SNAPSHOT_DIR)}
    claude = facade.detect_runtime() == "claude"
    if claude:
        trim_truth.settle(facade)
    deadline = time.monotonic() + SCAN_SECONDS
    finished = not claude or _settle_trims(facade, conn, done, deadline)
    outputs, all_read = _long_outputs(facade, conn, done, deadline)
    closed = [t["id"] for t in ledger.load_trims(facade.SNAPSHOT_DIR) if t["closed_at"] != before.get(t["id"])]
    nudges, unread = nudges
    trims, undated = _trim_rows(facade, conn)
    now = _now()
    try:
        conn.execute("BEGIN IMMEDIATE")
        _ensure(conn)
        for event_id, reason in nudges + trims:
            conn.execute("INSERT OR IGNORE INTO " + TABLE + " SELECT id, event_type, timestamp, tokens_saved, "
                         "cost_saved_usd, ?, ?, NULL FROM savings_events WHERE id=?", (reason, now, event_id))
        for event_id in outputs:
            conn.execute("INSERT OR IGNORE INTO " + TABLE + " SELECT id, ?||feature, timestamp, original_tokens-compressed_tokens, "
                         "NULL, ?, ?, NULL FROM compression_events WHERE id=?", (SHRINK, LONG_OUTPUT, now, event_id))
        count, tokens, usd = conn.execute("SELECT COUNT(*), COALESCE(SUM(tokens_saved),0), "
                                          "COALESCE(SUM(cost_saved_usd),0) FROM " + TABLE).fetchone()
        done.update(at=now, done=bool(finished and all_read), voided_rows=count, voided_tokens=tokens, voided_usd=round(usd, 4),
                    trims_closed=sorted(set(done.get("trims_closed", ())) | set(closed)), unchecked=unread + undated + len(done.get("unreadable", ())))
        conn.execute("INSERT OR REPLACE INTO token_optimizer_meta (key, value) VALUES (?, ?)",
                     (META_KEY, json.dumps(done, sort_keys=True)))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    for view in ("counted_savings_events", "counted_compression_events"):
        conn.execute("DROP VIEW IF EXISTS temp." + view)      # made before the voids table existed
    return done


def undo(facade, conn):
    """Count every corrected row and trim again. The records of the correction stay."""
    from . import structural_ledger as ledger
    if not has_table(conn):
        return 0
    now = _now()
    for trim_id in receipt(conn).get("trims_closed", ()):
        ledger.reopen_trim(facade.SNAPSHOT_DIR, trim_id, now, "correction undone")
    count = conn.execute("UPDATE " + TABLE + " SET restored_at=? WHERE restored_at IS NULL", (now,)).rowcount
    conn.commit()
    return count
