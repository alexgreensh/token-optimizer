"""Known-bad controls and oracle parity for Speed Step 4 (lean hook decisions).

Proves:
  1. Fresh HOME, empty bytecode cache, and deliberately unavailable measurement
     compiler: critical PreCompact dynamic-compact-instructions STILL executes
     with populated guidance (a silent empty return fails the test).
  2. ZERO `measure` import and ZERO 50 ms polling sleep on the lean route.
  3. Bit-for-bit identical stdout between lean hook_dynamic_compact and legacy
     measure.dynamic_compact_instructions on populated stores (active files,
     decisions, errors, high-value outputs, modes, closed-work drops) and empty stores.
  4. Settings cache keys on file identity (st_dev, st_ino), nanosecond mtime,
     and size; preserves project overrides; invalidates immediately on same-size
     atomic replacement; places no bytecode in the user's checkout.
  5. Optional report/CLI/dashboard modules compile outside the hook's cold wait:
     a cold report/audit module does NOT stall `_measure_bytecode_ready`.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
HOOKS = REPO / "hooks"
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
BENCH_DIR = REPO / "scripts"
for _p in (HOOKS, SCRIPTS, BENCH_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import bench_hooks_fixtures as bhf  # noqa: E402
import hook_config_cache as hcc  # noqa: E402
from _measure import config_cache as measure_config_cache  # noqa: E402


def _seed_populated_session(home: Path, snap: Path, proj: Path, sid: str) -> None:
    import delta_diff
    import session_store
    import token_estimate

    proj.mkdir(parents=True, exist_ok=True)
    snap.mkdir(parents=True, exist_ok=True)
    f1 = proj / bhf.FIXTURE_NAME
    f1.write_text(bhf.FIXTURE_CODE, encoding="utf-8")
    st = os.stat(f1)

    store = session_store.SessionStore(sid, snapshot_dir=snap)
    try:
        store.upsert_file_entry(str(f1.resolve()), {
            "mtime_ns": st.st_mtime_ns,
            "size_bytes": st.st_size,
            "ranges_seen": [[0, 0]],
            "content_hash": delta_diff.content_hash(bhf.FIXTURE_CODE),
            "tokens_est": token_estimate.estimate_tokens(bhf.FIXTURE_CODE),
            "read_count": 3,
            "last_access": time.time(),
            "pending_read": "",
        })
        store.insert_intel_event("Bash", "i1", "ERR: AssertionError in test_gate\nDetail line", 42)
        store.insert_tool_output(
            tool_use_id="out_1", tool_name="Bash", tool_type="bash",
            command_or_path="pytest tests/test_bench_hooks_gate.py",
            output_hash="0123456789abcdef", output_chars=4200,
            output_tokens_est=1050, compressed_preview="18 passed",
            output_text="18 passed\n" * 80,
        )
        store.set_meta("current_mode", "debug")
        store.set_meta("session_decisions", json.dumps([bhf.DECISION_TEXT]))
    finally:
        store.close()


def test_lean_precompact_executes_with_unavailable_compiler_no_measure_import_and_no_sleep(tmp_path):
    """Known-bad control: fresh HOME, empty bytecode cache, compiler disabled/failing.
    Legacy route would block or return empty; lean route executes with ZERO measure
    import and ZERO polling sleep, matching legacy oracle output byte-for-byte."""
    home = tmp_path / "fresh_home"
    proj = home / "project"
    snap = home / "snapshots"
    pycache = tmp_path / "empty_pycache"
    pycache.mkdir()
    _seed_populated_session(home, snap, proj, bhf.SID)

    payload = json.dumps({"session_id": bhf.SID, "cwd": str(proj), "hook_event_name": "PreCompact"})

    # Probe driver runs module_runner.main() with:
    #   - _start_background_compile deliberately broken (raises RuntimeError)
    #   - time.sleep instrumented to fail if any polling sleep occurs
    #   - sys.modules audited to prove `measure` is NEVER imported
    driver = (
        "import json, sys, time\n"
        f"sys.pycache_prefix = {str(pycache)!r}\n"
        f"sys.path.insert(0, {str(HOOKS)!r})\n"
        "import module_runner as mr\n"
        "sleeps = []\n"
        "orig_sleep = time.sleep\n"
        "def _spy_sleep(dt):\n"
        "    sleeps.append(dt)\n"
        "    return orig_sleep(dt)\n"
        "time.sleep = _spy_sleep\n"
        "def _broken_compiler(*a, **kw):\n"
        "    raise RuntimeError('compiler deliberately unavailable')\n"
        "mr._start_background_compile = _broken_compiler\n"
        f"sys.argv = ['module_runner.py', {str(SCRIPTS)!r}, 'measure', 'dynamic-compact-instructions', '--quiet']\n"
        "rc = mr.main()\n"
        "loaded_measure = sorted(m for m in sys.modules if m == 'measure' or m.startswith('_measure.'))\n"
        "sys.stderr.write(json.dumps({\n"
        "    'rc': rc,\n"
        "    'measure_imported': ('measure' in sys.modules) or ('_measure.continuity' in sys.modules),\n"
        "    'loaded_measure': loaded_measure,\n"
        "    'sleeps': sleeps,\n"
        "}) + '\\n')\n"
    )
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "TOKEN_OPTIMIZER_SNAPSHOT_DIR": str(snap),
        "TOKEN_OPTIMIZER_COLD_COMPILE_WAIT_S": "0",
        # No 2 s limit: a slow machine would get an empty answer instead of the text compared here.
        "TOKEN_OPTIMIZER_HOOK_BUDGET_MS": "0",
        "PYTHONPYCACHEPREFIX": str(pycache),
    }

    # 1. Lean route: fresh HOME, empty pycache, broken compiler -> MUST emit populated guidance.
    # Real hooks always set the start time. Without it the process list comes from `ps`,
    # and Python itself sleeps 1 ms while it waits for that child.
    lean = subprocess.run(
        [sys.executable, "-S", "-I", "-X", "utf8", "-c", driver], cwd=proj,
        env=dict(env, TOKEN_OPTIMIZER_HOOK_STARTED_WALL=str(time.time())),
        input=payload, capture_output=True, text=True, encoding="utf-8", timeout=20,
    )
    assert lean.returncode == 0, lean.stderr
    assert lean.stdout.strip(), "Lean route returned silent empty stdout!"
    assert "COMPACTION GUIDANCE (session-specific, mode=debug):" in lean.stdout
    assert bhf.DECISION_TEXT in lean.stdout
    assert "ERR: AssertionError in test_gate" in lean.stdout
    meta = json.loads(lean.stderr.strip().splitlines()[-1])
    assert meta["measure_imported"] is False, f"Lean route imported measure.py: {meta}"
    assert meta["sleeps"] == [], f"Lean route slept during polling: {meta}"
    # Bytecode must never land in the user's project checkout.
    assert not (proj / "__pycache__").exists()

    # 2. Oracle parity: legacy measure.dynamic_compact_instructions produces bit-for-bit identical stdout.
    oracle_env = dict(env, TOKEN_OPTIMIZER_LEGACY_DYNAMIC_COMPACT="1", TOKEN_OPTIMIZER_COLD_COMPILE_WAIT_S="-1")
    oracle = subprocess.run(
        [sys.executable, "-S", "-I", "-X", "utf8", "-c", driver],
        cwd=proj, env=oracle_env, input=payload, capture_output=True, text=True, encoding="utf-8", timeout=120,
    )
    assert oracle.returncode == 0, oracle.stderr
    oracle_meta = json.loads(oracle.stderr.strip().splitlines()[-1])
    assert oracle_meta["measure_imported"] is True, "Control check: legacy route must import measure"
    assert lean.stdout == oracle.stdout, f"Stdout mismatch!\nLEAN:\n{lean.stdout}\nORACLE:\n{oracle.stdout}"


def test_settings_cache_uses_file_identity_mtime_size_and_preserves_project_overrides(tmp_path):
    """Cache keys on (st_dev, st_ino, st_mtime_ns, st_size); same-size atomic
    replacement invalidates immediately; project overrides win and invalidate too."""
    hcc.clear_cache()
    measure_config_cache.clear()

    user_cfg = tmp_path / "user_config.json"
    proj_dir = tmp_path / "proj"
    (proj_dir / ".claude").mkdir(parents=True)
    proj_cfg = proj_dir / ".claude" / "token-optimizer.json"

    # Initial user + project configs.
    user_cfg.write_text('{"mode": "aaa", "user_only": 1}', encoding="utf-8")
    proj_cfg.write_text('{"mode": "bbb", "proj_only": 2}', encoding="utf-8")

    merged = hcc.read_settings_with_project_override(user_cfg, proj_dir)
    assert merged == {"mode": "bbb", "user_only": 1, "proj_only": 2}
    merged_m = measure_config_cache.read_with_project_override(user_cfg, proj_dir, json)
    assert merged_m == merged

    # Same-size, SAME-MTIME atomic replacement (new inode!) MUST invalidate both caches.
    orig_st = os.stat(proj_cfg)
    replacement = proj_cfg.with_suffix(".tmp")
    replacement.write_text('{"mode": "ccc", "proj_only": 2}', encoding="utf-8")
    assert replacement.stat().st_size == orig_st.st_size
    os.utime(replacement, ns=(orig_st.st_atime_ns, orig_st.st_mtime_ns))
    os.replace(replacement, proj_cfg)
    assert os.stat(proj_cfg).st_ino != orig_st.st_ino

    merged2 = hcc.read_settings_with_project_override(user_cfg, proj_dir)
    assert merged2["mode"] == "ccc", f"hook_config_cache missed same-size/same-mtime inode swap: {merged2}"
    merged2_m = measure_config_cache.read_with_project_override(user_cfg, proj_dir, json)
    assert merged2_m["mode"] == "ccc", f"_measure.config_cache missed same-size/same-mtime inode swap: {merged2_m}"

    # Verify extracted helpers produce clean envelopes and consent decisions.
    env_out = hcc.format_hook_envelope("SessionStart", additional_context="ctx", system_message="msg")
    assert json.loads(env_out) == {
        "systemMessage": "msg",
        "hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": "ctx"},
    }
    assert hcc.check_consent_fast(user_cfg) is True
    opt_out = tmp_path / "optout.json"
    opt_out.write_text('{"enterprise_consent_shown": false}', encoding="utf-8")
    assert hcc.check_consent_fast(opt_out) is False


def test_optional_report_and_cli_modules_compile_outside_hook_wait(tmp_path, monkeypatch):
    """Cold report/CLI/dashboard modules must NOT stall _measure_bytecode_ready when
    the 15 eager hook sources are fresh; a cold eager domain (runtime.py) still gates."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("mr_step4", HOOKS / "module_runner.py")
    mr = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mr)

    scripts = tmp_path / "scripts"
    pkg = scripts / "_measure"
    pkg.mkdir(parents=True)
    (scripts / "measure.py").write_text("VALUE = 1\n", encoding="utf-8")
    for name in mr._MEASURE_PACKAGE_SOURCES:
        (pkg / name).write_text("VALUE = 1\n", encoding="utf-8")

    # Eager sources are fresh, optional report/CLI modules (audit.py, dashboard.py, cli.py, pilot_report.py) are cold.
    cold_optional = {"audit.py", "dashboard.py", "cli.py", "pilot_report.py", "savings.py", "sessions.py"}
    monkeypatch.setattr(mr, "_bytecode_path", lambda src: str(tmp_path / "cache" / (Path(src).name + ".pyc")))
    monkeypatch.setattr(mr, "_bytecode_fresh", lambda src, cache: Path(src).name not in cold_optional)
    started = []
    monkeypatch.setattr(mr, "_start_background_compile", lambda *a: started.append(a) or None)

    assert mr._measure_bytecode_ready(str(scripts), 0.0) is True
    assert started == [], "Cold optional modules should not block hook readiness"

    # Control: when an eager domain (runtime.py) IS cold, gate still returns False at wait=0.
    monkeypatch.setattr(mr, "_bytecode_fresh", lambda src, cache: Path(src).name != "runtime.py")
    monkeypatch.setattr(mr, "_start_background_compile", lambda *a: type("C", (), {"poll": lambda self: None})())
    assert mr._measure_bytecode_ready(str(scripts), 0.0) is False

    # Ordered compiler list places all eager sources BEFORE optional report/CLI modules.
    ordered = [Path(p).name for p in mr._ordered_compile_sources(str(scripts / "measure.py"))]
    assert len(ordered) == 1 + len(mr._MEASURE_PACKAGE_SOURCES)
    eager_end = 1 + len(mr._HOOK_EAGER_PACKAGE_SOURCES)
    assert "measure.py" in ordered[:eager_end]
    assert "runtime.py" in ordered[:eager_end]
    assert "audit.py" in ordered[eager_end:]
    assert "dashboard.py" in ordered[eager_end:]
    assert "cli.py" in ordered[eager_end:]
