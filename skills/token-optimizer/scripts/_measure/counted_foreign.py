"""Keep Claude transcript rows out of another runtime's counted ledger.

The pre-ledger marker backfill (``mk`` rows) reads Claude Code's transcripts.
It used to run under every runtime, so a ledger owned by Codex booked Claude's
repeat reads. The rows stay stored; they are left out when the ledger is read,
and each day already closed with them is restated once with a recorded reason.
"""
REASON_CODE = "foreign_runtime"
_REASON = "Claude Code savings had been counted in this tool's ledger. They belong to Claude Code's total."


def applies(facade):
    """True when this ledger belongs to a runtime other than Claude Code.

    The runtime can be forced by environment while the database is still
    Claude's, so a database inside Claude's own folder is never touched.
    """
    if facade.detect_runtime() == "claude":
        return False
    try:
        return not facade.TRENDS_DB.resolve().is_relative_to(facade.CLAUDE_DIR.resolve())
    except (OSError, RuntimeError):
        return False


def foreign_rows(facade, stored):
    """{key: row} of stored rows that came from Claude transcripts."""
    if not applies(facade):
        return {}
    return {key: row for key, row in stored.items() if row["source"] == "mk"}


def correct_closes(facade, conn, closes, stamp):
    """Restate every closed day that includes foreign rows. Returns the count.

    A day is restated once: the recorded correction is the marker. A day with
    nothing else goes to zero; otherwise only the foreign part comes off, and
    never below what the runtime's own rows support today.
    """
    stored = facade._counted_stored_rows(conn)
    foreign = foreign_rows(facade, stored)
    if not foreign:
        return 0
    closes._create_counted(conn)
    done = {day for day, in conn.execute(
        "SELECT day FROM counted_corrections WHERE reason_code = ?", (REASON_CODE,))}
    own_days = {closes._removal_day(row) for key, row in stored.items() if key not in foreign}
    remove = closes._per_day(facade, conn, foreign.values())
    keep = closes.per_day(facade, conn)
    closed = {day: (usd, tokens) for day, usd, tokens in conn.execute(
        "SELECT day, usd, tokens FROM counted_day_close")}
    written = 0
    for day in sorted((remove.keys() & closed.keys()) - done):
        usd, tokens = closed[day]
        to_usd = to_tokens = 0
        if day in own_days:
            own_usd, own_tokens = keep.get(day, (0.0, 0))
            to_usd = max(own_usd, round(usd - remove[day][0], 6))
            to_tokens = max(own_tokens, tokens - remove[day][1])
        if closes.register_correction(conn, day, to_usd, REASON_CODE, _REASON, stamp=stamp):
            conn.execute("UPDATE counted_day_close SET tokens = ? WHERE day = ?", (to_tokens, day))
            written += 1
    return written
