"""Per-user savings line for shared session listings (the desktop module's src/prefix.ts).

The module moves the skill, agent and MCP listings a setup announced before out of
the first message and into the system prompt. A later session that starts while that
prompt is still cached reads those tokens instead of writing them again. This file
prices what that did in one of the user's own sessions, from its transcript alone.

What is observed: that the section was in the prompt that was sent, which listing rows
went out whole anyway, and the provider's own read and write counters.
What is estimated: how many tokens the section is. Its characters are multiplied by the
tokens per character this same first request billed. So the line is always [estimated].

One session, one outcome (`classify`):
  NOT_SHARED  no section in the first prompt sent: no row is written.
  HIT         the first request wrote about its messages only, so the section was read:
              credited (write price - read price) for the listings that left the message.
  MISS        it wrote the system prompt too: the listings cost a write in either place,
              so nothing is credited.
  UNSURE      between the two: nothing is credited.
In every outcome but NOT_SHARED, a listing that went out whole although the section held
an earlier copy is charged: that copy is billed on every request after. A session can
therefore lose money, and the line says so. When the module had to take a listing back
in words (this session never announced it), its size inside the section is not known,
so the whole section is charged and none of it credited: the cautious side.

Invariants: at most one row per first request (`backfill_key`), so a fork that copied it
adds none; no row without a section; the
credit never exceeds what the first request read. Not counted: listings a compaction
would have announced again, so the figure is a floor there.
Fail-closed: an unknown model price, missing counters or an unreadable record gives no row.

Runs off the hook hot paths, inside lever_materialize's transaction. Python 3.9+ stdlib.
"""
from __future__ import annotations

import sqlite3
from typing import Any, Iterable, Iterator, Mapping, Optional

EVENT = "shared_prefix_estimated"
LEVER_KEY = "shared_prefix"
LABEL = "Shared session listings"
# First line of src/prefix.ts SECTION_HEAD; tests hold the two together.
SECTION_HEAD = "# Session listings\n"
# The end of the sentence src/prefix.ts onRow adds; tests hold the two together.
TAKEN_BACK = 'under "Session listings" does not apply in this session.'
LISTINGS = ("agent_listing_delta", "mcp_instructions_delta", "skill_listing")
NOT_SHARED, HIT, MISS, UNSURE = "not_shared", "hit", "miss", "unsure"
# Characters per token used only to tell a hit from a miss; the credit uses the session's own.
_CHARS_PER_TOKEN = 2.4
_HIT_AT, _MISS_AT = 0.25, 0.6
_OPEN, _CLOSE = "<system-reminder>\n", "\n</system-reminder>"


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts = []
    for block in content:
        if isinstance(block, dict):
            value = block.get("text") if isinstance(block.get("text"), str) else block.get("content")
            if isinstance(value, (str, list)):
                parts.append(_text(value))
    return "".join(parts)


def _rendered(record: Mapping[str, Any]) -> str:
    rows = record.get("rendered")
    return "".join(_text(r.get("content")) for r in rows if isinstance(r, dict)) if isinstance(rows, list) else ""


def _count(value: Any) -> int:
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value < 1e12 else 0


def _heading(rendered: str) -> str:
    """The listing's own first line, which stays the same when its entries change."""
    body = rendered[len(_OPEN):] if rendered.startswith(_OPEN) else rendered
    return body.split("\n", 1)[0].strip()


