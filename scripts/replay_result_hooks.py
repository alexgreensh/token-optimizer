#!/usr/bin/env python3
"""Replay recorded Bash results through the real PostToolUse compressor and price it.

Each session runs in order inside an isolated temporary HOME, one worker process per
session. A compaction is written to a stand-in transcript, as the host does. The saving of
one call is its exact position-priced cost (oracle_exact_context) times the share of
visible characters the hook removed. Any additionalContext is charged. Two prices are
reported: cache reads at 0.1 and at the 0.05 really billed. Aggregates only.

  replay_result_hooks.py <corpus> [--scripts DIR] [--env K=V ...] [--jobs 8]
"""
import argparse
import collections
import contextlib
import io
import json
import multiprocessing
import os
import shutil
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import oracle_exact_context as exact  # noqa: E402

KEEP_CLOCK = bool(os.environ.get("REPLAY_KEEP_CLOCK"))
RECORDED_HOME = os.path.expanduser("~")
DEFAULT_SCRIPTS = os.path.join(os.path.dirname(HERE), "skills", "token-optimizer", "scripts")


def isolate(scripts, extra):
    home = tempfile.mkdtemp(prefix="replay-hooks-")
    for key in list(os.environ):
        if key.startswith(("CLAUDE", "TOKEN_OPTIMIZER", "CODEX")):
            del os.environ[key]
    os.environ.update({"HOME": home, "CLAUDE_CONFIG_DIR": os.path.join(home, ".claude"),
                       "TOKEN_OPTIMIZER_SNAPSHOT_DIR": os.path.join(home, "snap")})
    os.environ.update(extra)
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    return home


def call(hook, payload):
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        try:
            hook._run(payload)
        except Exception:
            return None, ""
    text = out.getvalue().strip()
    if not text:
        return None, ""
    spec = json.loads(text.splitlines()[-1]).get("hookSpecificOutput") or {}
    return spec.get("updatedToolOutput"), spec.get("additionalContext") or ""


def session(job):
    path, scripts, extra = job
    home = isolate(scripts, extra)
    try:
        import bash_compress_hook as hook
        try:
            import shell_noise
            shell_noise._home = lambda: RECORDED_HOME
        except ImportError:
            pass  # an older checkout
        # Archive lookups give up after 10 ms of wall time. Unless asked to keep it, stop
        # that clock, so a busy machine does not decide how much a compressor saves.
        if not KEEP_CLOCK:
            time.monotonic = lambda: 0.0
        comps, _, bill, _, _ = exact.walk(path)
        read, exact.READ = exact.READ, exact.REAL_READ
        at_real, _, real_bill, _, _ = exact.walk(path)
        exact.READ = read
        saved, count, real = (collections.Counter() for _ in range(3))
        slow, hits, sid = [], [], os.path.basename(path)[:-6]
        transcript = os.path.join(home, sid + ".jsonl")
        os.environ["CLAUDE_SESSION_ID"] = sid
        hook_log = []
        hook._log_event = lambda *a, **k: hook_log.append(k.get("feature") or "bash_compress_pipeline")
        for index, comp in enumerate(comps):
            with open(transcript, "a") as log:
                log.write(json.dumps({"type": "system", "subtype": "compact_boundary",
                                      "uuid": "b%d" % index} if comp.kind == "summary"
                                     else {"type": "user"}) + "\n")
            raw = comp.meta.get("raw")
            if comp.label != "res:Bash" or not isinstance(raw, dict) or not comp.chars:
                continue
            count["calls"] += 1
            if raw.get("persistedOutputPath") or comp.meta["error"]:
                count["skipped"] += 1
                continue
            del hook_log[:]
            began = time.perf_counter()
            updated, note = call(hook, {
                "session_id": sid, "tool_name": "Bash", "tool_input": comp.meta["input"],
                "tool_response": dict(raw), "tool_use_id": comp.meta["id"], "cwd": home,
                "transcript_path": transcript})
            slow.append((time.perf_counter() - began) * 1000)
            per = comp.cost / comp.chars
            before = len(str(raw.get("stdout") or ""))
            after = len(updated.get("stdout") or "") if isinstance(updated, dict) else before
            gain = per * (before - after - len(note))
            if gain:
                feature = "+".join(sorted(set(hook_log))) or ("nudge" if note else "unlogged")
                saved[feature] += gain
                real[feature] += gain / per * at_real[index].cost / comp.chars
                count[feature] += 1
                hits.append(gain)
        return bill, saved, count, slow, sum(hits), real_bill, real
    finally:
        shutil.rmtree(home, ignore_errors=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder")
    parser.add_argument("--scripts", default=DEFAULT_SCRIPTS)
    parser.add_argument("--env", action="append", default=[])
    parser.add_argument("--jobs", type=int, default=8)
    args = parser.parse_args()
    extra = dict(item.split("=", 1) for item in args.env)
    files = sorted(exact.corpus_files(args.folder), key=os.path.getsize, reverse=True)
    if not files:
        raise SystemExit("no transcripts")
    bill, saved, count, slow, nets = 0.0, collections.Counter(), collections.Counter(), [], []
    real_bill, real = 0.0, collections.Counter()
    with multiprocessing.get_context("spawn").Pool(args.jobs, maxtasksperchild=1) as pool:
        for b, s, c, t, net, rb, r in pool.imap_unordered(
                session, [(p, os.path.abspath(args.scripts), extra) for p in files]):
            bill += b
            saved.update(s)
            count.update(c)
            slow += t
            nets.append(net)
            real_bill += rb
            real.update(r)
    if not count["calls"]:
        raise SystemExit("no Bash results replayed")
    slow.sort()
    print("sessions=%d calls=%d skipped=%d bill=%.2f" % (
        len(files), count["calls"], count["skipped"], bill))
    print("TOTAL %.3f%% of bill, %.3f%% at real read price | sessions gaining %d losing %d "
          "| without best two %.3f%%" % (
        100 * sum(saved.values()) / bill, 100 * sum(real.values()) / real_bill, sum(n > 0 for n in nets), sum(n < 0 for n in nets),
        100 * (sum(saved.values()) - sum(sorted(nets)[-2:])) / bill))
    for name, units in saved.most_common():
        print("  %-60s %5d calls %7.3f%% %7.3f%%" % (
            name, count[name], 100 * units / bill, 100 * real[name] / real_bill))
    print("in-process ms p50 %.1f p95 %.1f max %.1f" % (
        slow[len(slow) // 2], slow[int(len(slow) * 0.95)], slow[-1]))


if __name__ == "__main__":
    main()
