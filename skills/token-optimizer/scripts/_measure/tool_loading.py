"""Which built-in tools can wait behind ToolSearch, how names are listed, and what that saved.

Claude Code sends the full schema of every tool it keeps in front on every
request. Tools this person carried and hardly ever called can wait behind
ToolSearch instead: they stay listed by name and load on first use. This module
decides which ones from the person's own sessions, writes that decision for the
hooks module (desktop/token-optimizer-desktop/src/tool-loading.ts) and counts
the result. The same policy lets the module write each MCP server's name once in
the list of waiting tools: `mcp__mail__{read,send}`. It runs off the hook hot
path, inside the lever queue drain.

Per session:
  UNSEEN   -> no row in `tool_loading_sessions`
  OBSERVED -> one row: tools in front (wire size), tools moved, tools used

Per tool:
  FRONT -> MOVED  used in at most 5% of 20 or more sessions that carried it,
                  or in none of 10 or more
  MOVED -> FRONT  used in more than 10% of them, or under 10 such sessions left
                  in the window (the gap between 5% and 10% stops flapping: each
                  flap would rewrite this person's cached tool list)

Policy file (`tool-loading.json`, beside the quality cache; written after the first session):
  ABSENT   -> the hooks module does nothing
  FRESH    -> rewritten only when the tools change or it is a week old
  EXPIRED  -> the hooks module ignores it after 45 days

Saving, per session, recorded once under a stable key:
  NONE     -> no receipt, or no request seen without the moved schemas
  RECORDED -> one `tool_schema_deferral` row, positive or negative

Invariants:
  - A saving needs both halves: the hooks module's receipt that it moved the
    tool, and Claude Code's own record of the request without that schema.
  - A shorter name list is credited per list Claude Code recorded, never above
    the cut the receipt reports, and only until the next compaction.
  - Every doubt is charged to us: a request that found our tool list cold pays for
    writing all of it, and each tool loaded later pays its round trip and its place in every
    request until the next compaction. Moved
    schemas are credited at the cache-read price. The one exception for both: the
    request before had the same list on the same model, and this one wrote it again.
    Then the stock list had expired too: write price, and no charge.
  - A subagent is counted from its own transcript under its parent's receipt, and only for a
    tool its own waiting list names: many subagents never had the tool at all. It is no
    evidence for the policy, and a request copied from another transcript is not counted.
  - Tools the person put in front (MCP servers) are theirs and never moved.
  - TOKEN_OPTIMIZER_TOOL_LOADING=0 stops both; a policy that does nothing is written, so
    a session that starts without the variable stays on stock too.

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
from datetime import datetime
from typing import Any, Iterable, Mapping, Optional

from . import lever_savings, setup_writes

EVENT = lever_savings.EVENT_TOOL_LOADING
SWITCH = "TOKEN_OPTIMIZER_TOOL_LOADING"
POLICY_FILE = "tool-loading.json"
RECEIPT_DIR = "tool-loading-receipts"
# The same set stays in front in src/tool-loading.ts (KEEP); a test holds them equal.
KEEP = frozenset({"Bash", "Read", "Edit", "Write", "Skill", "ToolSearch", "ReadNotifications", "StructuredOutput"})

WINDOW_S = 30 * 86400
TRIAL_SESSIONS = 5
ENTER_RATE, ENTER_SESSIONS, NEVER_SESSIONS, LEAVE_RATE = 0.05, 20, 10, 0.10
REFRESH_S = 7 * 86400
RECEIPT_KEEP_S = 60 * 86400
BACKFILL_S = 2.0
# The row that says every recent transcript has been read once; new ones then arrive by the queue.
_FULL_PASS = "@full-pass"
MAX_TRANSCRIPT_BYTES = 200 * 1024 * 1024

# Fitted on requests that read exactly the tools and system prefix from cache
# (2.9 measured; 3.05 counts fewer tokens, so it understates the saving).
TOOL_CHARS_PER_TOKEN = 3.05
TEXT_CHARS_PER_TOKEN = 3.0
LIST_CHARS_PER_TOKEN = 2.4
ANNOUNCE_CHARS_PER_TOOL = 110
DETOUR_OUTPUT_TOKENS, DETOUR_INPUT_TOKENS = 120, 180

_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,199}$")
_SESSION = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_MCP_NAME = re.compile(r"^(mcp__[A-Za-z0-9_-]+?__)([A-Za-z0-9_-]+)$")  # as in tool-loading.ts
_MARKS = ('"api-request-shape"', '"assistant"', '"deferred_tools_delta"')


def switched_off(env: Optional[Mapping[str, str]] = None) -> bool:
    value = (os.environ if env is None else env).get(SWITCH, "")
    return value.strip().lower() in ("0", "false", "off", "no")


def movable(name: str) -> bool:
    return bool(_NAME.match(name)) and name not in KEEP and not name.startswith("mcp__")


def decide(sessions: Iterable[Mapping[str, Any]], current: Iterable[str] = ()) -> list[str]:
    """The tools to move, from `{"carried": names, "used": names}` per session. Pure."""
    carried: dict[str, int] = {}
    used: dict[str, int] = {}
    for session in sessions:
        calls = set(session["used"])
        for name in set(session["carried"]):
            carried[name] = carried.get(name, 0) + 1
            used[name] = used.get(name, 0) + (name in calls)
    held, out = set(current), []
    for name, seen in carried.items():
        if not movable(name):
            continue
        hits = used[name]
        enters = (seen >= ENTER_SESSIONS and hits <= ENTER_RATE * seen) or (seen >= NEVER_SESSIONS and hits == 0)
        stays = name in held and seen >= NEVER_SESSIONS and hits <= LEAVE_RATE * seen
        if enters or stays:
            out.append(name)
    return sorted(out)


# ------------------------------------------------------------------ one transcript

def text_tokens(text: str) -> float:
    return len(text) / TEXT_CHARS_PER_TOKEN


def _wire_chars(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def list_cut(lines: Iterable[Any], sent: Any = None) -> int:
    """Characters `mcp__s__{a,b}` takes off a list of `mcp__s__a`, `mcp__s__b` lines.

    `sent` is the text Claude Code recorded as sent, where it did: a server counts only if that
    text really names it once (another plugin may have put the long list back)."""
    text = None if sent is None else json.dumps(sent, ensure_ascii=False)
    servers: dict[str, int] = {}
    for line in lines:
        match = _MCP_NAME.match(str(line))
        if match:
            servers[match.group(1)] = servers.get(match.group(1), 0) + 1
    return sum((count - 1) * len(head) - 2 for head, count in servers.items()
               if count > 1 and (text is None or head + "{" in text))


def request_row(row: Mapping[str, Any], message: Mapping[str, Any], usage: Mapping[str, Any]) -> dict[str, Any]:
    """One request's usage, in the shape lever_savings prices."""
    split = usage.get("cache_creation") if isinstance(usage.get("cache_creation"), dict) else {}
    return {
        "timestamp": row.get("timestamp"), "model": message.get("model"),
        "input_tokens": usage.get("input_tokens"), "output_tokens": usage.get("output_tokens"),
        "cache_read": usage.get("cache_read_input_tokens"),
        "cache_creation": usage.get("cache_creation_input_tokens"),
        "cache_creation_1h": split.get("ephemeral_1h_input_tokens"),
        "cache_creation_5m": split.get("ephemeral_5m_input_tokens"),
    }


