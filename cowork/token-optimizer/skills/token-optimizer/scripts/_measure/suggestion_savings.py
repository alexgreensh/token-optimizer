"""Per-user savings line for next-prompt guesses that were not made (the desktop module's
src/suggestions.ts).

After a turn the terminal can ask the main model to guess the person's next prompt. That
request reads the whole conversation from the cache and is not written to the transcript.
The module declines it for a person who never uses the guesses and hands over, at the next
session start, which session each skipped guess belonged to and when.

What is observed: that the host was about to make the request and was told not to, and the
context the last answer before that moment billed.
What is estimated: the price of a request that never happened, as that context at the
model's cache-read price. Always [estimated]. The guess's own few hundred tokens of input
and its output are left out, so the figure is a floor.

Invariants: at most one row per skipped guess (`backfill_key` = session and moment), so a
receipt sent twice adds nothing; a session whose transcript is not here yet, or a model
with no known price, writes no row; subagent answers are never the context.
Crash consistency: all rows of a receipt commit together, and the module forgets its skips
only after an ok, so a crash between the two repeats the receipt, which is idempotent.

Runs off the hook hot paths. Python 3.9+ stdlib.
"""
from __future__ import annotations

import re
import sqlite3
from typing import Any, Iterable, Mapping, Optional

EVENT = "suggestion_skipped_estimated"
LEVER_KEY = "suggestion_pause"
LABEL = "Unused prompt guesses"
ACTION = "suggestions-skipped"
MAX_SKIPS = 200
_ID = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_LATEST_MS = 4_102_444_800_000  # The year 2100: past it, a time is not one.


def _skips(event: Mapping[str, Any]) -> Optional[dict[str, list[int]]]:
    """{session: [ms, ...]} or None when any entry is not one the module writes."""
    raw = event.get("skips")
    if not isinstance(raw, list) or not 0 < len(raw) <= MAX_SKIPS:
        return None
    out: dict[str, list[int]] = {}
    for skip in raw:
        sid = skip.get("sid") if isinstance(skip, Mapping) else None
        at = skip.get("at") if isinstance(skip, Mapping) else None
        if not isinstance(sid, str) or not _ID.fullmatch(sid) or type(at) is not int or not 0 < at < _LATEST_MS:
            return None
        out.setdefault(sid, []).append(at)
    return out


def answers(records: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The main conversation's billed answers in time order, one per request."""
    from . import lever_savings as shared
    found: dict[str, dict[str, Any]] = {}
    for record in records:
        if not isinstance(record, Mapping) or record.get("type") != "assistant" or record.get("isSidechain"):
            continue
        message = record.get("message") if isinstance(record.get("message"), Mapping) else {}
        usage = message.get("usage") if isinstance(message.get("usage"), Mapping) else {}
        when = shared._parse_iso_epoch(record.get("timestamp"))
        context = sum(shared._nonneg_int(usage.get(k)) for k in (
            "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
        if when is None or context <= 0:
            continue
        key = str(message.get("id") or record.get("requestId") or len(found))
        found[key] = {"at": when, "context": context, "model": message.get("model"), "timestamp": record.get("timestamp")}
    return sorted(found.values(), key=lambda a: a["at"])


def _read_price(facade, tier_data, answer: Mapping[str, Any]) -> Optional[float]:
    from . import lever_savings as shared
    card = shared._card_for(facade, answer["model"], tier_data, answer["context"],
                            as_of=shared._utc_naive(answer["timestamp"]))
    return shared._finite_float(card.get("cache_read")) if card else None


def record_skips(facade, conn: sqlite3.Connection, event: Mapping[str, Any]) -> dict[str, Any]:
    """Book each skipped guess once. ok means every skip was looked at and committed."""
    from . import lever_savings as shared
    from .setup_attachment_counter import read_transcript
    skips = _skips(event)
    if skips is None:
        return {"ok": False, "reason": "invalid-skips"}
    tier_data = shared._tier_data(facade)
    inserted, unpriced, usd = 0, 0, 0.0
    for sid, times in skips.items():
        path = facade._find_session_jsonl_by_id(sid)
        try:
            billed = answers(read_transcript(path)) if path else []
        except OSError:
            billed = []
        for at in times:
            before = [a for a in billed if a["at"] <= at / 1000.0]
            price = _read_price(facade, tier_data, before[-1]) if before else None
            if price is None:
                unpriced += 1
                continue
            last = before[-1]
            saved = last["context"] * price / 1e6
            added = shared._insert_event_idempotent(
                conn, timestamp=shared._local_naive_iso(at / 1000.0), event_type=EVENT,
                tokens_saved=last["context"], cost_saved_usd=saved, session_id=sid, session_uuid=sid,
                model=last["model"], idempotency_key=f"lever:{LEVER_KEY}:{sid}:{at}",
                detail={"tier": "estimated", "lever": LEVER_KEY, "context_tokens": last["context"]},
            )
            inserted += added
            usd += saved if added else 0.0
    conn.commit()
    return {"ok": True, "inserted": inserted, "unpriced": unpriced, "cost_saved_usd": round(usd, 6)}


def record(facade, event: Mapping[str, Any]) -> dict[str, Any]:
    """The `mod-action` entry: open the ledger, book, close."""
    conn = facade._init_trends_db()
    try:
        return record_skips(facade, conn, event)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
