"""Which MCP servers and agent types are announced short, and what that saved.

Claude Code announces each MCP server's instructions and each agent type's
description once, and both ride along in every later request. For servers and
agent types this person was offered and hardly ever used, the hooks module
(desktop/token-optimizer-desktop/src/listing-trim.ts) keeps the opening sentence
and hands over the whole text on first use. This module decides which ones from
the person's own sessions, writes that decision and counts the result. It runs
off the hook hot path, inside the lever queue drain.

Per session:
  UNSEEN   -> no row in `listing_trim_sessions`
  OBSERVED -> one row: servers and agent types offered, and those used

Per server or agent type (the thresholds of tool_loading.py):
  WHOLE -> SHORT  used in at most 5% of 20 or more sessions that offered it, or
                  in none of 10 or more
  SHORT -> WHOLE  used in more than 10% of them, or under 10 such sessions left

Policy file (`listing-trim.json`, beside the quality cache):
  ABSENT   -> the hooks module does nothing
  FRESH    -> rewritten only when a name changes or it is a week old
  EXPIRED  -> the hooks module ignores it after 45 days

Saving, per session, recorded once under a stable key:
  NONE     -> no receipt, or no short text in Claude Code's own record
  RECORDED -> one `listing_trim` row, positive or negative

Invariants:
  - A saving needs both halves: the module's receipt with the short text it sent,
    and that exact text in Claude Code's record of what the model was given.
  - Credit is at the cache-read price only, at 3 characters per token, until the
    next compaction; after one, the short text must be on record again.
  - A whole text handed over is charged at the cache-write price, then on every
    later request, at 2.4 characters per token. One the receipt calls handed
    over but the record does not show earns nothing at all.
  - A server whose tools sit in front counts as used: its text is never cut.
  - TOKEN_OPTIMIZER_LISTING_TRIM=0 stops both; a policy that does nothing is
    written, so a session that starts without the variable stays on stock too.

Python 3.9+ stdlib only.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, Iterable, Mapping, Optional

from . import lever_savings, tool_loading

EVENT = lever_savings.EVENT_LISTING_TRIM
SWITCH = "TOKEN_OPTIMIZER_LISTING_TRIM"
POLICY_FILE = "listing-trim.json"
RECEIPT_DIR = "listing-trim-receipts"
MAX_NAMES = 400
CUT_CHARS_PER_TOKEN, BACK_CHARS_PER_TOKEN = tool_loading.TEXT_CHARS_PER_TOKEN, tool_loading.LIST_CHARS_PER_TOKEN
HANDED_OVER = "Shortened earlier, now in full: "  # as in listing-trim.ts; a test holds them equal

_MCP = re.compile(r"mcp__(.+?)__(?=[A-Za-z0-9_*-])")
_MARKS = ('"assistant"', '"api-request-shape"', '"mcp_instructions_delta"', '"agent_listing_delta"',
          '"prompt_snapshot"', '"hook_additional_context"')


def switched_off(env: Optional[Mapping[str, str]] = None) -> bool:
    return (os.environ if env is None else env).get(SWITCH, "").strip().lower() in ("0", "false", "off", "no")


def server_key(name: str) -> str:
    """A server's name as it stands in its tools' names, as in listing-trim.ts."""
    return re.sub(r"[^A-Za-z0-9_-]", "_", name)


def decide(sessions: Iterable[Mapping[str, Any]], current: Iterable[str] = ()) -> list[str]:
    """Names to announce short, from `{"offered": names, "used": names}` per session. Pure."""
    offered: dict[str, int] = {}
    used: dict[str, int] = {}
    for session in sessions:
        calls = set(session["used"])
        for name in set(session["offered"]):
            offered[name] = offered.get(name, 0) + 1
            used[name] = used.get(name, 0) + (name in calls)
    held, out = set(current), []
    for name, seen in offered.items():
        hits = used[name]
        enters = ((seen >= tool_loading.ENTER_SESSIONS and hits <= tool_loading.ENTER_RATE * seen)
                  or (seen >= tool_loading.NEVER_SESSIONS and hits == 0))
        stays = name in held and seen >= tool_loading.NEVER_SESSIONS and hits <= tool_loading.LEAVE_RATE * seen
        if (enters or stays) and 0 < len(name) <= 200:
            out.append(name)
    return sorted(out)[:MAX_NAMES]


# ------------------------------------------------------------------ one transcript

def _strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, (list, tuple)):
        for part in value:
            yield from _strings(part)
    elif isinstance(value, dict):
        for part in value.values():
            yield from _strings(part)


def read_session(path: Path) -> dict[str, Any]:
    """What one main transcript shows: what was offered, what was used, each request's usage,
    and the texts the model was given, each at the request that first carried it."""
    servers: set[str] = set()
    agents: set[str] = set()
    used_servers: set[str] = set()
    used_agents: set[str] = set()
    requests: list[dict[str, Any]] = []
    seen: dict[str, int] = {}
    shown: dict[int, list[str]] = {}
    back: dict[int, list[str]] = {}
    started = None
    with open(path, encoding="utf-8", errors="replace") as handle:
        for line in handle:
            if not any(mark in line for mark in _MARKS):
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict) or row.get("isSidechain"):
                continue
            if started is None:
                started = lever_savings._parse_iso_epoch(row.get("timestamp"))
            if row.get("type") == "api-request-shape":
                shape = row.get("shape") if isinstance(row.get("shape"), dict) else {}
                for tool in shape.get("tools") or ():
                    if isinstance(tool, dict) and not tool.get("defer_loading"):
                        used_servers.update(_MCP.findall(str(tool.get("name") or "")))
            elif row.get("type") == "attachment":
                item = row.get("attachment") if isinstance(row.get("attachment"), dict) else {}
                kind = item.get("type")
                if kind == "mcp_instructions_delta":
                    servers.update(server_key(str(name)) for name in item.get("addedNames") or ())
                elif kind == "agent_listing_delta":
                    agents.update(str(name) for name in item.get("addedTypes") or ())
                if kind in ("mcp_instructions_delta", "agent_listing_delta"):
                    shown.setdefault(len(requests), []).extend(_strings(row.get("rendered")))
                elif kind == "prompt_snapshot":
                    shown.setdefault(len(requests), []).extend(_strings(item.get("systemPrompt")))
                elif kind == "hook_additional_context":
                    back.setdefault(len(requests), []).extend(
                        text for text in _strings(item.get("content")) if HANDED_OVER in text)
            elif row.get("type") == "assistant":
                message = row.get("message") if isinstance(row.get("message"), dict) else {}
                usage = message.get("usage")
                if not isinstance(usage, dict) or message.get("model") == "<synthetic>":
                    continue
                key = str(message.get("id") or row.get("uuid") or len(requests))
                if key not in seen:
                    seen[key] = len(requests)
                    requests.append({})
                requests[seen[key]] = tool_loading.request_row(row, message, usage)
                for block in message.get("content") or ():
                    if not isinstance(block, dict) or block.get("type") != "tool_use":
                        continue
                    name = str(block.get("name") or "")
                    given = block.get("input") if isinstance(block.get("input"), dict) else {}
                    used_servers.update(_MCP.findall(str(given.get("query") or "") if name == "ToolSearch" else name))
                    if name in ("Agent", "Task"):
                        used_agents.add(str(given.get("subagent_type") or "general-purpose"))
    return {"started": started, "servers": servers, "agents": agents, "used_servers": used_servers,
            "used_agents": used_agents, "requests": requests, "shown": shown, "back": back}


def read_receipt(folder: Path, session_uuid: str) -> list[dict[str, Any]]:
    """The texts the hooks module says it shortened in this session: kind, name, chars, short, given."""
    if not tool_loading._SESSION.match(session_uuid or ""):
        return []
    try:
        data = json.loads((folder / RECEIPT_DIR / f"{session_uuid}.json").read_text(encoding="utf-8"))
        if data["v"] != 1 or data["session"] != session_uuid:
            return []
        given = set(data["given"])
        return [{"kind": x["kind"], "name": x["name"], "chars": int(x["chars"]), "short": str(x["short"]),
                 "given": f"{x['kind']}:{x['key']}" in given}
                for x in data["items"] if x["kind"] in ("server", "agent") and x["short"]]
    except (OSError, ValueError, KeyError, TypeError):
        return []


# ------------------------------------------------------------------ facts per session

def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS listing_trim_sessions ("
        "session_uuid TEXT PRIMARY KEY, started REAL NOT NULL, servers TEXT NOT NULL, used_servers TEXT NOT NULL, "
        "agents TEXT NOT NULL, used_agents TEXT NOT NULL, observed_at REAL NOT NULL)")


def remember(conn: sqlite3.Connection, session_uuid: str, facts: Mapping[str, Any], *, now: Optional[float] = None) -> None:
    """One row per session, replaced when it is read again after a resume. One that offered
    nothing or ran nothing says nothing: it is kept with no date, so it is read once."""
    ensure_schema(conn)
    speaks = facts["started"] is not None and facts["requests"] and (facts["servers"] or facts["agents"])
    lists = [json.dumps(sorted(x)) if speaks else "[]" for x in (
        facts["servers"], facts["used_servers"] & facts["servers"], facts["agents"], facts["used_agents"] & facts["agents"])]
    conn.execute("INSERT OR REPLACE INTO listing_trim_sessions VALUES (?, ?, ?, ?, ?, ?, ?)",
                 (session_uuid, float(facts["started"]) if speaks else 0.0, *lists, time.time() if now is None else now))


# ------------------------------------------------------------------ counting one session

def record_session(facade, conn: sqlite3.Connection, *, session_uuid: str, facts: Mapping[str, Any],
                   items: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Record what the shorter announcements saved, net of every text handed over."""
    none = {"inserted": 0, "tokens_saved": 0, "cost_saved_usd": 0.0, "reference_units": 0.0}
    handed = "\n".join(text for texts in facts["back"].values() for text in texts)
    # Handed over but not on record: what it cost is unknown, so it earns nothing.
    items = [x for x in items if not x["given"] or f"{x['name']} " in handed or f"{x['name']}." in handed]
    if not items or not facts["requests"]:
        return none
    tier_data = lever_savings._tier_data(facade)
    cuts: dict[tuple[str, str], float] = {}
    returned = credit = charge = units = 0.0
    counted = tokens = previous = 0
    kept: set[tuple[str, str]] = set()
    model, stamp = "unknown", None
    for index, request in enumerate(facts["requests"]):
        prompt = lever_savings._turn_prompt_tokens(request)
        if prompt < 0.6 * previous:
            cuts, returned = {}, 0.0  # a compaction: what is still in the prompt is recorded again
        previous = prompt
        texts = facts["shown"].get(index, ())
        for item in items:
            if any(item["short"] in text for text in texts):
                cuts[(item["kind"], item["name"])] = max(0, item["chars"] - len(item["short"])) / CUT_CHARS_PER_TOKEN
        new = sum(len(text) for text in facts["back"].get(index, ())) / BACK_CHARS_PER_TOKEN
        if not cuts and not returned and not new:
            continue
        card = lever_savings._card_for(facade, str(request.get("model") or ""), tier_data, prompt,
                                       as_of=lever_savings._utc_naive(request.get("timestamp")))
        if card is None or prompt <= 0:
            returned += new
            continue
        _written, w1, w5, _read = lever_savings._turn_cache_class(request)
        fresh = float(card["input"])
        r_read = float(card.get("cache_read") or fresh * lever_savings._MULT_READ)
        r_write = (float(card.get("cache_write_1h") or fresh * lever_savings._MULT_WRITE_1H) if w1 >= w5 else
                   float(card.get("cache_write") or fresh * lever_savings._MULT_WRITE_5M))
        gone = sum(cuts.values())
        cost = returned * r_read + new * r_write
        returned += new
        credit += gone * r_read
        charge += cost
        units += (gone * r_read - cost) / fresh
        tokens += int(gone - returned)
        counted += 1
        kept.update(cuts)
        model, stamp = str(request.get("model")), request.get("timestamp")
    if not kept:
        return none
    net = (credit - charge) / 1e6
    inserted = lever_savings._insert_event_idempotent(
        conn, timestamp=lever_savings._local_naive_iso(stamp), event_type=EVENT, tokens_saved=max(0, tokens),
        cost_saved_usd=net, session_id=session_uuid, session_uuid=session_uuid, model=model,
        idempotency_key=f"lever:listing_trim:{session_uuid}",
        detail={
            "tier": "measured", "lever": "listing_trim", "basis": "receipt_and_host_record",
            "servers": sorted(name for kind, name in kept if kind == "server"),
            "agents": sorted(name for kind, name in kept if kind == "agent"),
            "handed_over": sum(1 for x in items if x["given"]), "requests": counted,
            "credit_usd": round(credit / 1e6, 6), "handed_over_usd": round(charge / 1e6, 6),
            "reference_units": round(units, 4),
        })
    if not inserted:
        return none
    return {"inserted": inserted, "tokens_saved": max(0, tokens), "cost_saved_usd": round(net, 6),
            "reference_units": round(units, 4)}