def read_session(path: Path, *, subagent: bool = False) -> dict[str, Any]:
    """What one transcript shows: each request with the tool list it was sent, and the tools called.

    `front` is the first list's schemas ({name: [wire chars, description chars]}). Requests
    keep a reference to the list in force, so a session resumed under another policy is
    counted per stretch. A subagent's own transcript marks its replies as a side chain.
    """
    front: dict[str, list[int]] = {}
    sent: Optional[dict[str, Any]] = None
    requests: list[dict[str, Any]] = []
    seen: dict[str, int] = {}
    used: dict[str, int] = {}
    loads: list[tuple[int, str]] = []
    cuts: dict[int, int] = {}
    waiting: set[str] = set()
    started = None
    with open(path, encoding="utf-8", errors="replace") as handle:
        for line in handle:
            if not any(mark in line for mark in _MARKS):
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict) or (row.get("isSidechain") and not subagent):
                continue
            if started is None:
                started = lever_savings._parse_iso_epoch(row.get("timestamp"))
            if row.get("type") == "api-request-shape":
                shape = row.get("shape") if isinstance(row.get("shape"), dict) else {}
                tools = [t for t in shape.get("tools") or () if isinstance(t, dict) and isinstance(t.get("name"), str)]
                eager = {t["name"]: [_wire_chars(t), len(str(t.get("description") or ""))]
                         for t in tools if not t.get("defer_loading")}
                # A side request (a title, a summary) carries few or no tools: not the session's list.
                if len(eager) <= 3 and not subagent:
                    continue
                system = [_wire_chars(part) for part in shape.get("system") or ()]
                sent = {"eager": eager, "shared_chars": sum(system[:2])}
                if not front:
                    front = eager
            elif row.get("type") == "attachment":
                item = row.get("attachment") if isinstance(row.get("attachment"), dict) else {}
                if item.get("type") == "deferred_tools_delta":
                    cut = list_cut(item.get("addedLines") or item.get("addedNames") or (), row.get("rendered"))
                    cuts[len(requests)] = cuts.get(len(requests), 0) + cut
                    waiting.update(str(name) for name in item.get("addedNames") or ())
            elif row.get("type") == "assistant":
                message = row.get("message") if isinstance(row.get("message"), dict) else {}
                usage = message.get("usage")
                if not isinstance(usage, dict) or message.get("model") == "<synthetic>":
                    continue
                key = str(message.get("id") or row.get("uuid") or len(requests))
                if key not in seen:
                    seen[key] = len(requests)
                    requests.append({})
                index = seen[key]
                requests[index] = dict(request_row(row, message, usage), sent=sent, request_id=row.get("requestId") or message.get("id"))
                for block in message.get("content") or ():
                    if not isinstance(block, dict) or block.get("type") != "tool_use":
                        continue
                    name = str(block.get("name") or "")
                    used[name] = used.get(name, 0) + 1
                    if name == "ToolSearch":
                        query = (block.get("input") or {}).get("query") if isinstance(block.get("input"), dict) else ""
                        loads.append((index, str(query or "")))
                    elif name:
                        loads.append((index, name))
    return {"started": started, "front": front, "used": used, "requests": requests, "loads": loads, "cuts": cuts,
            "waiting": waiting, "subagent": subagent}


