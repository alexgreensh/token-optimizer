"""Recover historical lean-resume receivers from delivered hook attachments."""
import json
import hashlib
import re
import sqlite3
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from . import report_work, run_memo, session_effect, upgrade_drain_control

# Every wording of the note a continued session receives, newest first. The writer takes
# the first one, every reader takes all of them: a new wording goes in front, and none is
# ever removed, because the transcripts that hold it stay.
NOTES = ('Cold-resume lean (session ',               # since 5.13.0
         'Cold-resume-lean reconstruction (session ')  # 5.11.4 to 5.12.4
_MARK = re.compile('(?:' + '|'.join(map(re.escape, NOTES)) + r')([0-9a-fA-F]{8})(?=[, )])')
# 5.11.4 to 5.13.0 logged the row with this detail. These rows are searched for on their
# own, under their own scan records, so nothing the search for the other rows has proved is
# held back while old transcripts are read once more.
OLDER_DETAIL = 'lean resume vs --resume cold rewrite'
_OLDER_SCAN = 'older:'


_ONLY_OLDER = " AND detail LIKE '%s%%'" % OLDER_DETAIL


def is_older(detail):
    return str(detail or '').startswith(OLDER_DETAIL)


def _older_generation(conn):
    """No new rows of this kind are written, so these scans stay valid when a resume is logged today."""
    events = conn.execute("SELECT id,timestamp,COALESCE(session_uuid,session_id) FROM savings_events WHERE event_type='resume_lean'" + _ONLY_OLDER + ' ORDER BY id').fetchall()
    return _OLDER_SCAN + hashlib.sha256(repr(events).encode()).hexdigest()


def _stat_matches(path, size, mtime):
    try:
        s = Path(path).stat()
        return s.st_size == size and s.st_mtime_ns == mtime
    except OSError:
        return False


def _generation(conn, include_sessions=True):
    events = conn.execute("SELECT id,timestamp,COALESCE(session_uuid,session_id),detail FROM savings_events WHERE event_type='resume_lean' ORDER BY id").fetchall()
    sessions = conn.execute('SELECT session_uuid,jsonl_path FROM session_log WHERE session_uuid IS NOT NULL AND jsonl_path IS NOT NULL ORDER BY id').fetchall()
    return hashlib.sha256(repr(('receiver_scan_v3', events, sessions if include_sessions else [])).encode()).hexdigest()


# A marker is delivered within three minutes of its event; a day of slack keeps
# the comparison safe across time zones and clock skew.
_MARGIN_S = 86400 + 180


def _epoch(stamp):
    """Seconds for an event or file time, or None. Naive stamps are local time."""
    try:
        return datetime.fromisoformat(str(stamp).replace('Z', '+00:00')).timestamp()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _session_rows(conn):
    """(session_uuid, path, start day or None), oldest row first."""
    cols = {row[1] for row in conn.execute('PRAGMA table_info(session_log)')}
    days = [c for c in ('first_activity_day', 'date') if c in cols]
    day = ('MIN(' + ','.join("COALESCE(NULLIF(%s,''),'9999')" % c for c in days) + ')') if len(days) == 2 else (days[0] if days else 'NULL')
    out = []
    for sid, path, start in conn.execute('SELECT session_uuid,jsonl_path,' + day + ' FROM session_log WHERE session_uuid IS NOT NULL AND jsonl_path IS NOT NULL ORDER BY id'):
        start = str(start)[:10] if start else None
        out.append((sid, path, start if start and start[:1].isdigit() and start < '9999' else None))
    return out


def _could_hold(start_day, mtime_s, event_epoch):
    """Whether a transcript that began on `start_day` and was last written at
    `mtime_s` can contain the delivery of an event at `event_epoch`."""
    if event_epoch is None:
        return True
    if mtime_s < event_epoch - _MARGIN_S:
        return False
    begin = _epoch(start_day) if start_day else None
    return begin is None or begin <= event_epoch + _MARGIN_S


def _span(times):
    return (None, None) if None in times else (min(times), max(times))


def _in_span(start_day, mtime_s, span):
    """Whether a transcript can contain the delivery of any event of `span`."""
    return _could_hold(None, mtime_s, span[0]) and _could_hold(start_day, float('inf'), span[1])


def _coverage(conn, older=False):
    """{generation: highest event id its scans looked for}, of one kind of row."""
    conn.execute('CREATE TABLE IF NOT EXISTS lean_receiver_generations (generation TEXT PRIMARY KEY, max_event_id INTEGER)')
    return {generation: top for generation, top in conn.execute('SELECT generation,max_event_id FROM lean_receiver_generations')
            if generation.startswith(_OLDER_SCAN) == older}


