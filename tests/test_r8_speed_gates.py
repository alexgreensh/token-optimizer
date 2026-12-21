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

