"""Savings from before the ledger existed, read from the pointers Claude received.

Earlier versions took every transcript line that contained the pointer's words.
Claude Code stores the whole edited file next to an Edit reply, so editing a
file with those words booked a saving nobody made, at a guessed size. A marker
now counts only when the tool result itself ends in our pointer and states the
original size. Rows booked the old way stay stored and never count.
"""
import json
import re

from .transcript_backfill import POINTER_RX, _texts

BASIS = "result_pointer"
# The wording until May 2026. The current one is POINTER_RX.
_FIRST_POINTER_RX = re.compile(
    r"\[Full result archived \((?P<chars>\d{1,3}(?:,\d{3})*) chars(?:, truncated to 5MB)?\)\. "
    r"Use 'expand [\w\-]+' to retrieve\.\]\s*\Z")


def removed_tokens(line, sidechain=False):
    """Tokens each shortened tool result on this transcript line left out."""
    try:
        record = json.loads(line)
    except ValueError:
        return []
    if not isinstance(record, dict) or record.get("type") != "user":
        return []
    if record.get("isSidechain") and not sidechain:
        return []
    reply = record.get("toolUseResult")
    if isinstance(reply, dict) and "file" in reply:
        return []  # a Read: the pointer would be the end of the file itself
    message = record.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    out = []
    for block in content if isinstance(content, list) else []:
        if not isinstance(block, dict) or block.get("type") != "tool_result":
            continue
        text = "\n".join(_texts(block.get("content")))
        match = POINTER_RX.search(text) or _FIRST_POINTER_RX.search(text)
        if match:
            removed = (int(match.group("chars").replace(",", "")) - len(text)) // 4
            if removed > 0:
                out.append(removed)
    return out


def row_key(session, index):
    """A key of its own, so a row booked the old way is never taken for this one."""
    return f"mk:{session}:{BASIS}:{index}"


def unproven_rows(facade, stored):
    """{key: row} of stored marker rows without a pointer Claude received."""
    return {key: row for key, row in stored.items() if row["source"] == "mk"
            and facade._counted_pricing_detail(row.get("pricing_detail")).get("magnitude_basis") != BASIS}


def proven(facade, stored):
    """The stored rows without the ones above."""
    unproven = unproven_rows(facade, stored)
    return {key: row for key, row in stored.items() if key not in unproven}