def collect(conn, to_utc, max_files=8, deadline_seconds=None):
    """One pass for the rows logged today, then with what is left of it one for the older."""
    started = time.monotonic()
    out = _search(conn, to_utc, max_files, deadline_seconds, older=False)
    more = _search(conn, to_utc, None if max_files is None else max(0, max_files - out['scanned']),
                   None if deadline_seconds is None else max(0, deadline_seconds - (time.monotonic() - started)), older=True)
    return {key: out[key] + (more[key] if key != 'unavailable' else 0) for key in out}


# What the last complete search of a page build was for, and when. A new file from that
# time is indexed now and then, so a build looks again after a day.
_SEARCHED, AGAIN_SECONDS = 'older_resumes_searched', 86400
WAITED_SECONDS = 10  # with a person in front of it; the background build finishes the rest


def _any_older(conn, since=''):
    return conn.execute("SELECT 1 FROM savings_events WHERE event_type='resume_lean'" + _ONLY_OLDER +
                        ' AND timestamp>=? LIMIT 1', (since,)).fetchone() is not None


def for_report(facade, conn):
    """Search every transcript for the older rows, once, in a process that builds a report.

    Collecting has seconds and gives its files to the rows logged today, so after an update
    the notes of the older rows were charged and their savings never found. What a stopped
    build has read stays read. A file that cannot be read, or that grows, holds nothing up.
    """
    from . import archive_proof
    if report_work.building() not in archive_proof.REPORTS or conn.in_transaction or not _any_older(conn):
        return None
    generation, last = _older_generation(conn), archive_proof._read(conn, _SEARCHED)
    if last.get('for') == generation and 0 <= time.time() - last.get('at', 0) < AGAIN_SECONDS:
        return None
    limit = WAITED_SECONDS if getattr(report_work.current(), 'brisk', False) else None
    until = None if limit is None else time.monotonic() + limit
    with conn:  # a ledger that is locked just now leaves no half write behind
        out = _search(conn, facade._counted_event_utc, None, limit, older=True, keep=True)
    if until is None or time.monotonic() < until:
        archive_proof._write(conn, _SEARCHED, {'for': generation, 'at': time.time()})
    run_memo.drop('lean_links')  # the totals of this build use what was just found
    return out


def open_sessions(conn, since=''):
    """How many transcripts still have to be searched before the older rows from `since`
    on can count. None once a build has been through all of them, whatever it found."""
    if not isinstance(conn, sqlite3.Connection):
        return 0
    from . import archive_proof
    try:
        if not _any_older(conn, since):
            return 0
        generation = _older_generation(conn)
        if archive_proof._read(conn, _SEARCHED).get('for') == generation:
            return 0
        times = [_epoch(stamp) for (stamp,) in conn.execute(
            "SELECT timestamp FROM savings_events WHERE event_type='resume_lean'" + _ONLY_OLDER)]
        try:
            done = set(conn.execute('SELECT path,size,mtime_ns FROM lean_receiver_scans WHERE generation=?', (generation,)))
        except sqlite3.Error:
            done = set()  # nothing was searched yet
        left, span = set(), _span(times)
        for _sid, path, start in _session_rows(conn):
            try:
                st = Path(path).stat()
            except OSError:
                continue
            if _in_span(start, st.st_mtime, span) and (path, st.st_size, st.st_mtime_ns) not in done:
                left.add(path)
        return len(left)
    except sqlite3.Error:
        return 0


