"""One savings row per session and feature, kept in step with a session that is still going.

Sessions are counted while they are open. The first count writes the row; a later count over
more requests of the same session replaces its amounts, up or down, so a loss that comes late
still reaches the total. A count over the same or fewer requests changes nothing: a replay is
free, and a shortened transcript cannot erase what a fuller one showed.

The first timestamp stays. A row taken back in `savings_voids` is found by it, so a later
count cannot bring that row back.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any, Mapping, Optional

INSERTED = "inserted"
GREW = "grew"
SAME = "same"


def _requests(detail: Any) -> int:
    try:
        parsed = json.loads(detail) if isinstance(detail, str) else detail
        return max(0, int((parsed or {}).get("requests") or 0))
    except (AttributeError, TypeError, ValueError):
        return 0


def book(
    conn: sqlite3.Connection, *, timestamp: str, event_type: str, tokens_saved: int,
    cost_saved_usd: float, session_id: Optional[str], session_uuid: Optional[str],
    detail: Mapping[str, Any], model: Optional[str], idempotency_key: str,
    unjoinable: int = 0, origin: str, frozen: bool = False,
) -> str:
    """Write the row, or bring it up to date. The caller commits.

    `detail["requests"]` says how many requests the count covers. Without it the row is
    written once and never touched again; `frozen` says the same for a row already reversed.
    """
    if not idempotency_key:
        raise ValueError("idempotency_key is required")
    text = json.dumps(detail, sort_keys=True, separators=(",", ":"))
    amounts = (int(tokens_saved), round(float(cost_saved_usd), 6), text, model or "unknown")
    cur = conn.execute(
        "INSERT OR IGNORE INTO savings_events "
        "(timestamp, event_type, tokens_saved, cost_saved_usd, session_id, "
        "session_uuid, detail, model, unjoinable, origin, backfill_key) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (timestamp, event_type, amounts[0], amounts[1], session_id, session_uuid,
         text, amounts[3], int(unjoinable), origin, idempotency_key),
    )
    if int(cur.rowcount or 0) > 0:
        return INSERTED
    requests = _requests(detail)
    if frozen or not requests:
        return SAME
    row = conn.execute(
        "SELECT id, detail FROM savings_events "
        "WHERE backfill_key = ? AND event_type = ? AND session_uuid IS ?",
        (idempotency_key, event_type, session_uuid),
    ).fetchone()
    if row is None or requests <= _requests(row[1]):
        return SAME
    conn.execute(
        "UPDATE savings_events SET tokens_saved = ?, cost_saved_usd = ?, detail = ?, model = ? WHERE id = ?",
        amounts + (row[0],),
    )
    return GREW
