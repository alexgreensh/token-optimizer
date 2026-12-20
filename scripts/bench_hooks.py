#!/usr/bin/env python3
"""Time installed manifest commands. Run with --root PATH for a baseline checkout.

Cold means fresh HOME and snapshot state per sample. Warm reuses one primed
home per event and size. Neither evicts the OS page cache. Execute and check
async commands too, but report their durations separately from blocking time.
Keep the printed scratch directory until detached workers finish. The large
fixtures share hard links. Run on an isolated offline benchmark worker.
"""
import argparse
import json
import math
import os
from pathlib import Path
import re
import statistics
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
SID = "c7d694cd-6364-4d28-bb7c-83918419b018"


def registrations(root, scratch):
    yield "claude", json.loads((root / "hooks/hooks.json").read_text())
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
    result = subprocess.check_output([sys.executable, "-B", "-c", code, str(scripts)],
        cwd=scratch, env=dict(HOME=str(scratch), PATH=os.environ["PATH"],
                              TOKEN_OPTIMIZER_SNAPSHOT_DIR=str(scratch / "setup")))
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
    return statistics.median(samples), sorted(samples)[math.ceil(.95 * len(samples))-1], max(samples)


def transcript(path, large, codex=False):
    stamp = "2026-12-20T10:00:00Z"
    content = "fixture " * 512
    row = dict(type="user", sessionId=SID, timestamp=stamp, message=dict(role="user", content=content))
    if codex:
        row = dict(type="event_msg", timestamp=stamp, payload=dict(type="user_message", message=content))
    line = json.dumps(row) + "\n"
    with path.open("w") as out:
        if codex:
            out.write(json.dumps(dict(type="session_meta", timestamp=stamp, payload=dict(id=SID))) + "\n")
        for _ in range(13000 if large else 2):
            out.write(line)


def sample(root, home, log, runtime, event, name, commands, profile=False):
    snap = home / "snapshots"
    # Checkpoint capture rejects symlinks and paths outside the runtime's
    # session root. Hard links keep the large fixture at one copy per format.
    local = home / ("." + runtime) / "projects" / "fixture" / (SID + ".jsonl")
    if runtime == "codex":
        local = home / ".codex/sessions/2026/12/20" / ("rollout-2026-12-20T10-00-00-" + SID + ".jsonl")
    if not home.exists():
        snap.mkdir(parents=True)
        local.parent.mkdir(parents=True)
        os.link(log, local)
        config = home / (".gemini" if runtime == "antigravity" else "." + runtime) / "token-optimizer"
        config.mkdir(parents=True)
        consent = dict(v5_welcome_shown=True, enterprise_consent_shown=True)
        if runtime == "antigravity":
            consent["antigravity_consent"] = True
        (config / "config.json").write_text(json.dumps(consent))
        (home / "fixture.txt").write_text("hello\n")
    env = dict(PATH=os.environ["PATH"], HOME=str(home),
               TOKEN_OPTIMIZER_SNAPSHOT_DIR=str(snap), TMPDIR=str(home))
    if runtime == "claude":
        env.update(CLAUDE_PLUGIN_ROOT=str(root), CLAUDE_CONFIG_DIR=str(home / ".claude"),
                   CLAUDE_PROJECT_DIR=str(home))
    elif runtime == "codex":
        env["CODEX_HOME"] = str(home / ".codex")
    if profile:
        env["PYTHONPROFILEIMPORTTIME"] = "1"
    args = dict(file_path=str(home / "fixture.txt"), command="echo hello", pattern="hello",
                prompt="Inspect fixture", description="fixture", subagent_type="Explore")
    payload = dict(session_id=SID, conversation_id=SID, workspace_roots=[str(home)],
                           cwd=str(home), hook_event_name=event, tool_use_id="fixture-%s" % time.time_ns(),
                           transcript_path=str(local), source="startup", trigger="auto",
                           prompt="Inspect fixture", tool_name=name or "Shell", tool_input=args,
                           tool_response=dict(stdout="hello", content="hello"),
                           error="Exit code 1\nfixture failure", reason="exit")
    if runtime == "antigravity":
        payload = dict(conversationId=SID, invocationNum=1, workspacePaths=[str(home)],
                       toolCall=dict(name=name, args=dict(CommandLine="git status")))
    data = json.dumps(payload).encode()
    elapsed = background = 0
    for i, hook in enumerate(commands):
        start = time.perf_counter_ns()
        result = subprocess.run(["/bin/sh", "-c", hook["command"]], cwd=home, env=env,
                                input=data, capture_output=True, timeout=hook["timeout"])
        duration = time.perf_counter_ns() - start
        if runtime == "claude" and hook.get("async") is True:
            background += duration
        else:
            elapsed += duration
        result.check_returncode()
        if runtime == "claude" and event == "PreToolUse" and name.startswith("mcp__"):
            assert json.loads(result.stdout)["hookSpecificOutput"]["hookEventName"] == event
        if runtime == "claude" and "dynamic-compact-instructions" in hook["command"]:
            assert b"COMPACTION GUIDANCE" in result.stdout
        if runtime == "antigravity" and event == "PreToolUse":
            assert json.loads(result.stdout).get("decision")
        if result.stderr:
            (home / ("stderr-%d" % i)).write_bytes(result.stderr)
            if any(error in result.stderr for error in
                   (b"Traceback", b"SyntaxError", b"no usable Python")):
                raise RuntimeError(str(home))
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
    print("Runtime Event Tool Size State p50_ms p95_ms max_ms async_p50_ms async_p95_ms async_max_ms")
    failed = False
    for size in ("small", "large"):
        log = scratch / (size + ".jsonl")
        transcript(log, size == "large")
        rollout = scratch / (size + "-codex.jsonl")
        transcript(rollout, size == "large", codex=True)
        for index, case in enumerate(entries):
            fixture = rollout if case[0] == "codex" else log
            for state in ("cold", "warm"):
                base = scratch / size / str(index) / state
                if state == "warm":
                    sample(root, base, fixture, *case, profile=opts.profile)
                values = [sample(root, base if state == "warm" else base / str(i),
                                 fixture, *case, profile=opts.profile) for i in range(opts.n)]
                blocking, background = zip(*values)
                numbers = stats(blocking) + stats(background)
                print(case[0], case[1], case[2] or "-", size, state,
                      *("%.3f" % value for value in numbers), flush=True)
                if opts.check_budget is not None and numbers[1] >= opts.check_budget:
                    failed = True
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
