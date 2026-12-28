"""Trouble in the code that starts a hook never blocks a tool and stays quiet.

A host reads exit 2 as "block". Perl, Python and bash all end in 2 when their
script is missing, and in 255, 1 or 2 when it is half written, which is what a
plugin update looks like from a hook that starts at that moment. A block our
own Python code decides on has to come through unchanged.
"""
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
pytestmark = pytest.mark.skipif(sys.platform not in ("darwin", "linux"), reason="POSIX start routes")
SYSTEM_PYTHON = next((p for p in ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin") if os.access(p + "/python3", os.X_OK)), None)
ROUTES = {"client": {}, "plain": {"TOKEN_OPTIMIZER_HOOK_WORKER": "0"},
          "launcher": {"TOKEN_OPTIMIZER_HOOK_WORKER": "0", "PYTHONPATH": "/nonexistent"}}
DENY = '{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny"}}'


def _commands():
    groups = json.loads((REPO / "hooks/hooks.json").read_text())["hooks"]
    return [h["command"] for entries in groups.values() for g in entries for h in g["hooks"]]


@pytest.fixture
def plugin(tmp_path):
    if SYSTEM_PYTHON is None:
        pytest.skip("no system Python")
    root = tmp_path / "plugin"
    shutil.copytree(REPO / "hooks", root / "hooks", ignore=shutil.ignore_patterns("__pycache__"))
    (tmp_path / "home/.cache/token-optimizer/hook-worker").mkdir(parents=True, mode=0o700)
    # No worker process: the client then takes its way to the launcher.
    (tmp_path / "home/.cache/token-optimizer/hook-worker/off").touch()
    return root


def _fire(root, extra, command=None):
    command = command or next(c for c in _commands() if "read_cache.py --quiet" in c)
    env = {"PATH": f"{SYSTEM_PYTHON}:/usr/bin:/bin", "HOME": str(root.parent / "home"), "CLAUDE_PLUGIN_ROOT": str(root)}
    done = subprocess.run(["/bin/sh", "-c", command], env={**env, **extra}, input="{}", cwd=root.parent,
                          capture_output=True, text=True, timeout=120)
    return done.returncode, done.stdout, done.stderr


def _decide(root, code):
    """Stand in for the real dispatchers with a hook that decides."""
    body = f"import sys\n\n\ndef main():\n    print({DENY!r})\n    return {code}\n\n\nif __name__ == \"__main__\":\n    sys.exit(main())\n"
    for name in ("fast_dispatch.py", "run.py"):
        (root / "hooks" / name).write_text(body)


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("code", [0, 2])
def test_a_block_on_purpose_comes_through(plugin, route, code):
    _decide(plugin, code)
    got, out, err = _fire(plugin, ROUTES[route])
    assert (got, json.loads(out), err) == (code, json.loads(DENY), "")


@pytest.mark.parametrize("extra", [{"PERL_UNICODE": "SDL"}, {"PERL_UNICODE": ""}, {"PERLIO": ":utf8"}, {"PERLLIB": "/nonexistent"},
                                   {"PERL_HASH_SEED": "zz"}, {"PERL_HASH_SEED_DEBUG": "1"}, {"LC_ALL": "xx_YY.UTF-8"}], ids=str)
def test_odd_perl_settings_change_nothing(plugin, extra):
    (plugin.parent / "home/.cache/token-optimizer/hook-worker/off").unlink()
    _decide(plugin, 0)
    got, out, err = _fire(plugin, extra)
    assert got == 0 and json.loads(out) == json.loads(DENY)
    assert "perl" not in err.lower() and "HASH_" not in err and "sysread" not in err


@pytest.mark.parametrize("state", ["missing", "half", "empty"])
@pytest.mark.parametrize("route,name", [("client", "hook_client.pl"), ("plain", "fast_dispatch.py"), ("plain", "run.py"),
                                        ("launcher", "run.py"), ("launcher", "python-launcher.sh")])
def test_a_file_that_is_being_replaced_never_blocks(plugin, route, name, state):
    _decide(plugin, 0)
    path = plugin / "hooks" / name
    whole = path.read_bytes()
    cut = whole.index(b"syswrite(") + 3 if name.endswith(".pl") else len(whole) * 2 // 3
    if name.endswith(".py"):
        cut = whole.index(b"main():") + 5
    command = next(c for c in _commands() if "read_cache.py --quiet" in c)
    if state == "missing":
        # Gone after the shell's own check, which is the moment that matters.
        command = command.replace(f'[ -r "$D/hooks/{name}" ]', "true")
        path.unlink()
    else:
        path.write_bytes(b"" if state == "empty" else whole[:cut])
    got, out, err = _fire(plugin, ROUTES[route], command)
    if (name, state) == ("python-launcher.sh", "missing"):
        assert got != 2  # bash itself says 127, which no host reads as a block
        return
    assert (got, err) == (0, "")
    if name in ("hook_client.pl", "fast_dispatch.py"):
        assert json.loads(out) == json.loads(DENY), "the ordinary way still runs the hook"


def test_a_half_written_preflight_file_never_blocks(plugin):
    _decide(plugin, 0)
    path = plugin / "hooks/mcp-preflight.sh"
    path.write_bytes(path.read_bytes()[:3000])
    command = next(c for c in _commands() if "refetch_guard.py" in c)
    got, out, err = _fire(plugin, ROUTES["launcher"], command)
    assert (got, json.loads(out), err) == (0, json.loads(DENY), "")


def test_the_python_loader_is_the_same_text_everywhere():
    launcher = re.search(r"^_TO_START='(.*)'$", (REPO / "hooks/python-launcher.sh").read_text(), re.M).group(1)
    direct = [c for c in _commands() if 'fast_dispatch.py" "$D' in c]
    assert direct and all(f"-c '{launcher}' \"$D/hooks/fast_dispatch.py\"" in c for c in direct)


def test_the_loader_never_imports_from_the_project(plugin):
    """python -c puts the current folder on the path; a script does not."""
    (plugin.parent / "json.py").write_text("raise SystemExit(7)\n")
    (plugin / "hooks/run.py").write_text(
        "import sys\nimport json\n\n\ndef main():\n    print(sys.path[0])\n    return 0\n\n\nif __name__ == \"__main__\":\n    sys.exit(main())\n")
    got, out, _ = _fire(plugin, ROUTES["launcher"])
    assert got == 0 and out.strip() == str(plugin / "hooks")
