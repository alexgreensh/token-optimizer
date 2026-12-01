"""Python exits 2 on a missing script, and a hook that exits 2 blocks the user.

The wrapper checks only python-launcher.sh and then `exec`s it, so the launcher
itself must end 0 when hooks/run.py is gone.

Run: python3 -m pytest tests/test_launcher_missing_run_py.py -v
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
LAUNCHER = REPO / "hooks" / "python-launcher.sh"
pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX shells")
BASHES = sorted({b for b in ("/bin/bash", "/opt/homebrew/bin/bash", "/usr/local/bin/bash", shutil.which("bash"))
                 if b and os.path.exists(b)})
DIRS = ["plugin", "plug in (x)"]


def _entries(rel="hooks/hooks.json"):
    data = json.loads((REPO / rel).read_text(encoding="utf-8"))["hooks"]
    return [pytest.param(h["command"], id=f"{event}-{i}-{j}")
            for event, groups in data.items() for i, g in enumerate(groups) for j, h in enumerate(g["hooks"])]


def _root(tmp_path, name="plugin", run_py=None):
    root = tmp_path / name
    (root / "hooks").mkdir(parents=True)
    shutil.copy2(LAUNCHER, root / "hooks" / "python-launcher.sh")
    if run_py is not None:
        (root / "hooks" / "run.py").write_text(run_py)
    return root


def _env(tmp_path, **extra):
    return {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "TMPDIR": str(tmp_path),
            "TOKEN_OPTIMIZER_PYTHON": sys.executable, "TOKEN_OPTIMIZER_PY_CACHE": "", **extra}


def _launch(tmp_path, root, *args, bash="/bin/bash", **env):
    return subprocess.run([bash, str(root / "hooks" / "python-launcher.sh"), *args], capture_output=True,
                          input=b"{}", timeout=60, cwd=str(tmp_path), env=_env(tmp_path, **env))


def test_every_entry_is_covered():
    assert len(_entries()) == 16


@pytest.mark.parametrize("name", DIRS)
@pytest.mark.parametrize("command", _entries())
def test_every_hook_ends_zero_without_run_py(tmp_path, command, name):
    root = _root(tmp_path, name)
    p = subprocess.run(["/bin/sh", "-c", command], capture_output=True, input=b"{}", timeout=60, cwd=str(tmp_path),
                       env=_env(tmp_path, CLAUDE_PLUGIN_ROOT=str(root)))
    assert (p.returncode, p.stdout, p.stderr) == (0, b"", b"")


@pytest.mark.parametrize("command", _entries("cowork/token-optimizer/hooks/hooks.json"))
def test_every_cowork_hook_ends_zero_without_run_py(tmp_path, command):
    p = subprocess.run(["/bin/sh", "-c", command], capture_output=True, input=b"{}", timeout=60, cwd=str(tmp_path),
                       env=_env(tmp_path, CLAUDE_PLUGIN_ROOT=str(_root(tmp_path))))
    assert p.returncode == 0, p.stderr


@pytest.mark.parametrize("bash", BASHES)
@pytest.mark.parametrize("name", DIRS)
def test_each_bash(tmp_path, bash, name):
    root = _root(tmp_path, name)
    assert _launch(tmp_path, root, str(root / "hooks" / "run.py"), "hooks/x.py", bash=bash).returncode == 0


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="root reads everything")
def test_an_unreadable_run_py_ends_zero(tmp_path):
    root = _root(tmp_path, run_py="")
    (root / "hooks" / "run.py").chmod(0)
    assert _launch(tmp_path, root, str(root / "hooks" / "run.py"), "x").returncode == 0


def _call_try_exec(tmp_path, bash, *argv):
    """_try_exec alone, cut from the real launcher, with a stand-in interpreter."""
    body = re.search(r"^_try_exec\(\) \{\n.*?^\}\n", LAUNCHER.read_text(encoding="utf-8"), re.M | re.S).group(0)
    fake = tmp_path / "py"
    fake.write_text("#!/bin/sh\nprintf '%s|' \"$@\"\nexit 2\n")
    fake.chmod(0o755)
    script = "set -eu\nshopt -s execfail\n" + body + '_try_exec "$@"\n'
    return subprocess.run([bash, "-c", script, "x", str(fake), *argv], capture_output=True, text=True, timeout=60)


@pytest.mark.parametrize("bash", BASHES)
@pytest.mark.parametrize("name", DIRS)
@pytest.mark.parametrize("flag", [[], ["-3"]], ids=["plain", "py -3"])
@pytest.mark.parametrize("sep", ["/", "\\"], ids=["slash", "backslash"])
def test_a_missing_run_py_never_reaches_python(tmp_path, bash, name, flag, sep):
    p = _call_try_exec(tmp_path, bash, *flag, sep.join([str(tmp_path / name), "hooks", "run.py"]), "a")
    assert (p.returncode, p.stdout, p.stderr) == (0, "", "")


@pytest.mark.parametrize("bash", BASHES)
@pytest.mark.parametrize("argv", [
    ["-c", "/no/hooks/run.py"], ["-3", "-c", "/no/hooks/run.py"], ["/no/hooks/run.py.bak"], ["/no/run.py"],
    ["/no/hooks/measure.py"], ["-3", "/no/myhooks/run.py"], ["/no/x.py", "/no/hooks/run.py"], ["-3"], []],
    ids=repr)
def test_everything_else_still_reaches_python(tmp_path, bash, argv):
    p = _call_try_exec(tmp_path, bash, *argv)
    assert (p.returncode, p.stdout) == (2, "".join(a + "|" for a in argv) or "|")


@pytest.mark.parametrize("bash", BASHES)
@pytest.mark.parametrize("name", DIRS)
@pytest.mark.parametrize("code", [0, 1, 2, 7])
def test_a_normal_run_keeps_status_and_both_streams(tmp_path, bash, name, code):
    root = _root(tmp_path, name, "import sys\nd = sys.stdin.buffer.read()\nsys.stdout.buffer.write(d + b'\\0\\xff')\n"
                                 "sys.stderr.buffer.write(repr(sys.argv[1:]).encode() + b'\\xfe')\n"
                                 f"sys.exit({code})\n")
    p = _launch(tmp_path, root, str(root / "hooks" / "run.py"), "a b", "", bash=bash)
    assert (p.returncode, p.stdout, p.stderr) == (code, b"{}\0\xff", b"['a b', '']\xfe")


def test_the_launcher_has_one_exec_and_it_is_the_checked_one():
    code = [line.strip() for line in LAUNCHER.read_text(encoding="utf-8").splitlines()
            if re.search(r"(^|[;&|({]|\bthen|\bdo|\belse)\s*exec\s", line.split("#")[0])]
    assert code == ['exec "$@"']