def materialize(facade, conn: sqlite3.Connection, *, session_uuid: str, transcript: Path) -> dict[str, Any]:
    """The lever queue's per-session step, inside its transaction.

    A transcript this module cannot make sense of costs only this lever: its own
    writes are undone and the job goes on. Database errors rise, so the queue retries.
    """
    if facade.detect_runtime() != "claude":
        return {"inserted": 0}
    conn.execute("SAVEPOINT listing_trim")
    try:
        facts = read_session(transcript)
        remember(conn, session_uuid, facts)
        out = record_session(facade, conn, session_uuid=session_uuid, facts=facts,
                             items=read_receipt(Path(facade.QUALITY_CACHE_DIR), session_uuid))
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        conn.execute("ROLLBACK TO listing_trim")
        out = {"inserted": 0}
    conn.execute("RELEASE listing_trim")
    return out


# ------------------------------------------------------------------ the policy

def _read_policy(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data["v"] == 1 and math.isfinite(data["built_at"]) and all(isinstance(data[k], list) for k in ("servers", "known", "agents")):
            return data
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return {}


def backfill(facade, conn: sqlite3.Connection, *, deadline: float, now: float) -> None:
    """Read recent main transcripts nobody has read yet, newest first, until the deadline."""
    known = {row[0]: row[1] for row in conn.execute("SELECT session_uuid, observed_at FROM listing_trim_sessions")}
    if now - known.get(tool_loading._FULL_PASS, 0) < tool_loading.REFRESH_S:
        return
    nothing = {"started": None, "servers": set(), "agents": set(), "used_servers": set(), "used_agents": set(), "requests": []}
    for path in tool_loading.recent_transcripts(facade):
        if time.monotonic() >= deadline:
            return
        if path.stem in known:
            continue
        try:
            facts = read_session(path)
        except OSError:
            continue
        with conn:
            remember(conn, path.stem, facts, now=now)
    with conn:
        remember(conn, tool_loading._FULL_PASS, nothing, now=now)


def refresh_policy(facade, conn: sqlite3.Connection, *, deadline: Optional[float] = None,
                   now: Optional[float] = None) -> dict[str, Any]:
    """Bring the policy file in line with the last 30 days. Returns {"state", "servers", "agents"}."""
    if facade.detect_runtime() != "claude":
        return {"state": "ABSENT", "servers": [], "agents": []}
    now = time.time() if now is None else now
    folder = Path(facade.QUALITY_CACHE_DIR)
    path = folder / POLICY_FILE
    current = _read_policy(path)
    names: dict[str, list[str]] = {"servers": [], "known": [], "agents": []}
    if switched_off():
        if not current:
            return {"state": "ABSENT", "servers": [], "agents": []}
    else:
        ensure_schema(conn)
        conn.commit()
        if deadline is not None:
            backfill(facade, conn, deadline=deadline, now=now)
        with conn:
            conn.execute("DELETE FROM listing_trim_sessions WHERE observed_at < ?", (now - 3 * tool_loading.WINDOW_S,))
        rows = [[json.loads(x) for x in row] for row in conn.execute(
            "SELECT servers, used_servers, agents, used_agents FROM listing_trim_sessions WHERE started >= ? AND started <= ?",
            (now - tool_loading.WINDOW_S, now + 86400))]
        names["servers"] = decide(({"offered": r[0], "used": r[1]} for r in rows), current.get("servers") or ())
        names["agents"] = decide(({"offered": r[2], "used": r[3]} for r in rows), current.get("agents") or ())
        names["known"] = sorted({name for r in rows for name in r[0] if 0 < len(name) <= 200})[:MAX_NAMES]
    out = {"state": "FRESH", "servers": names["servers"], "agents": names["agents"]}
    if current and all(current[k] == names[k] for k in names) and 0 <= now - current["built_at"] < tool_loading.REFRESH_S:
        return out
    from .lever_materialize import _atomic_write_json
    _atomic_write_json(path, {
        "v": 1, "id": hashlib.sha256(json.dumps(names, sort_keys=True).encode("utf-8")).hexdigest()[:12],
        "built_at": int(now), **names})
    tool_loading._sweep_receipts(folder / RECEIPT_DIR, now)
    return out


def after_drain(facade, conn: sqlite3.Connection, *, deadline: Optional[float] = None) -> dict[str, Any]:
    """The drain's last step: never raises, never holds a transaction open."""
    try:
        return refresh_policy(facade, conn, deadline=deadline if deadline is not None else time.monotonic() + tool_loading.BACKFILL_S)
    except (OSError, ValueError, TypeError, AttributeError, sqlite3.Error):
        if conn.in_transaction:
            conn.rollback()
        return {"state": "ERROR", "servers": [], "agents": []}
