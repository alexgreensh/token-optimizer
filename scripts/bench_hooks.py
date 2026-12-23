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

try:
    from bench_hooks_fixtures import (  # noqa: E402
        DECISION_TEXT,
        EXPECTED_BENCHMARK_CASES as _FIXTURES_EXPECTED_CASES,
        FIXTURE_CODE,
        FIXTURE_NAME,
        SID,
        build_payload,
        build_populated_store_template,
        nearest_rank_p95,
        prepare_case_state,
        seed_prior_checkpoint,
        validate_benchmark_rows as _legacy_validate_benchmark_rows,
        verify_case_effects as _legacy_verify_case_effects,
        write_transcript,
    )
except ImportError:
    from bench_hook_fixtures_r7 import (  # noqa: E402
        DECISION_TEXT,
        EXPECTED_BENCHMARK_CASES as _FIXTURES_EXPECTED_CASES,
        FIXTURE_CODE,
        FIXTURE_NAME,
        SID,
        build_payload,
        build_populated_store_template,
        nearest_rank_p95,
        prepare_case_state,
        seed_prior_checkpoint,
        verify_case_effects as _legacy_verify_case_effects,
        write_transcript,
    )
    _legacy_validate_benchmark_rows = None

from bench_hook_fixtures_r7 import (  # noqa: E402
    prepare_case_state as _r7_prepare_case_state,
    verify_case_effects as _r7_verify_case_effects,
)
from check_hook_speed import validate_legacy_benchmark_rows as validate_benchmark_rows  # noqa: E402


def verify_case_effects(home, snap, runtime, event, name, outputs, *,
                        is_cold=True, before_state=None):
    return _r7_verify_case_effects(
        home, snap, runtime, event, name, outputs,
        is_cold=is_cold, before_state=before_state,
    )

