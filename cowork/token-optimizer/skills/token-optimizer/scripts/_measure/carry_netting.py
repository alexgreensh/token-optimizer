"""Take back the part of a shrunk tool result that the model fetched again.

A shrink event stores the archive key in its detail. `measure.py expand` writes a
`tool_archive_reexpand` row whose detail starts with the same key and whose tokens
are the text delivered for the first time. What came back was not saved.
"""
from __future__ import annotations

import sqlite3

KEY_PREFIX = "lever:carry_shrink:ce:"


def fetched_back(facade, conn, event_type, cutoff):
    """(tokens, usd) of this window's shrink rows that the model fetched back."""
    events = facade._counted_table(conn, "savings_events")
    shrinks = facade._counted_table(conn, "compression_events")
    try:
        back = {}
        for detail, tokens in conn.execute(
                f"SELECT detail, tokens_saved FROM {events} WHERE event_type = 'tool_archive_reexpand' "
                "AND timestamp >= ?", (cutoff,)):
            key = str(detail or "").split(" ", 1)[0]
            back[key] = back.get(key, 0) + abs(int(tokens or 0))
        if not back:
            return 0, 0.0
        ids = {f"{KEY_PREFIX}{rid}": (str(key), int(removed or 0)) for rid, key, removed in conn.execute(
            f"SELECT id, detail, original_tokens - compressed_tokens FROM {shrinks} "
            "WHERE detail IS NOT NULL AND timestamp >= ?", (cutoff,)) if key in back}
        tok_off, usd_off = 0, 0.0
        for row_key, tokens, usd in conn.execute(
                f"SELECT backfill_key, tokens_saved, cost_saved_usd FROM {events} "
                "WHERE event_type = ? AND timestamp >= ?", (event_type, cutoff)):
            key, removed = ids.get(row_key, (None, 0))
            if key is None or removed <= 0:
                continue
            share = min(1.0, back[key] / removed)
            tok_off += int(round(share * int(tokens or 0)))
            usd_off += share * float(usd or 0.0)
        return tok_off, usd_off
    except sqlite3.Error:
        return 0, 0.0
