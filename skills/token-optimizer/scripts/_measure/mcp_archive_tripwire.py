"""Helpers for evaluating MCP archive re-expansion and building previews."""

import os
import re
import math
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path

# Break-even full-expand rate = initial saving / (full output + command).
# With the review fixture's 3,863-char pointer and 73-token command:
# 4,096 chars => 71/(1,242+73) = 5.4%, 8,192 => 1,312/(2,483+73) = 51.3%.
# Keep the smaller preview and price the actual hint before replacing anything.
PREVIEW_CHARS = 2304
MCP_MIN_CHARS = 8192
DENIAL_BUDGET = 96
RECOVERY_TOKENS = 96 + 192
SAMPLE_SIZE = 20
WINDOW = 300


def _connect(db):
    conn = sqlite3.connect(str(db), timeout=0)
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute('CREATE TABLE IF NOT EXISTS mcp_archive_net_observations '
                 '(tool TEXT NOT NULL, session TEXT NOT NULL, archive_id TEXT NOT NULL, '
                 'created REAL NOT NULL, saved INTEGER NOT NULL, PRIMARY KEY(session, archive_id))')
    conn.execute('CREATE INDEX IF NOT EXISTS mcp_archive_net_observations_tool_time '
                 'ON mcp_archive_net_observations(tool, created DESC)')
    conn.execute('CREATE TABLE IF NOT EXISTS mcp_archive_expand_calls '
                 '(session TEXT NOT NULL, archive_id TEXT NOT NULL, created REAL NOT NULL, output_tokens INTEGER)')
    conn.execute('CREATE INDEX IF NOT EXISTS mcp_archive_expand_calls_lookup '
                 'ON mcp_archive_expand_calls(session, archive_id, created)')
    conn.execute('CREATE TABLE IF NOT EXISTS mcp_archive_net_demotions '
                 '(tool TEXT PRIMARY KEY, created REAL NOT NULL, samples INTEGER NOT NULL, '
                 'archived INTEGER NOT NULL, reexpanded INTEGER NOT NULL, overhead INTEGER NOT NULL)')
    return conn


def record(db, tool, session, archive_id, saved, now=None):
    """Record a replacement, never an archive that served the full result."""
    try:
        with closing(_connect(db)) as conn, conn:
            conn.execute('INSERT OR IGNORE INTO mcp_archive_net_observations VALUES (?,?,?,?,?)',
                         (tool, session, archive_id, time.time() if now is None else now, saved))
    except sqlite3.Error:
        pass


def expand_call_overhead(archive_id, session=None):
    """Estimate the printed command, including the locator path and tool framing."""
    from refetch_fingerprint import expand_command
    command = expand_command(archive_id)
    if session:
        command += f" --session {session} --start 1536 --chars 1200"
        if " --runtime " not in command:
            command += " --runtime claude"
    return 16 + math.ceil(len(command) / 3.3)


def demoted(db, tool):
    """Read the last decision without creating tables or taking a writer lock."""
    if os.environ.get("TOKEN_OPTIMIZER_MCP_ARCHIVE_TRIPWIRE", "active").lower() != "active":
        return False
    db = Path(db)
    if not db.exists():
        return False
    try:
        from hook_state_markers import sqlite_file_uri
        with closing(sqlite3.connect(sqlite_file_uri(db, "ro"), uri=True, timeout=0)) as conn:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='mcp_archive_net_demotions'").fetchone():
                return False
            return bool(conn.execute("SELECT 1 FROM mcp_archive_net_demotions WHERE tool=?", (tool,)).fetchone())
    except (sqlite3.Error, OSError, ValueError):
        return True


def single_text(event):
    """Allow a plain string or one text block. Joining blocks loses boundaries."""
    if (any(event.get(k) for k in ("isError", "is_error", "error", "tool_error", "tool_response_error"))
            or any(k in event for k in ("structuredContent", "cursor", "nextCursor"))
            or event.get("success") is False or event.get("status") in ("error", "failed")):
        return None
    value = event["tool_response"]
    if isinstance(value, dict) and "content" in value:
        if (value.keys() - {"content", "isError", "is_error"}
                or value.get("isError", False) is not False or value.get("is_error", False) is not False):
            return None
        value = value["content"]
    if isinstance(value, list) and len(value) == 1:
        value = value[0]
    if isinstance(value, dict) and not value.keys() - {"type", "text"} and value.get("type", "text") == "text":
        value = value.get("text")
    if not isinstance(value, str) or "\x00" in value or (not value.isascii() and re.search(r"[\ud800-\udfff]", value)):
        return None
    return value


