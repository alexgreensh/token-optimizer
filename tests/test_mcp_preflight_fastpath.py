"""Known-bad controls and oracle parity for the zero-Python MCP preflight (Speed Step 2)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
BENCH_DIR = REPO / "scripts"
for _p in (SCRIPTS, BENCH_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import bench_hooks_fixtures as bhf  # noqa: E402

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX fast path; Windows stays on Python")

NEUTRAL = b'{"hookSpecificOutput": {"hookEventName": "PreToolUse"}}\n'
SITECUSTOMIZE = """\
import os, sys
p = os.environ.get("MCP_PY_TRACE")
if p:
    with open(p, "a", encoding="utf-8") as fh:
        fh.write(repr(sys.argv) + "\\n")
"""


def _mcp_pre_command() -> str:
    data = json.loads((REPO / "hooks" / "hooks.json").read_text(encoding="utf-8"))
    for group in data["hooks"]["PreToolUse"]:
        if group.get("matcher") == "mcp__.*":
            return group["hooks"][0]["command"]
    raise AssertionError("PreToolUse mcp__.* command not found")


def _mcp_post_command() -> str:
    data = json.loads((REPO / "hooks" / "hooks.json").read_text(encoding="utf-8"))
    for group in data["hooks"]["PostToolUse"]:
        if "mcp__.*" in (group.get("matcher") or ""):
            return group["hooks"][0]["command"]
    raise AssertionError("PostToolUse mcp__.* command not found")


def _base_env(home: Path, snap: Path, site: Path, trace: Path, extra: dict | None = None) -> dict:
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "CLAUDE_PLUGIN_ROOT": str(REPO),
        "CLAUDE_CONFIG_DIR": str(home / ".claude"),
        "CLAUDE_PROJECT_DIR": str(home / "project"),
        "TOKEN_OPTIMIZER_SNAPSHOT_DIR": str(snap),
        "PYTHONPATH": str(site),
        "MCP_PY_TRACE": str(trace),
        # The shared worker answers before the shell route measured here.
        "TOKEN_OPTIMIZER_HOOK_WORKER": "0",
    }
    if extra:
        env.update(extra)
    return env


def _setup_home(root: Path, *, consent_obj: dict | None = None, settings_obj: dict | None = None):
    home = root / "home"
    proj = home / "project"
    snap = home / "snap"
    site = root / "site"
    for d in (proj, snap, site, home / ".claude" / "token-optimizer"):
        d.mkdir(parents=True, exist_ok=True)
    (site / "sitecustomize.py").write_text(SITECUSTOMIZE, encoding="utf-8")
    if consent_obj is not None:
        (home / ".claude" / "token-optimizer" / "config.json").write_text(
            json.dumps(consent_obj), encoding="utf-8"
        )
    if settings_obj is not None:
        (home / ".claude" / "settings.json").write_text(
            json.dumps(settings_obj), encoding="utf-8"
        )
    return home, proj, snap, site


def _run(cmd: str, env: dict, cwd: Path, data: bytes):
    t0 = time.perf_counter_ns()
    proc = subprocess.run(["/bin/sh", "-c", cmd], cwd=cwd, env=env,
                          input=data, capture_output=True, timeout=20)
    dt_ms = (time.perf_counter_ns() - t0) / 1e6
    return proc, dt_ms


def _py_launches(trace: Path) -> list[str]:
    if not trace.exists():
        return []
    return [line for line in trace.read_text(encoding="utf-8").splitlines() if line.strip()]


# ---------------------------------------------------------------------------
# 1. Known-bad control: count Python launches + strict 60 ms nearest-rank p95
# ---------------------------------------------------------------------------

def test_eligible_route_launches_zero_python_and_clears_strict_p95_gate(tmp_path):
    cmd = _mcp_pre_command()
    home, proj, snap, site = _setup_home(
        tmp_path / "cold",
        consent_obj={"v5_welcome_shown": True, "enterprise_consent_shown": True},
    )
    payload = json.dumps({"session_id": bhf.SID, "tool_name": "mcp__docs__get", "tool_input": {"id": 1}}).encode()

    # Known-bad control: old Python route (forced via escape hatch) launches >=1 Python process.
    py_trace = tmp_path / "py-route.trace"
    py_env = _base_env(home, snap, site, py_trace, {"TOKEN_OPTIMIZER_MCP_PREFLIGHT_PYTHON": "1"})
    py_proc, _ = _run(cmd, py_env, proj, payload)
    assert py_proc.returncode == 0 and py_proc.stdout == NEUTRAL
    assert len(_py_launches(py_trace)) >= 1, "control failed: Python fallback did not trace a Python launch"

    # Candidate route (Tier A: no settings.json, consented flat config): ZERO Python launches!
    fast_trace = tmp_path / "fast-route.trace"
    fast_env = _base_env(home, snap, site, fast_trace)
    # The best of three rounds: on a busy machine one round can lose time to other programs.
    # Each round starts in a fresh home, and the p95 of ten
    # is the slowest one, so a slow first call fails every round.
    for n in range(3):
        home, proj, snap, site = _setup_home(
            tmp_path / f"round{n}", consent_obj={"v5_welcome_shown": True, "enterprise_consent_shown": True})
        fast_env = _base_env(home, snap, site, fast_trace)
        samples = []
        for _ in range(10):
            proc, dt_ms = _run(cmd, fast_env, proj, payload)
            assert proc.returncode == 0 and proc.stdout == NEUTRAL and proc.stderr == b""
            samples.append(dt_ms)
        p95 = bhf.nearest_rank_p95(samples)
        if p95 < 60.0:
            break
    assert _py_launches(fast_trace) == [], f"unexpected Python launches: {_py_launches(fast_trace)}"
    assert p95 < 60.0, f"MCP preflight strict nearest-rank p95={p95:.2f}ms >= 60ms (samples={samples})"


def test_real_mac_layout_with_settings_and_rich_config_uses_zero_python_after_stamp(tmp_path):
    """Real Mac parity: settings.json + rich config.json (false flags, strings, numbers).
    Call 1 validates with real Python json.loads() and writes stat-validated stamp.
    Calls 2..N launch ZERO Python. Any edit to settings.json or config.json invalidates immediately."""
    cmd = _mcp_pre_command()
    plugin_meta = json.loads((REPO / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    market_meta = json.loads((REPO / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8"))
    plugin_key = f"{plugin_meta['name']}@{market_meta['name']}"

    home, proj, snap, site = _setup_home(
        tmp_path / "mac",
        consent_obj={"v5_welcome_shown": True, "enterprise_consent_shown": True,
                     "bash_compress": False, "last_check": 1700000000, "note": "user config"},
        settings_obj={"theme": "dark", "enabledPlugins": {plugin_key: True}},
    )
    payload = json.dumps({"session_id": bhf.SID, "tool_name": "mcp__docs__get", "tool_input": {}}).encode()

    # Call 1: validates via Python and writes stamp.
    t1 = tmp_path / "t1.trace"
    p1, _ = _run(cmd, _base_env(home, snap, site, t1), proj, payload)
    assert p1.returncode == 0 and p1.stdout == NEUTRAL
    assert len(_py_launches(t1)) >= 1

    # Call 2: hits stat-validated Tier B stamp -> ZERO Python launches!
    t2 = tmp_path / "t2.trace"
    p2, _ = _run(cmd, _base_env(home, snap, site, t2), proj, payload)
    assert p2.returncode == 0 and p2.stdout == NEUTRAL and p2.stderr == b""
    assert _py_launches(t2) == [], f"Tier B stamp missed: {_py_launches(t2)}"

    # Mutate settings.json to disable plugin -> stamp invalidates immediately -> empty stdout!
    settings_path = home / ".claude" / "settings.json"
    settings_path.write_text(json.dumps({"theme": "dark", "enabledPlugins": {plugin_key: False}}), encoding="utf-8")
    t3 = tmp_path / "t3.trace"
    p3, _ = _run(cmd, _base_env(home, snap, site, t3), proj, payload)
    assert p3.returncode == 0 and p3.stdout == b"", f"disabled plugin emitted output: {p3.stdout!r}"
    assert len(_py_launches(t3)) >= 1

    # Re-enable plugin, warm stamp, then revoke consent -> stamp invalidates immediately -> empty stdout!
    settings_path.write_text(json.dumps({"theme": "dark", "enabledPlugins": {plugin_key: True}}), encoding="utf-8")
    _run(cmd, _base_env(home, snap, site, tmp_path / "t4.trace"), proj, payload)
    (home / ".claude" / "token-optimizer" / "config.json").write_text(
        json.dumps({"v5_welcome_shown": True, "enterprise_consent_shown": False}), encoding="utf-8"
    )
    t5 = tmp_path / "t5.trace"
    p5, _ = _run(cmd, _base_env(home, snap, site, t5), proj, payload)
    assert p5.returncode == 0 and p5.stdout == b"", f"opt-out consent emitted output: {p5.stdout!r}"
    assert len(_py_launches(t5)) >= 1


# ---------------------------------------------------------------------------
# 2. Bit-for-bit oracle parity: empty, repeated, changed, oversized, chunked
# ---------------------------------------------------------------------------

def test_exact_stdout_matches_python_oracle_for_all_request_shapes(tmp_path):
    cmd = _mcp_pre_command()
    home, proj, snap, site = _setup_home(
        tmp_path / "oracle",
        consent_obj={"v5_welcome_shown": True, "enterprise_consent_shown": True},
    )
    fast_trace = tmp_path / "fast.trace"
    py_trace = tmp_path / "py.trace"
    fast_env = _base_env(home, snap, site, fast_trace)
    py_env = _base_env(home, snap, site, py_trace, {"TOKEN_OPTIMIZER_MCP_PREFLIGHT_PYTHON": "1"})

    cases = [
        ("empty", b""),
        ("repeated-1", json.dumps({"session_id": bhf.SID, "tool_name": "mcp__x__y", "tool_input": {"a": 1}}).encode()),
        ("repeated-2", json.dumps({"session_id": bhf.SID, "tool_name": "mcp__x__y", "tool_input": {"a": 1}}).encode()),
        ("changed", json.dumps({"session_id": bhf.SID, "tool_name": "mcp__x__y", "tool_input": {"a": 2}}).encode()),
        ("oversized", b'{"session_id":"s1","blob":"' + (b"x" * 1_500_000) + b'"}'),
    ]
    for label, body in cases:
        pf, _ = _run(cmd, fast_env, proj, body)
        pp, _ = _run(cmd, py_env, proj, body)
        assert pf.returncode == pp.returncode == 0, label
        assert pf.stdout == pp.stdout == NEUTRAL, (label, pf.stdout, pp.stdout)
    assert _py_launches(fast_trace) == []
    assert len(_py_launches(py_trace)) >= len(cases)

    # Chunked delivery over pipe with pauses between chunks.
    def _run_chunked(env):
        proc = subprocess.Popen(["/bin/sh", "-c", cmd], cwd=proj, env=env,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        for part in (b'{"session_id":"', bhf.SID.encode(), b'","tool_name":"mcp__x__y","tool_input":{"k":"v"}}'):
            proc.stdin.write(part)
            proc.stdin.flush()
            time.sleep(0.03)
        proc.stdin.close()
        proc.stdin = None  # Python 3.9 flushes a closed pipe otherwise
        out, err = proc.communicate(timeout=10)
        return proc.returncode, out, err

    rc_f, out_f, err_f = _run_chunked(fast_env)
    rc_p, out_p, err_p = _run_chunked(py_env)
    assert rc_f == rc_p == 0 and out_f == out_p == NEUTRAL and err_f == b""


# ---------------------------------------------------------------------------
# 3. Guard fallbacks: holdout, legacy backfill, hostile JSON, missing root
# ---------------------------------------------------------------------------

def test_guards_fall_back_to_python_and_preserve_semantics(tmp_path):
    cmd = _mcp_pre_command()
    payload = json.dumps({"session_id": bhf.SID, "tool_name": "mcp__docs__get", "tool_input": {}}).encode()

    # Holdout paused -> falls back to Python and suppresses neutral output.
    home, proj, snap, site = _setup_home(
        tmp_path / "holdout",
        consent_obj={"v5_welcome_shown": True, "enterprise_consent_shown": True},
    )
    (snap / "holdout.paused").write_text("paused\n", encoding="utf-8")
    t_h = tmp_path / "holdout.trace"
    p_h, _ = _run(cmd, _base_env(home, snap, site, t_h), proj, payload)
    assert p_h.returncode == 0 and p_h.stdout == b""
    assert len(_py_launches(t_h)) >= 1

    # Legacy consent backfill (v5_welcome_shown without enterprise_consent_shown) -> Python backfills!
    home2, proj2, snap2, site2 = _setup_home(
        tmp_path / "backfill",
        consent_obj={"v5_welcome_shown": True},
    )
    t_b = tmp_path / "backfill.trace"
    p_b, _ = _run(cmd, _base_env(home2, snap2, site2, t_b), proj2, payload)
    assert p_b.returncode == 0 and p_b.stdout == NEUTRAL
    assert len(_py_launches(t_b)) >= 1
    saved = json.loads((home2 / ".claude" / "token-optimizer" / "config.json").read_text(encoding="utf-8"))
    assert saved.get("enterprise_consent_shown") is True

    # Hostile unicode-escaped opt-out in config.json -> never matched by shell, Python enforces opt-out!
    home3, proj3, snap3, site3 = _setup_home(tmp_path / "hostile")
    (home3 / ".claude" / "token-optimizer" / "config.json").write_text(
        '{"\\u0065nterprise_consent_shown": false}', encoding="utf-8"
    )
    t_u = tmp_path / "hostile.trace"
    p_u, _ = _run(cmd, _base_env(home3, snap3, site3, t_u), proj3, payload)
    assert p_u.returncode == 0 and p_u.stdout == b""
    assert len(_py_launches(t_u)) >= 1

    # Missing CLAUDE_PLUGIN_ROOT -> exits 0 with empty stdout and zero Python.
    env_missing = _base_env(home, snap, site, tmp_path / "missing.trace")
    env_missing.pop("CLAUDE_PLUGIN_ROOT")
    p_m, _ = _run(cmd, env_missing, proj, payload)
    assert p_m.returncode == 0 and p_m.stdout == b""


# ---------------------------------------------------------------------------
# 4. Post-call freshness observation, repeat_or and Hermes _lookup_archived intact
# ---------------------------------------------------------------------------

def test_post_call_freshness_observation_and_hermes_lookup_still_work(tmp_path):
    pre_cmd = _mcp_pre_command()
    post_cmd = _mcp_post_command()
    home, proj, snap, site = _setup_home(
        tmp_path / "freshness",
        consent_obj={"v5_welcome_shown": True, "enterprise_consent_shown": True},
    )
    local = home / ".claude" / "projects" / "fixture" / f"{bhf.SID}.jsonl"
    local.parent.mkdir(parents=True)
    bhf.write_transcript(local, large=False, runtime="claude")
    env = _base_env(home, snap, site, tmp_path / "fresh.trace")

    # Pre-call (fast path, 0 Python) + Post-call (archives & observes).
    pre_payload = json.dumps({"session_id": bhf.SID, "tool_name": "mcp__docs__item", "tool_input": {"q": 1}}).encode()
    p_pre, _ = _run(pre_cmd, env, proj, pre_payload)
    assert p_pre.returncode == 0 and p_pre.stdout == NEUTRAL
    assert _py_launches(tmp_path / "fresh.trace") == []

    post_p1 = bhf.build_payload(home, proj, local, "claude", "PostToolUse", "mcp__docs__item")
    post_p1["tool_input"] = {"q": 1}
    post_p1["tool_use_id"] = "call-1"
    r1, _ = _run(post_cmd, env, proj, json.dumps(post_p1).encode())
    out1 = json.loads(r1.stdout)["hookSpecificOutput"]["updatedMCPToolOutput"]
    assert "[Full result archived" in out1

    # Identical repeat -> repeat_or emits shorter repeat pointer.
    post_p2 = dict(post_p1, tool_use_id="call-2")
    r2, _ = _run(post_cmd, env, proj, json.dumps(post_p2).encode())
    out2 = json.loads(r2.stdout)["hookSpecificOutput"]["updatedMCPToolOutput"]
    assert out2.startswith("[Same result as the previous identical call")

    # Changed short response -> PostToolUse observe() marks tool live so future calls pass through.
    post_changed = dict(post_p1, tool_use_id="call-3", tool_response="live status changed")
    r3, _ = _run(post_cmd, env, proj, json.dumps(post_changed).encode())
    assert r3.returncode == 0 and r3.stdout.strip() == b""
    with sqlite3.connect(snap / "mcp-live.sqlite3") as conn:
        assert conn.execute("SELECT tool FROM live WHERE tool = ?", ("mcp__docs__item",)).fetchone() == ("mcp__docs__item",)

    # Hermes _lookup_archived and repeat_or remain importable on refetch_guard.
    import refetch_guard
    assert callable(refetch_guard.repeat_or)
    assert callable(refetch_guard._lookup_archived)

    # Direct Python fallback execution of refetch_guard.py does not import refetch_fingerprint.
    code = (
        "import io, runpy, sys\n"
        f"sys.path.insert(0, {str(SCRIPTS)!r})\n"
        "sys.stdin = io.StringIO('{}')\n"
        "runpy.run_module('refetch_guard', run_name='__main__')\n"
        "assert 'refetch_fingerprint' not in sys.modules, 'archive stack imported on PreToolUse fallback'\n"
    )
    sub = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=15)
    assert sub.returncode == 0, sub.stderr
    assert sub.stdout == NEUTRAL.decode()


def test_a_stat_that_rounds_the_time_still_matches_the_stamp(tmp_path):
    """Ubuntu 26.04's stat prints %.9Y in whole microseconds. The stamp never matched, so every call started Python."""
    target = tmp_path / "settings.json"
    target.write_text("{}", encoding="utf-8")
    stat = ('stat() { case "$2" in *%.9Y*) echo "1:2:3:100.324527000:200.000000000" ;; '
            '*) echo "1:2:3:100|200|2026-12-23 19:02:56.324527042 +0000|2026-12-23 19:02:57.000000009 -0330" ;; esac; }')
    got = subprocess.run(["bash", "-c", f'. "$1"; {stat}; OSTYPE=linux-gnu; _mcp_stat_token "$2"; printf %s "$_MCP_STAT"',
                          "bash", str(REPO / "hooks" / "mcp-preflight.sh"), str(target)],
                         capture_output=True, text=True, timeout=30)
    assert got.stdout == "1:2:3:100.324527042:200.000000009", got
