"""Benchmark fixture repair, effect verification and known-bad controls (Speed Step 1)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
BENCH_DIR = REPO / "scripts"
for _p in (SCRIPTS, BENCH_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import bench_hooks as bh  # noqa: E402
import bench_hooks_fixtures as bhf  # noqa: E402
import cursor_transcript  # noqa: E402

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX sh benchmark harness")


def _cursor_precompact_cmd() -> list[dict]:
    import cursor_install
    entries = cursor_install._hook_entries(SCRIPTS / "cursor_hook_bridge.py")
    return entries["preCompact"]


def _run_claude_hook(cmd: str, payload: dict, home: Path, proj: Path, snap: Path,
                     extra_env: dict | None = None) -> subprocess.CompletedProcess:
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "CLAUDE_PLUGIN_ROOT": str(REPO),
        "CLAUDE_CONFIG_DIR": str(home / ".claude"),
        "CLAUDE_PROJECT_DIR": str(proj),
        "TOKEN_OPTIMIZER_SNAPSHOT_DIR": str(snap),
        "TMPDIR": str(home),
    }
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["/bin/sh", "-c", cmd],
        cwd=proj,
        env=env,
        input=json.dumps(payload).encode("utf-8"),
        capture_output=True,
        timeout=30,
    )


def _claude_hook_cmd(event: str, needle: str = "") -> str:
    manifest = json.loads((REPO / "hooks" / "hooks.json").read_text(encoding="utf-8"))
    for group in manifest["hooks"][event]:
        for hook in group["hooks"]:
            if needle in hook["command"]:
                return hook["command"]
    raise LookupError((event, needle))


def _consented_home(root: Path, *, consent: bool = True) -> tuple[Path, Path, Path]:
    home = root / "home"
    proj = home / "project"
    snap = home / "snapshots"
    for d in (proj, snap, home / ".claude" / "token-optimizer"):
        d.mkdir(parents=True, exist_ok=True)
    (home / ".claude" / "token-optimizer" / "config.json").write_text(
        json.dumps({"v5_welcome_shown": consent, "enterprise_consent_shown": consent}),
        encoding="utf-8",
    )
    (proj / bhf.FIXTURE_NAME).write_text(bhf.FIXTURE_CODE, encoding="utf-8")
    return home, proj, snap


# ---------------------------------------------------------------------------
# Known-bad control 1: old Cursor fixture MUST fail; native fixture MUST pass
# ---------------------------------------------------------------------------

@pytest.mark.usefixtures("installer_python")
def test_cursor_old_fixture_fails_and_native_fixture_captures_checkpoint(tmp_path):
    legacy = tmp_path / "legacy-cursor.jsonl"
    bhf.write_legacy_broken_cursor_transcript(legacy)
    native = tmp_path / "native-cursor.jsonl"
    bhf.write_transcript(native, large=False, runtime="cursor")

    # Direct parser proof: old fixture yields 0 accepted, 2 skipped; new yields >=2, 0 skipped.
    cur_home = tmp_path / "probe-home" / ".cursor"
    pdir = cur_home / "projects" / "fixture"
    pdir.mkdir(parents=True)
    old_copy = pdir / "old.jsonl"
    new_copy = pdir / "new.jsonl"
    old_copy.write_bytes(legacy.read_bytes())
    new_copy.write_bytes(native.read_bytes())

    old_msgs, old_skipped = cursor_transcript.read_cursor_messages(old_copy, cur_home)
    new_msgs, new_skipped = cursor_transcript.read_cursor_messages(new_copy, cur_home)
    assert old_msgs == [] and old_skipped == 2
    assert len(new_msgs) >= 2 and new_skipped == 0

    # End-to-end hook control: old fixture MUST fail verify_case_effects.
    cmds = _cursor_precompact_cmd()
    with pytest.raises(AssertionError, match="Cursor preCompact did not capture a checkpoint"):
        bh.sample(REPO, tmp_path / "bad-home", legacy, "cursor", "preCompact", "", cmds, is_cold=True)

    # End-to-end repaired fixture: MUST pass and write checkpoint with fixture work.
    good_home = tmp_path / "good-home"
    blocking_ms, _ = bh.sample(REPO, good_home, native, "cursor", "preCompact", "", cmds, is_cold=True)
    assert blocking_ms > 0
    cps = list((good_home / ".cursor" / "token-optimizer" / "checkpoints").glob(f"{bhf.SID}-*.md"))
    assert cps and bhf.FIXTURE_NAME in cps[-1].read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Known-bad control 2: replacing a hook with `exit 0` MUST fail
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("runtime,event,name", [
    ("claude", "PreToolUse", "mcp__fixture__lookup"),
    ("claude", "PreCompact", ""),
    ("claude", "CwdChanged", ""),
    ("claude", "Stop", ""),
    ("claude", "SessionStart", ""),
    ("claude", "PostToolUse", "mcp__fixture__lookup"),
    ("claude", "PostToolUse", "Bash"),
    ("cursor", "preCompact", ""),
    ("cursor", "preToolUse", "Shell"),
    ("antigravity", "PreToolUse", "run_command"),
])
def test_replacing_hook_with_exit_zero_fails_effect_verifier(tmp_path, runtime, event, name):
    log = tmp_path / f"{runtime}.jsonl"
    bhf.write_transcript(log, large=False, runtime=runtime if runtime in ("claude", "codex", "cursor") else "claude")
    store_tpl = bhf.build_populated_store_template(REPO, tmp_path / "tpl.db")
    noop_cmds = [{"command": "exit 0", "timeout": 10}]
    with pytest.raises(AssertionError):
        bh.sample(REPO, tmp_path / "noop-home", log, runtime, event, name, noop_cmds,
                  store_template=store_tpl, is_cold=True, verify_effects=True)


# ---------------------------------------------------------------------------
# Known-bad control 3: dropping a savings event MUST fail ledger assertion
# ---------------------------------------------------------------------------

def test_dropping_savings_event_fails_ledger_verifier(tmp_path):
    log = tmp_path / "claude.jsonl"
    bhf.write_transcript(log, large=False, runtime="claude")

    # Fake MCP PostToolUse hook emits updatedMCPToolOutput WITHOUT writing to trends.db.
    mcp_fake = [{"command": 'printf \'{"hookSpecificOutput":{"hookEventName":"PostToolUse","updatedMCPToolOutput":"short"}}\n\'', "timeout": 10}]
    with pytest.raises(AssertionError, match="tool_archive savings event"):
        bh.sample(REPO, tmp_path / "mcp-drop", log, "claude", "PostToolUse", "mcp__fixture__lookup",
                  mcp_fake, is_cold=True, verify_effects=True)

    # Fake Bash PostToolUse hook emits updatedToolOutput WITHOUT writing to trends.db.
    bash_fake = [{"command": 'printf \'{"hookSpecificOutput":{"hookEventName":"PostToolUse","updatedToolOutput":{"stdout":"short"}}}\n\'', "timeout": 10}]
    with pytest.raises(AssertionError, match="compression_events"):
        bh.sample(REPO, tmp_path / "bash-drop", log, "claude", "PostToolUse", "Bash",
                  bash_fake, is_cold=True, verify_effects=True)


# ---------------------------------------------------------------------------
# Known-bad control 4: suppressing a warning MUST fail warning assertions
# ---------------------------------------------------------------------------

def test_threshold_warnings_fire_and_suppression_fails(tmp_path):
    # 1. Codex SubagentStart: 7 open -> silent; 8th open -> sprawl warning.
    codex_home = tmp_path / "codex_home" / ".codex"
    to_dir = codex_home / "token-optimizer"
    to_dir.mkdir(parents=True)
    log_file = to_dir / f"codex-subagents-{bhf.SID}.jsonl"
    log_file.write_text('{"event": "start"}\n' * 6, encoding="utf-8")
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path / "codex_home"),
        "CODEX_HOME": str(codex_home),
        "TOKEN_OPTIMIZER_RUNTIME": "codex",
        "TOKEN_OPTIMIZER_SNAPSHOT_DIR": str(tmp_path / "codex_snap"),
    }
    bridge = [sys.executable, "-S", str(SCRIPTS / "codex_hook_bridge.py"), "subagent-start"]
    seventh = subprocess.run(bridge, input=json.dumps({"session_id": bhf.SID}),
                             text=True, capture_output=True, env=env, check=True, timeout=15)
    assert seventh.stdout.strip() == ""  # 7th does not cross threshold of 8
    eighth = subprocess.run(bridge, input=json.dumps({"session_id": bhf.SID}),
                            text=True, capture_output=True, env=env, check=True, timeout=15)
    assert "8 subagents" in json.loads(eighth.stdout)["hookSpecificOutput"]["additionalContext"]

    # Control: suppressing the warning via exit 0 fails the warning assertion.
    suppressed = subprocess.run(["/bin/sh", "-c", "exit 0"], text=True, capture_output=True, check=True)
    with pytest.raises(AssertionError):
        assert "8 subagents" in suppressed.stdout

    # 2. Claude PostToolUseFailure: repeated failing command crosses thrash threshold and warns.
    f_home, f_proj, f_snap = _consented_home(tmp_path / "thrash", consent=True)
    f_local = f_home / ".claude" / "projects" / "fixture" / f"{bhf.SID}.jsonl"
    f_local.parent.mkdir(parents=True)
    bhf.write_transcript(f_local, large=False, runtime="claude")
    fail_cmd = _claude_hook_cmd("PostToolUseFailure", "posttooluse_runner.py")
    warned = ""
    for i in range(4):
        p = bhf.build_payload(f_home, f_proj, f_local, "claude", "PostToolUseFailure", "Bash")
        p["tool_use_id"] = f"fail-{i}"
        r = _run_claude_hook(fail_cmd, p, f_home, f_proj, f_snap)
        assert r.returncode == 0
        if r.stdout.strip():
            warned = r.stdout.decode("utf-8", errors="replace")
    assert warned and "additionalContext" in warned, f"PostToolUseFailure never emitted thrash warning: {warned!r}"
    with pytest.raises(AssertionError):
        assert "additionalContext" in suppressed.stdout

    # 3. Antigravity PreInvocation: 69% silent, 70% warns once, 85% warns once.
    import antigravity_hook_bridge as agb
    ag_home = tmp_path / "ag_home" / ".gemini"
    (ag_home / "token-optimizer").mkdir(parents=True)
    (ag_home / "token-optimizer" / "config.json").write_text(
        json.dumps({"antigravity_consent": True, "session_start_hook_installed": True}),
        encoding="utf-8",
    )
    old_home = os.environ.get("HOME")
    os.environ["HOME"] = str(tmp_path / "ag_home")
    orig_fill = agb._current_fill_from_payload
    try:
        agb._current_fill_from_payload = lambda h, p: p.get("_fill")
        assert agb.handle_pre_invocation({"conversationId": "conv-ag-69", "invocationNum": 2, "_fill": 0.69}) == {}
        w70 = agb.handle_pre_invocation({"conversationId": "conv-ag-70", "invocationNum": 2, "_fill": 0.70})
        assert "70%" in str(w70)
        w85 = agb.handle_pre_invocation({"conversationId": "conv-ag-85", "invocationNum": 2, "_fill": 0.85})
        assert "85%" in str(w85)
        with pytest.raises(AssertionError):
            assert "85%" in suppressed.stdout
    finally:
        agb._current_fill_from_payload = orig_fill
        if old_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = old_home


# ---------------------------------------------------------------------------
# Edge cases: disabled consent, holdout, malformed input, MCP thresholds
# ---------------------------------------------------------------------------

def test_disabled_consent_holdout_malformed_and_mcp_threshold_crossings(tmp_path):
    # 1. Disabled consent: PostToolUse MCP produces no output and no ledger row.
    home, proj, snap = _consented_home(tmp_path / "no-consent", consent=False)
    local = home / ".claude" / "projects" / "fixture" / f"{bhf.SID}.jsonl"
    local.parent.mkdir(parents=True)
    bhf.write_transcript(local, large=False, runtime="claude")
    post_cmd = _claude_hook_cmd("PostToolUse", "posttooluse_runner.py")
    payload = bhf.build_payload(home, proj, local, "claude", "PostToolUse", "mcp__fixture__lookup")
    res = _run_claude_hook(post_cmd, payload, home, proj, snap)
    assert res.returncode == 0 and res.stdout.strip() == b""
    assert bhf.savings_event_count(snap / "trends.db") == 0

    # 2. Holdout active: control arm suppresses replacement.
    h_home, h_proj, h_snap = _consented_home(tmp_path / "holdout", consent=True)
    h_local = h_home / ".claude" / "projects" / "fixture" / f"{bhf.SID}.jsonl"
    h_local.parent.mkdir(parents=True)
    bhf.write_transcript(h_local, large=False, runtime="claude")
    (h_snap / "holdout.paused").write_text("paused\n", encoding="utf-8")
    h_payload = bhf.build_payload(h_home, h_proj, h_local, "claude", "PostToolUse", "mcp__fixture__lookup")
    h_res = _run_claude_hook(post_cmd, h_payload, h_home, h_proj, h_snap)
    assert h_res.returncode == 0 and h_res.stdout.strip() == b""

    # 3. Malformed inputs: invalid JSON, non-dict JSON, empty stdin all fail-open cleanly.
    m_home, m_proj, m_snap = _consented_home(tmp_path / "malformed", consent=True)
    env = {
        "PATH": os.environ["PATH"], "HOME": str(m_home),
        "CLAUDE_PLUGIN_ROOT": str(REPO), "CLAUDE_CONFIG_DIR": str(m_home / ".claude"),
        "CLAUDE_PROJECT_DIR": str(m_proj), "TOKEN_OPTIMIZER_SNAPSHOT_DIR": str(m_snap),
    }
    for bad_in in (b"", b"{not-json", b"[1, 2, 3]"):
        proc = subprocess.run(["/bin/sh", "-c", post_cmd], cwd=m_proj, env=env,
                              input=bad_in, capture_output=True, timeout=20)
        assert proc.returncode == 0 and b"Traceback" not in proc.stderr

    # 4. MCP exact threshold crossing (8191 vs 8192) + repeated byte-identical call pointer.
    t_home, t_proj, t_snap = _consented_home(tmp_path / "threshold", consent=True)
    t_local = t_home / ".claude" / "projects" / "fixture" / f"{bhf.SID}.jsonl"
    t_local.parent.mkdir(parents=True)
    bhf.write_transcript(t_local, large=False, runtime="claude")

    p_below = bhf.build_payload(t_home, t_proj, t_local, "claude", "PostToolUse", "mcp__docs__page")
    p_below["tool_response"] = "a" * 8191
    p_below["tool_use_id"] = "below-8192"
    r_below = _run_claude_hook(post_cmd, p_below, t_home, t_proj, t_snap)
    assert r_below.returncode == 0 and r_below.stdout.strip() == b""

    body_at = ("line of doc output\n" * 440)[:8192]
    p_at1 = bhf.build_payload(t_home, t_proj, t_local, "claude", "PostToolUse", "mcp__docs__item")
    p_at1["tool_response"] = body_at
    p_at1["tool_use_id"] = "at-8192-1"
    r_at1 = _run_claude_hook(post_cmd, p_at1, t_home, t_proj, t_snap)
    out1 = json.loads(r_at1.stdout)["hookSpecificOutput"]["updatedMCPToolOutput"]
    assert "[Full result archived" in out1
    assert bhf.savings_event_count(t_snap / "trends.db", "tool_archive") == 1

    # Second identical call gets the shorter byte-identical repeat pointer.
    p_at2 = dict(p_at1, tool_use_id="at-8192-2")
    r_at2 = _run_claude_hook(post_cmd, p_at2, t_home, t_proj, t_snap)
    out2 = json.loads(r_at2.stdout)["hookSpecificOutput"]["updatedMCPToolOutput"]
    assert out2.startswith("[Same result as the previous identical call")
    assert bhf.savings_event_count(t_snap / "trends.db", "tool_archive") == 2


@pytest.mark.usefixtures("installer_python")
def test_registrations_cover_all_expected_cases_uniquely(tmp_path):
    entries = [(rt, *case) for rt, man in bh.registrations(REPO, tmp_path) for case in bh.cases(man)]
    by_runtime = {}
    for rt, ev, name, _ in entries:
        by_runtime.setdefault(rt, []).append((ev, name))
    assert set(by_runtime) == {"claude", "codex", "cursor", "antigravity"}
    assert len(by_runtime["claude"]) >= 24
    assert len(by_runtime["codex"]) >= 7
    assert len(by_runtime["cursor"]) >= 12
    assert len(by_runtime["antigravity"]) >= 4
    # Every (runtime, event, tool) triple is unique.
    keys = [(rt, ev, name) for rt, ev, name, _ in entries]
    assert len(keys) == len(set(keys))


# ---------------------------------------------------------------------------
# Astra regression controls (each MUST fail on 7714dd75 and pass after fix)
# ---------------------------------------------------------------------------

def test_regression_p0_success_payloads_error_free_and_read_confirms_fixture_code(tmp_path):
    """P0 regression: success payloads carry no error keys; Read response matches FIXTURE_CODE."""
    from _measure import mcp_archive_tripwire as tripwire
    import delta_diff
    import session_store

    home, proj, snap = _consented_home(tmp_path / "p0", consent=True)
    local = home / ".claude" / "projects" / "fixture" / f"{bhf.SID}.jsonl"
    local.parent.mkdir(parents=True)
    bhf.write_transcript(local, large=False, runtime="claude")

    error_keys = {"error", "isError", "is_error", "tool_error", "tool_response_error"}
    for rt, ev, tool in (
        ("claude", "PostToolUse", "mcp__fixture__lookup"),
        ("claude", "PostToolUse", "Read"),
        ("claude", "PostToolUse", "Bash"),
        ("claude", "PreToolUse", "Read"),
        ("claude", "Stop", ""),
        ("cursor", "postToolUse", "Read"),
    ):
        payload = bhf.build_payload(home, proj, local, rt, ev, tool)
        assert not (error_keys & set(payload)), f"Success payload {(rt, ev, tool)} carried error keys: {payload}"

    for rt, ev, tool in (
        ("claude", "PostToolUseFailure", "Bash"),
        ("claude", "StopFailure", ""),
        ("cursor", "postToolUseFailure", ""),
    ):
        payload = bhf.build_payload(home, proj, local, rt, ev, tool)
        assert payload.get("error"), f"Failure payload {(rt, ev, tool)} missing error field"

    mcp_payload = bhf.build_payload(home, proj, local, "claude", "PostToolUse", "mcp__fixture__lookup")
    assert len(bhf.MCP_BODY) >= tripwire.MCP_MIN_CHARS
    assert tripwire.single_text(mcp_payload) == bhf.MCP_BODY
    # Known-bad control: injecting an error field makes single_text reject the payload.
    assert tripwire.single_text({**mcp_payload, "error": "boom"}) is None

    # Read PostToolUse payload MUST return FIXTURE_CODE and confirm delivery end-to-end.
    read_pre = bhf.build_payload(home, proj, local, "claude", "PreToolUse", "Read")
    read_post = bhf.build_payload(home, proj, local, "claude", "PostToolUse", "Read")
    assert read_post["tool_response"].get("content") == bhf.FIXTURE_CODE, (
        f"Read tool_response does not match FIXTURE_CODE: {read_post['tool_response']!r}"
    )
    read_post["tool_use_id"] = read_pre["tool_use_id"]

    pre_cmd = _claude_hook_cmd("PreToolUse", "read_cache.py")
    post_cmd = _claude_hook_cmd("PostToolUse", "posttooluse_runner.py")
    r_pre = _run_claude_hook(pre_cmd, read_pre, home, proj, snap)
    assert r_pre.returncode == 0
    r_post = _run_claude_hook(post_cmd, read_post, home, proj, snap)
    assert r_post.returncode == 0

    abs_fixture = str((proj / bhf.FIXTURE_NAME).resolve())
    store = session_store.SessionStore(bhf.SID, snapshot_dir=snap)
    try:
        entry = store.get_file_entry(abs_fixture)
        assert entry is not None, "Read confirmation left no file_reads row"
        assert entry.get("pending_read") == "", f"Read confirmation left pending_read: {entry}"
        assert entry.get("ranges_seen") == [[0, 0]], f"Read confirmation missed full range: {entry}"
        assert entry.get("content_hash") == delta_diff.content_hash(bhf.FIXTURE_CODE)
    finally:
        store.close()


@pytest.mark.usefixtures("installer_python")
def test_regression_p1_warm_effects_cannot_pass_on_warmup_or_legacy_seed(tmp_path):
    """P1 regression: warm samples must prove fresh effects, valid absolute-path seed & epoch advance."""
    import delta_diff
    import session_store

    entries = {(rt, ev, name): cmds for rt, man in bh.registrations(REPO, tmp_path)
               for ev, name, cmds in bh.cases(man)}
    tpl = bhf.build_populated_store_template(REPO, tmp_path / "tpl.db")
    log = tmp_path / "claude.jsonl"
    bhf.write_transcript(log, large=False, runtime="claude")
    noop_cmds = [{"command": "exit 0", "timeout": 10}]

    # 1. Seeded file_reads row before CwdChanged must use valid modern schema + absolute path.
    cwd_home = tmp_path / "cwd_warm"
    bh.sample(REPO, cwd_home, log, "claude", "CwdChanged", "",
              entries[("claude", "CwdChanged", "")], store_template=tpl, is_cold=True)
    # Warm sample with noop MUST fail: prepare_case_state must reseed the DB with a valid
    # absolute-path row and verify_case_effects must catch that it was not removed / epoch did not advance.
    with pytest.raises(AssertionError):
        bh.sample(REPO, cwd_home, log, "claude", "CwdChanged", "",
                  noop_cmds, store_template=tpl, is_cold=False, verify_effects=True)
    # Inspect the seeded row that prepare_case_state left behind when noop didn't clear it:
    abs_fixture = str((cwd_home / "project" / bhf.FIXTURE_NAME).resolve())
    store = session_store.SessionStore(bhf.SID, snapshot_dir=cwd_home / "snapshots")
    try:
        row = store.get_file_entry(abs_fixture)
        assert row is not None, "CwdChanged warm prepare_case_state did not reseed absolute-path row"
        assert row["mtime_ns"] > 0, f"Seeded row has zero mtime_ns: {row}"
        assert row["size_bytes"] == len(bhf.FIXTURE_CODE.encode("utf-8")), f"Seeded row wrong size_bytes: {row}"
        assert row["ranges_seen"] == [[0, 0]], f"Seeded row has empty ranges_seen: {row}"
        assert row["content_hash"] == delta_diff.content_hash(bhf.FIXTURE_CODE), f"Seeded row missing digest: {row}"
        epoch_before = store.get_reset_epoch()
    finally:
        store.close()
    # Real warm CwdChanged clears it and advances reset_epoch.
    bh.sample(REPO, cwd_home, log, "claude", "CwdChanged", "",
              entries[("claude", "CwdChanged", "")], store_template=tpl, is_cold=False, verify_effects=True)
    store = session_store.SessionStore(bhf.SID, snapshot_dir=cwd_home / "snapshots")
    try:
        assert store.get_file_entry(abs_fixture) is None
        assert store.get_reset_epoch() > epoch_before
    finally:
        store.close()

    # 2. Warm Stop checkpoint cannot pass on warm-up's existing checkpoint file.
    stop_home = tmp_path / "stop_warm"
    bh.sample(REPO, stop_home, log, "claude", "Stop", "",
              entries[("claude", "Stop", "")], store_template=tpl, is_cold=True)
    with pytest.raises(AssertionError):
        bh.sample(REPO, stop_home, log, "claude", "Stop", "",
                  noop_cmds, store_template=tpl, is_cold=False, verify_effects=True)
    bh.sample(REPO, stop_home, log, "claude", "Stop", "",
              entries[("claude", "Stop", "")], store_template=tpl, is_cold=False, verify_effects=True)

    # 3. Warm PostToolUse MCP & Bash ledger counts cannot pass on warm-up's cumulative rows.
    mcp_home = tmp_path / "mcp_warm"
    bh.sample(REPO, mcp_home, log, "claude", "PostToolUse", "mcp__fixture__lookup",
              entries[("claude", "PostToolUse", "mcp__fixture__lookup")], store_template=tpl, is_cold=True)
    mcp_fake = [{"command": 'printf \'{"hookSpecificOutput":{"hookEventName":"PostToolUse","updatedMCPToolOutput":"short"}}\n\'', "timeout": 10}]
    with pytest.raises(AssertionError):
        bh.sample(REPO, mcp_home, log, "claude", "PostToolUse", "mcp__fixture__lookup",
                  mcp_fake, store_template=tpl, is_cold=False, verify_effects=True)
    bh.sample(REPO, mcp_home, log, "claude", "PostToolUse", "mcp__fixture__lookup",
              entries[("claude", "PostToolUse", "mcp__fixture__lookup")], store_template=tpl, is_cold=False, verify_effects=True)

    bash_home = tmp_path / "bash_warm"
    bh.sample(REPO, bash_home, log, "claude", "PostToolUse", "Bash",
              entries[("claude", "PostToolUse", "Bash")], store_template=tpl, is_cold=True)
    bash_fake = [{"command": 'printf \'{"hookSpecificOutput":{"hookEventName":"PostToolUse","updatedToolOutput":{"stdout":"short"}}}\n\'', "timeout": 10}]
    with pytest.raises(AssertionError):
        bh.sample(REPO, bash_home, log, "claude", "PostToolUse", "Bash",
                  bash_fake, store_template=tpl, is_cold=False, verify_effects=True)
    bh.sample(REPO, bash_home, log, "claude", "PostToolUse", "Bash",
              entries[("claude", "PostToolUse", "Bash")], store_template=tpl, is_cold=False, verify_effects=True)


@pytest.mark.usefixtures("installer_python")
def test_regression_p1_independent_inventory_codex_effects_nonfinite_and_percentile(tmp_path):
    """P1 regression: independent inventory, Codex effect checks, nonfinite/negative rejection, nearest-rank."""
    # 1. Independent pinned registration inventory rejects a 1-case inventory.
    assert hasattr(bhf, "EXPECTED_BENCHMARK_CASES"), "Missing independent EXPECTED_BENCHMARK_CASES constant"
    assert len(bhf.EXPECTED_BENCHMARK_CASES) == 49
    one_case_rows = [
        {"runtime": "claude", "event": "PreToolUse", "tool": "Read", "size": sz, "state": st,
         "p50_ms": 10.0, "p95_ms": 12.0, "max_ms": 15.0,
         "async_p50_ms": 0.0, "async_p95_ms": 0.0, "async_max_ms": 0.0}
        for sz in ("small", "large") for st in ("cold", "warm")
    ]
    ok, failures = bhf.validate_benchmark_rows(one_case_rows, bhf.EXPECTED_BENCHMARK_CASES, budget_ms=60.0)
    assert not ok and any("missing expected benchmark case" in m for m in failures)
    # bench_hooks.py itself must NOT derive expected_cases from entries.
    bench_src = (REPO / "scripts" / "bench_hooks.py").read_text(encoding="utf-8")
    assert "EXPECTED_BENCHMARK_CASES" in bench_src
    assert "expected_cases = [(rt, ev, name) for rt, ev, name, _ in entries]" not in bench_src

    # 2. NaN, inf and negative times MUST be rejected by nearest_rank_p95 and validate_benchmark_rows.
    for bad_samples in ([10.0, float("nan")], [10.0, float("inf")], [10.0, -0.1]):
        with pytest.raises(ValueError):
            bhf.nearest_rank_p95(bad_samples)
    single_expected = [("claude", "PreToolUse", "Read")]
    for bad_field, bad_val in (
        ("p95_ms", float("nan")),
        ("p95_ms", float("inf")),
        ("p95_ms", -5.0),
        ("p50_ms", float("nan")),
        ("max_ms", -1.0),
        ("async_p95_ms", float("nan")),
    ):
        bad_rows = [dict(r) for r in one_case_rows]
        bad_rows[0][bad_field] = bad_val
        ok_budget, f_budget = bhf.validate_benchmark_rows(bad_rows, single_expected, budget_ms=60.0)
        assert not ok_budget, f"validate_benchmark_rows accepted {bad_field}={bad_val} with budget"
        ok_none, f_none = bhf.validate_benchmark_rows(bad_rows, single_expected, budget_ms=None)
        assert not ok_none, f"validate_benchmark_rows accepted {bad_field}={bad_val} without budget"

    # 3. Codex runtime-specific effects MUST fail on exit 0 and pass on real hooks.
    entries = {(rt, ev, name): cmds for rt, man in bh.registrations(REPO, tmp_path)
               for ev, name, cmds in bh.cases(man)}
    codex_log = tmp_path / "codex.jsonl"
    bhf.write_transcript(codex_log, large=False, runtime="codex")
    noop_cmds = [{"command": "exit 0", "timeout": 10}]
    for ev, name in (
        ("Stop", ""),
        ("SessionStart", ""),
        ("PreToolUse", "Bash"),
        ("SubagentStart", ""),
        ("SubagentStop", ""),
        ("PostToolUse", "Bash"),
        ("UserPromptSubmit", ""),
    ):
        with pytest.raises(AssertionError):
            bh.sample(REPO, tmp_path / f"codex_noop_{ev}_{name}", codex_log,
                      "codex", ev, name, noop_cmds, is_cold=True, verify_effects=True)
        # Real hook passes cold and warm.
        ch = tmp_path / f"codex_real_{ev}_{name}"
        bh.sample(REPO, ch, codex_log, "codex", ev, name,
                  entries[("codex", ev, name)], is_cold=True, verify_effects=True)
        bh.sample(REPO, ch, codex_log, "codex", ev, name,
                  entries[("codex", ev, name)], is_cold=False, verify_effects=True)

    # 4. test_hook_latency_budget.py must not use floor-based p95 inside its budget test.
    budget_src = (REPO / "tests" / "test_hook_latency_budget.py").read_text(encoding="utf-8")
    in_budget_fn = budget_src.split("def test_hook_latency_budget_and_linear_scaling")[1].split("\ndef ")[0]
    assert "int(len(xs) * 0.95) - 1" not in in_budget_fn
    assert "nearest_rank_p95" in in_budget_fn
