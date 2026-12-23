"""Settle archived tool results whose proof is still open, from the whole session.

archive_verify.py looks at the end of one transcript shortly after the call. That
misses a result written to a subagent's own file, one that a long session has
pushed out of the last 16 MB, and every row logged before the proof table existed.
This pass reads the session's main file and its subagent files once, line by line,
for all of its open rows together. It runs in the report build, at most once an
hour (every ten minutes while it has work left), never in a hook.

What it stores in archive_verifications:
  pointer  the short version is in the transcript: the saving counts
  full     the whole result is there: nothing was saved
  absent   every file was read to its end and the result is in none of them
           (a single line over 16 MB is skipped, as everywhere), or a Codex log
           does not show it
  gone     there is no transcript left to look at
  unreadable  a file could not be read on three different days
``unknown`` comes from versions that gave up after a day without this search, so
those rows are looked at once more. Only ``pointer`` is ever counted.

Rows younger than a day stay with archive_verify: their session may still be
running, and reading it again on every build would cost more than it tells.
"""
import json
import os
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import archive_verify
from . import report_work, transcript_stream

PASS_BYTES = 4 * 1024 * 1024 * 1024  # per pass in a report build: about 8 s of work, with rests
# The session-end worker builds the page too, and for many people nothing else does.
# It has seconds, so it settles a little each time and never holds up a full pass.
SHORT_BYTES = 64 * 1024 * 1024
REPORTS = frozenset(('generate_dashboard', 'generate_standalone_dashboard', '_dashboard_savings_data',
                     'savings_report', 'full_report'))
WORKER = '_run_session_end_flush_worker'
# One build asks for several totals, and they must rest on the same proof. The mark
# is in the store, so the next report skips it too: for an hour, or for ten minutes
# while a pass has left something over. A process never searches twice within the hour.
PASS_SECONDS, LEFT_SECONDS = 3600, 600
_searched = {}  # store file: when this process last searched for it
GIVE_UP_DAYS = 3
_PASS, _FAILED = 'archive_proof_pass', 'archive_proof_failed'  # keys in token_optimizer_meta
REST_BYTES = 4 * 1024 * 1024
WINDOW_SECONDS = 20
_STAMP = re.compile(rb'"timestamp"\s*:\s*"(\d{4}-\d\d-\d\dT\d\d:\d\d)')
_RESULT_OF = re.compile(rb'"tool_use_id"\s*:\s*"([^"]+)"')
_NAME = re.compile(rb'"name"\s*:\s*"([^"]+)"')
_LEDGER = re.compile(r'^replaced (\S+) \(([\d,]+) chars -> ([\d,]+) chars\)')


def _cutoff():
    return (datetime.now() - timedelta(seconds=archive_verify.EXPIRE_SECONDS)).isoformat()


def _is_time(stamp):
    try:
        return bool(datetime.fromisoformat(stamp))
    except ValueError:
        return False


def _read(conn, key):
    try:
        row = conn.execute('SELECT value FROM token_optimizer_meta WHERE key=?', (key,)).fetchone()
        return json.loads(row[0]) if row else {}
    except (sqlite3.Error, ValueError, TypeError):
        return {}


def _write(conn, key, value):
    with conn:
        conn.execute('CREATE TABLE IF NOT EXISTS token_optimizer_meta (key TEXT PRIMARY KEY, value TEXT)')
        conn.execute('INSERT OR REPLACE INTO token_optimizer_meta (key, value) VALUES (?,?)', (key, json.dumps(value)))


