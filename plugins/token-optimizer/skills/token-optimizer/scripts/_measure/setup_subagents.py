"""The part of an agent-list trim that subagents and delegated runs carried.

The first-call step (setup_step) knows main sessions only. A subagent gets its agent list
after its first request, so the first call says nothing about it. Its own transcript does:
  * Nothing counts before the list is announced there, nor after a compaction until it is
    announced again. A subagent without a list counts nothing.
  * A trim counts only where the announced list does not name the trimmed agent, and nothing
    counts where the list holds only built-in agents while other sessions list own ones.
  * The first request after an announcement writes the list. What that request read lies in
    front of it, so a later one that read no further and wrote at least its size wrote it
    again. Every other request read it.
  * A request counts only if its bill (usage_request_claims) is stored under the session that
    started the subagent, once, and at the model that bill names. The session's own calls, which
    the first-call step counts, do not include it. The one exception is a subagent's first
    request, which can be the session's own, copied in: it never counts.
  * A request that another main session holds too counts nothing: that session's calls have it.

A delegated run is a whole session that another agent started with a prompt. The step leaves it
out like a subagent, and the same rules hold: its own transcript, its own bill. Its first
request is its own, so that one counts when the list stands before it.

Main sessions use the same reading for one thing, their writes (session_writes): by request id, so
no subagent's request is mixed in, and from a new position after each compaction.

Each transcript is read once and remembered as request figures and hashed names, no text.
"""
import json
import os
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

from . import setup_observation_cache, setup_step, setup_writes, structural_ledger as ledger
from .structural_dedupe import _hash63


def owners(path, f):
    """Hashes the bills of this subagent can be stored under: its session's and, once that is gone, its own."""
    path = Path(path)
    session = path.parent.parent
    above = (session.name, str(session) + ".jsonl") if _subagent(path) else ()
    return [f._stable_hash63(k) for k in (*above, path.stem, str(path))]


def _subagent(path):
    return Path(path).parent.name == "subagents"


def observe(path, f):
    """{"start", "delegated", "owners", "own", "names", "requests": [[request hash, epoch, model, prompt, cc, one hour, wrote]]} or None.
    wrote: 0 no, 1 yes, 2 yes if the first request wrote its first message."""
    start = last = size = None
    front = False  # the list stands before the first request: only the first-call reading can show it was written
    below, fresh, names, requests, own, copied = 0, False, set(), [], None, _subagent(path)
    with open(path, "rb") as stream:
        for raw in stream:
            if b"agent_listing_delta" not in raw and b'"usage"' not in raw and b"compact_boundary" not in raw:
                continue
            try:
                row = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(row, dict) or (row.get("isSidechain") and not copied):
                continue
            if row.get("type") == "system" and row.get("subtype") == "compact_boundary":
                size, front = None, False
                continue
            note = row.get("attachment")
            if isinstance(note, dict) and note.get("type") == "agent_listing_delta":
                added, lines = note.get("addedTypes"), note.get("addedLines")
                if isinstance(added, list) and added and isinstance(lines, list):
                    names.update(_hash63(name) for name in added)
                    said = setup_step.own_agents([note])
                    own = own if said is None else bool(own) or said
                    if note.get("isInitial") is not False:  # a later note of single agents leaves the list where it is
                        size, fresh, front = max(1, round(sum(len(str(line)) for line in lines) / 4)), True, start is None
                continue
            message = row.get("message")
            usage = message.get("usage") if isinstance(message, dict) else None
            model = message.get("model") if isinstance(message, dict) else None
            if row.get("type") != "assistant" or not isinstance(usage, dict) or not isinstance(model, str) or model[:1] == "<":
                continue
            base = f._request_base_key(f._usage_request_key(row, message))
            epoch = ledger.to_epoch(row.get("timestamp"))
            if base is None or epoch is None or base == last:
                continue
            first, last, start = start is None, base, epoch if start is None else start
            if size is None or (first and copied):
                continue
            split = usage.get("cache_creation") if isinstance(usage.get("cache_creation"), dict) else {}
            read, written, plain = (int(usage.get(k) or 0) for k in (
                "cache_read_input_tokens", "cache_creation_input_tokens", "input_tokens"))
            if fresh:
                below = read
            wrote, fresh = written >= size and (fresh or read <= below), False
            requests.append([f._stable_hash63(base), epoch, model, read + written + plain, written,
                             int(split.get("ephemeral_1h_input_tokens") or 0), int(wrote) * (2 if front else 1)])
    return {"start": start, "delegated": not copied, "owners": owners(path, f), "own": own, "names": sorted(names), "requests": requests} if requests else None


