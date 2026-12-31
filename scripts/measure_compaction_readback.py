#!/usr/bin/env python3
"""Count the extra requests that follow a compaction, from local Claude Code transcripts.

A look-back is a request that names only files the session had already touched, names at
least one, and edits none. Every session looks back now and then, so the count in the 20
requests after an automatic compaction is reduced by the 20 after those, and by the same
difference at a point 40 requests earlier in the same session, where nothing was compacted.
Prints totals per model. No text, path or session name leaves the script.
"""
import argparse
import json
import mmap
import random
import re
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

SPAN = 20
EDITS = ("Edit", "Write", "NotebookEdit")
FILE = re.compile(r"(?:[~\w.$@+-]*/)+[\w.@+-]+|\b[\w-]+\.(?:py|js|ts|md|json|sh|rs|toml|yml|yaml|html|css|txt|sql)\b")


def names(text):
    return {found.rsplit("/", 1)[-1] for found in FILE.findall(text) if found != "/dev/null"}


def call(block):
    """Whether a tool call leaves files alone, and the files it names."""
    given, tool = block.get("input") or {}, block.get("name")
    if tool == "Read" or tool in EDITS:
        path = given.get("file_path") or given.get("notebook_path") or ""
        return tool == "Read", {path.rsplit("/", 1)[-1]}
    if tool in ("Grep", "Glob"):
        return True, names(str(given.get("path") or ""))
    return tool == "Bash", names(str(given.get("command") or "")) if tool == "Bash" else set()


def read(path):
    """The requests of a session as [model, calls], and (position, automatic) of each compaction."""
    requests, known, marks = [], {}, []
    with open(path, "rb") as source:
        for line in source:
            if b'"assistant"' not in line and b"compact_boundary" not in line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict) or (row.get("isSidechain") and "subagents" not in Path(path).parts):
                continue
            if row.get("subtype") == "compact_boundary":
                marks.append((len(requests), (row.get("compactMetadata") or {}).get("trigger") == "auto"))
                continue
            message = row.get("message") or {}
            key = row.get("requestId") or message.get("id")
            if row.get("type") != "assistant" or not key or message.get("model") in (None, "<synthetic>"):
                continue
            if key not in known:
                known[key] = [message["model"], {}]
                requests.append(known[key])
            for block in message.get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    known[key][1][block.get("id")] = call(block)
    return requests, marks


def look_backs(requests, at):
    """Look-backs in the first and in the second span after a position."""
    seen = {name for _, calls in requests[:at] for _, files in calls.values() for name in files}
    hits = []
    for _, calls in requests[at:at + 2 * SPAN]:
        files = {name for _, found in calls.values() for name in found}
        hits.append(bool(files) and files <= seen and all(leaves for leaves, _ in calls.values()))
    return sum(hits[:SPAN]), sum(hits[SPAN:])


def compactions(path):
    try:
        with open(path, "rb") as source, mmap.mmap(source.fileno(), 0, access=mmap.ACCESS_READ) as text:
            if text.find(b'"compact_boundary"') < 0:
                return []
        requests, marks = read(path)
    except (OSError, ValueError):
        return []
    rows = []
    for n, (at, automatic) in enumerate(marks):
        start = marks[n - 1][0] if n else 0
        end = marks[n + 1][0] if n + 1 < len(marks) else len(requests)
        quiet = at - 2 * SPAN
        if not automatic or end - at < 2 * SPAN + 4 or quiet - start < 5:
            continue
        if len({model for model, _ in requests[quiet:at + 2 * SPAN]}) != 1:
            continue
        after, later = look_backs(requests, at)
        quiet_after, quiet_later = look_backs(requests, quiet)
        rows.append((requests[at][0], after - later, quiet_after - quiet_later))
    return rows


def spread(sessions, rng, draws=2000):
    """The mean per compaction, and a 95% interval that draws whole sessions."""
    totals = [(len(rows), sum(rows)) for rows in sessions]
    means = []
    for _ in range(draws):
        drawn = rng.choices(totals, k=len(totals))
        means.append(sum(extra for _, extra in drawn) / sum(n for n, _ in drawn))
    means.sort()
    return {"mean": round(sum(extra for _, extra in totals) / sum(n for n, _ in totals), 2),
            "95_percent_interval": [round(means[int(draws * .025)], 2), round(means[int(draws * .975) - 1], 2)]}


def summary(sessions, rng):
    """Both readings are printed, so the choice between them stays visible."""
    return {"compactions": sum(map(len, sessions)), "sessions": len(sessions),
            "less_later_requests": spread([[after for after, _ in rows] for rows in sessions], rng),
            "less_quiet_point_too": spread([[after - quiet for after, quiet in rows] for rows in sessions], rng)}


def measure(folder, workers=3, limit=None, seed=56):
    rng = random.Random(seed)
    paths = sorted(str(path) for path in Path(folder).rglob("*.jsonl"))
    if limit and len(paths) > limit:
        paths = rng.sample(paths, limit)
    if workers > 1:
        with ProcessPoolExecutor(workers) as pool:
            found = list(pool.map(compactions, paths, chunksize=16))
    else:
        found = [compactions(path) for path in paths]
    models = {}
    for rows in found:
        mine = {}
        for model, after, quiet in rows:
            mine.setdefault(model, []).append((after, quiet))
        for model, pairs in mine.items():
            models.setdefault(model, []).append(pairs)
    return {"files": len(paths), "models": {model: summary(models[model], rng) for model in sorted(models)}}


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("folder", type=Path, help="a folder of transcripts, such as ~/.claude/projects")
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--limit", type=int, help="read only this many files, picked at random")
    given = parser.parse_args()
    if not given.folder.is_dir():
        parser.error("no such folder")
    print(json.dumps(measure(given.folder, max(1, given.workers), given.limit), indent=2))


if __name__ == "__main__":
    main()
