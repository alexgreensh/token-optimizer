"""Long skills come back shorter after a compaction: what that saved, and which skills stay whole.

After a compaction Claude Code sends the skills used so far once more and carries them in every
later request. The hooks module (`desktop/.../skill-bodies.ts`) sends the older long ones with
their opening, headings and rules, and names the file that holds the rest. This module counts
what that saved in a finished session, takes off what it cost when Claude opened the file again,
and keeps such a skill whole for 30 days.

State machine of one skill, across sessions:
  OPEN  -> WHOLE  Claude opened it again after it came back short
  WHOLE -> OPEN   30 days later without another such session
State machine of the whole feature, per person:
  OFF -> ON      only by the switch
  ON  -> PAUSED  at least 5 sessions booked in the last 30 days and together they lost money
  PAUSED -> ON   once those sessions are older than 30 days
State machine of one session's saving:
  NONE -> RECORDED  once, under a stable key, positive or negative; needs both the module's
                    receipt and the same shortened text in Claude Code's own record
Invariants:
  1. A shortened text that Claude Code did not record, or recorded at another length, earns nothing.
  2. Opening a shortened skill again is charged in full: its text, and one more request.
  3. The policy file holds skill names and a date, never text. Without a fresh one the module
     shortens nothing, so a machine where nobody counts is a machine where nothing is cut.
  4. Any failure to read a transcript costs only this lever.

Off by default. Switch: TOKEN_OPTIMIZER_SKILL_BODIES=1 (also true, on, yes). What a session already
shortened is still counted after it is switched off.
"""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Optional

from . import lever_savings, tool_loading

EVENT = lever_savings.EVENT_SKILL_BODIES
SWITCH = "TOKEN_OPTIMIZER_SKILL_BODIES"
POLICY_FILE = "skill-bodies.json"
RECEIPT_DIR = "skill-bodies-receipts"
WHOLE_S = 30 * 86400
TRIAL_SESSIONS = 5
MAX_WHOLE = 500  # as MAX_KEPT in skill-bodies.ts; a test holds them equal
# Measured on the growth of real prompts: 2.6 on Opus, 2.75 on Fable. A little more understates the saving.
CUT_CHARS_PER_TOKEN = 2.8
BACK_CHARS_PER_TOKEN = 2.4  # a file read back carries line numbers
REOPEN_OUTPUT_TOKENS = 150

_MARKS = ('"invoked_skills"', '"compact_boundary"', '"assistant"', '"tool_result"')
_SHORT = re.compile(r"^### Skill: ([^\n]{1,200})\nPath: [^\n]{1,400}\n\n\[Shortened to save room\. [^\n]*? read ([^\n]{1,1000}?/SKILL\.md) once\.", re.M)
_WRAP = ("<system-reminder>\n", "\n</system-reminder>")


def switched_on(env: Optional[Mapping[str, str]] = None) -> bool:
    value = (os.environ if env is None else env).get(SWITCH, "")
    return value.strip().lower() in ("1", "true", "on", "yes")


def bare(name: str) -> str:
    """A plugin's skill may be called with or without the plugin's name."""
    return name.lstrip("/").split(":")[-1].strip()


def _rows(path: Path) -> Iterator[Mapping[str, Any]]:
    with open(path, encoding="utf-8", errors="replace") as handle:
        for line in handle:
            if not any(mark in line for mark in _MARKS):
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and not row.get("isSidechain"):
                yield row


def _sent_text(row: Mapping[str, Any]) -> str:
    """The text Claude Code recorded as sent, without its wrapper."""
    parts = row.get("rendered")
    text = "".join(str(x.get("content") or "") for x in parts if isinstance(x, dict)) if isinstance(parts, list) else ""
    if text.startswith(_WRAP[0]) and text.endswith(_WRAP[1]):
        return text[len(_WRAP[0]):-len(_WRAP[1])]
    return text


def _opened(block: Mapping[str, Any], files: Mapping[str, str]) -> Optional[str]:
    """The shortened skill a tool call opens again, if it does."""
    given = block.get("input") if isinstance(block.get("input"), dict) else {}
    name = bare(str(given.get("skill") or "")) if block.get("name") == "Skill" else ""
    if name in files:
        return name
    path, command = str(given.get("file_path") or ""), str(given.get("command") or "")
    for known, file in files.items():
        if path == file or "/" + "/".join(file.split("/")[-2:]) in command:
            return known
    return None