class Cache(setup_observation_cache.Cache):
    NAME = "setup-subagents-v1.json"
    keep_gone = True  # Claude Code deletes old transcripts; what they showed stays true

    def __init__(self, data_dir, f):
        self.f = f
        super().__init__(data_dir)

    def read(self, path):
        return observe(path, self.f)

    def gone(self, there):
        """What transcripts showed that are not in the list any more: Claude Code deleted them."""
        keys = {self.key(name) for name in there}
        return [e["observation"] for k, e in self.entries.items()
                if k not in keys and isinstance(e, dict) and self.valid(e.get("observation"))]

    @staticmethod
    def valid(seen):
        return seen is None or (isinstance(seen, dict) and isinstance(seen.get("names"), list) and isinstance(seen.get("owners"), list)
                                and isinstance(seen.get("start"), (int, float)) and isinstance(seen.get("requests"), list)
                                and all(isinstance(r, list) and len(r) == 7 for r in seen["requests"]))

    @staticmethod
    def stamp():
        return {"schema": 1, "code": [setup_observation_cache.code_hash(name) for name in (__file__, setup_step.__file__)]}


class Sessions(Cache):
    """The writes of main sessions."""
    NAME = "setup-sessions-v1.json"

    def read(self, path):
        one = observe(path, self.f)
        return one and {**one, "names": [], "requests": [r for r in one["requests"] if r[6]]}


def session_writes(conn, data_dir, observed, keys, since, card_at, f):
    """Set wrote["agents"] of each main session since then from its own transcript: (requests, 1-hour dollars per
    token, 5-minute dollars per token). observed: path -> session, keys: path -> hashes of its names. A session
    whose transcript is gone keeps what its bills alone show (setup_writes.of_session)."""
    cache, counted = Sessions(data_dir, f), set()
    for name, ks in keys.items():
        session = observed[name]
        if session["ts_epoch"] < since or session.get("absent") or not session["components"].get("agents"):
            continue
        one = cache.observe(name)
        if not one:
            continue
        shown, found = bool(setup_writes.reads({0: session})), []
        for request, _epoch, _model, prompt, written, one_hour, wrote in one["requests"]:
            if request in counted or (wrote == 2 and not shown):
                continue
            bill = conn.execute("SELECT model, day FROM usage_request_claims WHERE request_hash=? AND COALESCE(calls,1)>0 "
                                "AND owner_hash IN (%s)" % ",".join("?" * len(ks)), (request, *ks)).fetchone()
            card = card_at(bill[0], prompt, bill[1]) if bill and bill[0] else None
            if card is not None:
                counted.add(request)
                found.append(setup_writes.price(card, 1, written, one_hour))
        found = sorted(found, key=sum)[:int(session["api_calls"] or 0)]
        session["wrote"] = {k: v for k, v in session["wrote"].items() if k != "agents"}
        if found:
            session["wrote"]["agents"] = (len(found), sum(h for h, _ in found), sum(m for _, m in found))
    cache.save()


def _seen(conn, data_dir, since, f):
    """What the subagents of every session and the delegated runs showed, those written to since then and those now gone."""
    cache, out, there = Cache(data_dir, f), [], set()
    for path, run in conn.execute("SELECT DISTINCT jsonl_path, COALESCE(is_sidechain,0)=1 AND sidechain_reason='osrc_prompt' "
                                  "FROM session_log WHERE jsonl_path IS NOT NULL").fetchall():
        files = [path] if _subagent(path) else [*([path] if run else ()), *f._session_subagent_files(path)]
        for name in files:
            name = str(name)
            if name in there:
                continue
            there.add(name)
            try:
                if os.stat(name).st_mtime < since:
                    continue
            except OSError:
                pass
            out.append(cache.observe(name))
    out += cache.gone(there)
    cache.save()
    return [one for one in out if one]


