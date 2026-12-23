"""Settle archived tool results whose proof is still open, from the whole session.

archive_verify.py looks at the end of one transcript shortly after the call. That
misses a result written to a subagent's own file, one that a long session has
pushed out of the last 16 MB, and every row logged before the proof table existed.
This pass reads the session's main file and its subagent files once, line by line,
for all of its open rows together. It runs in the report build, never in a hook.

What it stores in archive_verifications:
  pointer  the short version is in the transcript: the saving counts
  full     the whole result is there: nothing was saved
  absent   every file was read to its end and the result is in none of them
  gone     there is no transcript left to look at
``unknown`` comes from versions that gave up after a day without this search, so
those rows are looked at once more. Only ``pointer`` is ever counted.

Rows younger than a day stay with archive_verify: their session may still be
running, and reading it again on every build would cost more than it tells.
"""
import json
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import archive_verify
from . import report_work, transcript_stream

PASS_BYTES = 128 * 1024 * 1024  # per build, as much as the tail checks may read
REST_BYTES = 4 * 1024 * 1024
WINDOW_SECONDS = 20
_LEDGER = re.compile(r'^replaced (\S+) \(([\d,]+) chars -> ([\d,]+) chars\)')


def _cutoff():
    return (datetime.now() - timedelta(seconds=archive_verify.EXPIRE_SECONDS)).isoformat()


def _is_time(stamp):
    try:
        return bool(datetime.fromisoformat(stamp))
    except ValueError:
        return False


