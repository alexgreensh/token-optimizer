#!/usr/bin/env python3
"""Replay shorter MCP instructions and agent descriptions against real sessions.

Read-only, offline, aggregates only: servers and agent types are never printed.
The parsing, prices and positions are oracle_tool_prefix's; this file only decides
what is shortened, from sessions that started EARLIER, and what that gives back.

  mcp     a server's instructions become their opening plus one pointer line; the
          whole text arrives once, with the first of its tools that is loaded, and is
          charged with one extra request
  agents  NOT SHIPPED, kept so the reason can be checked. An agent type's line keeps its
          first sentence and tool list; its first run is held once to hand over the rest,
          which costs one more request and the call written twice
  agents_with_triggers  the same, but sentences that say when to use the type stay whole

Usage: oracle_listing_trim.py CORPUS [--history DIR ...] [--read-price 0.05]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import oracle_tool_prefix as base  # noqa: E402

STUB_CHARS, STUB_NOTE_CHARS, MIN_CUT = 160, 90, 120
RULES = ("oracle", "causal")
TRIGGER = re.compile(r"\b(use|uses|used|when|whenever|if|for (?:any|every|all)|before|after|must|always|never|only|"
                     r"proactively|instead|anything|every|all)\b", re.I)


def agent_line(line, keep_triggers=False):
    """First sentence of the description, then the tool list the line ends with."""
    name, colon, text = line.partition(": ")
    if not colon:
        return line
    head, mark, tools = text.rpartition(" (Tools: ")
    body = head if mark else text
    kept = base.first_sentence(body)
    if keep_triggers:
        first, *rest = re.split(r"(?<=[.!?])\s+(?=[A-Z*])", body)
        kept = " ".join([first if TRIGGER.search(first) else kept] + [part for part in rest if TRIGGER.search(part)])
    short = "%s: %s%s" % (name, kept, mark + tools if mark else "")
    return short if len(line) - len(short) >= MIN_CUT else line


def agent_name(line):
    return line.lstrip("- ").split(":", 1)[0]


def rare(name, past, carried, used):
    """The product's own evidence rule, on sessions that announced `name`."""
    seen = [h for h in past if name in carried(h)]
    hits = sum(name in used(h) for h in seen)
    return (len(seen) >= base.tool_loading.ENTER_SESSIONS and hits <= base.tool_loading.ENTER_RATE * len(seen)) or (
        len(seen) >= base.tool_loading.NEVER_SESSIONS and hits == 0)


def facts(session):
    servers, agents = set(), set()
    for _, kind, item in session.events:
        if kind == "mcp_instructions_delta":
            servers.update(base.norm(n) for n in item.get("addedNames") or [])
        elif kind == "agent_listing_delta":
            agents.update(item.get("addedTypes") or [])
    return servers, agents, {base.norm(base.server_of(n)) for n in session.uses if base.server_of(n)}, session.agents


def held_run(requests, first, end, chars):
    """The first run answered with the whole description instead: the prompt read once more,
    the call written again, and both copies carried from there."""
    request = requests[first]
    again = request["out"] + chars / 2.4
    return base.READ * request["total"] + base.OUT * request["out"] + base.block_units(requests, first, end, request["total"], 1.0) * again


def replay(session, past, known, rule, ratio, warm):
    """(mcp units, agent units, sessions-shape counters) for one session."""
    requests, out = session.requests, {"mcp": 0.0, "agents": 0.0, "agents_with_triggers": 0.0, "back": 0.0, "late": 0, "held": 0}
    mine = known[id(session)]

    def acts(name, which):
        if rule == "oracle":
            return name not in mine[which + 2]
        return rare(name, past, lambda h: known[id(h)][which], lambda h: known[id(h)][which + 2])

    for index, kind, item in session.events:
        if index >= len(requests) or kind == "deferred_tools_delta":
            continue
        end = base.epoch_end(requests, index)
        position = base.attach_position(requests, index)
        unit = base.block_units(requests, index, end, position, 1.0) / ratio
        if warm:
            unit = base.READ * (end - index) / ratio
        if kind == "agent_listing_delta":
            for line in item.get("addedLines") or []:
                line, name = str(line), agent_name(str(line))
                first = session.agents.get(name)
                for half in ("agents", "agents_with_triggers"):
                    cut = len(line) - len(agent_line(line, half != "agents"))
                    if not cut or not acts(name, 1):
                        continue
                    out[half] += cut * unit
                    if first is not None and index <= first < end:
                        out[half] -= held_run(requests, first, end, len(line))
                        out["held"] += half == "agents"
            continue
        for name, block in zip(item.get("addedNames") or [], item.get("addedBlocks") or []):
            key, cut = base.norm(name), len(block) - STUB_CHARS - STUB_NOTE_CHARS
            if cut < MIN_CUT or not acts(key, 0):
                continue
            out["mcp"] += cut * unit
            calls = [i for n, at in session.uses.items() if base.norm(base.server_of(n) or "") == key for i in at if index <= i < end]
            if calls:
                first = min(calls)
                back = base.block_units(requests, first, end, requests[first]["total"], 1.0) / ratio * len(block)
                # One more request: the model may load a second tool only once it has read the text.
                back += (base.READ * requests[first]["total"] + requests[first]["wr"] * base.DETOUR_INPUT_TOKENS
                         + base.OUT * base.DETOUR_OUTPUT_TOKENS)
                out["mcp"] -= back
                out["back"] += back
                out["late"] += 1
    return out


def run(folder, history_folders=(), read=0.05):
    base.READ = read
    sessions = base.load(folder, {})
    past = list(sessions)
    for extra in history_folders:
        past += base.load(extra, {})
    history, known = base.History(past), {id(s): facts(s) for s in past}
    bill = sum(r["units"] for s in sessions for r in s.requests)
    report = {"sessions": len(sessions), "units": round(bill, 2), "read_price": read, "history_sessions": len(past)}
    before = {id(s): history.before(s) for s in sessions}
    for rule in RULES:
        for label, ratio, warm in (("list_2.4", 2.4, False), ("prose_3.0", 3.0, False), ("prose_3.0_all_read", 3.0, True)):
            rows = [replay(s, before[id(s)], known, rule, ratio, warm) for s in sessions]
            mcp = sorted((r["mcp"] for r in rows), reverse=True)
            report["%s/%s" % (rule, label)] = {
                "mcp_pct": round(100 * sum(r["mcp"] for r in rows) / bill, 3), "agents_pct": round(100 * sum(r["agents"] for r in rows) / bill, 3),
                "agents_with_triggers_pct": round(100 * sum(r["agents_with_triggers"] for r in rows) / bill, 3),
                "given_back_pct": round(100 * sum(r["back"] for r in rows) / bill, 3), "servers_needed_after_all": sum(r["late"] for r in rows),
                "agents_held": sum(r["held"] for r in rows),
                "mcp_gain": sum(x > 0 for x in mcp), "mcp_lose": sum(x < 0 for x in mcp), "mcp_without_best_two_pct": round(100 * sum(mcp[2:]) / bill, 3)}
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("corpus")
    parser.add_argument("--history", action="append", default=[])
    parser.add_argument("--read-price", type=float, default=0.05)
    args = parser.parse_args(argv)
    report = run(args.corpus, args.history, args.read_price) if os.path.isdir(args.corpus) else {}
    if not report.get("units"):
        print("no priced requests found: refusing to report", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
