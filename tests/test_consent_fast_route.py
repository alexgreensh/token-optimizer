"""The launcher's short route never overrules the consent gate of run.py.

`consent --reset` writes to the plugin's own data folder where there is one, else to
the runtime's home. The short route may answer by itself or hand over (None); a "no"
that run.py obeys must never come out as a "yes".
"""
import itertools
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
MEASURE = REPO / "skills" / "token-optimizer" / "scripts" / "measure.py"
BOTH = """
import importlib.util, json, sys
def load(name):
    spec = importlib.util.spec_from_file_location(name, sys.argv[1] + "/hooks/" + name + ".py")
    mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod); return mod
print(json.dumps([load("fast_dispatch")._fast_consent_ok(sys.argv[2]), load("run")._check_consent()]))
"""
YES = {"enterprise_consent_shown": True, "v5_welcome_shown": True}
NO = {"enterprise_consent_shown": False, "v5_welcome_shown": True}
STATES = ("none", "yes", "no", "linked no", "broken")


def _box(tmp_path, runtime):
    base = tmp_path / "home" / (".codex" if runtime == "codex" else ".claude")
    data = base / "plugins" / "data" / "token-optimizer-market"
    base.mkdir(parents=True)
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path / "home"), "USERPROFILE": str(tmp_path / "home"),
           "SYSTEMROOT": os.environ.get("SYSTEMROOT", ""), "TMPDIR": str(tmp_path), "TEMP": str(tmp_path),
           "TMP": str(tmp_path), "TOKEN_OPTIMIZER_RUNTIME": runtime, "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1"}
    return base, data, env


def _put(path, state, tmp_path):
    if state == "none":
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    if state == "broken":
        path.write_text("{", encoding="utf-8")
    elif state == "linked no":
        real = tmp_path / ("real-" + path.parent.name + ".json")
        real.write_text(json.dumps(NO), encoding="utf-8")
        try:
            path.symlink_to(real)
        except OSError:
            pytest.skip("this system does not allow links")
    else:
        path.write_text(json.dumps(YES if state == "yes" else NO), encoding="utf-8")


def _answers(env, runtime):
    out = subprocess.run([sys.executable, "-c", BOTH, str(REPO), runtime], env=env, text=True,
                         capture_output=True, timeout=60)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


@pytest.mark.parametrize("home,own", list(itertools.product(STATES, STATES)))
def test_codex_short_route_hands_over_or_agrees(tmp_path, home, own):
    base, data, env = _box(tmp_path, "codex")
    _put(base / "token-optimizer" / "config.json", home, tmp_path)
    _put(data / "config" / "config.json", own, tmp_path)
    fast, full = _answers(env, "codex")
    assert fast is None or fast == full


@pytest.mark.parametrize("runtime,where", [("codex", "home"), ("codex", "plugin"), ("claude", "home")])
def test_a_real_reset_is_a_no_on_both_routes(tmp_path, runtime, where):
    base, data, env = _box(tmp_path, runtime)
    _put(base / "token-optimizer" / "config.json", "yes", tmp_path)
    if where == "plugin":
        _put(data / "config" / "config.json", "yes", tmp_path)
    assert _answers(env, runtime) == [True, True]  # the short route is in use
    reset = subprocess.run([sys.executable, str(MEASURE), "consent", "--reset"], env=env, text=True,
                           capture_output=True, timeout=120)
    assert reset.returncode == 0, reset.stderr
    fast, full = _answers(env, runtime)
    assert full is False and not fast  # None hands over to the full gate


def test_two_plugin_folders_are_left_to_the_full_gate(tmp_path):
    base, data, env = _box(tmp_path, "codex")
    _put(base / "token-optimizer" / "config.json", "yes", tmp_path)
    for folder in (data, data.with_name("token-optimizer-other")):
        _put(folder / "config" / "config.json", "yes", tmp_path)
    assert _answers(env, "codex")[0] is None