def _open(conn, since='', last=None):
    """{session id: (rows with a tool call id, older ledger rows)}, newest session first.

    ``last``: only rows logged before it. A day ago unless given.
    """
    tables = {name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {archive_verify.TABLE, 'savings_events'} <= tables:
        return {}
    last, rows = last or _cutoff(), []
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
    """How many sessions the last pass left over. Their savings are missing.

    A row that has turned a day old since then is not one of them: a reader that
    builds nothing would hide the total until the next pass.
    """
    if not isinstance(conn, sqlite3.Connection):
        return 0
    try:
        return len(_open(conn, since, _read(conn, _PASS).get('cutoff')))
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
    """Read every file once. ({tool call id: (length, marker)}, [(time, tool, id, length)]).

    What a line holds is taken out of it once and looked up, however many rows are open.
    """
    wanted = {row[1] for row in called}
    ids = {ident.encode() for ident in wanted}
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
            if names and b'"tool_use"' in line and not names.isdisjoint(_NAME.findall(line)):
                tools.update((block['id'], block.get('name')) for block in _blocks(line, 'tool_use')[1])
            if b'"tool_result"' not in line:
                continue
            near = bool(minutes) and not minutes.isdisjoint(_STAMP.findall(line))
            if not near and ids.isdisjoint(_RESULT_OF.findall(line)):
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


def for_report(conn):
    """Search if this process builds a report. Collecting sessions, the status line
    and other readers take what the last pass has settled."""
    name = report_work.building()
    if name in REPORTS:
        search(conn)
    elif name == WORKER:
        search(conn, limit=SHORT_BYTES)


def search(conn, limit=PASS_BYTES, everything=False):
    """Settle the open rows of as many sessions as one pass may read, newest first.

    The first session is read whatever its size, or a large one would never settle.
    ``everything``: no limits, for the detached upgrade drain. Only a version that
    raises the drain's key starts one, so nothing may depend on it.
    """
    if os.environ.get('TOKEN_OPTIMIZER_HOOK_STARTED_WALL') or conn.in_transaction:
        return
    now, cutoff = time.time(), _cutoff()
    store = conn.execute('PRAGMA database_list').fetchone()[2]
    if not everything:
        last = _read(conn, _PASS)
        rest = LEFT_SECONDS if last.get('left') else PASS_SECONDS
        held = limit <= last.get('limit', limit) and 0 <= now - last.get('at', 0) < rest
        if held or 0 <= now - _searched.get(store, 0) < PASS_SECONDS:
            return
    waiting = _open(conn, last=cutoff)
    # Written first: a pass that is stopped half way has left something over.
    _searched[store] = now
    mark = {'at': now, 'cutoff': cutoff, 'limit': limit}
    _write(conn, _PASS, dict(mark, left=bool(waiting)))
    _settle(conn, waiting, None if everything else limit)
    _write(conn, _PASS, dict(mark, left=bool(_open(conn, last=cutoff))))


def _settle(conn, waiting, limit):
    failed = _read(conn, _FAILED)
    spent, rollouts = 0, None
    for session, (called, older) in waiting.items():
        report_work.checkpoint()
        proven = None
        try:
            files = _files(conn, session, called, older)
            size = sum(path.stat().st_size for path in files)
            if limit and spent and spent + size > limit:
                return
            found, dated = _search(files, called, older)
            spent += size  # an unreadable file must not use up the turn of the next session
        except OSError:
            days = sorted({*failed.get(session, ()), datetime.now().date().isoformat()})
            _write(conn, _FAILED, dict(failed, **{session: days}))
            failed[session] = days
            if len(days) < GIVE_UP_DAYS:
                continue  # not read to the end, so it stays open
            unreadable, found, dated = True, {}, []
        else:
            unreadable = False
        if not files and not unreadable:
            if rollouts is None:
                from . import archive_void_codex
                rollouts = archive_void_codex.rollout_index()
            thread = rollouts.get(str(older[0][6] if older else session).lower())
            if thread:
                details = dict(conn.execute(
                    "SELECT id, detail FROM savings_events WHERE event_type='tool_archive' AND session_id=?", (session,)))
                proven = _codex(session, called, older, details, thread)
        missing = 'unreadable' if unreadable else 'absent' if files or proven is not None else 'gone'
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
        if session in failed:
            _write(conn, _FAILED, {name: days for name, days in failed.items() if name != session})
            del failed[session]
