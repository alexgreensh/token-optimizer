"""Credit each real session once when valuing setup trims.

The same session can sit in more than one project dir (a Total Recall cloud
stub, a copied or restored project folder). Two things keep it from being
credited twice:

  * canonical_sessions(): one session_log row per real session. Copies are
    grouped by session uuid, and rows with no uuid by the first request they
    billed. The most complete copy wins (most API calls, then messages, then
    tokens, then a local-looking row over a proven-foreign one, then the
    newest row), so the project, start time and foreign flag used for scope
    come from one deterministic row instead of whichever row was read last.
    A losing copy is not dropped: it resolves to the winner, so any request
    it alone holds is still credited once, under the winner.

  * request_weight(): usage_request_claims keeps one row per (request, session
    copy). Only the copy that owns the request carries its calls; the other
    copies hold calls = 0. A zero-call claim is a duplicate share and credits
    nothing. Only a legacy row with no call count (NULL) counts as one call.

A copy can also carry a session id of its own (a session resumed or restored
under a new id). Bookings the backfill rebuilt from such copies name the same
tool call; copied_booking_filter() lets one of them count.
"""
from __future__ import annotations

import hashlib
import json


def _hash63(text):
    digest = hashlib.blake2b(str(text).encode("utf-8", "replace"), digest_size=8).digest()
    return int.from_bytes(digest, "big") >> 1


def request_weight(calls):
    """Calls to credit for one claim row: 0 for a duplicate share, 1 for a legacy NULL."""
    if calls is None:
        return 1
    return max(0, int(calls))


def _first_requests(conn):
    """owner_hash -> first billed request (earliest day, then request hash)."""
    try:
        rows = conn.execute(
            "SELECT owner_hash, request_hash, day FROM usage_request_claims").fetchall()
    except Exception:
        return {}
    first = {}
    for owner, request, day in rows:
        key = (day or "", request)
        if owner not in first or key < first[owner]:
            first[owner] = key
    return {owner: key[1] for owner, key in first.items()}


def _completeness(row, foreign):
    """Higher is more complete. row = (id, uuid, path, ..., api_calls, messages, tokens)."""
    return (int(row["api_calls"] or 0), int(row["messages"] or 0), int(row["tokens"] or 0),
            not foreign, int(row["id"] or 0))


def canonical_sessions(conn, is_foreign):
    """Rows of session_log with one winner per real session.

    Returns (rows, canon): rows is a list of dicts (id, uuid, path, project,
    metrics, first_day, date, foreign), one per real session; canon maps each
    row's path to its winner's row, so a copy resolves to the session it
    duplicates. is_foreign(uuid, path) is the proven-foreign test.
    """
    out = []
    for r in conn.execute(
            "SELECT id, session_uuid, jsonl_path, project, daily_metrics_json, first_activity_day, date, "
            "api_calls, message_count, COALESCE(input_tokens,0) + COALESCE(output_tokens,0) FROM session_log"):
        out.append({"id": r[0], "uuid": r[1] or "", "path": r[2], "project": r[3], "metrics": r[4],
                    "first_day": r[5], "date": r[6], "api_calls": r[7], "messages": r[8],
                    "tokens": r[9], "foreign": bool(is_foreign(r[1], r[2]))})
    first = None
    groups = {}
    for row in out:
        if row["uuid"]:
            key = ("uuid", row["uuid"])
        else:
            if first is None:
                first = _first_requests(conn)
            request = first.get(_hash63(row["path"])) if row["path"] else None
            key = ("request", request) if request is not None else ("path", row["path"], row["id"])
        groups.setdefault(key, []).append(row)
    winners, canon = [], {}
    for rows in groups.values():
        best = max(rows, key=lambda x: _completeness(x, x["foreign"]))
        winners.append(best)
        for row in rows:
            canon[row["path"]] = best
    return winners, canon


_SAME_CALL = ("OVER (PARTITION BY substr(b.backfill_key, instr(b.backfill_key, ':') + 1) ORDER BY COALESCE("
              "(SELECT MAX(s.api_calls) FROM main.session_log s WHERE s.session_uuid = b.session_uuid), 0) DESC, b.id)")
_REBUILT = "b WHERE b.backfill_key IS NOT NULL AND b.origin = 'transcript_backfill'"


