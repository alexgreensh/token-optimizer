"""Known-bad controls for Speed Step 3: one trusted, isolated launcher.

Exercises:
  - Atomic stable version pointer (zero directory enumeration on installed path)
  - Version deletion fallback (deleted pointed version -> discovers newer sibling)
  - Explicit interpreter override (TOKEN_OPTIMIZER_PYTHON)
  - Missing Python (fail-open exit 0)
  - Copied installations, spaces in paths, symlinks
  - Hostile working directories (decoy modules in cwd cannot shadow trusted roots)
  - Custom site behavior (PYTHONPATH sitecustomize runs when set; -S -I -X utf8 skips site when unset)
  - Killed children (SIGTERM reaps child process group cleanly)
  - Single interpreter per hook invocation on normal POSIX path
  - Cursor and Antigravity isolated flags (-S -I -X utf8) with real bridge execution
"""
from __future__ import annotations

import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX launcher controls; Windows has its own suite")

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import antigravity_install  # noqa: E402
import codex_install  # noqa: E402
import cursor_install  # noqa: E402
import install_pointer  # noqa: E402


def _make_minimal_plugin(dest: Path, script_body: str) -> Path:
    hooks_dir = dest / "hooks"
    scripts_dir = dest / "skills" / "token-optimizer" / "scripts"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    scripts_dir.mkdir(parents=True, exist_ok=True)
    for name in ("python-launcher.sh", "run.py", "module_runner.py", "mcp-preflight.sh", "mcp_preflight_cache.py"):
        src = REPO / "hooks" / name
        if src.exists():
            shutil.copy2(src, hooks_dir / name)
    for name in ("hook_io.py", "hook_runtime.py", "plugin_env.py", "runtime_env.py", "utf8_io.py"):
        src = SCRIPTS / name
        if src.exists():
            shutil.copy2(src, scripts_dir / name)
    (scripts_dir / "codemap_hint.py").write_text(script_body, encoding="utf-8")
    return dest


def _clean_env(home: Path, plugin_root: Path | None = None, extra: dict | None = None) -> dict:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "TOKEN_OPTIMIZER_SNAPSHOT_DIR": str(home / "snap"),
    }
    if plugin_root is not None:
        env["CLAUDE_PLUGIN_ROOT"] = str(plugin_root)
    if extra:
        env.update(extra)
    return env


def test_isolated_mode_skips_site_and_enforces_utf8_in_one_interpreter(tmp_path):
    """Normal POSIX path runs -S -I -X utf8 inside ONE Python process (no site import,
    no second Python interpreter) and honors explicit PYTHONPYCACHEPREFIX under -I."""
    home = tmp_path / "home"
    home.mkdir()
    pycache = tmp_path / "ext-pycache"
    plugin = _make_minimal_plugin(
        tmp_path / "plugin copy with spaces",
        (
            "import json, os, sys\n"
            "print(json.dumps({\n"
            "    'pid': os.getpid(),\n"
            "    'isolated': bool(sys.flags.isolated),\n"
            "    'no_site': bool(sys.flags.no_site),\n"
            "    'utf8_mode': bool(sys.flags.utf8_mode),\n"
            "    'site_loaded': 'site' in sys.modules,\n"
            "    'pycache_prefix': sys.pycache_prefix,\n"
            "    'cwd_in_path': '' in sys.path or '.' in sys.path,\n"
            "}))\n"
        ),
    )
    # Put hostile decoy modules in cwd to prove isolated launcher never imports them.
    hostile_cwd = tmp_path / "hostile cwd"
    hostile_cwd.mkdir()
    for decoy in ("runtime_env.py", "plugin_env.py", "hook_io.py", "codemap_hint.py", "site.py"):
        (hostile_cwd / decoy).write_text("raise RuntimeError('HOSTILE_CWD_IMPORTED')\n", encoding="utf-8")

    env = _clean_env(home, plugin, {"PYTHONPYCACHEPREFIX": str(pycache)})
    proc = subprocess.run(
        ["bash", str(plugin / "hooks" / "python-launcher.sh"),
         str(plugin / "hooks" / "run.py"), "skills/token-optimizer/scripts/codemap_hint.py"],
        cwd=hostile_cwd, env=env, capture_output=True, text=True, timeout=15,
    )
    assert proc.returncode == 0, proc.stderr
    info = json.loads(proc.stdout)
    assert info["isolated"] is True
    assert info["no_site"] is True
    assert info["utf8_mode"] is True
    assert info["site_loaded"] is False
    assert info["cwd_in_path"] is False
    assert info["pycache_prefix"] == str(pycache)
    # Bytecode must land in pycache, never inside the plugin copy or hostile cwd.
    assert not (hostile_cwd / "__pycache__").exists()


