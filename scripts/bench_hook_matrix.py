#!/usr/bin/env python3
"""R7 hook latency matrix runner with paired baseline/candidate sampling and load control.

Emits raw nanosecond JSONL records for scripts/check_hook_speed.py across
installed/override layouts, four runtimes, five cohorts, three fixture sizes,
and independent seeded repetitions. Python 3.9 compatible, stdlib only.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import random
import re
import subprocess
import sys
import tempfile
import time

try:
    import resource
except ImportError:  # Windows: this module still loads there, for its fixtures and arithmetic
    resource = None

ROOT = Path(__file__).resolve().parents[1]
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from bench_hook_fixtures_r7 import (  # noqa: E402
    FIXTURE_CODE,
    FIXTURE_NAME,
    SID,
    build_payload,
    build_populated_store_template,
    prepare_case_state,
    seed_cohort_state,
    seed_prior_checkpoint,
    verify_case_effects,
    write_transcript,
)


def host_load_per_core() -> tuple[float, int]:
    cores = max(1, os.cpu_count() or 1)
    if hasattr(os, "getloadavg"):
        try:
            return os.getloadavg()[0] / float(cores), cores
        except OSError:
            pass
    return 0.0, cores


def git_rev_short(root: Path) -> str:
    try:
        out = subprocess.check_output(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        return out
    except Exception:
        return "unknown"


def file_sha256(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    except OSError:
        return "unknown"


def registrations(root: Path, scratch: Path):
    yield "claude", json.loads((root / "hooks/hooks.json").read_text(encoding="utf-8"))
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
                 TOKEN_OPTIMIZER_SNAPSHOT_DIR=str(scratch / "setup"),
                 # The installers refuse a Python others can write to; whoever
                 # runs this from one names a trusted one.
                 TOKEN_OPTIMIZER_PYTHON=os.environ.get("TOKEN_OPTIMIZER_PYTHON", "")),
    )
    for runtime, events in json.loads(result).items():
        for event, groups in events.items():
            events[event] = [g if "hooks" in g else
                             {"matcher": g.get("matcher", ""), "hooks": [g]} for g in groups]
        yield runtime, {"hooks": events}


def cases(manifest: dict):
    if not manifest.get("hooks"):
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


def resolved_snap_dir(home: Path, runtime: str, installed_layout: bool) -> Path:
    if not installed_layout:
        return home / "snapshots"
    if runtime == "claude":
        return home / ".claude" / "plugins" / "data" / "token-optimizer-marketplace" / "data"
    base = ".gemini" if runtime == "antigravity" else ("." + runtime)
    return home / base / "_backups" / "token-optimizer"


def prepare_home(root: Path, home: Path, log: Path, runtime: str,
                 installed_layout: bool, cohort: str) -> tuple[Path, Path, Path]:
    snap = resolved_snap_dir(home, runtime, installed_layout)
    proj = home / "project"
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
        if installed_layout and runtime == "claude":
            plugins_dir = home / ".claude" / "plugins"
            plugins_dir.mkdir(parents=True, exist_ok=True)
            (plugins_dir / "installed_plugins.json").write_text(
                json.dumps({"plugins": {"token-optimizer@marketplace": [{"installPath": str(root)}]}}),
                encoding="utf-8",
            )
        (proj / FIXTURE_NAME).write_text(FIXTURE_CODE, encoding="utf-8")
        (proj / "fixture_module.py").write_text(FIXTURE_CODE, encoding="utf-8")
        seed_prior_checkpoint(home, proj, runtime)
        seed_cohort_state(home, proj, snap, runtime, cohort)
    return snap, proj, local


def run_hook_sample(
    root: Path,
    home: Path,
    log: Path,
    runtime: str,
    event: str,
    name: str,
    commands: list[dict],
    *,
    layout: str,
    cohort: str,
    size: str,
    seed: int,
    sample_idx: int,
    store_template: Path | None,
    verify_effects: bool,
    reboot_verified: bool,
    load_valid: bool,
    parity_ok: bool = True,
) -> list[dict]:
    installed_layout = (layout == "installed")
    is_cold = (cohort != "warm")
    snap, proj, local = prepare_home(root, home, log, runtime, installed_layout, cohort)
    before_state = prepare_case_state(home, proj, snap, runtime, event, store_template, name=name)

    env = dict(PATH=os.environ["PATH"], HOME=str(home), TMPDIR=str(home))
    if not installed_layout:
        env["TOKEN_OPTIMIZER_SNAPSHOT_DIR"] = str(snap)
    if runtime == "claude":
        env.update(CLAUDE_PLUGIN_ROOT=str(root), CLAUDE_CONFIG_DIR=str(home / ".claude"),
                   CLAUDE_PROJECT_DIR=str(proj))
        if event == "SubagentStart":
            env["TOKEN_OPTIMIZER_CODEMAP_HINT"] = "1"
    elif runtime == "codex":
        env["CODEX_HOME"] = str(home / ".codex")

    source = "clear" if (cohort == "clear" and event == "SessionStart") else "startup"
    payload = build_payload(home, proj, local, runtime, event, name,
                            tool_use_id=before_state.get("tool_use_id"), source=source)
    data = json.dumps(payload).encode("utf-8")

    outputs: list[tuple[dict, bytes]] = []
    blocking_ns = 0
    async_ns = 0
    cpu_before = resource.getrusage(resource.RUSAGE_CHILDREN)
    stderr_ok = True
    timed_out = False
    rc = 0
    for i, hook in enumerate(commands):
        start = time.perf_counter_ns()
        try:
            result = subprocess.run(
                ["/bin/sh", "-c", hook["command"]],
                cwd=proj,
                env=env,
                input=data,
                capture_output=True,
                timeout=hook["timeout"],
            )
            dur = time.perf_counter_ns() - start
            rc = result.returncode
            if result.stderr and any(
                err in result.stderr for err in (b"Traceback", b"SyntaxError", b"no usable Python")
            ):
                stderr_ok = False
            outputs.append((hook, result.stdout))
        except subprocess.TimeoutExpired:
            dur = time.perf_counter_ns() - start
            timed_out = True
            rc = 124
            outputs.append((hook, b""))
        if runtime == "claude" and hook.get("async") is True:
            async_ns += dur
        else:
            blocking_ns += dur

    cpu_after = resource.getrusage(resource.RUSAGE_CHILDREN)
    cpu_ns = int(round(
        ((cpu_after.ru_utime - cpu_before.ru_utime) + (cpu_after.ru_stime - cpu_before.ru_stime)) * 1e9
    ))

    effect_ok = True
    effect_err = ""
    if verify_effects:
        try:
            verify_case_effects(home, snap, runtime, event, name, outputs,
                                is_cold=is_cold, before_state=before_state)
        except Exception as exc:
            effect_ok = False
            effect_err = str(exc)

    records: list[dict] = []
    has_blocking = any(not (runtime == "claude" and h.get("async") is True) for h in commands)
    has_async = any(runtime == "claude" and h.get("async") is True for h in commands)
    stdout_len = sum(len(out.strip()) for _, out in outputs)

    base_rec = {
        "record_type": "sample",
        "layout": layout,
        "runtime": runtime,
        "event": event,
        "tool": name or "-",
        "size": size,
        "state": cohort,
        "seed": seed,
        "sample_index": sample_idx,
        "returncode": rc,
        "stderr_ok": stderr_ok,
        "timed_out": timed_out,
        "stdout_len": stdout_len,
        "effect_verified": effect_ok,
        "effect_error": effect_err,
        "fallback_activated": False,
        "load_valid": load_valid,
        "parity_ok": parity_ok,
        "reboot_real": bool(reboot_verified and cohort == "reboot"),
        "cpu_ns": max(0, cpu_ns),
    }
    if has_blocking:
        wall = max(1, blocking_ns)
        records.append({
            **base_rec,
            "sample_id": f"{layout}:{runtime}:{event}:{name or '-'}:{size}:{cohort}:s{seed}:i{sample_idx}:sync",
            "is_async": False,
            "duration_ns": wall,
            "cpu_wall_ratio": round(max(0, cpu_ns) / float(wall), 4),
        })
    if has_async:
        wall = max(1, async_ns)
        records.append({
            **base_rec,
            "sample_id": f"{layout}:{runtime}:{event}:{name or '-'}:{size}:{cohort}:s{seed}:i{sample_idx}:async",
            "is_async": True,
            "duration_ns": wall,
            "cpu_wall_ratio": round(max(0, cpu_ns) / float(wall), 4),
        })
    return records


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--reference-root", type=Path, default=None)
    parser.add_argument("--layouts", default="installed,override")
    parser.add_argument("--runtimes", default="claude,codex,cursor,antigravity")
    parser.add_argument("--states", default="install,upgrade,reboot,clear,warm")
    parser.add_argument("--sizes", default="small,large,unique-large")
    parser.add_argument("--samples", type=int, default=100)
    parser.add_argument("--seeds", default="701,702,703")
    parser.add_argument("--max-start-load-per-core", type=float, default=0.50)
    parser.add_argument("--max-run-load-per-core", type=float, default=0.75)
    parser.add_argument("--verify-effects", action="store_true")
    parser.add_argument("--raw", action="store_true")
    parser.add_argument("--reboot-verified", action="store_true")
    parser.add_argument("--filter", default="", help="Optional substring filter on runtime:event:tool")
    parser.add_argument("--output", type=Path, required=True)
    opts = parser.parse_args(argv)

    root = opts.root.resolve()
    layouts = [x.strip() for x in opts.layouts.split(",") if x.strip()]
    runtimes = {x.strip() for x in opts.runtimes.split(",") if x.strip()}
    states = [x.strip() for x in opts.states.split(",") if x.strip()]
    sizes = [x.strip() for x in opts.sizes.split(",") if x.strip()]
    seeds = [int(x.strip()) for x in opts.seeds.split(",") if x.strip()]

    start_lpc, cores = host_load_per_core()
    load_valid = start_lpc <= opts.max_start_load_per_core
    load_reason = "" if load_valid else f"start load/core {start_lpc:.3f} > {opts.max_start_load_per_core:.3f}"

    opts.output.parent.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(dir=str(ROOT), prefix=".scratch-bench-r7-matrix-"))
    all_entries = [
        (rt, *case)
        for rt, manifest in registrations(root, scratch)
        if rt in runtimes
        for case in cases(manifest)
    ]
    if opts.filter:
        all_entries = [
            e for e in all_entries
            if opts.filter in f"{e[0]}:{e[1]}:{e[2]}"
        ]
    store_template = build_populated_store_template(root, scratch / "populated-session.db")

    last_load_check = time.monotonic()
    peak_lpc = start_lpc
    with opts.output.open("w", encoding="utf-8") as out:
        meta = {
            "record_type": "meta",
            "candidate_sha": git_rev_short(root),
            "reference_sha": git_rev_short(opts.reference_root.resolve()) if opts.reference_root else None,
            "harness_sha": file_sha256(Path(__file__)),
            "os": platform.platform(),
            "cpu_count": cores,
            "python": platform.python_version(),
            "start_load_per_core": round(start_lpc, 4),
            "max_start_load_per_core": opts.max_start_load_per_core,
            "max_run_load_per_core": opts.max_run_load_per_core,
            "load_valid": load_valid,
            "load_reason": load_reason,
            "scratch": str(scratch),
        }
        out.write(json.dumps(meta) + "\n")

        for size in sizes:
            logs = {}
            for rt in ("claude", "codex", "cursor"):
                lp = scratch / f"{size}-{rt}.jsonl"
                write_transcript(lp, size, runtime=rt)
                logs[rt] = lp
            for layout in layouts:
                for seed in seeds:
                    rng = random.Random(seed)
                    order = list(enumerate(all_entries))
                    rng.shuffle(order)
                    for idx, case in order:
                        rt, ev, name, cmds = case
                        fixture = logs.get(rt, logs["claude"])
                        for state in states:
                            base = scratch / size / layout / f"s{seed}" / str(idx) / state
                            if state == "warm":
                                run_hook_sample(
                                    root, base, fixture, rt, ev, name, cmds,
                                    layout=layout, cohort="install", size=size, seed=seed,
                                    sample_idx=-1, store_template=store_template,
                                    verify_effects=opts.verify_effects,
                                    reboot_verified=opts.reboot_verified,
                                    load_valid=load_valid,
                                )
                            for i in range(opts.samples):
                                now_m = time.monotonic()
                                if now_m - last_load_check >= 10.0:
                                    lpc, _ = host_load_per_core()
                                    peak_lpc = max(peak_lpc, lpc)
                                    if lpc > opts.max_run_load_per_core:
                                        load_valid = False
                                        load_reason = f"run load/core {lpc:.3f} > {opts.max_run_load_per_core:.3f}"
                                    last_load_check = now_m
                                home = base if state == "warm" else base / str(i)
                                recs = run_hook_sample(
                                    root, home, fixture, rt, ev, name, cmds,
                                    layout=layout, cohort=state, size=size, seed=seed,
                                    sample_idx=i, store_template=store_template,
                                    verify_effects=opts.verify_effects,
                                    reboot_verified=opts.reboot_verified,
                                    load_valid=load_valid,
                                )
                                for r in recs:
                                    out.write(json.dumps(r) + "\n")
                                out.flush()

        end_lpc, _ = host_load_per_core()
        peak_lpc = max(peak_lpc, end_lpc)
        if end_lpc > opts.max_run_load_per_core:
            load_valid = False
            load_reason = f"end load/core {end_lpc:.3f} > {opts.max_run_load_per_core:.3f}"
        out.write(json.dumps({
            "record_type": "meta",
            "phase": "end",
            "end_load_per_core": round(end_lpc, 4),
            "peak_load_per_core": round(peak_lpc, 4),
            "load_valid": load_valid,
            "load_reason": load_reason,
        }) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