def read_receipt(folder: Path, session_uuid: str) -> tuple[dict[str, int], int]:
    """What the hooks module says it did in this session: ({tool: description chars}, longest list cut)."""
    if not _SESSION.match(session_uuid or ""):
        return {}, 0
    try:
        data = json.loads((folder / RECEIPT_DIR / f"{session_uuid}.json").read_text(encoding="utf-8"))
        if data["v"] != 1 or data["session"] != session_uuid:
            return {}, 0
        return ({t["name"]: int(t["description_chars"]) for t in data["tools"] if movable(t["name"])},
                max(0, int(data.get("list_cut_chars") or 0)))
    except (OSError, ValueError, KeyError, TypeError):
        return {}, 0


# ------------------------------------------------------------------ facts per session

def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS tool_loading_sessions ("
        "session_uuid TEXT PRIMARY KEY, started REAL NOT NULL, carried TEXT NOT NULL, "
        "used TEXT NOT NULL, observed_at REAL NOT NULL)")


def remember(conn: sqlite3.Connection, session_uuid: str, facts: Mapping[str, Any],
             moved: Mapping[str, int], *, now: Optional[float] = None) -> bool:
    """One row per session, replaced when the session is read again after a resume."""
    if not facts["front"] or facts["started"] is None:
        return False
    ensure_schema(conn)
    carried: dict[str, Any] = {name: size for name, size in facts["front"].items() if movable(name)}
    for name in moved:
        carried.setdefault(name, None)
    conn.execute(
        "INSERT INTO tool_loading_sessions VALUES (?, ?, ?, ?, ?) ON CONFLICT(session_uuid) DO UPDATE SET "
        "started=excluded.started, carried=excluded.carried, used=excluded.used, observed_at=excluded.observed_at",
        (session_uuid, float(facts["started"]), json.dumps(carried, sort_keys=True),
         json.dumps(sorted(n for n in facts["used"] if n in carried)), time.time() if now is None else now))
    return True