def _search(conn, to_utc, max_files, deadline_seconds, older, keep=False):
    """`keep`: write down every file at once. The ledger is free while a build rests, and
    a build that is stopped goes on where it was."""
    started = time.monotonic()
    conn.execute('CREATE TABLE IF NOT EXISTS lean_receiver_candidates (event_id INTEGER, receiver TEXT, path TEXT, size INTEGER, mtime_ns INTEGER, PRIMARY KEY(event_id,receiver,path,size,mtime_ns))')
    conn.execute('CREATE TABLE IF NOT EXISTS lean_receiver_scans (path TEXT, size INTEGER, mtime_ns INTEGER, generation TEXT, PRIMARY KEY(path,size,mtime_ns,generation))')
    conn.execute('CREATE TABLE IF NOT EXISTS lean_receiver_state (id INTEGER PRIMARY KEY, complete INTEGER, generation TEXT)')
    generation = _generation(conn)
    event_generation = _older_generation(conn) if older else _generation(conn, include_sessions=False)
    targets = defaultdict(list)
    newest = conn.execute("SELECT COALESCE(MAX(id),0) FROM savings_events WHERE event_type='resume_lean'" + _ONLY_OLDER * older).fetchone()[0]
    covered = _coverage(conn, older)
    conn.execute('INSERT OR REPLACE INTO lean_receiver_generations VALUES (?,?)', (event_generation, newest))
    if keep:
        conn.commit()
    pending_events = []
    for ident, stamp, sid, detail in conn.execute("SELECT id,timestamp,COALESCE(session_uuid,session_id),detail FROM savings_events WHERE event_type='resume_lean'"):
        dt = to_utc(stamp)
        if is_older(detail) != older:
            continue
        if sid and dt and 'receiver=' not in (detail or ''):
            targets[sid[:8].lower()].append((ident, sid, dt))
            pending_events.append((ident, _epoch(stamp)))
    if not targets:
        if not older:
            conn.execute('INSERT OR REPLACE INTO lean_receiver_state VALUES (1, 1, ?)', (generation,))
        conn.commit()
        return {'scanned': 0, 'matches': 0, 'pending': 0, 'unavailable': 0}
    sessions, starts = {}, {}
    for sid, path, start in _session_rows(conn):
        sessions[path], starts[path] = sid, start
    out = {'scanned': 0, 'matches': 0, 'pending': 0, 'unavailable': 0}
    span = _span([when for _ident, when in pending_events])
    for path, receiver in sessions.items():
        report_work.checkpoint()
        try:
            st = Path(path).stat()
        except OSError:
            out['unavailable'] += 1
            continue
        proof = (path, st.st_size, st.st_mtime_ns)
        if older and not _in_span(starts.get(path), st.st_mtime, span):
            continue  # not from the time of the older notes
        if conn.execute('SELECT 1 FROM lean_receiver_scans WHERE path=? AND size=? AND mtime_ns=? AND generation=?', (*proof, event_generation)).fetchone():
            continue
        # An unchanged file already searched for every event up to id N only
        # needs reading again when a later event could have been delivered in it.
        seen = max([covered.get(g, -1) for (g,) in conn.execute('SELECT generation FROM lean_receiver_scans WHERE path=? AND size=? AND mtime_ns=?', proof)] or [-1])
        if seen >= 0 and not any(ident > seen and _could_hold(starts.get(path), st.st_mtime, when) for ident, when in pending_events):
            conn.execute('INSERT OR IGNORE INTO lean_receiver_scans VALUES (?,?,?,?)', (*proof, event_generation))
            if keep:
                conn.commit()
            continue
        if (max_files is not None and out['scanned'] >= max_files) or (deadline_seconds is not None and time.monotonic() - started >= deadline_seconds):
            out['pending'] += 1
            continue
        out['scanned'] += 1
        found = set()
        try:
            with open(path, 'r', encoding='utf-8', errors='replace') as stream:
                for line in stream:
                    if not any(note in line for note in NOTES):
                        continue
                    try:
                        obj = json.loads(line)
                        when = datetime.fromisoformat(obj.get('timestamp', '').replace('Z', '+00:00')).astimezone(timezone.utc).replace(tzinfo=None)
                    except (ValueError, TypeError):
                        continue
                    att = obj.get('attachment') or {}
                    if obj.get('type') != 'attachment' or obj.get('isSidechain') or not session_effect.reaches_model(att):
                        continue
                    for match in _MARK.finditer(json.dumps(att)):
                        possible = [(ident, target) for ident, target, stamp in targets.get(match.group(1).lower(), ())
                                    if receiver != target and abs((when - stamp).total_seconds()) <= 180]
                        if len(possible) == 1:
                            found.add((possible[0][0], receiver, path, st.st_size, st.st_mtime_ns))
        except OSError:
            out['unavailable'] += 1
            continue
        if not _stat_matches(*proof):
            out['pending'] += 1
            continue
        for item in found:
            r = conn.execute('INSERT OR IGNORE INTO lean_receiver_candidates VALUES (?,?,?,?,?)', item)
            out['matches'] += max(0, r.rowcount)
        conn.execute('INSERT OR IGNORE INTO lean_receiver_scans VALUES (?,?,?,?)', (*proof, event_generation))
        conn.commit() if keep else upgrade_drain_control.commit_drain_session(conn)
    if not older:
        conn.execute('INSERT OR REPLACE INTO lean_receiver_state VALUES (1, ?, ?)', (int(out['pending'] == 0), generation))
    conn.commit()
    return out


def _delivered(path, size, mtime):
    """A transcript only grows, so a marker found in it earlier is still there."""
    try:
        s = Path(path).stat()
        return s.st_size >= size and s.st_mtime_ns >= mtime
    except OSError:
        return False


