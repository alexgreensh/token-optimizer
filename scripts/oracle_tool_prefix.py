#!/usr/bin/env python3
"""Price the tool prefix of real sessions and replay the tool-loading levers.

Read-only, offline, aggregates only: tool names of built-in tools are printed,
MCP servers are printed as ordinals, and no transcript text ever leaves a run.

What makes this exact rather than estimated: Claude Code records the tool list
it sent (`prompt_snapshot` attachments and `api-request-shape` rows), and every
reply records how many prompt tokens were read from cache and how many were
written. A block at the front of the prompt was therefore either read (0.1) or
written (1.25 or 2) on each request, and the usage row says which.

Levers replayed, each against the same bill:
  defer    eager built-in tools wait behind ToolSearch: `oracle` knows the session's future,
           `shipped` runs the product's own rule on the 30 days before each session
  group    deferred MCP names are listed once per server
  instr    a server's instructions arrive when its first tool is loaded
  agents   agent types not used lately are listed by their first sentence

Usage: oracle_tool_prefix.py CORPUS [--history DIR ...] [--read-price 0.05]
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "skills", "token-optimizer", "scripts"))
from _measure import tool_loading  # noqa: E402  (the shipped rule itself, not a copy)

READ, W5M, W1H, OUT = 0.1, 1.25, 2.0, 5.0
# Fitted on first requests that read exactly the tools + system prefix from cache.
TOOL_CHARS_PER_TOKEN = 3.05
TEXT_CHARS_PER_TOKEN = 3.0
# Name lists and short prose tokenize worse; fitted on exact prompt growth (2.2 to 2.5).
LIST_CHARS_PER_TOKEN = 2.4
WINDOW_DAYS = 30
MIN_SESSIONS = 5
# One extra round trip to load a tool: the call, its result, and the reply framing.
DETOUR_OUTPUT_TOKENS = 120
DETOUR_INPUT_TOKENS = 180
ANNOUNCE_CHARS_PER_TOOL = 110
INSTR_STUB_CHARS = 160
ALWAYS_EAGER = frozenset(("Bash", "Read", "Edit", "Write", "Skill", "ToolSearch"))
ATTACHMENTS = ("deferred_tools_delta", "mcp_instructions_delta", "agent_listing_delta")


def _chars(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


def _when(value):
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def server_of(name):
    parts = name.split("__")
    return parts[1] if len(parts) >= 3 and parts[0] == "mcp" else None


def norm(name):
    return "".join(ch.lower() for ch in str(name) if ch.isalnum())


def group_names(lines):
    """`mcp__s__a`, `mcp__s__b` -> `mcp__s__{a,b}`; every other line unchanged, order kept."""
    out, slot = [], {}
    for line in lines:
        server = server_of(line)
        if server is None or any(ch in line for ch in " ,{}:\n"):
            out.append(line)
            continue
        head = "mcp__%s__" % server
        if head not in slot:
            slot[head] = len(out)
            out.append([head, []])
        out[slot[head]][1].append(line[len(head):])
    return [x if isinstance(x, str) else
            (x[0] + x[1][0] if len(x[1]) == 1 else "%s{%s}" % (x[0], ",".join(x[1]))) for x in out]


def expand_names(lines):
    """Exact inverse of group_names, the proof that grouping loses nothing."""
    out = []
    for line in lines:
        if line.startswith("mcp__") and line.endswith("}") and "__{" in line:
            head, _, rest = line.partition("{")
            out.extend(head + part for part in rest[:-1].split(","))
        else:
            out.append(line)
    return out


def first_sentence(text, limit=200):
    head = text.split("\n", 1)[0]
    cut = head.find(". ")
    head = head if cut < 0 else head[:cut + 1]
    return head if len(head) <= limit else head[:limit - 1] + "…"


class Session(object):
    __slots__ = ("start", "requests", "eager", "system", "uses", "loads", "events", "agents", "path")

    def __init__(self, path):
        self.path = path
        self.start = None
        self.requests = []   # dicts: cr, w, wr, fresh, out, total
        self.eager = {}      # tool name -> wire chars, as first sent
        self.system = (0, 0)  # shared part chars, own part chars
        self.uses = {}       # tool name -> [request index of each call]
        self.loads = set()
        self.events = []     # (request index, kind, payload)
        self.agents = {}         # agent type -> request index of its first run


def parse(path, wire):
    session, seen, shape_done, snap = Session(path), {}, False, None
    with open(path, errors="replace") as handle:
        for line in handle:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict) or row.get("isSidechain"):
                continue
            kind = row.get("type")
            if session.start is None and row.get("timestamp"):
                session.start = _when(row["timestamp"])
            if kind == "api-request-shape" and not shape_done:
                shape = row.get("shape") or {}
                tools = [t for t in shape.get("tools") or [] if not t.get("defer_loading")]
                if len(tools) > 3:
                    shape_done = True
                    session.eager = {t["name"]: _chars(t) for t in tools}
                    parts = [_chars(p) for p in shape.get("system") or []]
                    if parts:
                        session.system = (sum(parts[:2]), sum(parts[2:]))
                    for tool in tools:
                        wire[(tool["name"], len(tool.get("description") or ""))] = _chars(tool)
            elif kind == "attachment":
                item = row.get("attachment") or {}
                name = item.get("type")
                if name == "prompt_snapshot" and item.get("tools") and snap is None:
                    snap = item
                elif name in ATTACHMENTS:
                    session.events.append((len(session.requests), name, item))
            elif kind == "assistant":
                message = row.get("message") or {}
                usage, mid = message.get("usage"), message.get("id")
                if not isinstance(usage, dict) or message.get("model") == "<synthetic>":
                    continue
                if mid not in seen:
                    seen[mid] = len(session.requests)
                    session.requests.append({})
                index = seen[mid]
                detail = usage.get("cache_creation") or {}
                w1 = detail.get("ephemeral_1h_input_tokens")
                w5 = detail.get("ephemeral_5m_input_tokens")
                write = usage.get("cache_creation_input_tokens") or 0
                if w1 is None and w5 is None:
                    w1, w5 = 0, write
                w1, w5 = w1 or 0, w5 or 0
                read = usage.get("cache_read_input_tokens") or 0
                fresh = usage.get("input_tokens") or 0
                session.requests[index] = {
                    "cr": read, "w": w1 + w5, "fresh": fresh, "out": usage.get("output_tokens") or 0,
                    "units": READ * read + W1H * w1 + W5M * w5 + fresh + OUT * (usage.get("output_tokens") or 0),
                    "wr": W5M if w5 > w1 else W1H, "total": read + w1 + w5 + fresh}
                for block in message.get("content") or []:
                    if not isinstance(block, dict) or block.get("type") != "tool_use":
                        continue
                    tool, args = block.get("name") or "", block.get("input") or {}
                    session.uses.setdefault(tool, []).append(index)
                    if tool in ("Agent", "Task"):
                        session.agents.setdefault(str(args.get("subagent_type") or "general-purpose"), index)
                    if tool == "ToolSearch":
                        query = str(args.get("query") or "")
                        if query.startswith("select:"):
                            session.loads.update(x.strip() for x in query[7:].split(","))
    if not shape_done and snap is not None:
        session.eager = {t["name"]: (t.get("description") or "", t.get("schema")) for t in snap["tools"]}
        session.system = (_chars(snap.get("systemPrompt") or []), 0)
    return session if session.requests else None


def settle_wire(sessions, wire):
    """Snapshot-only sessions get the wire size seen for the same tool, else a scaled one."""
    ratio = collections.defaultdict(list)
    for (name, desc), size in wire.items():
        ratio[name].append((desc, size))
    for session in sessions:
        for name, value in list(session.eager.items()):
            if not isinstance(value, tuple):
                continue
            desc = len(value[0])
            exact = wire.get((name, desc))
            if exact is None and ratio.get(name):
                near = min(ratio[name], key=lambda x: abs(x[0] - desc))
                exact = near[1] - near[0] + desc
            session.eager[name] = exact or desc + int(0.4 * _chars(value[1]))


def load(folder, wire):
    out = []
    for name in sorted(os.listdir(folder)):
        if name.endswith(".jsonl"):
            session = parse(os.path.join(folder, name), wire)
            if session:
                out.append(session)
    return out


class History(object):
    """Only sessions that started before this one, at most WINDOW_DAYS back."""

    def __init__(self, sessions):
        self.rows = sorted((s for s in sessions if s.start), key=lambda s: s.start)

    def before(self, session):
        low = (session.start or 0) - WINDOW_DAYS * 86400
        return [s for s in self.rows if low <= s.start < (session.start or 0)]


def block_units(requests, start, end, position, tokens):
    """Read or write price of a block sitting `position` tokens into the prompt."""
    units = 0.0
    for request in requests[start:end]:
        units += tokens * (READ if request["cr"] > position else request["wr"])
    return units


def epoch_end(requests, start):
    """First request after `start` whose prompt collapsed: a compaction or a clear."""
    for index in range(max(1, start + 1), len(requests)):
        if requests[index]["total"] < 0.6 * requests[index - 1]["total"]:
            return index
    return len(requests)


def attach_position(requests, index):
    """Where text attached before request `index` sits. After a compaction the prompt
    restarts, so the length before it says nothing about the position now."""
    now = requests[index]["total"]
    if index and now >= 0.6 * requests[index - 1]["total"]:
        return min(now, requests[index - 1]["total"])
    return 0.6 * now


def shipped_policies(history):
    """What the product would have moved at the start of each session, in time order.
    A tool already moved keeps counting as carried, and gets the wider band, as in the product."""
    out, held = {}, []
    for session in history.rows:
        past = [{"carried": list(h.eager), "used": list(h.uses)} for h in history.before(session) if h.eager]
        held = tool_loading.decide(past, held)
        out[id(session)] = held
    return out


def replay_defer(session, moved, causal=True):
    """Net units saved by moving these tools behind ToolSearch for the whole session."""
    result = {"gross": 0.0, "detour": 0.0, "shared": 0.0, "announce": 0.0, "tools": {}, "missed": 0}
    requests = session.requests
    moved = [name for name in session.eager if name in moved]
    if not moved:
        return result
    all_tokens = sum(session.eager.values()) / TOOL_CHARS_PER_TOKEN
    shared = all_tokens + session.system[0] / TEXT_CHARS_PER_TOKEN
    own = session.system[1] / TEXT_CHARS_PER_TOKEN
    for name in moved:
        tokens = session.eager[name] / TOOL_CHARS_PER_TOKEN
        gross = block_units(requests, 0, len(requests), 0, tokens)
        result["gross"] += gross
        result["tools"][name] = [gross, len(session.uses.get(name, ()))]
        if name in session.uses:
            result["missed"] += 1
            first = session.uses[name][0]
            request = requests[first]
            cost = (READ * request["total"] + request["wr"] * DETOUR_INPUT_TOKENS + OUT * DETOUR_OUTPUT_TOKENS
                    + tokens * request["wr"] + READ * tokens * max(0, len(requests) - first - 1))
            result["detour"] += cost
            result["tools"][name][0] -= cost
    gone = sum(session.eager[n] for n in moved) / TOOL_CHARS_PER_TOKEN
    if causal:
        # The stock tool list is shared by every Claude Code user. A changed one is
        # only warm from this person's own sessions, so where the request read the
        # shared part but not this account's own part, ours has to be written.
        for request in requests:
            if 0 < request["cr"] < shared + 0.5 * own:
                result["shared"] += (request["wr"] - READ) * max(0.0, shared - gone)
    tokens = len(moved) * ANNOUNCE_CHARS_PER_TOOL / LIST_CHARS_PER_TOKEN
    start = 0
    while start < len(requests):
        end = epoch_end(requests, start)
        result["announce"] += block_units(requests, start, end, shared + own, tokens)
        start = end
    return result


def replay_attachments(session, history):
    """Units carried and removable for the three announcement attachments."""
    out = {k: [0.0, 0.0] for k in ATTACHMENTS}
    used_servers = {norm(server_of(n)) for h in history for n in h.uses if server_of(n)}
    used_agents = {a for h in history for a in h.agents}
    observed = len(history) >= MIN_SESSIONS
    requests = session.requests
    for index, kind, item in session.events:
        if index >= len(requests):
            continue
        end = epoch_end(requests, index)
        position = attach_position(requests, index)
        price = block_units(requests, index, end, position, 1.0) / LIST_CHARS_PER_TOKEN
        if kind == "deferred_tools_delta":
            lines = [str(x) for x in item.get("addedLines") or []]
            size = len("\n".join(lines))
            saved = size - len("\n".join(group_names(lines)))
            back = 0.0
        elif kind == "mcp_instructions_delta":
            size, saved, back = 0, 0, 0.0
            for name, block in zip(item.get("addedNames") or [], item.get("addedBlocks") or []):
                size += len(block)
                if not observed or norm(name) in used_servers or len(block) <= 2 * INSTR_STUB_CHARS:
                    continue
                saved += len(block) - INSTR_STUB_CHARS
                calls = [i for n, idx in session.uses.items() if norm(server_of(n) or "") == norm(name) for i in idx]
                if calls:
                    first = max(index, min(calls))
                    back += block_units(requests, first, epoch_end(requests, first), requests[first]["total"],
                                        1.0) / LIST_CHARS_PER_TOKEN * len(block)
        else:
            lines = [str(x) for x in item.get("addedLines") or []]
            size, saved, back = len("\n".join(lines)), 0, 0.0
            for line in lines:
                name = line.lstrip("- ").split(":", 1)[0]
                if observed and name not in used_agents and name not in session.agents:
                    saved += max(0, len(line) - len(first_sentence(line)))
        out[kind][0] += size * price
        out[kind][1] += saved * price - back
    return out


def run(folder, history_folders=(), read=0.1):
    global READ
    READ = read
    wire = {}
    sessions = load(folder, wire)
    past = list(sessions)
    for extra in history_folders:
        past += load(extra, wire)
    settle_wire(past, wire)
    history = History(past)
    bill = sum(r["units"] for s in sessions for r in s.requests)
    report = {"sessions": len(sessions), "requests": sum(len(s.requests) for s in sessions), "units": round(bill, 2), "read_price": READ,
              "with_tools": sum(bool(s.eager) for s in sessions)}
    carried = collections.Counter()
    for session in sessions:
        for name, size in session.eager.items():
            carried[name] += block_units(session.requests, 0, len(session.requests), 0, size / TOOL_CHARS_PER_TOKEN)
    pct = lambda units: round(100.0 * units / bill, 3) if bill else 0.0
    report["eager_schema_pct"] = pct(sum(carried.values()))
    shipped = shipped_policies(history)
    for mode in ("oracle", "shipped"):
        total = collections.Counter()
        tools, per = collections.defaultdict(lambda: [0.0, 0, 0]), []
        for session in sessions:
            moved = (shipped.get(id(session), ()) if mode == "shipped" else
                     [n for n in session.eager if n not in ALWAYS_EAGER and n not in session.uses])
            row = replay_defer(session, moved, mode == "shipped")
            net = row["gross"] - row["detour"] - row["shared"] - row["announce"]
            per.append(net)
            for key in ("gross", "detour", "shared", "announce", "missed"):
                total[key] += row[key]
            for name, (units, calls) in row["tools"].items():
                label = name if server_of(name) is None else "mcp"
                tools[label][0] += units
                tools[label][1] += 1
                tools[label][2] += calls > 0
        ranked = sorted(per, reverse=True)
        report["defer_" + mode] = {
            "net_pct": pct(sum(per)), "gross_pct": pct(total["gross"]), "detour_pct": pct(total["detour"]),
            "shared_cache_pct": pct(total["shared"]), "announce_pct": pct(total["announce"]),
            "tools_deferred_then_used": total["missed"], "sessions_acted": sum(x != 0 for x in per),
            "sessions_losing": sum(x < 0 for x in per), "without_best_two_pct": pct(sum(ranked[2:])),
            "by_tool_pct": {k: [pct(v[0]), v[1], v[2]] for k, v in sorted(tools.items(), key=lambda z: -z[1][0])[:16]}}
    lists = {k: [0.0, 0.0] for k in ATTACHMENTS}
    for session in sessions:
        for kind, (size, saved) in replay_attachments(session, history.before(session)).items():
            lists[kind][0] += size
            lists[kind][1] += saved
    report["lists"] = {k: {"carried_pct": pct(v[0]), "net_pct": pct(v[1])} for k, v in lists.items()}
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("corpus")
    parser.add_argument("--history", action="append", default=[])
    parser.add_argument("--read-price", type=float, default=0.1)
    parser.add_argument("--expect-units", type=float)
    args = parser.parse_args(argv)
    if not os.path.isdir(args.corpus):
        print("not a folder", file=sys.stderr)
        return 2
    report = run(args.corpus, args.history, args.read_price)
    if not report["requests"]:
        print("no priced requests found: refusing to report", file=sys.stderr)
        return 2
    if args.expect_units and abs(report["units"] - args.expect_units) > 0.05:
        print("bill mismatch: %.2f" % report["units"], file=sys.stderr)
        return 2
    print(json.dumps(report, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
