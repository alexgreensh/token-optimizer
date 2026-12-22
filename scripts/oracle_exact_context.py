#!/usr/bin/env python3
"""Exact-context oracle: price every byte the model was actually sent.

Claude Code transcripts log what earlier meters had to guess: `rendered` on each
attachment record (the text sent; absent means never sent) and `api-request-shape`
(the real system prompt and tools array). This meter walks each transcript, keeps the
ordered list of components in context, and prices every request by position:
tokens [0, cache_read) at 0.1, the cache write region at 2 (1h) or 1.25 (5m), the rest
at 1. Component token sizes are chars / a per-kind ratio, then scaled so each request
sums to its measured prompt size. The scale spread is reported as the error bar.
A second column reprices cache reads at 0.05, the rate Opus 5.5 really bills.

Read-only, no state, aggregates only: labels are allowlisted tool names, attachment
type names and size bands. Never prints transcript text.
"""
import argparse
import collections
import json
import os
import statistics
import sys

READ, W1H, W5M, FRESH, OUT = 0.1, 2.0, 1.25, 1.0, 5.0
REAL_READ = 0.05  # what Opus 5.5 cache reads really bill at, fitted on cost records
# chars per token by kind, fitted on prompt-size deltas by --fit
RATIO = {"tool_result": 2.2, "tool_use": 2.2, "attachment": 2.3, "prefix": 2.7,
         "user": 2.4, "assistant": 2.4, "summary": 2.4}
KNOWN_TOOLS = {"Bash", "Read", "Edit", "Write", "Grep", "Glob", "Agent", "Task", "Skill",
               "ToolSearch", "WebFetch", "WebSearch", "NotebookEdit", "AskUserQuestion",
               "TodoWrite", "TaskOutput", "BashOutput", "SendMessage", "Artifact",
               "Monitor", "ListAgents", "SendUserFile"}
IMAGE_TOKENS = 1600


class Comp(object):
    __slots__ = ("kind", "label", "text", "chars", "tok", "cost", "write", "rides", "meta")

    def __init__(self, kind, label, text, chars=None, tok=None, meta=None):
        self.kind, self.label, self.text = kind, label, text
        self.chars = len(text) if chars is None else chars
        self.tok = tok if tok is not None else self.chars / RATIO[kind]
        self.cost = self.write = 0.0
        self.rides = 0
        self.meta = meta or {}


def safe_tool(name):
    if name in KNOWN_TOOLS:
        return name
    return "mcp" if str(name).startswith("mcp__") else "other_tool"


def flat_text(content):
    """Return (text, image_count) for a message or tool_result content value."""
    if isinstance(content, str):
        return content, 0
    out, images = [], 0
    for block in content or []:
        if not isinstance(block, dict):
            continue
        kind = block.get("type")
        if kind == "text":
            out.append(block.get("text") or "")
        elif kind in ("image", "document"):
            images += 1
        elif kind == "tool_reference":
            out.append(block.get("tool_name") or "")
    return "".join(out), images


def record_components(rec, names):
    """Components one transcript record adds to context, in order."""
    kind, out = rec.get("type"), []
    if kind == "attachment":
        att = rec.get("attachment") or {}
        rendered = rec.get("rendered")
        if rendered:
            text = "".join(flat_text(m.get("content"))[0] for m in rendered)
            out.append(Comp("attachment", "att:" + str(att.get("type")), text,
                            meta={"att": att, "role": rec.get("renderedRole")}))
        return out
    message = rec.get("message") or {}
    content = message.get("content")
    if kind == "user":
        if rec.get("isCompactSummary"):
            return [Comp("summary", "summary", flat_text(content)[0])]
        if isinstance(content, str):
            return [Comp("user", "user_text", content, meta={"is_meta": rec.get("isMeta")})]
        for block in content or []:
            if block.get("type") == "tool_result":
                name, inp = names.get(block.get("tool_use_id"), ("?", {}))
                text, images = flat_text(block.get("content"))
                out.append(Comp("tool_result", "res:" + safe_tool(name), text, meta={
                    "tool": name, "input": inp, "error": bool(block.get("is_error")),
                    "id": block.get("tool_use_id"), "raw": rec.get("toolUseResult")}))
                if images:
                    out.append(Comp("tool_result", "res:image", "", chars=0,
                                    tok=IMAGE_TOKENS * images))
            elif block.get("type") == "text":
                out.append(Comp("user", "user_text", block.get("text") or "",
                                meta={"is_meta": rec.get("isMeta")}))
            elif block.get("type") in ("image", "document"):
                out.append(Comp("user", "user_image", "", chars=0, tok=IMAGE_TOKENS))
    elif kind == "assistant":
        for block in content or []:
            if block.get("type") == "text":
                out.append(Comp("assistant", "assistant_text", block.get("text") or ""))
            elif block.get("type") == "tool_use":
                names[block.get("id")] = (block.get("name"), block.get("input") or {})
                text = json.dumps(block.get("input") or {}, ensure_ascii=False)
                out.append(Comp("tool_use", "use:" + safe_tool(block.get("name")), text,
                                meta={"tool": block.get("name"), "input": block.get("input")}))
    return out


