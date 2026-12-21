#!/usr/bin/env python3
"""R7 correlated event and tool-call combination benchmark.

Measures every Token Optimizer firing around a single event or tool call
(PreToolUse + PostToolUse, PreCompact sync + async, clear -> SessionStart ->
first prompt, multi-callback Cursor Shell, etc.) and concurrency levels 1/8/32.
Reports both conservative summed wall duration (sum_ns) and actual union of
blocked intervals (union_blocked_ns). Python 3.9 compatible, stdlib only.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from bench_hook_fixtures_r7 import (  # noqa: E402
    build_payload,
    build_populated_store_template,
    prepare_case_state,
    verify_case_effects,
    write_transcript,
)
from bench_hook_matrix import (  # noqa: E402
    cases,
    host_load_per_core,
    prepare_home,
    registrations,
)

# Correlated event/tool-call combinations per runtime.
EVENT_COMBOS: dict[str, list[tuple[str, list[tuple[str, str]]]]] = {
    "claude": [
        ("Read", [("PreToolUse", "Read"), ("PostToolUse", "Read")]),
        ("MCP", [("PreToolUse", "mcp__fixture__lookup"), ("PostToolUse", "mcp__fixture__lookup")]),
        ("Agent", [("PreToolUse", "Agent"), ("SubagentStart", ""), ("PostToolUse", "Agent")]),
        ("Task", [("PreToolUse", "Task"), ("SubagentStart", "")]),
        ("Bash", [("PostToolUse", "Bash")]),
        ("BashFailure", [("PostToolUseFailure", "Bash")]),
        ("PreCompact", [("PreCompact", "")]),
        ("ClearToPrompt", [("SessionStart", ""), ("UserPromptSubmit", "")]),
    ],
    "codex": [
        ("Bash", [("PreToolUse", "Bash"), ("PostToolUse", "Bash")]),
        ("Subagent", [("SubagentStart", ""), ("SubagentStop", "")]),
        ("Lifecycle", [("SessionStart", ""), ("UserPromptSubmit", "")]),
    ],
    "cursor": [
        ("Shell", [("preToolUse", "Shell"), ("postToolUse", ""), ("afterShellExecution", "")]),
        ("ShellFailure", [("preToolUse", "Shell"), ("postToolUseFailure", "")]),
        ("Read", [("preToolUse", "Read"), ("postToolUse", "")]),
        ("PreCompact", [("preCompact", "")]),
    ],
    "antigravity": [
        ("RunCommand", [("PreToolUse", "run_command")]),
        ("SessionRestore", [("SessionStart", ""), ("PreInvocation", "")]),
    ],
}


def merge_intervals_ns(intervals: list[tuple[int, int]]) -> int:
    if not intervals:
        return 0
    ordered = sorted(intervals)
    total = 0
    cur_s, cur_e = ordered[0]
    for s, e in ordered[1:]:
        if s <= cur_e:
            cur_e = max(cur_e, e)
        else:
            total += max(0, cur_e - cur_s)
            cur_s, cur_e = s, e
    total += max(0, cur_e - cur_s)
    return total


def run_combo_once(
    root: Path,
    home: Path,
    log: Path,
    runtime: str,
    combo_name: str,
    steps: list[tuple[str, str]],
    reg_map: dict[tuple[str, str, str], list[dict]],
    *,
    installed_layout: bool,
    cohort: str,
    size: str,
    seed: int,
    sample_idx: int,
    concurrency: int,
    worker_idx: int,
    store_template: Path | None,
    verify_effects: bool,
    load_valid: bool,
) -> dict:
    snap, proj, local = prepare_home(root, home, log, runtime, installed_layout, cohort)
    env = dict(PATH=os.environ["PATH"], HOME=str(home), TMPDIR=str(home))
    if not installed_layout:
        env["TOKEN_OPTIMIZER_SNAPSHOT_DIR"] = str(snap)
    if runtime == "claude":
        env.update(CLAUDE_PLUGIN_ROOT=str(root), CLAUDE_CONFIG_DIR=str(home / ".claude"),
                   CLAUDE_PROJECT_DIR=str(proj))
        env["TOKEN_OPTIMIZER_CODEMAP_HINT"] = "1"
    elif runtime == "codex":
        env["CODEX_HOME"] = str(home / ".codex")

    sum_ns = 0
    blocked_intervals: list[tuple[int, int]] = []
    effect_ok = True
    effect_err = ""
    timed_out = False
    shared_tool_use_id = f"combo-{seed}-{sample_idx}-{worker_idx}-{time.time_ns()}"
    step_timings: list[dict] = []

    for ev, tool in steps:
        cmds = reg_map.get((runtime, ev, tool))
        if not cmds:
            continue
        if combo_name == "Read" and runtime == "claude" and ev == "PostToolUse" and tool == "Read":
            # PreToolUse Read in this combo already created the real pending_read ticket
            # for shared_tool_use_id; preserve it instead of reseeding a new ticket.
            before_state = {
                "tool_use_id": shared_tool_use_id,
                "abs_fixture": str((proj / "fixture.txt").resolve()),
            }
        else:
            before_state = prepare_case_state(home, proj, snap, runtime, ev, store_template, name=tool)
            if combo_name in ("Read", "MCP") and ev in ("PreToolUse", "PostToolUse", "preToolUse", "postToolUse"):
                before_state["tool_use_id"] = shared_tool_use_id
        source = "clear" if (combo_name == "ClearToPrompt" and ev == "SessionStart") else "startup"
        payload = build_payload(
            home, proj, local, runtime, ev, tool,
            tool_use_id=before_state.get("tool_use_id"),
            source=source,
        )
        data = json.dumps(payload).encode("utf-8")
        outputs: list[tuple[dict, bytes]] = []
        for hook in cmds:
            s_ns = time.perf_counter_ns()
            try:
                res = subprocess.run(
                    ["/bin/sh", "-c", hook["command"]],
                    cwd=proj,
                    env=env,
                    input=data,
                    capture_output=True,
                    timeout=hook["timeout"],
                )
                e_ns = time.perf_counter_ns()
                outputs.append((hook, res.stdout))
            except subprocess.TimeoutExpired:
                e_ns = time.perf_counter_ns()
                timed_out = True
                outputs.append((hook, b""))
            dur = max(1, e_ns - s_ns)
            sum_ns += dur
            if not (runtime == "claude" and hook.get("async") is True):
                blocked_intervals.append((s_ns, e_ns))
            step_timings.append({
                "event": ev, "tool": tool or "-", "async": bool(hook.get("async")),
                "duration_ns": dur,
            })
        if verify_effects:
            try:
                if combo_name == "ClearToPrompt" and ev == "SessionStart":
                    from pathlib import Path as _P
                    import sys as _sys
                    _sd = str((root / "skills/token-optimizer/scripts").resolve())
                    if _sd not in _sys.path:
                        _sys.path.insert(0, _sd)
                    import hook_state_markers as _hsm
                    from bench_hook_fixtures_r7 import SID as _SID
                    gen = _hsm.read_reset_generation(snap, _SID)
                    assert gen > 0, f"ClearToPrompt SessionStart(clear) did not publish reset generation: {gen}"
                else:
                    verify_case_effects(
                        home, snap, runtime, ev, tool, outputs,
                        is_cold=(cohort != "warm"), before_state=before_state,
                    )
            except Exception as exc:
                effect_ok = False
                effect_err = f"{ev}/{tool}: {exc}"

    union_ns = merge_intervals_ns(blocked_intervals) if blocked_intervals else sum_ns
    return {
        "record_type": "event",
        "event_id": f"{runtime}:{combo_name}:{size}:{cohort}:c{concurrency}:w{worker_idx}:s{seed}:i{sample_idx}",
        "runtime": runtime,
        "combo": combo_name,
        "size": size,
        "state": cohort,
        "seed": seed,
        "sample_index": sample_idx,
        "concurrency": concurrency,
        "worker_index": worker_idx,
        "sum_ns": max(1, sum_ns),
        "union_blocked_ns": max(1, union_ns),
        "steps": step_timings,
        "effect_verified": effect_ok,
        "effect_error": effect_err,
        "fallback_activated": False,
        "timed_out": timed_out,
        "load_valid": load_valid,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--installed-layout", action="store_true")
    parser.add_argument("--all-registrations", action="store_true")
    parser.add_argument("--states", default="install,upgrade,reboot,clear,warm")
    parser.add_argument("--sizes", default="small,large,unique-large")
    parser.add_argument("--samples", type=int, default=100)
    parser.add_argument("--seeds", default="701,702,703")
    parser.add_argument("--concurrency", default="1,8,32")
    parser.add_argument("--max-start-load-per-core", type=float, default=0.50)
    parser.add_argument("--max-run-load-per-core", type=float, default=0.75)
    parser.add_argument("--verify-effects", action="store_true")
    parser.add_argument("--filter", default="")
    parser.add_argument("--output", type=Path, required=True)
    opts = parser.parse_args(argv)

    root = opts.root.resolve()
    states = [x.strip() for x in opts.states.split(",") if x.strip()]
    sizes = [x.strip() for x in opts.sizes.split(",") if x.strip()]
    seeds = [int(x.strip()) for x in opts.seeds.split(",") if x.strip()]
    concurrencies = [int(x.strip()) for x in opts.concurrency.split(",") if x.strip()]

    start_lpc, cores = host_load_per_core()
    load_valid = start_lpc <= opts.max_start_load_per_core

    opts.output.parent.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(dir=str(ROOT), prefix=".scratch-bench-r7-events-"))
    reg_map: dict[tuple[str, str, str], list[dict]] = {}
    for rt, manifest in registrations(root, scratch):
        for ev, tool, cmds in cases(manifest):
            reg_map[(rt, ev, tool)] = cmds
    store_template = build_populated_store_template(root, scratch / "populated-session.db")

    combo_list = [
        (rt, cname, steps)
        for rt, items in EVENT_COMBOS.items()
        for cname, steps in items
        if not opts.filter or opts.filter in f"{rt}:{cname}"
    ]

    with opts.output.open("w", encoding="utf-8") as out:
        out.write(json.dumps({
            "record_type": "meta",
            "cpu_count": cores,
            "start_load_per_core": round(start_lpc, 4),
            "load_valid": load_valid,
            "scratch": str(scratch),
        }) + "\n")

        for size in sizes:
            logs = {}
            for rt in ("claude", "codex", "cursor"):
                lp = scratch / f"{size}-{rt}.jsonl"
                write_transcript(lp, size, runtime=rt)
                logs[rt] = lp
            for seed in seeds:
                rng = random.Random(seed)
                order = list(combo_list)
                rng.shuffle(order)
                for rt, cname, steps in order:
                    fixture = logs.get(rt, logs["claude"])
                    for state in states:
                        for conc in concurrencies:
                            warm_base = scratch / size / f"s{seed}" / rt / cname / state / f"c{conc}" / "warm_home"
                            if state == "warm":
                                for w in range(max(1, conc)):
                                    run_combo_once(
                                        root, warm_base / f"w{w}", fixture, rt, cname, steps, reg_map,
                                        installed_layout=opts.installed_layout,
                                        cohort="install", size=size, seed=seed, sample_idx=-1,
                                        concurrency=conc, worker_idx=w,
                                        store_template=store_template,
                                        verify_effects=False,
                                        load_valid=load_valid,
                                    )
                            for i in range(opts.samples):
                                base = warm_base if state == "warm" else (scratch / size / f"s{seed}" / rt / cname / state / f"c{conc}" / str(i))
                                if conc <= 1:
                                    rec = run_combo_once(
                                        root, base / "w0", fixture, rt, cname, steps, reg_map,
                                        installed_layout=opts.installed_layout,
                                        cohort=state, size=size, seed=seed, sample_idx=i,
                                        concurrency=conc, worker_idx=0,
                                        store_template=store_template,
                                        verify_effects=opts.verify_effects,
                                        load_valid=load_valid,
                                    )
                                    out.write(json.dumps(rec) + "\n")
                                else:
                                    with ThreadPoolExecutor(max_workers=conc) as pool:
                                        futs = [
                                            pool.submit(
                                                run_combo_once,
                                                root, base / f"w{w}", fixture, rt, cname, steps, reg_map,
                                                installed_layout=opts.installed_layout,
                                                cohort=state, size=size, seed=seed, sample_idx=i,
                                                concurrency=conc, worker_idx=w,
                                                store_template=store_template,
                                                verify_effects=opts.verify_effects,
                                                load_valid=load_valid,
                                            )
                                            for w in range(conc)
                                        ]
                                        for f in futs:
                                            out.write(json.dumps(f.result()) + "\n")
                                out.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
