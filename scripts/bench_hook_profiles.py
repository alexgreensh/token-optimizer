#!/usr/bin/env python3
"""R7 diagnostic profiler for hook importtime, cProfile and audit/syscall counts.

Uses explicit ``-X importtime`` (never ``PYTHONPROFILEIMPORTTIME``, which
isolated Python ignores and which alters MCP preflight routing) and captures
unmodified shell-path timing separately from instrumented runs.
Python 3.9 compatible, stdlib only.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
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
    write_transcript,
)
from bench_hook_matrix import (  # noqa: E402
    cases,
    prepare_home,
    registrations,
)


def _extract_python_target(command: str) -> tuple[str, list[str]] | None:
    """Extract (script_path_or_rel, args) from a hook shell command for diagnostic profiling."""
    import shlex
    def _split_after(marker: str) -> list[str]:
        idx = command.find(marker)
        tail = command[idx + len(marker):].lstrip("\"'").split(";")[0]
        for redir in (">/dev/null", "2>&1"):
            tail = tail.split(redir)[0]
        return shlex.split(tail.strip())

    if "hooks/run.py" in command:
        toks = _split_after("hooks/run.py")
        if toks:
            return "hooks/run.py", toks
    for bridge in ("cursor_hook_bridge.py", "antigravity_hook_bridge.py", "codex_hook_bridge.py"):
        if bridge in command:
            return f"skills/token-optimizer/scripts/{bridge}", _split_after(bridge)
    return None


def _profile_one(
    root: Path,
    scratch: Path,
    log: Path,
    runtime: str,
    event: str,
    tool: str,
    commands: list[dict],
    *,
    installed_layout: bool,
    state: str,
    size: str,
    store_template: Path | None,
    do_importtime: bool,
    do_cprofile: bool,
    do_syscalls: bool,
) -> dict:
    # 1. Unmodified shell-path timing (separate from instrumented runs).
    unmod_home = scratch / "unmod" / f"{runtime}-{event}-{tool or 'none'}-{size}-{state}"
    snap, proj, local = prepare_home(root, unmod_home, log, runtime, installed_layout, state)
    before = prepare_case_state(unmod_home, proj, snap, runtime, event, store_template, name=tool)
    env = dict(PATH=os.environ["PATH"], HOME=str(unmod_home), TMPDIR=str(unmod_home))
    if not installed_layout:
        env["TOKEN_OPTIMIZER_SNAPSHOT_DIR"] = str(snap)
    if runtime == "claude":
        env.update(CLAUDE_PLUGIN_ROOT=str(root), CLAUDE_CONFIG_DIR=str(unmod_home / ".claude"),
                   CLAUDE_PROJECT_DIR=str(proj), TOKEN_OPTIMIZER_CODEMAP_HINT="1")
    elif runtime == "codex":
        env["CODEX_HOME"] = str(unmod_home / ".codex")
    payload = build_payload(unmod_home, proj, local, runtime, event, tool,
                            tool_use_id=before.get("tool_use_id"))
    data = json.dumps(payload).encode("utf-8")

    shell_timings_ms: list[float] = []
    for hook in commands:
        t0 = time.perf_counter_ns()
        subprocess.run(["/bin/sh", "-c", hook["command"]], cwd=proj, env=env,
                       input=data, capture_output=True, timeout=hook["timeout"])
        shell_timings_ms.append(round((time.perf_counter_ns() - t0) / 1e6, 3))

    entry = {
        "runtime": runtime,
        "event": event,
        "tool": tool or "-",
        "size": size,
        "state": state,
        "unmodified_shell_ms": shell_timings_ms,
        "importtime_top": [],
        "cprofile_top": [],
        "audit_counts": {},
    }

    target = _extract_python_target(commands[0]["command"]) if commands else None
    if target is None:
        return entry
    target_rel, target_args = target
    target_abs = str(root / target_rel)

    if do_importtime:
        imp_home = scratch / "imp" / f"{runtime}-{event}-{tool or 'none'}-{size}-{state}"
        snap2, proj2, local2 = prepare_home(root, imp_home, log, runtime, installed_layout, state)
        prepare_case_state(imp_home, proj2, snap2, runtime, event, store_template, name=tool)
        env2 = dict(env, HOME=str(imp_home), TMPDIR=str(imp_home))
        if not installed_layout:
            env2["TOKEN_OPTIMIZER_SNAPSHOT_DIR"] = str(snap2)
        if runtime == "claude":
            env2.update(CLAUDE_CONFIG_DIR=str(imp_home / ".claude"), CLAUDE_PROJECT_DIR=str(proj2))
        elif runtime == "codex":
            env2["CODEX_HOME"] = str(imp_home / ".codex")
        p2 = build_payload(imp_home, proj2, local2, runtime, event, tool)
        proc = subprocess.run(
            [sys.executable, "-S", "-I", "-X", "utf8", "-X", "importtime", target_abs, *target_args],
            cwd=proj2, env=env2, input=json.dumps(p2).encode("utf-8"),
            capture_output=True, timeout=30,
        )
        rows = []
        for line in proc.stderr.decode("utf-8", errors="replace").splitlines():
            if line.startswith("import time:"):
                parts = [p.strip() for p in line[len("import time:"):].split("|")]
                if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
                    rows.append((int(parts[1]), int(parts[0]), parts[2]))
        rows.sort(reverse=True)
        entry["importtime_top"] = [
            {"module": m, "cumulative_us": c, "self_us": s} for c, s, m in rows[:15]
        ]

    if do_cprofile or do_syscalls:
        prof_home = scratch / "prof" / f"{runtime}-{event}-{tool or 'none'}-{size}-{state}"
        snap3, proj3, local3 = prepare_home(root, prof_home, log, runtime, installed_layout, state)
        prepare_case_state(prof_home, proj3, snap3, runtime, event, store_template, name=tool)
        env3 = dict(env, HOME=str(prof_home), TMPDIR=str(prof_home))
        if not installed_layout:
            env3["TOKEN_OPTIMIZER_SNAPSHOT_DIR"] = str(snap3)
        if runtime == "claude":
            env3.update(CLAUDE_CONFIG_DIR=str(prof_home / ".claude"), CLAUDE_PROJECT_DIR=str(proj3))
        elif runtime == "codex":
            env3["CODEX_HOME"] = str(prof_home / ".codex")
        p3 = build_payload(prof_home, proj3, local3, runtime, event, tool)
        wrapper = (
            "import cProfile, io, json, pstats, runpy, sys\n"
            "counts = {}\n"
            "def _audit(ev, _args):\n"
            "    if ev in ('open', 'os.stat', 'os.lstat', 'subprocess.Popen', 'sqlite3.connect', 'os.fsync'):\n"
            "        counts[ev] = counts.get(ev, 0) + 1\n"
            "sys.addaudithook(_audit)\n"
            "sys.argv = sys.argv[1:]\n"
            "pr = cProfile.Profile()\n"
            "pr.enable()\n"
            "try:\n"
            "    runpy.run_path(sys.argv[0], run_name='__main__')\n"
            "except SystemExit:\n"
            "    pass\n"
            "pr.disable()\n"
            "st = pstats.Stats(pr)\n"
            "top = sorted(((v[3], v[2], f'{k[0]}:{k[1]}:{k[2]}') for k, v in st.stats.items()), reverse=True)[:12]\n"
            "sys.stderr.write('PROFILE_JSON:' + json.dumps({'counts': counts, 'top': top}) + '\\n')\n"
        )
        proc = subprocess.run(
            [sys.executable, "-S", "-I", "-X", "utf8", "-c", wrapper, target_abs, *target_args],
            cwd=proj3, env=env3, input=json.dumps(p3).encode("utf-8"),
            capture_output=True, timeout=30,
        )
        for line in proc.stderr.decode("utf-8", errors="replace").splitlines():
            if line.startswith("PROFILE_JSON:"):
                try:
                    info = json.loads(line[len("PROFILE_JSON:"):])
                    if do_syscalls:
                        entry["audit_counts"] = info.get("counts", {})
                    if do_cprofile:
                        entry["cprofile_top"] = [
                            {"cum_s": round(c, 5), "self_s": round(s, 5), "fn": fn}
                            for c, s, fn in info.get("top", [])
                        ]
                except ValueError:
                    pass
    return entry


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--installed-layout", action="store_true")
    parser.add_argument("--all-registrations", action="store_true")
    parser.add_argument("--states", default="install,upgrade,reboot,clear,warm")
    parser.add_argument("--sizes", default="small,large,unique-large")
    parser.add_argument("--importtime", action="store_true")
    parser.add_argument("--cprofile", action="store_true")
    parser.add_argument("--syscalls", action="store_true")
    parser.add_argument("--filter", default="")
    parser.add_argument("--output", type=Path, required=True)
    opts = parser.parse_args(argv)

    root = opts.root.resolve()
    states = [x.strip() for x in opts.states.split(",") if x.strip()]
    sizes = [x.strip() for x in opts.sizes.split(",") if x.strip()]

    opts.output.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(dir=str(ROOT), prefix=".scratch-bench-r7-profiles-"))
    entries = [
        (rt, *case)
        for rt, manifest in registrations(root, scratch)
        for case in cases(manifest)
    ]
    if opts.filter:
        entries = [e for e in entries if opts.filter in f"{e[0]}:{e[1]}:{e[2]}"]
    store_template = build_populated_store_template(root, scratch / "populated-session.db")

    results = []
    for size in sizes:
        logs = {}
        for rt in ("claude", "codex", "cursor"):
            lp = scratch / f"{size}-{rt}.jsonl"
            write_transcript(lp, size, runtime=rt)
            logs[rt] = lp
        for rt, ev, tool, cmds in entries:
            fixture = logs.get(rt, logs["claude"])
            for state in states:
                rec = _profile_one(
                    root, scratch, fixture, rt, ev, tool, cmds,
                    installed_layout=opts.installed_layout,
                    state=state, size=size, store_template=store_template,
                    do_importtime=opts.importtime,
                    do_cprofile=opts.cprofile,
                    do_syscalls=opts.syscalls,
                )
                results.append(rec)

    out_file = opts.output / "profiles.json"
    out_file.write_text(json.dumps({"profiles": results}, indent=2), encoding="utf-8")
    print(f"Wrote {len(results)} profile entries to {out_file}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