def prefix_components(shape):
    system = "".join(flat_text([b])[0] for b in shape.get("system") or [])
    tools = json.dumps(shape.get("tools") or [], ensure_ascii=False)
    return [Comp("prefix", "tools", tools), Comp("prefix", "system", system)]


def unlogged_prefix(live, usage):
    """Older hosts did not log the prefix: size it as the first request's remainder."""
    total = sum(usage.get(k) or 0 for k in (
        "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
    return Comp("prefix", "prefix_unlogged", "", chars=0,
                tok=max(0.0, total - sum(c.tok for c in live)))


def overlap(a, b, lo, hi):
    return max(0.0, min(b, hi) - max(a, lo))


def price_request(comps, usage):
    """Add this request's position-priced cost to each live component."""
    cr = usage.get("cache_read_input_tokens") or 0
    cc = usage.get("cache_creation_input_tokens") or 0
    fresh = usage.get("input_tokens") or 0
    split = usage.get("cache_creation") or {}
    w5 = split.get("ephemeral_5m_input_tokens") or 0
    rate = (W5M * w5 + W1H * (cc - w5)) / cc if cc else W1H
    total, est = cr + cc + fresh, sum(c.tok for c in comps)
    if not total or not est:
        return 0.0, None
    scale, pos = total / est, 0.0
    for c in comps:
        end = pos + c.tok * scale
        wrote = overlap(pos, end, cr, cr + cc) * rate
        cost = overlap(pos, end, 0, cr) * READ + wrote + overlap(pos, end, cr + cc, total) * FRESH
        c.cost += cost
        c.write += wrote
        c.rides += 1
        pos = end
    bill = cr * READ + cc * rate + fresh * FRESH + OUT * (usage.get("output_tokens") or 0)
    return bill, scale


def walk(path):
    """Return (components, requests, bill, scales, deltas) for one transcript."""
    names, prefix, live, everything = {}, [], [], []
    seen, bill, scales, deltas = set(), 0.0, [], []
    pending, last_total, last_out = collections.Counter(), None, 0
    msg_usage, exact_out = {}, {}
    records = []
    with open(path, errors="replace") as handle:
        for line in handle:
            try:
                records.append(json.loads(line))
            except ValueError:
                continue
    for rec in records:  # last usage per message id is the final one
        if rec.get("type") == "assistant" and not rec.get("isSidechain"):
            m = rec.get("message") or {}
            if m.get("usage") and m.get("model") != "<synthetic>":
                msg_usage[m.get("id")] = m["usage"]
    for rec in records:
        kind = rec.get("type")
        if rec.get("isSidechain"):
            continue
        if kind == "api-request-shape":
            new = prefix_components(rec.get("shape") or {})
            if [c.text for c in new] != [c.text for c in prefix]:
                prefix = new
                everything.extend(new)
            continue
        if kind == "system" and rec.get("subtype") == "compact_boundary":
            live, last_total = [], None
            pending.clear()
            continue
        if kind == "assistant":
            m = rec.get("message") or {}
            mid = m.get("id")
            if mid in msg_usage and mid not in seen:
                seen.add(mid)
                usage = msg_usage[mid]
                if not prefix:
                    prefix = [unlogged_prefix(live, usage)]
                    everything.extend(prefix)
                cost, scale = price_request(prefix + live, usage)
                bill += cost
                if scale:
                    scales.append(scale)
                total = sum(usage.get(k) or 0 for k in (
                    "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
                if last_total is not None and total > last_total:
                    deltas.append((total - last_total - last_out, dict(pending)))
                pending.clear()
                last_total, last_out = total, usage.get("output_tokens") or 0
                exact_out[mid] = [last_out, 0, []]
                thinking = (usage.get("output_tokens_details") or {}).get("thinking_tokens") or 0
                if thinking:
                    exact_out[mid][0] -= thinking
                    comp = Comp("assistant", "thinking", "", chars=0, tok=thinking)
                    live.append(comp)
                    everything.append(comp)
        for comp in record_components(rec, names):
            live.append(comp)
            everything.append(comp)
            if comp.kind not in ("assistant", "tool_use"):
                pending[comp.kind] += comp.chars
            elif (rec.get("message") or {}).get("id") in exact_out:
                share = exact_out[rec["message"]["id"]]
                share[1] += comp.chars
                share[2].append(comp)
                for other in share[2]:
                    other.tok = max(0, share[0]) * other.chars / float(share[1] or 1)
    return everything, len(seen), bill, scales, deltas


def corpus_files(folder):
    return sorted(os.path.join(folder, n) for n in os.listdir(folder) if n.endswith(".jsonl"))


def fit(deltas):
    """Chars per token by kind, from requests where one kind dominates the delta."""
    out = {}
    for kind in ("tool_result", "attachment", "user"):
        rows = [(p.get(kind, 0), d) for d, p in deltas
                if d > 200 and p.get(kind, 0) > 0.97 * sum(p.values()) and p.get(kind, 0) > 800]
        if rows:
            ratios = [c / d for c, d in rows]
            out[kind] = (len(rows), sum(c for c, _ in rows) / sum(d for _, d in rows),
                         statistics.median(ratios))
    return out


def real_costs(path):
    """(label, cost) per component with cache reads at the price really billed."""
    global READ
    listed, READ = READ, REAL_READ
    try:
        comps, _, bill, _, _ = walk(path)
    finally:
        READ = listed
    return [("", 0.0, bill)] + [(c.label, c.cost, 0.0) for c in comps]


def report(folder, top):
    agg = collections.defaultdict(lambda: [0, 0, 0.0, 0.0, 0])
    bill, reqs, scales, deltas = 0.0, 0, [], []
    files = corpus_files(folder)
    real, real_bill = collections.Counter(), 0.0
    for path in files:
        for label, cost, spent in real_costs(path):
            real[label] += cost
            real_bill += spent
        comps, n, b, s, d = walk(path)
        bill, reqs = bill + b, reqs + n
        scales += s
        deltas += d
        for c in comps:
            row = agg[c.label]
            row[0] += 1
            row[1] += c.chars
            row[2] += c.cost
            row[3] += c.write
            row[4] += c.rides
    if not files or not bill:
        raise SystemExit("no priced requests found")
    print("Exact Context Oracle (aggregates only)")
    print("sessions=%d requests=%d bill_units=%.2f at_real_read_price=%.2f" % (
        len(files), reqs, bill, real_bill))
    scales.sort()
    print("scale p10/p50/p90 = %.2f / %.2f / %.2f" % tuple(
        scales[int(len(scales) * q)] for q in (0.1, 0.5, 0.9)))
    for kind, (n, mean, med) in sorted(fit(deltas).items()):
        print("fit %-12s n=%d chars/token pooled=%.2f median=%.2f" % (kind, n, mean, med))
    print("%-34s %7s %11s %9s %9s %8s %7s" % (
        "component", "count", "chars", "bill%", "real%", "write%", "rides"))
    for label, row in sorted(agg.items(), key=lambda kv: -kv[1][2])[:top]:
        print("%-34s %7d %11d %8.3f%% %8.3f%% %7.3f%% %7.1f" % (
            label, row[0], row[1], 100 * row[2] / bill, 100 * real[label] / real_bill, 100 * row[3] / bill, row[4] / row[0]))
    return bill


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder")
    parser.add_argument("--top", type=int, default=60)
    options = parser.parse_args()
    report(options.folder, options.top)
    sys.exit(0)