def read_session(path: Path) -> dict[str, Any]:
    """What one main transcript shows: each request's usage; by request, `short` (the length of the
    text that brought skills back shortened, and their names) and `back` ({skill: characters} opened again)."""
    requests: list[dict[str, Any]] = []
    seen: dict[str, int] = {}
    short: dict[int, tuple[int, list[str]]] = {}
    back: dict[int, dict[str, int]] = {}
    files: dict[str, str] = {}
    waiting: dict[str, str] = {}
    for row in _rows(path):
        kind = row.get("type")
        message = row.get("message") if isinstance(row.get("message"), dict) else {}
        blocks = [x for x in message.get("content") if isinstance(x, dict)] if isinstance(message.get("content"), list) else []
        if kind == "system" and row.get("subtype") == "compact_boundary":
            files, waiting = {}, {}
        elif kind == "attachment":
            item = row.get("attachment") if isinstance(row.get("attachment"), dict) else {}
            if item.get("type") != "invoked_skills" or not item.get("skills"):
                continue
            text = _sent_text(row)
            files = {bare(name): file for name, file in _SHORT.findall(text)}
            if files:
                short[len(requests)] = (len(text), sorted(files))
        elif kind == "user":
            for block in blocks:
                name = waiting.pop(str(block.get("tool_use_id")), None) if block.get("type") == "tool_result" else None
                if name:
                    content = block.get("content")
                    size = len(content) if isinstance(content, str) else sum(len(str(x.get("text") or "")) for x in content or () if isinstance(x, dict))
                    held = back.setdefault(len(requests), {})
                    held[name] = held.get(name, 0) + size
        elif kind == "assistant":
            usage = message.get("usage")
            if not isinstance(usage, dict) or message.get("model") == "<synthetic>":
                continue
            key = str(message.get("id") or row.get("uuid") or len(requests))
            if key not in seen:
                seen[key] = len(requests)
                requests.append({})
            requests[seen[key]] = tool_loading.request_row(row, message, usage)
            for block in blocks:
                name = _opened(block, files) if block.get("type") == "tool_use" else None
                if name:
                    waiting[str(block.get("id"))] = name
    return {"requests": requests, "short": short, "back": back}


def read_receipt(folder: Path, session_uuid: str) -> dict[int, dict[str, int]]:
    """What the hooks module says it left out: {length of the text it sent: {skill: characters gone}}."""
    if not tool_loading._SESSION.match(session_uuid or ""):
        return {}
    try:
        data = json.loads((folder / RECEIPT_DIR / f"{session_uuid}.json").read_text(encoding="utf-8"))
        if data["v"] != 1 or data["session"] != session_uuid:
            return {}
        return {int(row["sent"]): {bare(x["name"]): max(0, int(x["gone"])) for x in row["skills"]} for row in data["rows"]}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def record_session(facade, conn: sqlite3.Connection, *, session_uuid: str, facts: Mapping[str, Any],
                   receipt: Mapping[int, Mapping[str, int]]) -> dict[str, Any]:
    """Record what the shorter skills saved, less every one that was opened again."""
    none = {"inserted": 0, "tokens_saved": 0, "cost_saved_usd": 0.0, "reference_units": 0.0}
    if not receipt or not facts["short"]:
        return none
    tier_data = lever_savings._tier_data(facade)
    gone = returned = credit = charge = units = 0.0
    counted = tokens = previous = opened = 0
    skills: set[str] = set()
    model, stamp = "unknown", None
    for index, request in enumerate(facts["requests"]):
        prompt = lever_savings._turn_prompt_tokens(request)
        if prompt < 0.6 * previous:
            gone = returned = 0.0  # a compaction: what still counts is recorded again
        previous = prompt
        new_cut = 0.0
        if index in facts["short"]:
            length, names = facts["short"][index]
            cut = receipt.get(length, {})
            gone = returned = 0.0
            if sorted(cut) == names:
                gone = new_cut = sum(cut.values()) / CUT_CHARS_PER_TOKEN
                skills |= cut.keys()
        back = facts["back"].get(index, {})
        if not gone and not returned:
            continue
        new = sum(back.values()) / BACK_CHARS_PER_TOKEN
        card = lever_savings._card_for(facade, str(request.get("model") or ""), tier_data, prompt,
                                       as_of=lever_savings._utc_naive(request.get("timestamp")))
        if card is None or prompt <= 0:
            returned += new
            continue
        written, w1, w5, _read = lever_savings._turn_cache_class(request)
        fresh = float(card["input"])
        r_read = float(card.get("cache_read") or fresh * lever_savings._MULT_READ)
        r_write = (float(card.get("cache_write_1h") or fresh * lever_savings._MULT_WRITE_1H) if w1 >= w5 else
                   float(card.get("cache_write") or fresh * lever_savings._MULT_WRITE_5M))
        # The text would have been written to the cache once, with the request that did write.
        saved = gone * (r_write if new_cut and written > 0 else r_read)
        cost = returned * r_read + new * r_write
        if back:
            opened += len(back)
            cost += len(back) * (prompt * r_read + REOPEN_OUTPUT_TOKENS * float(card.get("output") or 5 * fresh))
        returned += new
        credit += saved
        charge += cost
        units += (saved - cost) / fresh
        tokens += int(gone - returned)
        counted += 1
        model, stamp = str(request.get("model")), request.get("timestamp")
    if not counted:
        return none
    net = (credit - charge) / 1e6
    inserted = lever_savings._insert_event_idempotent(
        conn, timestamp=lever_savings._local_naive_iso(stamp), event_type=EVENT, tokens_saved=max(0, tokens),
        cost_saved_usd=net, session_id=session_uuid, session_uuid=session_uuid, model=model,
        idempotency_key=f"lever:skill_bodies:{session_uuid}",
        detail={
            "tier": "measured", "lever": "skill_bodies", "basis": "receipt_and_host_record",
            "skills": len(skills), "opened_again": opened, "requests": counted,
            "credit_usd": round(credit / 1e6, 6), "opened_again_usd": round(charge / 1e6, 6),
            "reference_units": round(units, 4),
        })
    if not inserted:
        return none
    return {"inserted": inserted, "tokens_saved": max(0, tokens), "cost_saved_usd": round(net, 6), "reference_units": round(units, 4)}


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute("CREATE TABLE IF NOT EXISTS skill_bodies_opened (skill TEXT PRIMARY KEY, opened_at REAL NOT NULL)")