def replacement_for(response, key, sid, runtime, live, breaks_cluster):
    from refetch_fingerprint import recovery_command, recovery_window
    from token_estimate import CODE_CHARS_PER_TOKEN, estimate_tokens, size_content
    flags, sample = recovery_window(response)
    command = recovery_command(key, sid, runtime, flags)
    if not command:
        return None
    preview = structured_preview(response, breaks_cluster=breaks_cluster)
    hint = "For fresh data, call the tool again for current state." if live else "Call again for fresh data."
    replacement = (f"{preview}\n\n[Full result archived ({len(response):,} chars). {hint}\n"
                   f"Saved window (omit range for full):\n    {command}\n]")
    # Count the entire message. Reserve at least a denial, a recovery call
    # with framing and an extra turn. Retrieved text is debited on expand.
    call = estimate_tokens(command) + 16
    redirect = command[:-len(flags)] + "--start 1536 --chars 1200"
    denial = estimate_tokens("Identical results twice. Saved window (omit range for full):\n    " + redirect)
    orig_sized = size_content(response)
    orig_tok = orig_sized.total_tokens if orig_sized.media_blocks > 0 else int(len(response) / CODE_CHARS_PER_TOKEN)
    repl_tok = size_content(replacement).total_tokens if orig_sized.media_blocks > 0 else estimate_tokens(replacement)
    saved = (orig_tok - repl_tok
             - max(DENIAL_BUDGET, denial) - max(RECOVERY_TOKENS, call + 192))
    # Current bounded reader prints up to three navigation commands plus
    # provenance. Do not issue a pointer if even one targeted read loses.
    if saved <= 3 * call + 180 + estimate_tokens(sample):
        return None
    return replacement, saved


def record_rendered(db, session, data, archive_id, rendered):
    if '__' in (data.get('tool_name') or ''):
        record_expand(db, session, archive_id, rendered=rendered)


def record_expand(db, session, archive_id, now=None, rendered=None):
    """Price every CLI response, even when the ledger has no fresh debit."""
    try:
        from token_estimate import estimate_host_billed_tokens
        tokens = estimate_host_billed_tokens(rendered) if rendered is not None else None
        with closing(_connect(db)) as conn, conn:
            # Migrate old histories on expand, off the hook path. NULL
            # distinguishes calls that only have the historical ledger.
            conn.execute('BEGIN IMMEDIATE')
            if not _priced_calls(conn):
                conn.execute('ALTER TABLE mcp_archive_expand_calls ADD COLUMN output_tokens INTEGER')
            conn.execute('INSERT INTO mcp_archive_expand_calls (session,archive_id,created,output_tokens) '
                         'SELECT ?,?,?,? WHERE EXISTS '
                         '(SELECT 1 FROM mcp_archive_net_observations WHERE session=? AND archive_id=?)',
                         (session, archive_id, time.time() if now is None else now, tokens, session, archive_id))
    except Exception:
        pass


def _priced_calls(conn):
    return any(r[1] == 'output_tokens' for r in conn.execute('PRAGMA table_info(mcp_archive_expand_calls)'))