# Independent pinned registration inventory committed directly into bench_hooks.py
# (49 total cases: 47 blocking [188 rows] + 2 async-only Claude PreToolUse Agent/Task).
EXPECTED_BENCHMARK_CASES: tuple[tuple[str, str, str], ...] = (
    # Claude Code (26: 24 blocking + 2 async-only)
    ("claude", "PreToolUse", "Agent"),
    ("claude", "PreToolUse", "Read"),
    ("claude", "PreToolUse", "Task"),
    ("claude", "PreToolUse", "mcp__fixture__lookup"),
    ("claude", "PreCompact", ""),
    ("claude", "SessionStart", ""),
    ("claude", "SubagentStart", ""),
    ("claude", "Stop", ""),
    ("claude", "SessionEnd", ""),
    ("claude", "StopFailure", ""),
    ("claude", "UserPromptSubmit", ""),
    ("claude", "PostToolUse", "Agent"),
    ("claude", "PostToolUse", "Bash"),
    ("claude", "PostToolUse", "Edit"),
    ("claude", "PostToolUse", "Glob"),
    ("claude", "PostToolUse", "Grep"),
    ("claude", "PostToolUse", "MultiEdit"),
    ("claude", "PostToolUse", "NotebookEdit"),
    ("claude", "PostToolUse", "PowerShell"),
    ("claude", "PostToolUse", "Read"),
    ("claude", "PostToolUse", "Write"),
    ("claude", "PostToolUse", "mcp__fixture__lookup"),
    ("claude", "PostToolUseFailure", "Bash"),
    ("claude", "PostToolUseFailure", "PowerShell"),
    ("claude", "PostCompact", ""),
    ("claude", "CwdChanged", ""),
    # Codex (7)
    ("codex", "Stop", ""),
    ("codex", "SessionStart", ""),
    ("codex", "UserPromptSubmit", ""),
    ("codex", "SubagentStart", ""),
    ("codex", "SubagentStop", ""),
    ("codex", "PostToolUse", "Bash"),
    ("codex", "PreToolUse", "Bash"),
    # Cursor (12)
    ("cursor", "sessionStart", ""),
    ("cursor", "preToolUse", "Read"),
    ("cursor", "preToolUse", "Shell"),
    ("cursor", "postToolUse", ""),
    ("cursor", "preCompact", ""),
    ("cursor", "stop", ""),
    ("cursor", "sessionEnd", ""),
    ("cursor", "afterAgentResponse", ""),
    ("cursor", "postToolUseFailure", ""),
    ("cursor", "afterShellExecution", ""),
    ("cursor", "subagentStart", ""),
    ("cursor", "subagentStop", ""),
    # Antigravity (4)
    ("antigravity", "PreToolUse", "run_command"),
    ("antigravity", "SessionStart", ""),
    ("antigravity", "PreInvocation", ""),
    ("antigravity", "Stop", ""),
)
assert EXPECTED_BENCHMARK_CASES == _FIXTURES_EXPECTED_CASES, (
    "bench_hooks.EXPECTED_BENCHMARK_CASES diverged from bench_hooks_fixtures"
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


def _place_transcript(log: Path, local: Path, proj: Path) -> None:
    """Put the transcript where the host keeps it, naming this sample's project.

    A restore only happens in the folder the session's own log names, and the
    seeded logs name a placeholder folder.
    """
    named, own = '"cwd": "/work/fixture"', '"cwd": ' + json.dumps(str(proj))
    with Path(log).open(encoding="utf-8") as src:
        if named not in src.readline():
            os.link(log, local)
            return
        src.seek(0)
        with local.open("w", encoding="utf-8") as out:
            out.writelines(line.replace(named, own) for line in src)


def _resolved_snap_dir(home: Path, runtime: str, installed_layout: bool) -> Path:
    if not installed_layout:
        return home / "snapshots"
    if runtime == "claude":
        return home / ".claude" / "plugins" / "data" / "token-optimizer-marketplace" / "data"
    base = ".gemini" if runtime == "antigravity" else ("." + runtime)
    return home / base / "_backups" / "token-optimizer"


def sample(root, home, log, runtime, event, name, commands, profile=False,
           store_template=None, is_cold=True, verify_effects=True,
           installed_layout=False):
    snap = _resolved_snap_dir(home, runtime, installed_layout)
    proj = home / "project"
    # Checkpoint capture rejects symlinks and paths outside the runtime's
    # session root. Logs without a folder name are hard links, to save space.
    local = home / ("." + runtime) / "projects" / "fixture" / (SID + ".jsonl")
    if runtime == "codex":
        local = home / ".codex/sessions/2026/12/20" / ("rollout-2026-12-20T10-00-00-" + SID + ".jsonl")
    if not home.exists():
        snap.mkdir(parents=True)
        proj.mkdir(parents=True)
        local.parent.mkdir(parents=True)
        _place_transcript(log, local, proj)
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
    before_state = _r7_prepare_case_state(home, proj, snap, runtime, event, store_template, name=name)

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


def _loadavg_str() -> str:
    if hasattr(os, "getloadavg"):
        try:
            a, b, c = os.getloadavg()
            return f"{a:.2f} {b:.2f} {c:.2f}"
        except OSError:
            pass
    return "n/a"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("-n", type=int, default=30)
    parser.add_argument("--check-budget", type=float)
    parser.add_argument("--max-event-ms", type=float, default=200.0)
    parser.add_argument("--filter", default="", help="Diagnostic substring filter on runtime:event:tool (disallowed with --check-budget)")
    parser.add_argument("--profile", action="store_true", help="collect -X importtime separately")
    parser.add_argument(
        "--installed-layout",
        action="store_true",
        help="run without TOKEN_OPTIMIZER_SNAPSHOT_DIR in an installed-plugin home layout",
    )
    opts = parser.parse_args()
    if opts.n < 1 or (opts.profile and opts.check_budget is not None):
        parser.error("use positive N and separate profiling from budget checks")
    if opts.filter and opts.check_budget is not None:
        parser.error("--filter cannot be combined with --check-budget")
    root = opts.root.resolve()
    scratch = Path(tempfile.mkdtemp(dir=str(ROOT), prefix=".scratch-bench-hooks-"))
    print("Scratch", scratch, flush=True)
    cores = max(1, os.cpu_count() or 1)
    lpc_start = (os.getloadavg()[0] / float(cores)) if hasattr(os, "getloadavg") else 0.0
    print(f"LoadStart {_loadavg_str()} LoadPerCore {lpc_start:.3f} Cores {cores} Layout {'installed' if opts.installed_layout else 'override'} N {opts.n}", flush=True)
    entries = [(runtime, *case) for runtime, manifest in registrations(root, scratch)
               for case in cases(manifest)]
    if opts.filter:
        entries = [e for e in entries if opts.filter in f"{e[0]}:{e[1]}:{e[2]}"]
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
                           store_template=store_template, is_cold=True,
                           installed_layout=opts.installed_layout)
                values = [
                    sample(root, base if state == "warm" else base / str(i),
                           fixture, *case, profile=opts.profile,
                           store_template=store_template, is_cold=(state == "cold"),
                           installed_layout=opts.installed_layout)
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
    lpc_end = (os.getloadavg()[0] / float(cores)) if hasattr(os, "getloadavg") else 0.0
    print(f"LoadEnd {_loadavg_str()} LoadPerCore {lpc_end:.3f}", flush=True)
    blocking_p95s = [r["p95_ms"] for r in rows if r["p50_ms"] > 0 or r["max_ms"] > 0]
    async_p95s = [r["async_p95_ms"] for r in rows if r["async_p50_ms"] > 0 or r["async_max_ms"] > 0]
    blk_ok = sum(1 for v in blocking_p95s if v <= 40.0)
    asy_ok = sum(1 for v in async_p95s if v <= 40.0)
    med_p95 = statistics.median(blocking_p95s) if blocking_p95s else 0.0
    worst_p95 = max(blocking_p95s + async_p95s) if (blocking_p95s or async_p95s) else 0.0
    max_comb = max((r["max_ms"] + r["async_max_ms"] for r in rows), default=0.0)
    print(
        f"Summary blocking<=40ms {blk_ok}/{len(blocking_p95s)} "
        f"async<=40ms {asy_ok}/{len(async_p95s)} "
        f"median_p95={med_p95:.3f}ms worst_p95={worst_p95:.3f}ms "
        f"max_combined={max_comb:.3f}ms",
        flush=True,
    )
    if opts.filter:
        return 0
    ok, failures = validate_benchmark_rows(
        rows,
        EXPECTED_BENCHMARK_CASES,
        budget_ms=opts.check_budget,
        max_event_ms=opts.max_event_ms if opts.check_budget is not None else None,
    )
    if not ok:
        for msg in failures:
            print("FAIL:", msg, file=sys.stderr, flush=True)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