def _bills(conn, seen, f):
    """request -> (owner, model) of the requests in seen that hold their bill, without those a main
    session other than their own holds as well."""
    asked = {}
    for one in seen:
        for r in one["requests"]:
            asked.setdefault(r[0], set()).update(one["owners"])
    mains = {f._stable_hash63(k) for row in conn.execute(
        "SELECT session_uuid, jsonl_path FROM session_log WHERE COALESCE(is_sidechain,0)=0") for k in row if k}
    bills, shared = {}, set()
    for request, owner, calls, model in conn.execute(
            "SELECT request_hash, owner_hash, COALESCE(calls,1), model FROM usage_request_claims") if asked else ():
        if request not in asked:
            continue
        if owner in mains and owner not in asked[request]:
            shared.add(request)
        elif calls > 0:
            bills[request] = (owner, model)
    return {r: b for r, b in bills.items() if r not in shared}


def carried(conn, data_dir, start, end, since, card, f, own=False):
    """One entry per subagent or delegated run with an agent list: (start epoch, hashed names, requests, writes,
    dollars per token read, written for an hour, written for five minutes, delegated), for the days start to end.
    since: epoch of the oldest trim, no transcript last written before it is opened.
    own: main sessions since then list agents of the user's own."""
    lo = datetime.strptime(start, "%Y-%m-%d").astimezone().timestamp()
    hi = (datetime.strptime(end, "%Y-%m-%d") + timedelta(days=1)).astimezone().timestamp()
    try:
        seen = _seen(conn, data_dir, since, f)
        if own or any(one["own"] for one in seen):
            seen = [one for one in seen if one["own"] is not False]
        bills = _bills(conn, seen, f)
    except (sqlite3.Error, OSError):
        return []
    out, cards, counted = [], {}, set()
    for one in seen:
        mine, calls, writes = set(one["owners"]), 0, 0
        read = hour = five = 0.0
        for request, epoch, _model, prompt, written, one_hour, wrote in one["requests"]:
            owner, model = bills.get(request, (None, None))
            if owner not in mine or request in counted or not lo <= epoch < hi:
                continue
            at = (model, prompt, datetime.fromtimestamp(epoch).strftime("%Y-%m-%d"))
            if at not in cards:
                cards[at] = card.on_day(*at) if model else None
            if cards[at] is None:
                continue
            counted.add(request)
            calls += 1
            writes += bool(wrote)
            if wrote:
                h, m = setup_writes.price(cards[at], 1, written, one_hour)
                hour, five = hour + h, five + m
            else:
                read += float(cards[at].get("cache_read") or 0) / 1e6
        if calls:
            out.append((one["start"], frozenset(one["names"]), calls, writes, read, hour, five, one["delegated"]))
    return out


def add(t, r, subagents):
    """Row r of a trim proven by a step, plus what subagents and delegated runs carried of it."""
    if t.get("component") != "agents" or not t.get("item"):
        return r
    name, closed = _hash63(t["item"]), ledger.to_epoch(t["closed_at"]) if t.get("closed_at") else None
    mine = [s for s in subagents if s[0] >= t["ts_epoch"] and (closed is None or s[0] < closed) and name not in s[1]]
    if not mine:
        return r
    per_call = t["step"]["drop"] * int(t["tokens"]) / t["step"]["size"]
    calls, writes = sum(s[2] for s in mine), sum(s[3] for s in mine)
    read, hour, five = (per_call * sum(s[i] for s in mine) for i in (4, 5, 6))
    runs = sum(s[2] for s in mine if s[7])
    return {**r, "requests": r["requests"] + calls, "subagent_requests": calls - runs, "delegated_requests": runs,
            "read_tokens": r["read_tokens"] + int(per_call * (calls - writes)),
            "write_tokens": r["write_tokens"] + int(per_call * writes), "usd": r["usd"] + read + hour + five,
            "read_usd": r["read_usd"] + read, "write_1h_usd": r["write_1h_usd"] + hour, "write_5m_usd": r["write_5m_usd"] + five}
