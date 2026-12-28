"""R7 fail-closed hook speed gate, negative fixtures, boundaries, and strengthened verifiers."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
BENCH = REPO / "scripts"
for _p in (SCRIPTS, BENCH):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import bench_hook_fixtures_r7 as r7f  # noqa: E402
import bench_hooks as bh  # noqa: E402
import check_hook_speed as chs  # noqa: E402


def _make_passing_records(
    *,
    p95_ns: int = 35_000_000,
    p99_ns: int = 45_000_000,
    event_sum_ns: int = 180_000_000,
    include_reboot_real: bool = True,
    cases=None,
) -> tuple[list[dict], list[dict]]:
    """Build synthetic R7 hook and event records with exact nearest-rank p95/p99."""
    use_cases = cases if cases is not None else r7f.EXPECTED_BENCHMARK_CASES
    states = ("install", "upgrade", "reboot", "clear", "warm")
    hooks: list[dict] = [{"record_type": "meta", "load_valid": True}]
    events: list[dict] = [{"record_type": "meta", "load_valid": True}]

    # 100 samples for the first case so 95th and 99th sorted elements equal p95_ns and p99_ns.
    first_case = use_cases[0]
    for st in states:
        for i in range(100):
            if i < 94:
                dur = min(p95_ns, 20_000_000)
            elif i == 94:
                dur = p95_ns
            elif i < 98:
                dur = min(p99_ns, p95_ns)
            elif i == 98:
                dur = p99_ns
            else:
                dur = p99_ns
            hooks.append({
                "record_type": "sample",
                "sample_id": f"installed:{first_case[0]}:{first_case[1]}:{first_case[2] or '-'}:small:{st}:s701:i{i}:sync",
                "layout": "installed",
                "runtime": first_case[0],
                "event": first_case[1],
                "tool": first_case[2] or "-",
                "size": "small",
                "state": st,
                "seed": 701,
                "is_async": first_case in r7f.ASYNC_ONLY_CASES,
                "duration_ns": dur,
                "returncode": 0,
                "stderr_ok": True,
                "timed_out": False,
                "stdout_len": 32,
                "requires_stdout": False,
                "effect_verified": True,
                "fallback_activated": False,
                "load_valid": True,
                "parity_ok": True,
                "reboot_real": bool(include_reboot_real and st == "reboot"),
            })

    # Populate remaining cases so complete inventory passes.
    for rt, ev, tool in use_cases[1:]:
        hooks.append({
            "record_type": "sample",
            "sample_id": f"installed:{rt}:{ev}:{tool or '-'}:small:warm:s701:i0:sync",
            "layout": "installed",
            "runtime": rt,
            "event": ev,
            "tool": tool or "-",
            "size": "small",
            "state": "warm",
            "seed": 701,
            "is_async": (rt, ev, tool) in r7f.ASYNC_ONLY_CASES,
            "duration_ns": min(p95_ns, 25_000_000),
            "returncode": 0,
            "stderr_ok": True,
            "timed_out": False,
            "stdout_len": 32,
            "requires_stdout": False,
            "effect_verified": True,
            "fallback_activated": False,
            "load_valid": True,
            "parity_ok": True,
            "reboot_real": False,
        })

    events.append({
        "record_type": "event",
        "event_id": "claude:Read:small:warm:c1:w0:s701:i0",
        "runtime": "claude",
        "combo": "Read",
        "size": "small",
        "state": "warm",
        "seed": 701,
        "sum_ns": event_sum_ns,
        "union_blocked_ns": min(event_sum_ns, 150_000_000),
        "effect_verified": True,
        "fallback_activated": False,
        "timed_out": False,
        "load_valid": True,
    })
    return hooks, events


# ---------------------------------------------------------------------------
# Exact boundary acceptance (40, 50, 200 ms) and 0.001 ms over-budget rejection
# ---------------------------------------------------------------------------

def test_exact_boundaries_pass_and_one_microsecond_over_fails():
    hooks_ok, events_ok = _make_passing_records(
        p95_ns=40_000_000, p99_ns=50_000_000, event_sum_ns=200_000_000,
    )
    ok, failures, _ = chs.check_r7_records(hooks_ok, events_ok, p95_ms=40, p99_ms=50, max_event_ms=200)
    assert ok, f"Exact boundaries (40/50/200 ms) must pass, got: {failures}"

    # 40.001 ms p95 MUST fail.
    hooks_p95, events_p95 = _make_passing_records(p95_ns=40_001_000, p99_ns=50_000_000, event_sum_ns=200_000_000)
    ok, failures, _ = chs.check_r7_records(hooks_p95, events_p95, p95_ms=40, p99_ms=50, max_event_ms=200)
    assert not ok and any("p95=40.001ms" in f for f in failures), failures

    # 50.001 ms p99 MUST fail.
    hooks_p99, events_p99 = _make_passing_records(p95_ns=40_000_000, p99_ns=50_001_000, event_sum_ns=200_000_000)
    ok, failures, _ = chs.check_r7_records(hooks_p99, events_p99, p95_ms=40, p99_ms=50, max_event_ms=200)
    assert not ok and any("p99=50.001ms" in f for f in failures), failures

    # 200.001 ms combined event MUST fail.
    hooks_ev, events_ev = _make_passing_records(p95_ns=40_000_000, p99_ns=50_000_000, event_sum_ns=200_001_000)
    ok, failures, _ = chs.check_r7_records(hooks_ev, events_ev, p95_ms=40, p99_ms=50, max_event_ms=200)
    assert not ok and any("200.001ms" in f for f in failures), failures


def test_legacy_validator_fixes_r6_false_passes_and_inclusive_boundary():
    """Fixes the exact R6 bugs Astra reproduced: async overrun (85ms/222ms) and >= 40ms rejection."""
    # Exact 40.000 ms blocking MUST pass (R6 used >= and falsely rejected 40.0).
    exact_rows = [
        {"runtime": "claude", "event": "PreToolUse", "tool": "Read", "size": sz, "state": st,
         "p50_ms": 30.0, "p95_ms": 40.0, "max_ms": 40.0,
         "async_p50_ms": 0.0, "async_p95_ms": 0.0, "async_max_ms": 0.0}
        for sz in ("small", "large") for st in ("cold", "warm")
    ]
    ok, failures = chs.validate_legacy_benchmark_rows(
        exact_rows, expected_cases=[("claude", "PreToolUse", "Read")], budget_ms=40.0, max_event_ms=200.0,
    )
    assert ok, f"Exact 40.0ms boundary rejected: {failures}"

    # 40.001 ms blocking MUST fail.
    over_rows = [dict(r) for r in exact_rows]
    over_rows[0]["p95_ms"] = 40.001
    over_rows[0]["max_ms"] = 40.001
    ok, failures = chs.validate_legacy_benchmark_rows(
        over_rows, expected_cases=[("claude", "PreToolUse", "Read")], budget_ms=40.0, max_event_ms=200.0,
    )
    assert not ok and any("over budget" in f for f in failures), failures

    # Async Task 85 ms p95 and 222 ms max MUST fail (R6 falsely accepted this!).
    async_rows = [
        {"runtime": "claude", "event": "PreToolUse", "tool": "Task", "size": sz, "state": st,
         "p50_ms": 0.0, "p95_ms": 0.0, "max_ms": 0.0,
         "async_p50_ms": 60.0, "async_p95_ms": 85.0, "async_max_ms": 222.0}
        for sz in ("small", "large") for st in ("cold", "warm")
    ]
    ok, failures = chs.validate_legacy_benchmark_rows(
        async_rows, expected_cases=[("claude", "PreToolUse", "Task")], budget_ms=40.0, max_event_ms=200.0,
    )
    assert not ok
    assert any("async over budget" in f for f in failures), failures
    assert any("combined max over" in f for f in failures), failures


# ---------------------------------------------------------------------------
# All Section 7 negative fixtures
# ---------------------------------------------------------------------------

def test_negative_fixtures_all_rejected():
    # 1. Async-only overrun
    h, e = _make_passing_records()
    h.append({
        **h[-1], "sample_id": "async-over", "is_async": True,
        "event": "PreToolUse", "tool": "Task", "duration_ns": 85_000_000,
    })
    ok, failures, _ = chs.check_r7_records(h, e)
    assert not ok and any("async group" in f for f in failures)

    # 2. Individually passing hooks whose combined event exceeds 200 ms
    h, e = _make_passing_records(p95_ns=39_000_000, p99_ns=45_000_000, event_sum_ns=205_000_000)
    ok, failures, _ = chs.check_r7_records(h, e)
    assert not ok and any("205.000ms" in f for f in failures)

    # 3. Empty stdout where effect output was required
    h, e = _make_passing_records()
    h[1]["requires_stdout"] = True
    h[1]["stdout_len"] = 0
    ok, failures, _ = chs.check_r7_records(h, e)
    assert not ok and any("empty stdout" in f for f in failures)

    # 4. Unverified effect (unchanged warm state, absent checkpoint, dropped credit)
    h, e = _make_passing_records()
    h[1]["effect_verified"] = False
    ok, failures, _ = chs.check_r7_records(h, e)
    assert not ok and any("effect_verified" in f for f in failures)

    # 5. Unexecuted required worker
    h, e = _make_passing_records()
    h[1]["worker_required"] = True
    h[1]["worker_ok"] = False
    ok, failures, _ = chs.check_r7_records(h, e)
    assert not ok and any("required worker" in f for f in failures)

    # 6. Activated fallback skipping substantive work
    h, e = _make_passing_records()
    h[1]["fallback_activated"] = True
    ok, failures, _ = chs.check_r7_records(h, e)
    assert not ok and any("fallback_activated" in f for f in failures)

    # 7. Duplicate sample_id and missing sample_id
    h, e = _make_passing_records()
    h.append(dict(h[1]))
    ok, failures, _ = chs.check_r7_records(h, e)
    assert not ok and any("duplicate sample_id" in f for f in failures)

    h, e = _make_passing_records()
    h[1]["sample_id"] = ""
    ok, failures, _ = chs.check_r7_records(h, e)
    assert not ok and any("missing sample_id" in f for f in failures)

    # 8. NaN, Inf, negative, fake zero
    for bad_dur in (float("nan"), float("inf"), -1, 0):
        h, e = _make_passing_records()
        h[1]["duration_ns"] = bad_dur
        ok, failures, _ = chs.check_r7_records(h, e)
        assert not ok, f"Accepted bad duration {bad_dur!r}"

    # 9. Truncated inventory
    h, e = _make_passing_records(cases=r7f.EXPECTED_BENCHMARK_CASES[:3])
    ok, failures, _ = chs.check_r7_records(h, e, require_complete=True)
    assert not ok and any("incomplete registration inventory" in f for f in failures)

    # 10. Missing real reboot cohort
    h, e = _make_passing_records(include_reboot_real=False)
    ok, failures, _ = chs.check_r7_records(h, e, require_complete=True, allow_simulated_reboot=False)
    assert not ok and any("reboot cohort" in f for f in failures)

    # 11. Invalid host load & parity failure
    h, e = _make_passing_records()
    h[0]["load_valid"] = False
    ok, failures, _ = chs.check_r7_records(h, e, require_valid_load=True)
    assert not ok and any("invalid host load" in f for f in failures)

    h, e = _make_passing_records()
    h[1]["parity_ok"] = False
    ok, failures, _ = chs.check_r7_records(h, e, require_parity=True)
    assert not ok and any("parity_ok" in f for f in failures)


# ---------------------------------------------------------------------------
# Strengthened Agent/Task pre-fanout + cooldown and PostCompact verifiers
# ---------------------------------------------------------------------------

@pytest.mark.skipif(os.name == "nt", reason="POSIX sh hook verifier")
@pytest.mark.usefixtures("installer_python")
def test_agent_task_real_pre_fanout_and_seeded_cooldown_and_postcompact_refresh(tmp_path):
    log = tmp_path / "claude.jsonl"
    r7f.write_transcript(log, "small", runtime="claude")
    entries = {(rt, ev, name): cmds for rt, man in bh.registrations(REPO, tmp_path)
               for ev, name, cmds in bh.cases(man)}

    # 1. Empty/noop Agent async hook MUST fail (old len(outputs) >= 1 falsely passed!).
    noop_async = [{"command": "exit 0", "async": True, "timeout": 10}]
    with pytest.raises(AssertionError, match="did not capture a checkpoint"):
        bh.sample(REPO, tmp_path / "agent-noop", log, "claude", "PreToolUse", "Agent",
                  noop_async, is_cold=True, verify_effects=True)

    # 2. Real Agent PreToolUse hook captures a real pre-fanout checkpoint.
    agent_home = tmp_path / "agent-real"
    _, bg_ms = bh.sample(REPO, agent_home, log, "claude", "PreToolUse", "Agent",
                         entries[("claude", "PreToolUse", "Agent")], is_cold=True, verify_effects=True)
    assert bg_ms > 0
    cp_dir = agent_home / ".claude" / "token-optimizer" / "checkpoints"
    cps = list(cp_dir.glob(f"{r7f.SID}-*.md"))
    assert cps and any("pre-fanout" in p.name or "milestone" in p.name for p in cps), cps

    # 3. Seeded cooldown case proves suppression on immediate second firing without clearing cooldown.
    before_cps = {p.name for p in cps}
    proj = agent_home / "project"
    local = agent_home / ".claude" / "projects" / "fixture" / f"{r7f.SID}.jsonl"
    env = {
        "PATH": os.environ["PATH"], "HOME": str(agent_home), "TMPDIR": str(agent_home),
        "CLAUDE_PLUGIN_ROOT": str(REPO), "CLAUDE_CONFIG_DIR": str(agent_home / ".claude"),
        "CLAUDE_PROJECT_DIR": str(proj), "TOKEN_OPTIMIZER_SNAPSHOT_DIR": str(agent_home / "snapshots"),
    }
    payload = r7f.build_payload(agent_home, proj, local, "claude", "PreToolUse", "Agent")
    cmd = entries[("claude", "PreToolUse", "Agent")][0]
    res = subprocess.run(["/bin/sh", "-c", cmd["command"]], cwd=proj, env=env,
                         input=json.dumps(payload).encode(), capture_output=True, timeout=20, check=True)
    r7f.verify_case_effects(
        agent_home, agent_home / "snapshots", "claude", "PreToolUse", "Agent",
        [(cmd, res.stdout)], is_cold=False, before_state={"checkpoints": before_cps},
        expect_cooldown_suppressed=True,
    )

    # 4. PostCompact: noop with a pre-existing cache file MUST fail (no genuine refresh).
    pc_home = tmp_path / "pc-home"
    bh.sample(REPO, pc_home, log, "claude", "PostCompact", "",
              entries[("claude", "PostCompact", "")], is_cold=True, verify_effects=True)
    noop_sync = [{"command": "exit 0", "timeout": 10}]
    with pytest.raises(AssertionError, match="genuine refresh"):
        bh.sample(REPO, pc_home, log, "claude", "PostCompact", "",
                  noop_sync, is_cold=False, verify_effects=True)
    # Real warm PostCompact passes.
    bh.sample(REPO, pc_home, log, "claude", "PostCompact", "",
              entries[("claude", "PostCompact", "")], is_cold=False, verify_effects=True)