# Unsearched transcripts read on the spot per call, so a session indexed since
# the last collect pass does not hold recent events back until the next one.
_INLINE_FILES = 16
_INLINE_BYTES = 256 * 1024 * 1024


def _deliveries(path):
    """[(session prefix, epoch seconds)] of every lean-resume marker delivered in
    a transcript, or None when it cannot be read."""
    out = []
    try:
        with open(path, 'r', encoding='utf-8', errors='replace') as stream:
            for line in stream:
                if not any(note in line for note in NOTES):
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                att = obj.get('attachment') or {}
                if obj.get('type') != 'attachment' or obj.get('isSidechain') or not session_effect.reaches_model(att):
                    continue
                when = _epoch(obj.get('timestamp'))
                if when is not None:
                    out.extend((match.group(1).lower(), when) for match in _MARK.finditer(json.dumps(att)))
    except OSError:
        return None
    return out


def resolved(conn):
    """{event id: receiver session} for events with exactly one proven receiver.

    An event is held back only while a transcript that could contain a second
    delivery of it has not been searched: a file never scanned that was active
    around the event, or lines appended after the last scan to a file that was.
    A session that began later, or text appended long after the event, cannot
    hold that delivery, so it never takes back a receiver already proven.
    """
    return {**_resolved(conn, older=True), **_resolved(conn, older=False)}


def _resolved(conn, older):
    try:
        candidates = defaultdict(set)
        for ident, receiver, path, size, mtime in conn.execute('SELECT event_id,receiver,path,size,mtime_ns FROM lean_receiver_candidates'):
            if _delivered(path, size, mtime):
                candidates[ident].add(receiver)
        single = {ident: next(iter(r)) for ident, r in candidates.items() if len(r) == 1}
        if not single:
            return {}
        events, prefixes = {}, {}
        for ident, stamp, sid, detail in conn.execute(
                "SELECT id,timestamp,COALESCE(session_uuid,session_id),detail FROM savings_events WHERE event_type='resume_lean'"):
            if ident in single and is_older(detail) == older:
                events[ident], prefixes[ident] = _epoch(stamp), str(sid or '')[:8].lower()
        single = {ident: receiver for ident, receiver in single.items() if ident in events}
        if not single:
            return {}
        covered = _coverage(conn, older)
        scans = defaultdict(list)
        for path, size, mtime, generation in conn.execute('SELECT path,size,mtime_ns,generation FROM lean_receiver_scans'):
            if generation in covered:
                scans[path].append((size, mtime, covered[generation]))
        need, span = max(single), _span(list(events.values()))
        unsearched = []  # (start day, mtime seconds, exact cover id, [(older scan mtime seconds, cover id)], path, receiver, size)
        for sid, path, start in _session_rows(conn):
            try:
                st = Path(path).stat()
            except OSError:
                continue
            if not _in_span(start, st.st_mtime, span):
                continue
            exact = max([top for size, mtime, top in scans.get(path, ()) if size == st.st_size and mtime == st.st_mtime_ns] or [-1])
            if exact >= need:
                continue
            earlier = [(mtime / 1e9, top) for size, mtime, top in scans.get(path, ()) if size <= st.st_size and mtime < st.st_mtime_ns]
            unsearched.append((start, st.st_mtime, exact, earlier, path, sid, st.st_size))
        out, read, budget = {}, {}, [_INLINE_FILES, _INLINE_BYTES]

        def second_delivery(path, size, sid, ident, when):
            """True when this unsearched transcript holds, or may hold, a delivery
            of the event to a different session. Reads it once, within a budget."""
            if path not in read:
                if budget[0] <= 0 or size > budget[1]:
                    return True  # over budget: stay conservative until collect scans it
                budget[0] -= 1
                budget[1] -= size
                read[path] = _deliveries(path)
            found = read[path]
            if found is None or when is None:
                return True
            return sid != single[ident] and any(
                prefix == prefixes[ident] and abs(stamp - when) <= _MARGIN_S for prefix, stamp in found)

        for ident, receiver in single.items():
            when = events[ident]
            for start, mtime_s, exact, earlier, path, sid, size in unsearched:
                if exact >= ident or not _could_hold(start, mtime_s, when):
                    continue
                if when is not None and any(top >= ident and when < seen - _MARGIN_S for seen, top in earlier):
                    continue  # only lines written well after the event are unread
                if second_delivery(path, size, sid, ident, when):
                    break
            else:
                out[ident] = receiver
        return out
    except Exception:
        return {}
