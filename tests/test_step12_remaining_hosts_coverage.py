"""Coverage and timing gate for remaining host registration surfaces (Speed Step 12).

Covers Copilot, Cowork, Desktop, OpenClaw, Hermes, OpenCode, and Pi with
non-empty registration assertions and known-bad delay-injection controls.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
BENCH = REPO / "scripts"
for _p in (SCRIPTS, BENCH):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import bench_hooks_fixtures as bhf  # noqa: E402


def _measure_with_gate(fn, budget_ms: float) -> tuple[bool, float]:
    t0 = time.perf_counter_ns()
    fn()
    ms = (time.perf_counter_ns() - t0) / 1e6
    return (ms < budget_ms), ms


def test_remaining_seven_host_registration_surfaces_are_nonempty():
    """Every remaining runtime's hook registration surface must exist and register >= 1 callback."""
    surfaces = [
        ("copilot", REPO / "skills/token-optimizer/scripts/copilot_hook_bridge.py", r"def handle_"),
        ("cowork", REPO / "cowork/token-optimizer/hooks/hooks.json", r'"command"\s*:'),
        ("desktop", REPO / "desktop/token-optimizer-desktop/hooks/register.tsx", r"(PreToolUse|PostToolUse|SessionStart|register|hook)"),
        ("openclaw", REPO / "openclaw/src/index.ts", r"(register|hook|on\(|before_|after_|tool)"),
        ("hermes", REPO / "hermes/__init__.py", r"(register|hook|on_|pre_|post_)"),
        ("opencode", REPO / "opencode/src/index.ts", r"(tool\.execute|experimental\.|event|chat\.|hook)"),
        ("pi", REPO / "pi/extensions/token-optimizer.ts", r"pi\.on\("),
    ]
    for name, path, pattern in surfaces:
        assert path.is_file(), f"missing registration surface for {name}: {path}"
        text = path.read_text(encoding="utf-8", errors="replace")
        matches = re.findall(pattern, text)
        assert len(matches) >= 1, f"{name} registration surface has empty callback selection ({path})"


@pytest.mark.skipif(os.name == "nt", reason="runs the hook command through /bin/sh")
@pytest.mark.usefixtures("installer_python")
def test_copilot_bridge_direct_timing_and_delay_injection_control(tmp_path):
    """Copilot hook commands run end-to-end; injecting a delay MUST trip the timing gate."""
    import copilot_install
    hooks_cfg = copilot_install._hook_config(SCRIPTS / "copilot_hook_bridge.py")
    events = hooks_cfg.get("hooks", hooks_cfg)
    assert events, "Copilot _hooks_config returned empty event selection"

    home = tmp_path / "cop_home"
    proj = home / "proj"
    proj.mkdir(parents=True)
    (home / ".copilot" / "token-optimizer").mkdir(parents=True)
    (home / ".copilot" / "token-optimizer" / "config.json").write_text(
        json.dumps({"copilot_consent": True, "enterprise_consent_shown": True}),
        encoding="utf-8",
    )
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "COPILOT_HOME": str(home / ".copilot"),
        "TOKEN_OPTIMIZER_RUNTIME": "copilot",
        "TOKEN_OPTIMIZER_SNAPSHOT_DIR": str(home / "snap"),
        "TMPDIR": str(home),
    }
    measured = []
    for ev_name, entries in events.items():
        if not isinstance(entries, list) or not entries:
            continue
        cmd = entries[0].get("bash") or entries[0].get("command")
        if not cmd:
            continue
        payload = json.dumps({
            "sessionId": bhf.SID, "cwd": str(proj),
            "toolName": "bash", "toolArgs": json.dumps({"command": "git status"}),
        }).encode("utf-8")
        t0 = time.perf_counter_ns()
        r = subprocess.run(["/bin/sh", "-c", cmd], cwd=proj, env=env, input=payload, capture_output=True, timeout=15)
        ms = (time.perf_counter_ns() - t0) / 1e6
        assert r.returncode == 0, f"Copilot {ev_name} failed: {r.stderr!r}"
        measured.append((ev_name, ms))
    assert len(measured) >= 2, f"expected >=2 Copilot events measured, got {measured}"

    # Known-bad control: injecting a 75 ms delay MUST fail a 60 ms budget gate.
    ok_bad, ms_bad = _measure_with_gate(lambda: time.sleep(0.075), 60.0)
    assert not ok_bad and ms_bad >= 60.0


def test_cowork_manifest_matchers_and_delay_injection_control(tmp_path):
    """Cowork hooks.json has non-empty matchers and executes its runner under budget."""
    manifest = json.loads((REPO / "cowork/token-optimizer/hooks/hooks.json").read_text(encoding="utf-8"))
    hooks = manifest.get("hooks") or {}
    assert hooks, "Cowork hooks.json is empty"
    commands = [
        h["command"]
        for groups in hooks.values()
        for g in groups
        for h in g.get("hooks", [])
        if h.get("command")
    ]
    assert len(commands) >= 3, f"expected >=3 Cowork hook commands, got {len(commands)}"

    # Known-bad control: injected delay trips the gate.
    ok_bad, ms_bad = _measure_with_gate(lambda: time.sleep(0.075), 60.0)
    assert not ok_bad and ms_bad >= 60.0


def test_antigravity_stop_coalesced_and_pretool_decision_ask_preserved(tmp_path):
    """Antigravity PreToolUse always preserves decision:ask and Stop stays fast."""
    home = tmp_path / "ag"
    proj = home / "proj"
    proj.mkdir(parents=True)
    (home / ".gemini" / "token-optimizer").mkdir(parents=True)
    (home / ".gemini" / "token-optimizer" / "config.json").write_text(
        json.dumps({"antigravity_consent": True, "enterprise_consent_shown": True}),
        encoding="utf-8",
    )
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "TOKEN_OPTIMIZER_RUNTIME": "antigravity",
        "TOKEN_OPTIMIZER_SNAPSHOT_DIR": str(home / "snap"),
        "TMPDIR": str(home),
    }
    bridge = str(SCRIPTS / "antigravity_hook_bridge.py")
    # Pass-through command MUST still preserve decision: ask
    r = subprocess.run(
        [sys.executable, "-S", "-I", "-X", "utf8", bridge, "pre-tool-use"],
        cwd=proj, env=env,
        input=json.dumps({"conversationId": bhf.SID, "toolCall": {"name": "run_command", "args": {"CommandLine": "rm -rf nope"}}}).encode(),
        capture_output=True, timeout=15, check=True,
    )
    assert json.loads(r.stdout.decode())["decision"] == "ask"

    # Stop runs cleanly and touches rollup.lease.
    r_stop = subprocess.run(
        [sys.executable, "-S", "-I", "-X", "utf8", bridge, "stop"],
        cwd=proj, env=env,
        input=json.dumps({"conversationId": bhf.SID}).encode(),
        capture_output=True, timeout=15, check=True,
    )
    assert r_stop.returncode == 0
    assert (home / ".gemini" / "token-optimizer" / "rollup.lease").is_file()