def _known_sizes(conn: sqlite3.Connection, names: Iterable[str]) -> dict[str, list[int]]:
    """The last wire size this person's own sessions recorded for each tool while it was in front."""
    wanted, out = set(names), {}
    for (raw,) in conn.execute("SELECT carried FROM tool_loading_sessions ORDER BY started DESC"):
        for name, size in json.loads(raw).items():
            if name in wanted and size:
                out[name] = size
                wanted.discard(name)
        if not wanted:
            break
    return out


# ------------------------------------------------------------------ counting one session

def record_session(facade, conn: sqlite3.Connection, *, session_uuid: str, facts: Mapping[str, Any],
                   moved: Mapping[str, int], cut: int = 0, first: tuple[int, int] = (0, 0)) -> dict[str, Any]:
    """Record what moved schemas and shorter lists saved, net of everything moving cost.

    first: setup_writes.front of the transcript. Text a request is shown to have written counts at
    its write price, saved and charged alike."""
    none = {"inserted": 0, "tokens_saved": 0, "cost_saved_usd": 0.0, "reference_units": 0.0}
    if not (moved or cut) or not facts["requests"]:
        return none
    known = _known_sizes(conn, moved) if moved else {}
    size = {}
    for name, description in moved.items():
        # Wire size last seen, corrected for a description that changed since; never seen: the description alone.
        chars = known[name][0] + description - known[name][1] if name in known else description
        size[name] = max(0, chars) / TOOL_CHARS_PER_TOKEN
    tier_data = lever_savings._tier_data(facade)
    credit = cold = announce = detour = units = grouped = shorter = first_writes = 0.0
    lists: list[tuple[int, float, float]] = []
    later: list[tuple[int, float, float]] = []
    held: tuple[Any, Any] = (None, None)
    counted = cold_requests = tokens = previous = 0
    loaded: set[str] = set()
    announced = False
    model, stamp, tools_seen = "unknown", None, set()
    calls: dict[int, list[str]] = {}
    for index, text in facts["loads"]:
        calls.setdefault(index, []).append(text)
    prompts = [lever_savings._turn_prompt_tokens(request) for request in facts["requests"]]
    ends = [i for i in range(1, len(prompts)) if prompts[i] < 0.6 * prompts[i - 1]] + [len(prompts)]
    in_prompt: set[str] = set()
    for index, request in enumerate(facts["requests"]):
        sent = request.get("sent")
        gone = [n for n in moved if sent is not None and n not in sent["eager"]]
        prompt = prompts[index]
        before, compacted, previous = previous, prompt < 0.6 * previous, prompt
        if compacted:
            shorter, lists = 0.0, []  # the list is sent again, and recorded again
            later, in_prompt = [], set()  # a loaded tool waits again: to use it, it has to be loaded again
        new = min(cut, facts["cuts"].get(index, 0)) / LIST_CHARS_PER_TOKEN
        shorter += new
        if new:
            lists.append((setup_writes.stands(new, index, before, first, compacted), new, new))
        now, held = held, (str(request.get("model") or ""), sorted(sent["eager"]) if sent is not None else None)
        same = index > 0 and held[1] is not None and now == held
        if not gone and not shorter:
            continue
        card = lever_savings._card_for(facade, str(request.get("model") or ""), tier_data, prompt,
                                       as_of=lever_savings._utc_naive(request.get("timestamp")))
        if card is None or prompt <= 0:
            continue
        written, w1, w5, read = lever_savings._turn_cache_class(request)
        fresh = float(card["input"])
        r_read = float(card.get("cache_read") or fresh * lever_savings._MULT_READ)
        r_write = (float(card.get("cache_write_1h") or fresh * lever_savings._MULT_WRITE_1H) if w1 >= w5 else
                   float(card.get("cache_write") or fresh * lever_savings._MULT_WRITE_5M))
        absent = sum(size[n] for n in gone)
        names = len(gone) * ANNOUNCE_CHARS_PER_TOOL / LIST_CHARS_PER_TOKEN
        prefix = 0.0 if not gone else (
            sum(s[0] for s in sent["eager"].values()) / TOOL_CHARS_PER_TOKEN + sent["shared_chars"] / TEXT_CHARS_PER_TOKEN)
        # The request before had the same list and model, and this one found the list expired and wrote it:
        # the whole list would have expired and been written the same way.
        expired = bool(gone) and same and read < prefix <= written
        dearer = r_write - r_read
        in_front = absent * dearer if expired else 0.0
        in_list = setup_writes.rewritten(lists, read, written) * dearer
        usd = (absent + shorter) * r_read + in_front + in_list
        credit += absent * r_read + in_front
        grouped += shorter * r_read + in_list
        first_writes += in_front + in_list
        cost = names * r_read
        if not announced or (written and read < prefix) or (
                names and setup_writes.wrote((setup_writes.stands(names, 0, 0, first), names), read, written)):
            cost += names * dearer
        announce += cost
        again = setup_writes.rewritten(later, read, written) * dearer
        detour += again
        cost += again
        if read < prefix and not expired:
            # Everyone's stock tool list might have been warm; ours was not. Pay for writing it.
            cold += prefix * (r_write - r_read)
            cost += prefix * (r_write - r_read)
            cold_requests += 1
        for text in calls.get(index, ()):
            hit = [n for n in gone if n not in in_prompt and (text == n or re.search(r"(?<![\w-])" + re.escape(n) + r"(?![\w-])", text))]
            for name in hit:
                loaded.add(name)
                in_prompt.add(name)
                later.append((prompt, size[name], size[name]))
                trip = (prompt * r_read + DETOUR_INPUT_TOKENS * r_write
                        + DETOUR_OUTPUT_TOKENS * float(card.get("output") or 5 * fresh))
                carry = size[name] * (r_write + r_read * (next(end for end in ends if end > index) - index - 1))
                detour += trip + carry
                cost += trip + carry
        announced = announced or bool(gone)
        units += (usd - cost) / fresh
        tokens += int(absent + shorter - names)
        counted += 1
        tools_seen.update(gone)
        model, stamp = str(request.get("model")), request.get("timestamp")
    if not counted:
        return none
    net = (credit + grouped - announce - cold - detour) / 1e6
    inserted = lever_savings._insert_event_idempotent(
        conn, timestamp=lever_savings._local_naive_iso(stamp), event_type=EVENT, tokens_saved=max(0, tokens),
        cost_saved_usd=net, session_id=session_uuid, session_uuid=session_uuid, model=model,
        idempotency_key=f"lever:tool_loading:{session_uuid}",
        detail={
            "tier": "measured", "lever": "tool_loading", "basis": "receipt_and_wire_record",
            "subagent": bool(facts.get("subagent")),
            "tools": sorted(tools_seen), "tools_loaded_later": sorted(loaded), "requests": counted,
            "cold_requests": cold_requests, "tokens_per_request": int(sum(size[n] for n in tools_seen)),
            "credit_usd": round(credit / 1e6, 6), "written_usd": round(first_writes / 1e6, 6), "shorter_list_usd": round(grouped / 1e6, 6),
            "announce_usd": round(announce / 1e6, 6),
            "cold_usd": round(cold / 1e6, 6), "detour_usd": round(detour / 1e6, 6),
            "reference_units": round(units, 4),
        })
    if not inserted:
        return none
    return {"inserted": inserted, "tokens_saved": max(0, tokens), "cost_saved_usd": round(net, 6),
            "reference_units": round(units, 4)}