def read_session(records: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """The facts this line needs, from the main conversation's records in order."""
    system: Optional[str] = None
    section = ""
    message_chars = 0
    requests: list[dict[str, Any]] = []
    index: dict[str, int] = {}
    repeats: list[tuple[int, int, str]] = []
    taken_back = False
    for record in records:
        if not isinstance(record, Mapping) or record.get("isSidechain"):
            continue
        kind = record.get("type")
        attachment = record.get("attachment") if kind == "attachment" else None
        if isinstance(attachment, Mapping):
            name = attachment.get("type")
            if name == "prompt_snapshot":
                blocks = [b for b in (attachment.get("systemPrompt") or []) if isinstance(b, str)]
                if system is None and blocks:
                    system = "".join(blocks)
                    section = next((b for b in blocks if b.startswith(SECTION_HEAD)), "")
                continue
            shown = _rendered(record)
            if not requests:
                message_chars += len(shown)
            if name in LISTINGS and not requests and TAKEN_BACK in shown:
                taken_back = True
            if name in LISTINGS and shown.startswith(_OPEN):
                repeats.append((len(requests), len(shown) - len(_OPEN) - len(_CLOSE), _heading(shown)))
        elif kind == "user" and not requests:
            message_chars += len(_text((record.get("message") or {}).get("content")))
        elif kind == "assistant":
            message = record.get("message") if isinstance(record.get("message"), Mapping) else {}
            usage = message.get("usage") if isinstance(message.get("usage"), Mapping) else {}
            split = usage.get("cache_creation") if isinstance(usage.get("cache_creation"), Mapping) else {}
            one = _count(split.get("ephemeral_1h_input_tokens"))
            five = _count(split.get("ephemeral_5m_input_tokens"))
            row = {
                "id": str(message.get("id") or ""), "model": str(message.get("model") or ""), "timestamp": record.get("timestamp"),
                "input_tokens": _count(usage.get("input_tokens")),
                "cache_read": _count(usage.get("cache_read_input_tokens")),
                "cache_creation": max(_count(usage.get("cache_creation_input_tokens")), one + five),
                "cache_creation_1h": one, "cache_creation_5m": five,
            }
            if row["cache_read"] + row["cache_creation"] <= 0:
                continue
            if not section:
                break  # Nothing was shared: the rest of the conversation has nothing to say.
            key = str(message.get("id") or record.get("requestId") or f"row-{len(requests)}")
            if key in index:
                requests[index[key]] = row
            else:
                index[key] = len(requests)
                requests.append(row)
    stale = [(at, size) for at, size, heading in repeats if section and heading and heading in section]
    if section and taken_back:
        whole = len(section) - len(SECTION_HEAD) - sum(size for at, size in stale if at == 0)
        stale.append((0, max(0, whole)))
    if not section:
        requests = []
    return {"section": section, "system_chars": len(system or ""), "message_chars": message_chars,
            "requests": requests, "stale": stale}


def shared_skills(records: Iterable[Mapping[str, Any]]) -> Iterator[Mapping[str, Any]]:
    """The records in order, with the skill list written back where the module sent it in the
    system prompt.

    There the listing row holds no entries, so a meter that reads the row would see a list that
    shrank to nothing. Claude Code records the prompt a few rows later: only those rows are held
    back, up to the first reply. A row that carries its own entries, or names a skill the prompt
    does not list, comes through as it was. Nothing given is modified.
    """
    section, held = "", []
    for record in records:
        attachment = record.get("attachment") if isinstance(record, Mapping) and not record.get("isSidechain") else None
        kind = attachment.get("type") if isinstance(attachment, Mapping) else None
        if kind == "prompt_snapshot":
            blocks = attachment.get("systemPrompt")
            found = [b for b in blocks if isinstance(b, str) and b.startswith(SECTION_HEAD)] if isinstance(blocks, list) else []
            section = found[0] if found else section
            if found:
                yield from (_written_back(row, section) for row in held)
                held = []
        elif held and isinstance(record, Mapping) and record.get("type") == "assistant":
            yield from held
            held = []
        elif kind == "skill_listing" and is_moved(attachment):
            if section:
                record = _written_back(record, section)
            elif not held:
                held = [record]
                continue
        if held:
            held.append(record)
        else:
            yield record
    yield from held


def is_moved(attachment: Mapping[str, Any]) -> bool:
    """Whether a skill_listing row names skills but holds none of their entries."""
    names, content = attachment.get("names"), attachment.get("content")
    return (isinstance(names, list) and bool(names) and all(isinstance(n, str) and n for n in names)
            and not (isinstance(content, str) and _listed(content) & set(names)))


def _written_back(record: Mapping[str, Any], section: str) -> Mapping[str, Any]:
    attachment = record.get("attachment") if isinstance(record, Mapping) else None
    if not isinstance(attachment, Mapping) or attachment.get("type") != "skill_listing" or not is_moved(attachment):
        return record
    names = attachment["names"]
    # The skill list is the section's last text, so its first entry is the last such line.
    start = max(section.rfind(f"\n- {names[0]}: "), (section + "\n").rfind(f"\n- {names[0]}\n"))
    text = section[start + 1:] if start >= 0 else ""
    return {**record, "attachment": {**attachment, "content": text}} if set(names) <= _listed(text) else record


def _listed(text: str) -> set[str]:
    return {line[2:].split(": ", 1)[0].strip() for line in text.split("\n") if line.startswith("- ")}


def classify(session: Mapping[str, Any]) -> str:
    if not session["section"] or not session["requests"]:
        return NOT_SHARED
    first = session["requests"][0]
    # A miss writes the whole system prompt, a hit none of it: ask how much of it was written.
    written = first["cache_creation"] * _CHARS_PER_TOKEN - session["message_chars"]
    share = written / max(1, session["system_chars"])
    if first["cache_read"] <= 0 or share >= _MISS_AT:
        return MISS
    return HIT if share <= _HIT_AT else UNSURE


def _tokens_per_char(session: Mapping[str, Any], outcome: str) -> float:
    first = session["requests"][0]
    chars = session["message_chars"] + (0 if outcome == HIT else session["system_chars"])
    rate = first["cache_creation"] / chars if outcome in (HIT, MISS) and chars > 0 else 0.0
    return rate if 0.2 <= rate <= 0.6 else 1.0 / _CHARS_PER_TOKEN


def _prices(facade, tier_data, request: Mapping[str, Any]) -> Optional[tuple[float, float]]:
    """(write, read) dollars per million tokens for one request, or None."""
    from . import lever_savings as shared
    card = shared._card_for(facade, request["model"], tier_data, shared._turn_prompt_tokens(request),
                            as_of=shared._utc_naive(request["timestamp"]))
    if card is None:
        return None
    read = shared._finite_float(card.get("cache_read"))
    counters = shared._turn_cache_class(request)
    write, _ = facade._counted_oneshot_rate(card, (max(1, counters[0]), counters[1], counters[2], 0))
    write = shared._finite_float(write)
    return None if read is None or write is None else (write, read)


def price(facade, session: Mapping[str, Any]) -> Optional[dict[str, Any]]:
    """What sharing did to this session's bill, or None when there is nothing to say."""
    from . import lever_savings as shared
    outcome = classify(session)
    if outcome == NOT_SHARED:
        return None
    tier_data = shared._tier_data(facade)
    prices = [_prices(facade, tier_data, r) for r in session["requests"]]
    if any(p is None for p in prices):
        return None
    rate = _tokens_per_char(session, outcome)
    first_stale = sum(size for at, size in session["stale"] if at == 0)
    moved = max(0, len(session["section"]) - len(SECTION_HEAD) - first_stale)
    moved_tokens = int(moved * rate)
    if outcome == HIT:
        moved_tokens = min(moved_tokens, session["requests"][0]["cache_read"])
    write, read = prices[0]
    saved = moved_tokens * (write - read) / 1e6 if outcome == HIT else 0.0
    tokens = moved_tokens if outcome == HIT else 0
    lost = 0.0
    for at, size in session["stale"]:
        for i in range(at, len(prices)):
            wrote = i == 0 and outcome != HIT
            lost += size * rate * (prices[i][0] if wrote else prices[i][1]) / 1e6
    return {"outcome": outcome, "tokens": tokens, "usd": saved - lost, "saved_usd": saved,
            "stale_usd": lost, "moved_tokens": moved_tokens, "stale_rows": len(session["stale"]),
            "requests": len(prices)}


def record_session(facade, conn: sqlite3.Connection, *, session_uuid: str,
                   records: Iterable[Mapping[str, Any]], commit: bool = True) -> dict[str, Any]:
    """Write this session's row once. Returns {inserted, tokens_saved, cost_saved_usd}."""
    from . import lever_savings as shared
    session = read_session(records)
    result = price(facade, session)
    if result is None:
        return {"inserted": 0, "tokens_saved": 0, "cost_saved_usd": 0.0}
    first = session["requests"][0]
    inserted = shared._insert_event_idempotent(
        conn, timestamp=shared._local_naive_iso(first["timestamp"]), event_type=EVENT,
        tokens_saved=result["tokens"], cost_saved_usd=result["usd"], session_id=session_uuid,
        session_uuid=session_uuid, model=first["model"],
        idempotency_key=f"lever:shared_prefix:{first['id'] or session_uuid}",
        detail={
            "tier": "estimated", "lever": LEVER_KEY, "outcome": result["outcome"],
            "section_tokens": result["moved_tokens"], "requests": result["requests"],
            "saved_usd": round(result["saved_usd"], 6), "stale_usd": round(result["stale_usd"], 6),
            "stale_rows": result["stale_rows"],
        },
    )
    if commit:
        conn.commit()
    return {"inserted": inserted, "tokens_saved": result["tokens"] if inserted else 0,
            "cost_saved_usd": round(result["usd"], 6) if inserted else 0.0}


def record_from_transcript(facade, conn: sqlite3.Connection, *, session_uuid: str, path: Any) -> dict[str, Any]:
    """`record_session` for a transcript on disk; an unreadable one writes nothing."""
    from .setup_attachment_counter import read_transcript
    try:
        return record_session(facade, conn, session_uuid=session_uuid, records=read_transcript(path), commit=False)
    except OSError:
        return {"inserted": 0, "tokens_saved": 0, "cost_saved_usd": 0.0}