def test_custom_site_behavior_preserved_when_pythonpath_is_set(tmp_path):
    """When PYTHONPATH is set (custom site / wire trace), sitecustomize.py MUST still run."""
    home = tmp_path / "home"
    home.mkdir()
    site_dir = tmp_path / "custom_site"
    site_dir.mkdir()
    trace = tmp_path / "site.trace"
    (site_dir / "sitecustomize.py").write_text(
        f"import os\nwith open({str(trace)!r}, 'a', encoding='utf-8') as f: f.write('loaded\\n')\n",
        encoding="utf-8",
    )
    plugin = _make_minimal_plugin(tmp_path / "plugin", "print('ok')\n")
    env = _clean_env(home, plugin, {"PYTHONPATH": str(site_dir)})
    proc = subprocess.run(
        ["bash", str(plugin / "hooks" / "python-launcher.sh"),
         str(plugin / "hooks" / "run.py"), "skills/token-optimizer/scripts/codemap_hint.py"],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=15,
    )
    assert proc.returncode == 0 and proc.stdout.strip() == "ok", proc.stderr
    assert trace.is_file() and "loaded" in trace.read_text(encoding="utf-8")


def test_interpreter_override_and_missing_python_fail_open(tmp_path):
    """TOKEN_OPTIMIZER_PYTHON override wins; missing Python fails open cleanly."""
    home = tmp_path / "home"
    home.mkdir()
    plugin = _make_minimal_plugin(tmp_path / "plugin", "print('override_ok')\n")
    marker = tmp_path / "override.used"
    wrapper = tmp_path / "custom_py"
    wrapper.write_text(
        f"#!/bin/sh\necho used >> {shlex.quote(str(marker))}\nexec {shlex.quote(sys.executable)} \"$@\"\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    env = _clean_env(home, plugin, {"TOKEN_OPTIMIZER_PYTHON": str(wrapper)})
    proc = subprocess.run(
        ["bash", str(plugin / "hooks" / "python-launcher.sh"),
         str(plugin / "hooks" / "run.py"), "skills/token-optimizer/scripts/codemap_hint.py"],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=15,
    )
    assert proc.returncode == 0 and "override_ok" in proc.stdout
    assert marker.is_file()

    # Missing Python on an empty PATH must NOT crash with non-zero blocking code 2.
    empty_bin = tmp_path / "empty_bin"
    empty_bin.mkdir()
    env_missing = _clean_env(home, plugin, {"PATH": str(empty_bin)})
    proc2 = subprocess.run(
        ["/bin/bash", str(plugin / "hooks" / "python-launcher.sh"),
         str(plugin / "hooks" / "run.py"), "skills/token-optimizer/scripts/codemap_hint.py"],
        cwd=tmp_path, env=env_missing, capture_output=True, text=True, timeout=15,
    )
    # Direct python-launcher.sh exits 0 (fail-open hook) or 127 when no Python exists at all,
    # never exit 2 (host block).
    assert proc2.returncode in (0, 127)


def test_atomic_version_pointer_skips_dir_enumeration_and_survives_version_deletion(
        tmp_path, monkeypatch, direct_route_path):
    """Semver marketplace command reads atomic pointer with ZERO ls/grep/sort/tail;
    when pointed version is deleted, falls back cleanly to newest surviving semver dir."""
    base = tmp_path / "cache" / "token-optimizer"
    v_old = _make_minimal_plugin(base / "5.13.87", "print('v_old')\n")
    v_new = _make_minimal_plugin(base / "5.13.88", "print('v_new')\n")
    # Also test symlinked version root.
    v_link = base / "5.13.89"
    v_link_target = _make_minimal_plugin(tmp_path / "symlink target dir", "print('v_link')\n")
    v_link.symlink_to(v_link_target, target_is_directory=True)

    # Atomic pointer refresh points to 5.13.88 first.
    install_pointer.refresh_version_pointer(v_new)
    assert install_pointer.read_version_pointer(base) == v_new.resolve()

    monkeypatch.setattr(codex_install, "_repo_root", lambda: v_old)
    cmd = codex_install._hook_command("skills/token-optimizer/scripts/codemap_hint.py")

    # Plant counting stubs for ls/grep/sort/tail ahead of system bins on PATH.
    stub_dir = tmp_path / "enum_stubs"
    stub_dir.mkdir()
    enum_log = tmp_path / "enum.log"
    for tool in ("ls", "grep", "sort", "tail"):
        real = shutil.which(tool)
        p = stub_dir / tool
        p.write_text(f"#!/bin/sh\necho {tool} >> {shlex.quote(str(enum_log))}\nexec {shlex.quote(real)} \"$@\"\n",
                     encoding="utf-8")
        p.chmod(0o755)

    home = tmp_path / "home"
    home.mkdir()
    # With a Python the launcher does not know, it tidies its cache folder (one `ls`)
    # the first time; that is not the version search this test is about.
    env = _clean_env(home, extra={"PATH": f"{stub_dir}:{direct_route_path}"})
    # 1. Valid pointer -> runs v_new with ZERO directory enumeration calls!
    r1 = subprocess.run(["/bin/sh", "-c", cmd], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=15)
    assert r1.returncode == 0 and r1.stdout.strip() == "v_new", (r1.stdout, r1.stderr)
    assert not enum_log.exists(), f"Pointer hit enumerated directory: {enum_log.read_text()}"

    # 2. Delete pointed version (5.13.88) -> fallback discovers newest surviving (5.13.89 symlink)!
    shutil.rmtree(v_new)
    r2 = subprocess.run(["/bin/sh", "-c", cmd], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=15)
    assert r2.returncode == 0 and r2.stdout.strip() == "v_link", (r2.stdout, r2.stderr)
    assert enum_log.exists(), "Fallback after version deletion did not trigger semver discovery"


def test_sigterm_reaps_child_process_group_cleanly(tmp_path):
    """Cancellation via SIGTERM must reap both dispatcher and any spawned grandchild."""
    home = tmp_path / "home"
    home.mkdir()
    child_pid_file = tmp_path / "grandchild.pid"
    plugin = _make_minimal_plugin(
        tmp_path / "plugin",
        (
            "import subprocess, time\n"
            f"p = subprocess.Popen(['sleep', '30'])\n"
            f"open({str(child_pid_file)!r}, 'w').write(str(p.pid))\n"
            "time.sleep(30)\n"
        ),
    )
    env = _clean_env(home, plugin)
    proc = subprocess.Popen(
        ["bash", str(plugin / "hooks" / "python-launcher.sh"),
         str(plugin / "hooks" / "run.py"), "skills/token-optimizer/scripts/codemap_hint.py"],
        cwd=tmp_path, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    deadline = time.monotonic() + 5.0
    while not child_pid_file.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert child_pid_file.exists(), "grandchild never started"
    grandchild_pid = int(child_pid_file.read_text().strip())
    proc.send_signal(signal.SIGTERM)
    proc.wait(timeout=5)
    # Give OS a moment to reap the process group, then verify grandchild is dead.
    end = time.monotonic() + 2.0
    alive = True
    while time.monotonic() < end:
        try:
            os.kill(grandchild_pid, 0)
            time.sleep(0.05)
        except ProcessLookupError:
            alive = False
            break
    if alive:
        try:
            os.kill(grandchild_pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    assert not alive, f"grandchild {grandchild_pid} survived SIGTERM"


@pytest.mark.usefixtures("installer_python")
def test_cursor_and_antigravity_bridges_execute_under_isolated_flags(tmp_path):
    """Cursor and Antigravity install commands use -S -I -X utf8 and run their bridges cleanly."""
    cur_cmds = cursor_install._hook_entries(SCRIPTS / "cursor_hook_bridge.py")
    ag_cmds = antigravity_install._hooks_config(SCRIPTS / "antigravity_hook_bridge.py")[antigravity_install.HOOK_NAME]
    assert "-S -I -X utf8" in cur_cmds["preToolUse"][0]["command"]
    assert "-S -I -X utf8" in ag_cmds["PreToolUse"][0]["hooks"][0]["command"]

    # Smoke-run Antigravity PreInvocation under its exact generated isolated command.
    home = tmp_path / "ag_home"
    (home / ".gemini" / "token-optimizer").mkdir(parents=True)
    (home / ".gemini" / "token-optimizer" / "config.json").write_text(
        json.dumps({"antigravity_consent": True}), encoding="utf-8"
    )
    r = subprocess.run(
        ["/bin/sh", "-c", ag_cmds["PreInvocation"][0]["command"]],
        cwd=tmp_path,
        env={"PATH": os.environ["PATH"], "HOME": str(home)},
        input=json.dumps({"conversationId": "c1", "invocationNum": 2}).encode(),
        capture_output=True, timeout=15,
    )
    assert r.returncode == 0 and b"Traceback" not in r.stderr