def _ledger_debits(conn, rows, now):
    """Read the sample's debits once, even if every call write was lost."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='savings_events'").fetchone():
        return {}
    starts = {(s, key): datetime.fromtimestamp(created).isoformat() for s, key, created, _ in rows}
    sessions = list({s for s, _ in starts})
    end = datetime.fromtimestamp(now).isoformat()
    slots = ','.join('?' for _ in sessions)
    debits = {}
    # Older databases may lack the session/type/time index. Defer a slow
    # decision instead of holding up the tool or judging a partial sample.
    deadline = time.monotonic() + 0.008
    conn.set_progress_handler(lambda: time.monotonic() >= deadline, 2000)
    try:
        matches = conn.execute(
            "SELECT session_id, detail, timestamp, tokens_saved FROM savings_events "
            f"WHERE session_id IN ({slots}) AND event_type='tool_archive_reexpand' "
            "AND timestamp BETWEEN ? AND ?", (*sessions, min(starts.values()), end))
        for session, detail, stamp, cost in matches:
            key = session, (detail or '').partition(' ')[0]
            if key in starts and stamp >= starts[key]:
                debits.setdefault(key, []).append((stamp, cost or 0))
    except sqlite3.OperationalError as exc:
        if str(exc) == "interrupted":
            return None
        raise
    finally:
        conn.set_progress_handler(None, 0)
    return debits


def _recovery_cost(conn, session, archive_id, created, now, priced, debits):
    totals = ('sum(output_tokens), count(output_tokens), min(CASE WHEN output_tokens IS NOT NULL THEN created END)'
              if priced else '0, 0, NULL')
    calls, tokens, measured, first = conn.execute(
        'SELECT count(*), ' + totals + ' FROM mcp_archive_expand_calls '
        'WHERE session=? AND archive_id=? AND created>=? AND created<=?',
        (session, archive_id, created, now)).fetchone()
    # Before the first measured call only ledger debits exist. After it,
    # the two sources overlap, so the ledger supplies a floor, never a bonus.
    cutoff = datetime.fromtimestamp(first).isoformat() if first is not None else None
    prior = [cost for stamp, cost in debits if cutoff is None or stamp < cutoff]
    tokens = max(sum(prior) + (tokens or 0), sum(cost for _, cost in debits))
    calls = max(calls, measured + len(prior), len(debits))
    return tokens, calls * expand_call_overhead(archive_id, session) if calls else 0


def decide(db, tool, active=True, now=None):
    """Recompute a sticky demotion on mature samples; shadow never blocks."""
    now = time.time() if now is None else now
    db_path = Path(db)
    if not db_path.is_file():
        return False
    # Fast read-only probe: avoid write-mode connect + DDL when < SAMPLE_SIZE mature rows.
    try:
        from hook_state_markers import sqlite_file_uri
        with closing(sqlite3.connect(sqlite_file_uri(db_path, "ro"), uri=True, timeout=0)) as rconn:
            tables = {
                r[0] for r in rconn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
                    "('mcp_archive_net_demotions', 'mcp_archive_net_observations')"
                ).fetchall()
            }
            if "mcp_archive_net_demotions" in tables:
                if rconn.execute("SELECT 1 FROM mcp_archive_net_demotions WHERE tool=?", (tool,)).fetchone():
                    return bool(active)
            if "mcp_archive_net_observations" not in tables:
                return False
            cnt_row = rconn.execute(
                "SELECT count(*) FROM (SELECT 1 FROM mcp_archive_net_observations "
                "WHERE tool=? AND created<=? LIMIT ?)",
                (tool, now - WINDOW, SAMPLE_SIZE),
            ).fetchone()
            if not cnt_row or int(cnt_row[0]) < SAMPLE_SIZE:
                return False
    except (sqlite3.Error, OSError, ValueError):
        pass
    blocked = False
    try:
        with closing(_connect(db)) as conn, conn:
            conn.execute('BEGIN')
            blocked = conn.execute('SELECT 1 FROM mcp_archive_net_demotions WHERE tool=?', (tool,)).fetchone()
            if not blocked:
                rows = conn.execute('SELECT session, archive_id, created, saved FROM mcp_archive_net_observations '
                                    'WHERE tool=? AND created<=? ORDER BY created DESC, rowid DESC LIMIT ?',
                                    (tool, now - WINDOW, SAMPLE_SIZE)).fetchall()
                if len(rows) < SAMPLE_SIZE:
                    return False
                expanded = overhead = 0
                priced = _priced_calls(conn)
                debits = _ledger_debits(conn, rows, now)
                if debits is None:
                    return bool(active)
                for session, archive_id, created, _ in rows:
                    output, command = _recovery_cost(conn, session, archive_id, created, now, priced,
                                                     debits.get((session, archive_id), ()))
                    expanded += output
                    overhead += command
                archived = sum(row[3] for row in rows)
                if expanded + overhead >= archived:
                    blocked = True
                    conn.execute('INSERT OR IGNORE INTO mcp_archive_net_demotions VALUES (?,?,?,?,?,?)',
                                 (tool, now, len(rows), archived, expanded, overhead))
            return bool(active and blocked)
    except (sqlite3.Error, OSError, ValueError):
        # A writer can prevent schema setup or committing a new decision.
        # Keep known losses suppressed and never wait for the writer.
        return bool(active and (blocked or demoted(db, tool)))


def evaluate(events, sample_size=20):
    """Demote a complete sample when its signed net is not positive."""
    recent = list(events)[-sample_size:]
    return len(recent) == sample_size and sum(reexpanded + overhead for _, reexpanded, overhead in recent) >= sum(saved for saved, _, _ in recent)


def structured_preview(text, limit=PREVIEW_CHARS, breaks_cluster=None):
    """Show both ends and a bounded outline of recognizable headings."""
    if len(text) <= limit:
        return text
    headings = []
    outline_chars = 0
    for line in text[:131072].splitlines():
        line = line.strip()
        prior = len(headings)
        if re.match(r'^#{1,6}\s+\S', line):
            headings.append(line[:120])
        else:
            key = re.match(r'^"([^"\\]{1,80})"\s*:', line)
            if key and key.group(1) not in headings:
                headings.append(key.group(1))
        if len(headings) > prior:
            outline_chars += len(headings[-1]) + 1
            if outline_chars > min(1000, limit // 3):
                break
    outline = '\n'.join(headings)
    outline = outline[:min(1000, limit // 3)]
    prefix = '\n\n[Outline]\n' + outline if outline else ''
    separator = '\n\n[... middle omitted ...]\n\n'
    remaining = max(0, limit - len(prefix) - len(separator))
    head = remaining * 2 // 3
    tail = remaining - head
    tail_start = len(text) - tail
    if breaks_cluster:
        while head > 0 and breaks_cluster(text, head):
            head -= 1
        while tail_start < len(text) and breaks_cluster(text, tail_start):
            tail_start += 1
    return text[:head] + prefix + separator + text[tail_start:]
