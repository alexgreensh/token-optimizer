#!/usr/bin/env python3
"""Time installed manifest commands. Run with --root PATH for a baseline checkout.

Cold means fresh HOME and snapshot state per sample. Warm reuses one primed
home per event and size. Neither evicts the OS page cache. Execute and check
async commands too, but report their durations separately from blocking time.
Keep the printed scratch directory until detached workers finish. The large
fixtures share hard links. Run on an isolated offline benchmark worker.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import statistics
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from bench_hooks_fixtures import (  # noqa: E402
    DECISION_TEXT,
    EXPECTED_BENCHMARK_CASES,
    FIXTURE_CODE,
    FIXTURE_NAME,
    SID,
    build_payload,
    build_populated_store_template,
    nearest_rank_p95,
    prepare_case_state,
    seed_prior_checkpoint,
    validate_benchmark_rows,
    verify_case_effects,
    write_transcript,
)


def registrations(root, scratch):
    yield "claude", json.loads((root / "hooks/hooks.json").read_text(encoding="utf-8"))
    # Ask each installer for command text without installing anything. Isolate
    # imports so --root never mixes baseline and candidate modules.
    scripts = root / "skills/token-optimizer/scripts"
    code = """
import json, sys
from pathlib import Path
scripts = Path(sys.argv[1])
sys.path.insert(0, str(scripts))
import codex_install, cursor_install, antigravity_install
print(json.dumps({
    'codex': codex_install._managed_hooks(enable_bash_compression=True,
        enable_hot_path_hooks=True, enable_prompt_hooks=True, enable_subagent_hooks=True),
    'cursor': cursor_install._hook_entries(scripts / 'cursor_hook_bridge.py'),
    'antigravity': antigravity_install._hooks_config(
        scripts / 'antigravity_hook_bridge.py')[antigravity_install.HOOK_NAME]
}))
"""
    result = subprocess.check_output(
        [sys.executable, "-B", "-c", code, str(scripts)],
        cwd=scratch,
        env=dict(HOME=str(scratch), PATH=os.environ["PATH"],
                 TOKEN_OPTIMIZER_SNAPSHOT_DIR=str(scratch / "setup")),
    )
    for runtime, events in json.loads(result).items():
        for event, groups in events.items():
            events[event] = [g if "hooks" in g else
                             {"matcher": g.get("matcher", ""), "hooks": [g]} for g in groups]
        yield runtime, {"hooks": events}


def cases(manifest):
    if not manifest["hooks"]:
        raise ValueError("empty hook manifest")
    for event, groups in manifest["hooks"].items():
        names = set()
        for group in groups:
            for name in group.get("matcher", "").split("|"):
                names.add("mcp__fixture__lookup" if name == "mcp__.*" else name)
        for name in sorted(names - {""} or {""}):
            commands = [hook for group in groups
                        if not group.get("matcher") or re.fullmatch(group["matcher"], name)
                        for hook in group["hooks"]]
            if not commands or any(not h.get("command") for h in commands):
                raise ValueError((event, name))
            yield event, name, commands


def stats(samples):
    return statistics.median(samples), nearest_rank_p95(samples), max(samples)


def transcript(path, large, codex=False, runtime=None):
    target_runtime = runtime or ("codex" if codex else "claude")
    write_transcript(Path(path), large, runtime=target_runtime)


def sample(root, home, log, runtime, event, name, commands, profile=False,
           store_template=None, is_cold=True, verify_effects=True):
    snap = home / "snapshots"
    proj = home / "project"
    # Checkpoint capture rejects symlinks and paths outside the runtime's
    # session root. Hard links keep the large fixture at one copy per format.
    local = home / ("." + runtime) / "projects" / "fixture" / (SID + ".jsonl")
    if runtime == "codex":
        local = home / ".codex/sessions/2026/12/20" / ("rollout-2026-12-20T10-00-00-" + SID + ".jsonl")
    if not home.exists():
        snap.mkdir(parents=True)
        proj.mkdir(parents=True)
        local.parent.mkdir(parents=True)
        os.link(log, local)
        config = home / (".gemini" if runtime == "antigravity" else "." + runtime) / "token-optimizer"
        config.mkdir(parents=True)
        consent = dict(v5_welcome_shown=True, enterprise_consent_shown=True)
        if runtime == "antigravity":
            consent["antigravity_consent"] = True
        (config / "config.json").write_text(json.dumps(consent), encoding="utf-8")
        (proj / FIXTURE_NAME).write_text(FIXTURE_CODE, encoding="utf-8")
        seed_prior_checkpoint(home, proj, runtime)
    before_state = prepare_case_state(home, proj, snap, runtime, event, store_template, name=name)

    env = dict(PATH=os.environ["PATH"], HOME=str(home),
               TOKEN_OPTIMIZER_SNAPSHOT_DIR=str(snap), TMPDIR=str(home))
    if runtime == "claude":
        env.update(CLAUDE_PLUGIN_ROOT=str(root), CLAUDE_CONFIG_DIR=str(home / ".claude"),
                   CLAUDE_PROJECT_DIR=str(proj))
    elif runtime == "codex":
        env["CODEX_HOME"] = str(home / ".codex")
    if profile:
        env["PYTHONPROFILEIMPORTTIME"] = "1"

    payload = build_payload(home, proj, local, runtime, event, name,
                            tool_use_id=before_state.get("tool_use_id"))
    data = json.dumps(payload).encode()
    elapsed = background = 0
    outputs = []
    for i, hook in enumerate(commands):
        start = time.perf_counter_ns()
        result = subprocess.run(["/bin/sh", "-c", hook["command"]], cwd=proj, env=env,
                                input=data, capture_output=True, timeout=hook["timeout"])
        duration = time.perf_counter_ns() - start
        if runtime == "claude" and hook.get("async") is True:
            background += duration
        else:
            elapsed += duration
        result.check_returncode()
        outputs.append((hook, result.stdout))
        if result.stderr:
            (home / ("stderr-%d" % i)).write_bytes(result.stderr)
            if any(error in result.stderr for error in
                   (b"Traceback", b"SyntaxError", b"no usable Python")):
                raise RuntimeError(str(home))
    if verify_effects:
        verify_case_effects(home, snap, runtime, event, name, outputs,
                            is_cold=is_cold, before_state=before_state)
    return elapsed / 1e6, background / 1e6


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("-n", type=int, default=30)
    parser.add_argument("--check-budget", type=float)
    parser.add_argument("--profile", action="store_true", help="collect -X importtime separately")
    opts = parser.parse_args()
    if opts.n < 1 or (opts.profile and opts.check_budget is not None):
        parser.error("use positive N and separate profiling from budget checks")
    root = opts.root.resolve()
    scratch = Path(tempfile.mkdtemp(dir=str(ROOT), prefix=".scratch-bench-hooks-"))
    print("Scratch", scratch, flush=True)
    entries = [(runtime, *case) for runtime, manifest in registrations(root, scratch)
               for case in cases(manifest)]
    store_template = build_populated_store_template(root, scratch / "populated-session.db")
    print("Runtime Event Tool Size State p50_ms p95_ms max_ms async_p50_ms async_p95_ms async_max_ms")
    rows = []
    for size in ("small", "large"):
        logs = {}
        for rt in ("claude", "codex", "cursor"):
            path = scratch / f"{size}-{rt}.jsonl"
            transcript(path, size == "large", runtime=rt)
            logs[rt] = path
        for index, case in enumerate(entries):
            runtime = case[0]
            fixture = logs.get(runtime, logs["claude"])
            for state in ("cold", "warm"):
                base = scratch / size / str(index) / state
                if state == "warm":
                    sample(root, base, fixture, *case, profile=opts.profile,
                           store_template=store_template, is_cold=True)
                values = [
                    sample(root, base if state == "warm" else base / str(i),
                           fixture, *case, profile=opts.profile,
                           store_template=store_template, is_cold=(state == "cold"))
                    for i in range(opts.n)
                ]
                blocking, background = zip(*values)
                numbers = stats(blocking) + stats(background)
                rows.append({
                    "runtime": case[0],
                    "event": case[1],
                    "tool": case[2] or "-",
                    "size": size,
                    "state": state,
                    "p50_ms": numbers[0],
                    "p95_ms": numbers[1],
                    "max_ms": numbers[2],
                    "async_p50_ms": numbers[3],
                    "async_p95_ms": numbers[4],
                    "async_max_ms": numbers[5],
                })
                print(case[0], case[1], case[2] or "-", size, state,
                      *("%.3f" % value for value in numbers), flush=True)
    ok, failures = validate_benchmark_rows(rows, EXPECTED_BENCHMARK_CASES, budget_ms=opts.check_budget)
    if not ok:
        for msg in failures:
            print("FAIL:", msg, file=sys.stderr, flush=True)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
