"""Rows counted before their model had a price get their dollars in the next page build.

Collecting looks at them last and has seconds, so with sessions that keep growing they
never had a turn. A report build now looks at each of them once per price list, the
newest first. What is still open counts as pending, so the page says so.
"""
import sqlite3
import time
from contextvars import ContextVar

from . import counted_pricing_v5 as pricing, report_work, transcript_stream

WAITED_SECONDS = 10  # with a person in front of it; the background build finishes the rest
_until = ContextVar("token_optimizer_price_catchup", default=None)  # when the look has to end; None outside one


def today(facade):
    """The name of today's price list: a new model or a changed price changes it."""
    tier = facade.PRICING_TIERS.get(facade._load_pricing_tier(), facade.PRICING_TIERS["anthropic"])
    return pricing.price_list(tier, *(getattr(facade, name) for name in pricing.PRICE_TABLES))


def _in_no_total(facade, conn, keys):
    """Voided events, and results whose proof is still open, are in no total. They wait for
    nothing now, and stay unmarked: when one counts again, it gets its look."""
    out = set()
    for prefix, table in (("se:", "savings_events"), ("ce:", "compression_events")):
        ids = [key[3:] for key in keys if key.startswith(prefix)]
        view, counted = facade._counted_table(conn, table), set()
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            counted.update(str(row[0]) for row in conn.execute(
                "SELECT id FROM %s WHERE id IN (%s)" % (view, ",".join("?" * len(part))), part))
        out.update(prefix + i for i in ids if i not in counted)
    return out


def waiting(facade, conn, since=""):
    """{event key: session} of the counted rows without a price nobody checked against today's list."""
    cards, found = today(facade), {}
    for key, session, detail in conn.execute(
            "SELECT event_key, session_uuid, pricing_detail FROM counted_reread "
            "WHERE pricing_detail IS NOT NULL AND COALESCE(event_ts,'')>=?", (since,)):
        if pricing.wants_price({"pricing_detail": detail}, cards):
            found[key] = session
    left_out = _in_no_total(facade, conn, found)
    return {key: session for key, session in found.items() if key not in left_out}


def open_sessions(facade, conn, since=""):
    if not isinstance(conn, sqlite3.Connection):
        return 0
    try:
        return len(set(waiting(facade, conn, since).values()))
    except sqlite3.Error:
        return 0  # no counted rows yet


def order(todo, stored, cards):
    """The sessions of a collecting pass: the freshest first, prices alone last. In the
    look for prices: only sessions with a row that wants one, the newest first."""
    if _until.get() is None:
        return sorted(todo, reverse=True)
    return sorted((t for t in todo if t[5] or any(pricing.wants_price(stored.get(e[0]), cards) for e in t[4])),
                  key=lambda t: t[1], reverse=True)


def read_to_the_end(path):
    """A very large transcript is read a slice at a time, and none of its rows can be
    stored before the last one. A collecting pass takes one slice, the look takes all."""
    until, before = _until.get(), None
    while until is not None and time.monotonic() < until and transcript_stream.needs_resume(path):
        report_work.checkpoint()
        now = {}
        with transcript_stream.open_transcript(path, coverage=now):
            pass  # opening it reads one slice further
        if now == before:
            return  # a record that cannot be read: more slices do not help
        before = now


def for_report(facade, conn):
    """Only in a process that builds a report: hooks and collecting stay as fast as they are."""
    from . import archive_proof
    if _until.get() is not None or report_work.building() not in archive_proof.REPORTS or conn.in_transaction:
        return None
    if not waiting(facade, conn):
        return None
    limit = WAITED_SECONDS if getattr(report_work.current(), "brisk", False) else 10**9
    until = time.monotonic() + limit
    token = _until.set(until)
    try:
        stats = facade._update_counted_cumulative(conn, max_sessions=10**9, deadline_seconds=limit, quiet=True)
    finally:
        _until.reset(token)
    if stats.get("looked_through") and time.monotonic() < until:
        # No transcript, or no event any more: there is nothing left to look at.
        pricing.looked(conn, list(waiting(facade, conn)), today(facade))
        conn.commit()
    return stats