def _open(conn, since=''):
    """{session id: (rows with a tool call id, older ledger rows)}, newest session first."""
    tables = {name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {archive_verify.TABLE, 'savings_events'} <= tables:
        return {}
    last, rows = _cutoff(), []
    for row in conn.execute(
            "SELECT session_id, COALESCE(logged_at,''), tool_use_id, original_chars, pointer_chars, transcript_path, "
            "event_id FROM archive_verifications WHERE (verdict='unknown' OR (verdict IS NULL AND "
            "COALESCE(logged_at,'')<?)) AND COALESCE(logged_at,'')>=?", (last, since)):
        rows.append((row[1], row[0], 0, row[2:]))
    columns = {row[1] for row in conn.execute('PRAGMA table_info(savings_events)')}
    if {'origin', 'session_uuid'} <= columns:
        void = (' AND id NOT IN (SELECT event_id FROM archive_void_evidence_v2 WHERE event_id IS NOT NULL)'
                if 'archive_void_evidence_v2' in tables else '')
        for row in conn.execute(
                "SELECT session_id, timestamp, id, detail, COALESCE(session_uuid,session_id) FROM savings_events "
                "WHERE event_type='tool_archive' AND tokens_saved>0 AND session_id IS NOT NULL AND timestamp<? "
                "AND timestamp>=? AND COALESCE(origin,'')<>'transcript_backfill' AND id NOT IN "
                "(SELECT event_id FROM archive_verifications WHERE event_id IS NOT NULL)" + void, (last, since)):
            match = _LEDGER.match(row[3] or '')
            if match and '__' in match.group(1) and _is_time(row[1]):
                sizes = [int(size.replace(',', '')) for size in match.group(2, 3)]
                rows.append((row[1], row[0], 1, (row[2], match.group(1), *sizes, row[3], row[4])))
    sessions = {}
    for stamp, session, kind, row in sorted(rows, key=lambda item: item[0], reverse=True):
        sessions.setdefault(session, ([], []))[kind].append((stamp, *row))
    return sessions


def open_sessions(conn, since=''):
    """How many sessions still hold a result nobody has looked for. Their savings are missing."""
    if not isinstance(conn, sqlite3.Connection):
        return 0
    try:
        return len(_open(conn, since))
    except sqlite3.Error:
        return 0


def _files(conn, session, called, older):
    """The session's main transcript and every subagent file beside it."""
    mains, files = [], []
    for path in dict.fromkeys(row[4] for row in called if row[4]):
        path = Path(path)
        if 'subagents' in path.parts:
            files.append(path)
            path = Path(*path.parts[:path.parts.index('subagents')])
            path = path.with_name(path.name + '.jsonl')
        mains.append(path)
    if not any(path.is_file() for path in mains):
        ids = {session, *(row[6] for row in older)}
        mains += [Path(path) for (path,) in conn.execute(
            'SELECT DISTINCT jsonl_path FROM session_log WHERE jsonl_path IS NOT NULL AND session_uuid IN ('
            + ','.join('?' * len(ids)) + ')', sorted(ids))]
    for main in mains:
        files.append(main)
        files += sorted((main.with_suffix('') / 'subagents').rglob('*.jsonl'))
    return [path for path in dict.fromkeys(files) if path.is_file()]


def _utc_minutes(stamp):
    """The minutes a transcript line may carry when it belongs to this ledger row."""
    moment = datetime.fromisoformat(stamp).astimezone(timezone.utc)
    return {(moment + timedelta(seconds=shift)).strftime('%Y-%m-%dT%H:%M').encode()
            for shift in (-WINDOW_SECONDS, 0, WINDOW_SECONDS)}


def _blocks(line, kind):
    try:
        record = json.loads(line)
        content = record['message']['content']
    except (ValueError, KeyError, TypeError, RecursionError):
        return None, []
    return record, [block for block in content if isinstance(block, dict) and block.get('type') == kind
                    and isinstance(block.get('id' if kind == 'tool_use' else 'tool_use_id'), str)
                    ] if isinstance(content, list) else []


def _search(files, called, older):
    """Read every file once. ({tool call id: (length, marker)}, [(time, tool, id, length)])."""
    wanted = {row[1] for row in called}
    ids = [ident.encode() for ident in wanted]
    minutes = set().union(*(_utc_minutes(row[0]) for row in older)) if older else set()
    names = {row[2].encode() for row in older}
    found, dated, unread = {}, {}, 0
    for path in files:
        tools = {}
        for line in transcript_stream._raw_binary_lines(open(path, 'rb')):
            unread += len(line)
            if unread >= REST_BYTES:
                unread = 0
                report_work.checkpoint()
            if names and b'"tool_use"' in line and any(name in line for name in names):
                tools.update((block['id'], block.get('name')) for block in _blocks(line, 'tool_use')[1])
            if b'"tool_result"' not in line:
                continue
            near = any(minute in line for minute in minutes)
            if not near and not any(ident in line for ident in ids):
                continue
            record, blocks = _blocks(line, 'tool_result')
            for block in blocks:
                value, ident = block.get('content'), block['tool_use_id']
                if isinstance(value, list):
                    value = '\n'.join(part.get('text', '') for part in value
                                      if isinstance(part, dict) and part.get('type') == 'text')
                if not isinstance(value, str):
                    continue
                if ident in wanted:
                    found[ident] = (len(value), archive_verify.MARKER in value)
                elif near:
                    try:
                        stamp = datetime.fromisoformat(str(record.get('timestamp')).replace('Z', '+00:00'))
                    except ValueError:
                        continue
                    dated[ident] = (stamp.timestamp(), tools.get(ident), ident, len(value))
    return found, list(dated.values())


def _match(older, dated, taken):
    """{event id: tool call id}: same tool, same short size, seconds apart, each result used once."""
    proof, used = {}, set(taken)
    for stamp, event, tool, _original, pointer, _detail, _uuid in sorted(older):
        moment = datetime.fromisoformat(stamp).timestamp()
        near = [(abs(at - moment), ident) for at, name, ident, length in dated
                if name == tool and length == pointer and ident not in used and abs(at - moment) <= WINDOW_SECONDS]
        if near:
            proof[event] = min(near)[1]
            used.add(proof[event])
    return proof


def _codex(session, called, older, details, rollouts):
    """Codex keeps results in its rollout, without Claude Code's call ids."""
    from . import archive_void_codex
    rows = [(event, stamp, detail) for stamp, event, _tool, _o, _p, detail, _u in older] + [
        (row[5], row[0], details.get(row[5])) for row in called if row[5]]
    void = archive_void_codex.void_ids(rollouts, rows)
    return set() if void is None else {row[0] for row in rows if row[0] not in void and _LEDGER.match(row[2] or '')}


def search(conn, everything=False):
    """Settle the open rows of as many sessions as one build may read, newest first."""
    if os.environ.get('TOKEN_OPTIMIZER_HOOK_STARTED_WALL') or conn.in_transaction:
        return
    spent, rollouts = 0, None
    for session, (called, older) in _open(conn).items():
        report_work.checkpoint()
        proven = None
        try:
            files = _files(conn, session, called, older)
            size = sum(path.stat().st_size for path in files)
            if spent and spent + size > PASS_BYTES and not everything:
                return
            found, dated = _search(files, called, older)
            spent += size  # an unreadable file must not use up the turn of the next session
        except OSError:
            continue  # not read to the end, so it stays open
        if not files:
            if rollouts is None:
                from . import archive_void_codex
                rollouts = archive_void_codex.rollout_index()
            thread = rollouts.get(str(older[0][6] if older else session).lower())
            if thread:
                details = dict(conn.execute(
                    "SELECT id, detail FROM savings_events WHERE event_type='tool_archive' AND session_id=?", (session,)))
                proven = _codex(session, called, older, details, thread)
        missing = 'absent' if files or proven is not None else 'gone'
        taken = {ident for (ident,) in conn.execute(
            'SELECT tool_use_id FROM archive_verifications WHERE session_id=?', (session,))} if older else ()
        matched = _match(older, dated, taken)
        settled = []
        for stamp, ident, original, pointer, _path, event in called:
            verdict = (archive_verify.verdict_for(*found[ident], original, pointer) if ident in found
                       else 'pointer' if event in (proven or ()) else None)
            settled.append((verdict or missing, stamp, session, ident))
        added = [(matched.get(event, 'event:%d' % event), session, event, tool, original, pointer,
                  str(files[0]) if files else None, stamp,
                  'pointer' if event in matched or event in (proven or ()) else missing, stamp)
                 for stamp, event, tool, original, pointer, _detail, _uuid in older]
        # checked_at is the row's own time: health() reads the newest checks, and an
        # old delivery says nothing about whether the host replaces results today.
        with conn:
            conn.executemany("UPDATE archive_verifications SET verdict=?, checked_at=? WHERE session_id=? "
                             "AND tool_use_id=? AND (verdict IS NULL OR verdict='unknown')", settled)
            conn.executemany('INSERT OR IGNORE INTO archive_verifications VALUES (?,?,?,?,?,?,?,?,?,?)', added)