def copied_booking_filter(alias, table):
    """SQL condition of the counted views: a rebuilt booking counts once per tool call.

    transcript_backfill keys its rows "<session id>:<tool call id>". When several
    sessions hold the same call, the copy with the most requests counts (it holds
    the shared part and went on longest), then the oldest row. The others stay
    stored. The inner list does not depend on the outer row, so it is read once
    per statement, through the partial index on backfill_key.
    """
    return (f"({alias}.backfill_key IS NULL OR {alias}.id NOT IN (SELECT id FROM (SELECT b.id AS id, ROW_NUMBER() "
            f"{_SAME_CALL} AS place FROM main.{table} {_REBUILT}) WHERE place > 1))")


def _surplus_rows(facade, conn, rows, stored):
    """Scored copies that left the count while the booking kept for the same call counts."""
    counted = {id(row) for row in rows}
    surplus = []
    for prefix, table in (("se", "savings_events"), ("ce", "compression_events")):
        if not {"backfill_key", "origin"} <= {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}:
            continue
        for copy, kept in conn.execute(f"SELECT b.id, FIRST_VALUE(b.id) {_SAME_CALL} FROM main.{table} {_REBUILT}"):
            row = stored.get(f"{prefix}:{copy}")
            if (copy != kept and row is not None and id(row) not in counted
                    and id(stored.get(f"{prefix}:{kept}")) in counted):
                surplus.append(row)
    return surplus


def _unproven_markers(facade, conn, rows, stored):
    """Marker rows without a pointer Claude received. Another tool's ledger loses them in counted_foreign."""
    from . import counted_foreign, counted_markers

    foreign = counted_foreign.foreign_rows(facade, stored)
    return [row for key, row in counted_markers.unproven_rows(facade, stored).items() if key not in foreign]


# What older versions counted and this one does not: the mark that it came off, the reason, the rows.
_CORRECTIONS = (
    ("copied_sessions_corrected",
     ("copied_sessions", "Copies of the same session were counted more than once."), _surplus_rows),
    ("unproven_markers_corrected",
     ("unproven_markers", "Some results from early versions were counted without proof that they were shortened."),
     _unproven_markers),
)


def correct_closes(facade, conn, closes, stamp):
    """Take what an older version counted wrongly off the closed days, each kind once per history.

    Any other drop of the same day keeps the usual wait. Returns the days written.
    """
    due = [kind for kind in _CORRECTIONS if not conn.execute(
        "SELECT 1 FROM token_optimizer_meta WHERE key = ?", (kind[0],)).fetchone()]
    if not due:
        return 0
    rows, stored, *_ = closes.selected_rows(facade, conn)
    written, keep = 0, None
    for key, reason, wrong_rows in due:
        remove = closes._per_day(facade, conn, wrong_rows(facade, conn, rows, stored))
        if remove and keep is None:
            keep = closes._per_day(facade, conn, rows)
        closed = {day: (usd, tokens) for day, usd, tokens in conn.execute(
            "SELECT day, usd, tokens FROM counted_day_close") if day in remove}
        for day, (usd, tokens) in closed.items():
            own_usd, own_tokens = keep.get(day, (0.0, 0))
            written += closes.register_correction(
                conn, day, max(own_usd, round(usd - remove[day][0], 6)), *reason, stamp=stamp,
                to_tokens=max(own_tokens, tokens - remove[day][1]))
        # What came off waits here for the since-install balance, which closes only with a full summary.
        conn.execute("INSERT INTO token_optimizer_meta(key, value) VALUES (?, ?)",
                     (key, json.dumps({day: remove[day][0] for day in closed}, sort_keys=True)))
    return written


def correct_overall(conn, closes, previous, current, since, day, stamp):
    """The since-install balance without them: never below today's own figure, and once.

    A balance that only starts now (``previous`` is None) never held them."""
    for key, reason, _rows in _CORRECTIONS:
        row = conn.execute("SELECT value FROM token_optimizer_meta WHERE key = ?", (key,)).fetchone()
        waiting = json.loads(row[0]) if row else {}
        if not waiting:
            continue
        conn.execute("UPDATE token_optimizer_meta SET value = '{}' WHERE key = ?", (key,))
        if previous is None:
            continue
        lower = max(current, round(previous - sum(usd for on, usd in waiting.items() if on >= since), 2))
        if lower < previous:
            closes._write_correction(conn, "overall", day, stamp, previous, lower, reason)
            previous = lower
    return previous