def _drop_copied(facts: Mapping[str, Any], own_requests: Optional[Iterable[str]]) -> None:
    """A fork starts with a copy of its parent's requests: those are the parent's to count."""
    if own_requests is None:
        return
    mine = set(own_requests)
    for index, request in enumerate(facts["requests"]):
        if request.get("request_id") and request["request_id"] not in mine:
            request["sent"] = None
            facts["cuts"].pop(index, None)


def materialize(facade, conn: sqlite3.Connection, *, session_uuid: str, transcript: Path,
                own_requests: Optional[Iterable[str]] = None) -> dict[str, Any]:
    """The lever queue's per-session step, inside its transaction.

    A transcript this module cannot make sense of costs only this lever: its own
    writes are undone and the job goes on. Database errors rise, so the queue retries.
    """
    if facade.detect_runtime() != "claude":
        return {"inserted": 0}
    conn.execute("SAVEPOINT tool_loading")
    try:
        facts = read_session(transcript)
        moved, cut = read_receipt(Path(facade.QUALITY_CACHE_DIR), session_uuid)
        remember(conn, session_uuid, facts, moved)
        _drop_copied(facts, own_requests)
        first = setup_writes.front(transcript, text_tokens) if moved or cut else (0, 0)
        out = record_session(facade, conn, session_uuid=session_uuid, facts=facts, moved=moved, cut=cut, first=first)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        conn.execute("ROLLBACK TO tool_loading")
        out = {"inserted": 0}
    conn.execute("RELEASE tool_loading")
    return out


