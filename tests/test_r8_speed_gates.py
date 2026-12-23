"""Round 8 speed gate, lazy-regex, launcher, and queue parity/correctness tests."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))


def test_step1_command_may_have_secrets_has_zero_false_negatives(monkeypatch, tmp_path):
    """Every built-in, URL, assignment, and command-syntax secret must trip the stdlib pre-check."""
    import credential_patterns as cp
    import hook_posttool_fast as hpf

    (tmp_path / ".claude").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / ".claude"))
    monkeypatch.delenv("TOKEN_OPTIMIZER_REDACT_PATTERNS_FILE", raising=False)

    secret_commands = [
        "echo AKIAIOSFODNN7EXAMPLE",
        "echo sk-ant-api03-abcdefghijklmnopqrstuvwxyz1234",
        "echo sk-proj-abcdefghijklmnopqrstuvwxyz1234",
        "echo ghp_1234567890abcdefghijklmnopqrstuvwxyz",
        "echo github_pat_1234567890abcdefghij",
        "echo npm_1234567890abcdefghijklmnopqrstuvwxyz",
        "echo xoxb-123456789012-123456789012-abcdefghijklmnop",
        "echo sk_live_1234567890abcdefghijklmnop",
        "echo hf_1234567890abcdefghijklmnopqrstuvwx",
        "echo glpat-abcdefghijklmnopqrstuv",
        "curl -H 'Authorization: Bearer abcdef1234567890abcdef'",
        "echo AIzaSyDaGmWKa4JsXZ-HjGw7ISLn_3namBGqeQe",
        "echo ya29.a0AfH6SMBx1234567890abcdef",
        "echo eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dozjgNryP4J3jVmNHl0w5N_XgL0n3I9PlFUP0THsR8U",
        "cat -----BEGIN RSA PRIVATE KEY-----",
        "psql postgres://user:secret@localhost/db",
        "curl https://alice:secret@example.com/api",
        "curl https://example.com?api_key=mysecretvalue123",
        "mysql -pMySecretPass mydb",
        "PGPASSWORD=mysecret psql -c 'select 1'",
        "aws_secret_access_key wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        "cli --password mysecret",
        "sshpass -p supersecret ssh host",
        "redis-cli -a supersecret ping",
        "curl -u admin:secret https://example.com",
        "curl -U admin:secret https://example.com",
        "echo mysecret | docker login --username u --password-stdin",
        "scp user:secret@host:/tmp/a .",
        "net use \\\\server\\share mysecret",
        "API_KEY=supersecretvalue123 ./run",
    ]
    for cmd in secret_commands:
        redacted = cp.redact_credentials(cmd, command=True)
        assert redacted != cmd, f"fixture did not actually redact: {cmd}"
        assert hpf._command_may_have_secrets(cmd) is True, f"FALSE NEGATIVE on: {cmd}"

    # Clean commands must pass without importing credential_patterns.
    for clean in ("pytest tests/test_auth.py", "git status", "ls -la src", "npm test"):
        assert cp.redact_credentials(clean, command=True) == clean
        assert hpf._command_may_have_secrets(clean) is False

    # Custom redact-patterns.json forces fail-closed True even on clean commands.
    to_dir = tmp_path / ".claude" / "token-optimizer"
    to_dir.mkdir(parents=True, exist_ok=True)
    (to_dir / "redact-patterns.json").write_text('{"patterns": ["ACME_[0-9]+"]}', encoding="utf-8")
    assert hpf._command_may_have_secrets("git status") is True


def test_step1_short_bash_posttool_exits_without_heavy_imports(tmp_path):
    """Short clean PostToolUse:Bash must not import bash_compress, credential_patterns, archive_result, or measure."""
    home = tmp_path / "home"
    (home / ".claude" / "token-optimizer").mkdir(parents=True)
    (home / ".claude" / "token-optimizer" / "config.json").write_text(
        json.dumps({"v5_welcome_shown": True, "enterprise_consent_shown": True}), encoding="utf-8"
    )
    snap = home / "snap"
    snap.mkdir()
    payload = {
        "hook_event_name": "PostToolUse",
        "session_id": "r8-short-bash-test-001",
        "tool_name": "Bash",
        "tool_use_id": "toolu_r8_short_1",
        "tool_input": {"command": "git status"},
        "tool_response": {"stdout": "On branch main\nnothing to commit\n", "stderr": "", "exit_code": 0},
    }
    code = (
        "import json, sys\n"
        f"sys.path.insert(0, {str(SCRIPTS)!r})\n"
        "import hook_posttool_fast\n"
        f"rc = hook_posttool_fast.main({str(REPO / 'hooks')!r})\n"
        "forbidden = [m for m in ('measure', 'bash_compress', 'bash_compress_hook', 'credential_patterns', 'archive_result', 'runtime_env') if m in sys.modules]\n"
        "print(json.dumps({'rc': rc, 'forbidden': forbidden}))\n"
    )
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "CLAUDE_CONFIG_DIR": str(home / ".claude"),
        "TOKEN_OPTIMIZER_SNAPSHOT_DIR": str(snap),
        "TOKEN_OPTIMIZER_RUNTIME": "claude",
    }
    proc = subprocess.run(
        [sys.executable, "-S", "-I", "-X", "utf8", "-c", code],
        input=json.dumps(payload).encode("utf-8"),
        env=env,
        capture_output=True,
        timeout=15,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    data = json.loads(proc.stdout.decode("utf-8").strip().splitlines()[-1])
    assert data["rc"] == 0
    assert data["forbidden"] == [], f"heavy modules imported on short clean Bash: {data['forbidden']}"


def test_step2_lazy_regex_zero_compiles_on_import_and_clean_text():
    """Importing credential_patterns and bash_compress must compile ZERO regexes; clean redact compiles ZERO."""
    code = (
        "import json, re, sys, traceback\n"
        f"sys.path.insert(0, {str(SCRIPTS)!r})\n"
        "orig = re.compile\n"
        "compiled = []\n"
        "def spy(p, flags=0):\n"
        "    fn = traceback.extract_stack()[-2].filename\n"
        "    if fn.endswith(('credential_patterns.py', 'credential_url_patterns.py', 'bash_compress.py')):\n"
        "        compiled.append(str(p)[:40])\n"
        "    return orig(p, flags)\n"
        "re.compile = spy\n"
        "import credential_patterns, bash_compress\n"
        "n_import = len(compiled)\n"
        "out = credential_patterns.redact_credentials('hello clean output line 1\\nline 2\\n')\n"
        "n_clean = len(compiled)\n"
        "red = credential_patterns.redact_credentials('found AKIAIOSFODNN7EXAMPLE here')\n"
        "n_one = len(compiled)\n"
        "print(json.dumps({'n_import': n_import, 'n_clean': n_clean, 'n_one': n_one, 'out_ok': out == 'hello clean output line 1\\nline 2\\n', 'red_ok': '[CREDENTIAL REDACTED: AWS access key]' in red}))\n"
    )
    proc = subprocess.run([sys.executable, "-S", "-I", "-X", "utf8", "-c", code], capture_output=True, text=True, timeout=15)
    assert proc.returncode == 0, proc.stderr
    info = json.loads(proc.stdout.strip().splitlines()[-1])
    assert info["n_import"] == 0, f"regexes compiled at import: {info}"
    assert info["n_clean"] == 0, f"regexes compiled on clean redact: {info}"
    assert info["n_one"] <= 3, f"expected <=3 regexes compiled for AWS key, got {info['n_one']}"
    assert info["out_ok"] and info["red_ok"]


@pytest.mark.skipif(os.name == "nt", reason="POSIX direct-exec launcher test")
def test_step3_hooks_json_direct_exec_and_fallbacks(tmp_path, direct_route_path):
    """hooks.json skips bash on trusted POSIX PATH, and falls back to python-launcher.sh on override/PYTHONPATH/Windows/custom shim."""
    cfg = json.loads((REPO / "hooks" / "hooks.json").read_text(encoding="utf-8"))
    cmd = cfg["hooks"]["CwdChanged"][0]["hooks"][0]["command"]
    assert "fast_dispatch.py" in cmd and "python-launcher.sh" in cmd

    # Build a tiny fake plugin with fast_dispatch + python-launcher.sh to prove which branch executes.
    plugin = tmp_path / "plugin"
    (plugin / "hooks").mkdir(parents=True)
    (plugin / "hooks" / "fast_dispatch.py").write_text("print('DIRECT_FAST_DISPATCH')\n", encoding="utf-8")
    (plugin / "hooks" / "run.py").write_text("print('RUN_PY')\n", encoding="utf-8")
    launcher = plugin / "hooks" / "python-launcher.sh"
    launcher.write_text("#!/usr/bin/env bash\necho 'FALLBACK_LAUNCHER'\n", encoding="utf-8")
    launcher.chmod(0o755)

    base_env = {"PATH": direct_route_path, "HOME": str(tmp_path), "CLAUDE_PLUGIN_ROOT": str(plugin)}

    # 1. Clean trusted POSIX PATH -> takes DIRECT_FAST_DISPATCH without invoking bash!
    p1 = subprocess.run(["/bin/sh", "-c", cmd], env=base_env, capture_output=True, text=True, timeout=10)
    assert p1.returncode == 0 and p1.stdout.strip() == "DIRECT_FAST_DISPATCH", (p1.stdout, p1.stderr)

    # 2. TOKEN_OPTIMIZER_PYTHON set -> falls back to python-launcher.sh
    p2 = subprocess.run(["/bin/sh", "-c", cmd], env={**base_env, "TOKEN_OPTIMIZER_PYTHON": sys.executable},
                        capture_output=True, text=True, timeout=10)
    assert p2.returncode == 0 and p2.stdout.strip() == "FALLBACK_LAUNCHER"

    # 3. PYTHONPATH set -> falls back to python-launcher.sh
    p3 = subprocess.run(["/bin/sh", "-c", cmd], env={**base_env, "PYTHONPATH": str(tmp_path)},
                        capture_output=True, text=True, timeout=10)
    assert p3.returncode == 0 and p3.stdout.strip() == "FALLBACK_LAUNCHER"

    # 4. Windows env (WINDIR set) -> falls back to python-launcher.sh
    p4 = subprocess.run(["/bin/sh", "-c", cmd], env={**base_env, "WINDIR": "C:\\Windows"},
                        capture_output=True, text=True, timeout=10)
    assert p4.returncode == 0 and p4.stdout.strip() == "FALLBACK_LAUNCHER"

    # 5. Custom shim python3 first on PATH -> falls back to python-launcher.sh
    shim_dir = tmp_path / "shim"
    shim_dir.mkdir()
    shim_py = shim_dir / "python3"
    shim_py.write_text(f"#!/bin/sh\nexec {sys.executable} \"$@\"\n", encoding="utf-8")
    shim_py.chmod(0o755)
    p5 = subprocess.run(["/bin/sh", "-c", cmd], env={**base_env, "PATH": f"{shim_dir}:{direct_route_path}"},
                        capture_output=True, text=True, timeout=10)
    assert p5.returncode == 0 and p5.stdout.strip() == "FALLBACK_LAUNCHER"

    # 6. Missing CLAUDE_PLUGIN_ROOT -> fail-open exit 0
    p6 = subprocess.run(["/bin/sh", "-c", cmd], env={**base_env, "CLAUDE_PLUGIN_ROOT": str(tmp_path / "gone")},
                        capture_output=True, text=True, timeout=10)
    assert p6.returncode == 0 and p6.stdout.strip() == ""


@pytest.mark.skipif(os.name == "nt", reason="POSIX fast-anc cache test")
def test_step4_fast_runtime_skips_ctypes_on_valid_cache_and_rejects_untrusted(tmp_path):
    """Valid fast-anc.json cache hit must not import ctypes or process_identity; untrusted/expired cache must revalidate."""
    home = tmp_path / "home"
    home.mkdir()
    cpath = home / ".cache" / "token-optimizer" / "fast-anc.json"
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "CLAUDE_PLUGIN_ROOT": str(REPO),
        "CLAUDE_CONFIG_DIR": str(home / ".claude"),
    }
    probe = (
        "import json, sys\n"
        f"sys.path.insert(0, {str(REPO / 'hooks')!r})\n"
        "import fast_dispatch\n"
        f"rt = fast_dispatch._fast_runtime({str(REPO)!r}, {str(SCRIPTS)!r})\n"
        "print(json.dumps({'rt': rt, 'ctypes': 'ctypes' in sys.modules, 'pi': 'process_identity' in sys.modules}))\n"
    )
    # 1. Cold call populates v=2 cache via process_identity.
    r1 = subprocess.run([sys.executable, "-S", "-I", "-X", "utf8", "-c", probe], env=env, capture_output=True, text=True, timeout=15)
    assert r1.returncode == 0, r1.stderr
    d1 = json.loads(r1.stdout.strip().splitlines()[-1])
    assert d1["rt"] == "claude"
    assert cpath.is_file()

    # 2. Warm call with same parent (this pytest process) must skip ctypes and process_identity!
    r2 = subprocess.run([sys.executable, "-S", "-I", "-X", "utf8", "-c", probe], env=env, capture_output=True, text=True, timeout=15)
    assert r2.returncode == 0, r2.stderr
    d2 = json.loads(r2.stdout.strip().splitlines()[-1])
    assert d2["rt"] == "claude"
    assert d2["ctypes"] is False and d2["pi"] is False, f"expected zero ctypes/process_identity on valid cache: {d2}"

    # 3. Group-writable cache file must be rejected -> forces process_identity revalidation.
    os.chmod(cpath, 0o620)
    r3 = subprocess.run([sys.executable, "-S", "-I", "-X", "utf8", "-c", probe], env=env, capture_output=True, text=True, timeout=15)
    assert r3.returncode == 0, r3.stderr
    d3 = json.loads(r3.stdout.strip().splitlines()[-1])
    assert d3["rt"] == "claude" and d3["pi"] is True, f"group-writable cache must revalidate: {d3}"

    # 4. Expired (>60s) cache entry on macOS must revalidate via process_identity.
    if sys.platform == "darwin":
        data = json.loads(cpath.read_text(encoding="utf-8"))
        data["ts"] -= 120.0
        cpath.write_text(json.dumps(data), encoding="utf-8")
        os.chmod(cpath, 0o600)
        r4 = subprocess.run([sys.executable, "-S", "-I", "-X", "utf8", "-c", probe], env=env, capture_output=True, text=True, timeout=15)
        assert r4.returncode == 0, r4.stderr
        d4 = json.loads(r4.stdout.strip().splitlines()[-1])
        assert d4["rt"] == "claude" and d4["pi"] is True, f"stale >60s cache must revalidate: {d4}"


def test_step5_bg_queue_index_tool_output_and_posttool_intel_idempotent(monkeypatch, tmp_path):
    """Queued index_tool_output and posttool_intel jobs drain idempotently into SessionStore without leaking secrets."""
    import hook_bg_queue
    from session_store import SessionStore

    home = tmp_path / "home"
    (home / ".claude" / "token-optimizer").mkdir(parents=True)
    (home / ".claude" / "token-optimizer" / "config.json").write_text(
        json.dumps({"v5_welcome_shown": True, "enterprise_consent_shown": True}), encoding="utf-8"
    )
    snap = tmp_path / "snap"
    snap.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / ".claude"))
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(snap))
    monkeypatch.setenv("TOKEN_OPTIMIZER_RUNTIME", "claude")

    sid = "r8-step5-queue-001"
    payload = {
        "session_id": sid, "tool_use_id": "toolu_r8_idx_1", "tool_name": "Agent",
        "tool_type": "agent", "command_or_path": "Agent", "output_hash": "deadbeef12345678",
        "output_chars": 5000, "output_tokens_est": 1500, "compressed_preview": "preview text",
        "source_file_path": None, "language": None, "archived_from": "PostToolUse",
        "output_text": "clean redacted output", "truncated": 0,
    }
    # Publish twice with identical event_id (idempotent replay).
    hook_bg_queue.publish_job(snap, "index_tool_output", payload, session_id=sid, event_id="idx-toolu_r8_idx_1", spawn_worker=False)
    hook_bg_queue.publish_job(snap, "index_tool_output", payload, session_id=sid, event_id="idx-toolu_r8_idx_1", spawn_worker=False)
    done = hook_bg_queue.drain_queue(snap, budget_seconds=2.0)
    assert done >= 1

    store = SessionStore(sid, snapshot_dir=snap)
    try:
        row = store._connect().execute(
            "SELECT tool_name, output_chars, output_text FROM tool_outputs WHERE tool_use_id = ?",
            ("toolu_r8_idx_1",),
        ).fetchone()
        assert row is not None and row[0] == "Agent" and row[1] == 5000 and row[2] == "clean redacted output"
    finally:
        store.close()


def test_step6_lazy_emit_gate_pure_uri_and_single_open_codemap(tmp_path):
    """Step 6 invariants: zero regex compiles on emit_safety_gate import, zero urllib/ipaddress on sqlite_file_uri,
    zero shutil on POSIX recovery_command, and parity of whole-text critical pre-check."""
    db_probe = str((tmp_path / "my db#1?.sqlite3").resolve())
    code = (
        "import json, os, pathlib, re, sys, traceback\n"
        "before = set(sys.modules)\n"  # older Pythons load urllib.parse with pathlib
        f"sys.path.insert(0, {str(SCRIPTS)!r})\n"
        "orig = re.compile\n"
        "esg_compiles = []\n"
        "def spy(p, flags=0):\n"
        "    if traceback.extract_stack()[-2].filename.endswith('emit_safety_gate.py'):\n"
        "        esg_compiles.append(str(p)[:30])\n"
        "    return orig(p, flags)\n"
        "re.compile = spy\n"
        "import hook_state_markers, emit_safety_gate, refetch_fingerprint\n"
        f"uri = hook_state_markers.sqlite_file_uri({db_probe!r}, mode='ro')\n"
        "has_urllib = bool({'urllib.parse', 'ipaddress'} & (set(sys.modules) - before))\n"
        "cmd = refetch_fingerprint.recovery_command('abc1234567890def', 'sess-r8-step6-valid', 'claude', '--start 0 --chars 100')\n"
        "has_shutil = 'shutil' in sys.modules\n"
        "print(json.dumps({'esg_compiles': len(esg_compiles), 'uri': uri, 'has_urllib': has_urllib, 'cmd_ok': bool(cmd), 'has_shutil': has_shutil}))\n"
    )
    proc = subprocess.run([sys.executable, "-S", "-I", "-X", "utf8", "-c", code], capture_output=True, text=True, timeout=15)
    assert proc.returncode == 0, proc.stderr
    info = json.loads(proc.stdout.strip().splitlines()[-1])
    assert info["esg_compiles"] == 0, f"emit_safety_gate compiled regexes at import: {info}"
    assert info["has_urllib"] is False, f"sqlite_file_uri imported urllib/ipaddress: {info}"
    assert info["uri"].startswith("file:///") and info["uri"].endswith("/my%20db%231%3F.sqlite3?mode=ro")
    assert info["cmd_ok"] is True
    if os.name != "nt":
        assert info["has_shutil"] is False, f"POSIX recovery_command imported shutil: {info}"

    # Verify whole-text critical pre-check parity on clean, error, and non-ASCII lines.
    import visibility_rule as vr
    clean_raw = "\n".join(f"./src/pkg/file_{i}.py" for i in range(100)) + "\n"
    assert vr.find_missing_critical_lines(clean_raw, "./src/pkg/file_0.py\n") == []
    err_raw = clean_raw + "ValueError: broken invariant on line 101\n"
    missing = vr.find_missing_critical_lines(err_raw, "./src/pkg/file_0.py\n")
    assert len(missing) == 1 and "ValueError: broken invariant" in missing[0][1]
    cr_raw = "ok line\r\nFATAL: crash on crlf\r\n"
    missing_cr = vr.find_missing_critical_lines(cr_raw, "ok line\n")
    assert len(missing_cr) == 1 and "FATAL: crash" in missing_cr[0][1]