def remember(conn: sqlite3.Connection, facts: Mapping[str, Any]) -> None:
    """Note each skill Claude opened again, by the time of the session, so a second reading changes nothing."""
    ensure_schema(conn)
    for index, names in facts["back"].items():
        at = lever_savings._parse_iso_epoch(facts["requests"][min(index, len(facts["requests"]) - 1)].get("timestamp")) if facts["requests"] else None
        for name in names if at else ():
            conn.execute("INSERT INTO skill_bodies_opened VALUES (?, ?) ON CONFLICT(skill) DO UPDATE SET opened_at = MAX(opened_at, excluded.opened_at)", (name, at))


def materialize(facade, conn: sqlite3.Connection, *, session_uuid: str, transcript: Path) -> dict[str, Any]:
    """The lever queue's per-session step, inside its transaction. Database errors rise, so the queue retries."""
    if facade.detect_runtime() != "claude":
        return {"inserted": 0}
    receipt = read_receipt(Path(facade.QUALITY_CACHE_DIR), session_uuid)
    if not receipt:
        return {"inserted": 0}
    conn.execute("SAVEPOINT skill_bodies")
    try:
        facts = read_session(transcript)
        remember(conn, facts)
        out = record_session(facade, conn, session_uuid=session_uuid, facts=facts, receipt=receipt)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        conn.execute("ROLLBACK TO skill_bodies")
        out = {"inserted": 0}
    conn.execute("RELEASE skill_bodies")
    return out


def _read_policy(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data["v"] == 1 and isinstance(data["whole"], list) and math.isfinite(data["built_at"]):
            return data
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return {}


def losing(conn: sqlite3.Connection, now: float) -> bool:
    """Whether shortening cost this person money lately. Claude opens a needed skill again, so for
    somebody who keeps needing theirs the extra requests can outweigh the shorter text."""
    since = datetime.fromtimestamp(now - WHOLE_S).isoformat()
    count, net = conn.execute("SELECT COUNT(*), COALESCE(SUM(cost_saved_usd), 0) FROM savings_events WHERE event_type = ? AND timestamp >= ?",
                              (EVENT, since)).fetchone()
    return count >= TRIAL_SESSIONS and net < 0


def refresh_policy(facade, conn: sqlite3.Connection, *, now: Optional[float] = None) -> dict[str, Any]:
    """Bring the file the hooks module reads in line with the last 30 days. Returns {"state", "whole"}."""
    if facade.detect_runtime() != "claude":
        return {"state": "ABSENT", "whole": []}
    now = time.time() if now is None else now
    folder = Path(facade.QUALITY_CACHE_DIR)
    path = folder / POLICY_FILE
    current = _read_policy(path)
    if not switched_on():
        return {"state": "OFF", "whole": current.get("whole") or []}  # the module reads the switch itself
    ensure_schema(conn)
    conn.commit()
    with conn:
        conn.execute("DELETE FROM skill_bodies_opened WHERE opened_at < ?", (now - WHOLE_S,))
    whole = sorted(row[0] for row in conn.execute("SELECT skill FROM skill_bodies_opened ORDER BY opened_at DESC LIMIT ?", (MAX_WHOLE,)))
    off = losing(conn, now)
    if not current or current["whole"] != whole or bool(current.get("off")) != off or not 0 <= now - current["built_at"] < tool_loading.REFRESH_S:
        from .lever_materialize import _atomic_write_json  # noqa: PLC0415
        _atomic_write_json(path, {"v": 1, "built_at": int(now), "whole": whole, "off": off})
        tool_loading._sweep_receipts(folder / RECEIPT_DIR, now)
    return {"state": "LOSING" if off else "FRESH", "whole": whole}


def after_drain(facade, conn: sqlite3.Connection) -> dict[str, Any]:
    """The drain's last step: never raises, never holds a transaction open."""
    try:
        return refresh_policy(facade, conn)
    except (OSError, ValueError, TypeError, AttributeError, sqlite3.Error):
        if conn.in_transaction:
            conn.rollback()
        return {"state": "ERROR", "whole": []}