def materialize_subagent(facade, conn: sqlite3.Connection, *, parent_uuid: str, session_uuid: str,
                         transcript: Path, own_requests: Iterable[str]) -> dict[str, Any]:
    """One subagent of a session, under the receipt its parent's process wrote.

    Nothing is remembered for the policy, which speaks for main sessions.
    """
    none = {"inserted": 0}
    if facade.detect_runtime() != "claude":
        return none
    moved, _ = read_receipt(Path(facade.QUALITY_CACHE_DIR), parent_uuid)
    if not moved:
        return none
    conn.execute("SAVEPOINT tool_loading_subagent")
    try:
        ensure_schema(conn)
        facts = read_session(transcript, subagent=True)
        moved = {name: chars for name, chars in moved.items() if name in facts["waiting"]}
        _drop_copied(facts, own_requests)
        out = record_session(facade, conn, session_uuid=session_uuid, facts=facts, moved=moved)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        conn.execute("ROLLBACK TO tool_loading_subagent")
        out = none
    conn.execute("RELEASE tool_loading_subagent")
    return out


# ------------------------------------------------------------------ the policy

def _read_policy(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data["v"] == 1 and isinstance(data["tools"], list) and math.isfinite(data["built_at"]):
            return data
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return {}


def recent_transcripts(facade) -> Iterable[Path]:
    """Main transcripts of the window, newest first, without links and oversized files."""
    # The scan leaves a "was it complete" flag that other readers check after their own scan.
    flag = getattr(facade, "_last_jsonl_scan_incomplete", False)
    files = list(facade._find_all_jsonl_files(WINDOW_S // 86400))
    facade._last_jsonl_scan_incomplete = flag
    for name, _mtime, _project in files:
        path = Path(name)
        try:
            if path.parent.name != "subagents" and not path.is_symlink() and path.stat().st_size <= MAX_TRANSCRIPT_BYTES:
                yield path
        except OSError:
            continue


def backfill(facade, conn: sqlite3.Connection, *, deadline: float, now: float) -> int:
    """Read recent main transcripts nobody has read yet, newest first, until the deadline."""
    known = {row[0]: row[1] for row in conn.execute("SELECT session_uuid, observed_at FROM tool_loading_sessions")}
    count = 0
    if now - known.get(_FULL_PASS, 0) < REFRESH_S:
        return count
    for path in recent_transcripts(facade):
        if time.monotonic() >= deadline:
            return count
        if path.stem in known:
            continue
        try:
            facts = read_session(path)
        except OSError:
            continue
        with conn:
            if not remember(conn, path.stem, facts, read_receipt(Path(facade.QUALITY_CACHE_DIR), path.stem)[0], now=now):
                # Too old or too short to say anything: remembered as such, so it is read once.
                conn.execute("INSERT OR IGNORE INTO tool_loading_sessions VALUES (?, 0, '{}', '[]', ?)", (path.stem, now))
        count += 1
    with conn:
        conn.execute("INSERT OR REPLACE INTO tool_loading_sessions VALUES (?, 0, '{}', '[]', ?)", (_FULL_PASS, now))
    return count


def losing(conn: sqlite3.Connection, event: str, now: float) -> bool:
    """Pause when this lever's recent booked sessions cost money in total."""
    since = datetime.fromtimestamp(now - WINDOW_S).isoformat()
    count, net = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(cost_saved_usd), 0) FROM savings_events "
        "WHERE event_type = ? AND timestamp >= ?", (event, since)).fetchone()
    return count >= TRIAL_SESSIONS and net < 0


def refresh_policy(facade, conn: sqlite3.Connection, *, deadline: Optional[float] = None,
                   now: Optional[float] = None) -> dict[str, Any]:
    """Bring the policy file in line with the last 30 days. Returns {"state", "tools"}."""
    if facade.detect_runtime() != "claude":
        return {"state": "ABSENT", "tools": []}
    now = time.time() if now is None else now
    folder = Path(facade.QUALITY_CACHE_DIR)
    path = folder / POLICY_FILE
    current = _read_policy(path)
    group = not switched_off()
    off = False
    if not group:
        tools: list[str] = []
        if not current:
            return {"state": "ABSENT", "tools": []}
    else:
        ensure_schema(conn)
        conn.commit()
        if deadline is not None:
            backfill(facade, conn, deadline=deadline, now=now)
        with conn:
            conn.execute("DELETE FROM tool_loading_sessions WHERE observed_at < ?", (now - 3 * WINDOW_S,))
        rows = conn.execute("SELECT carried, used FROM tool_loading_sessions WHERE started >= ? AND started <= ?",
                            (now - WINDOW_S, now + 86400)).fetchall()
        off = losing(conn, EVENT, now)
        tools = [] if off else decide(
            ({"carried": json.loads(c), "used": json.loads(u)} for c, u in rows), current.get("tools") or ())
    out = {"state": "LOSING" if off else "FRESH", "tools": tools}
    if current and current["tools"] == tools and current.get("group") is group and 0 <= now - current["built_at"] < REFRESH_S:
        return out
    from .lever_materialize import _atomic_write_json
    _atomic_write_json(path, {
        "v": 1, "id": hashlib.sha256("\n".join([*tools, str(group)]).encode("utf-8")).hexdigest()[:12],
        "built_at": int(now), "tools": tools, "group": group})
    _sweep_receipts(folder / RECEIPT_DIR, now)
    return out


def _sweep_receipts(folder: Path, now: float) -> None:
    """Receipts outlive their session's counting by far; old ones go."""
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                if (entry.name.endswith(".json") and entry.is_file(follow_symlinks=False)
                        and now - entry.stat(follow_symlinks=False).st_mtime > RECEIPT_KEEP_S):
                    os.unlink(entry.path)
    except OSError:
        pass


def after_drain(facade, conn: sqlite3.Connection, *, deadline: Optional[float] = None) -> dict[str, Any]:
    """The drain's last step: never raises, never holds a transaction open."""
    try:
        return refresh_policy(facade, conn, deadline=deadline if deadline is not None else time.monotonic() + BACKFILL_S)
    except (OSError, ValueError, TypeError, AttributeError, sqlite3.Error):
        if conn.in_transaction:
            conn.rollback()
        return {"state": "ERROR", "tools": []}
