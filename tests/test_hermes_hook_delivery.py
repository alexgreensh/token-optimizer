"""Hook delivery evidence (#372): doctor said 17/17 registered while no callback ran.

register() against a stand-in context proves nothing about whether the host later
calls the callbacks. Each registered hook is now counted, a heartbeat records the
Hermes home key a real call ran under, and hermes_doctor drives one real dispatch
through the host's own invoke_hook, for the plugin's callback only. The host here is a minimal
stand-in for hermes_cli.plugins / hermes_constants, installed in a temp venv's
site-packages (the probe runs with -E); no real Hermes is imported (see the PR for what was run
against a real Hermes).
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import stat
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import hermes_doctor  # noqa: E402
import hermes_hook_bridge as bridge  # noqa: E402


@pytest.fixture()
def clean(monkeypatch, tmp_path):
    monkeypatch.setattr(bridge, "_DELIVERY", {})
    monkeypatch.setattr(bridge, "_DELIVERY_PROBES", {})
    monkeypatch.setattr(bridge, "_DELIVERY_LAST_WRITE", {})
    monkeypatch.setattr(bridge, "_HOME_KEYS", {})
    home = tmp_path / "hermes-home"
    home.mkdir()
    monkeypatch.setattr(bridge, "active_hermes_home", lambda: str(home))
    return home


def _beat(home: Path) -> dict:
    return json.loads((home / bridge.DELIVERY_FILE).read_text(encoding="utf-8"))


def _write_beat(home: Path, data) -> None:
    path = home / bridge.DELIVERY_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")


def test_wrapper_keeps_signature_result_and_counts(clean):
    def on_pre_tool_call(**kwargs):
        return {"seen": kwargs["tool_name"]}

    wrapped = bridge.counted_hook("pre_tool_call", on_pre_tool_call)
    assert inspect.signature(wrapped) == inspect.signature(on_pre_tool_call)
    assert wrapped(tool_name="read_file") == {"seen": "read_file"}
    assert bridge.delivery_counts()["pre_tool_call"]["calls"] == 1


def test_wrapper_never_breaks_the_hook_when_the_heartbeat_cannot_be_written(clean, monkeypatch):
    monkeypatch.setattr(bridge, "active_hermes_home", lambda: str(clean / "missing"))
    wrapped = bridge.counted_hook("pre_tool_call", lambda **kw: "ok")
    assert wrapped(tool_name="terminal") == "ok"


def test_first_call_of_each_hook_writes_the_heartbeat_then_it_is_throttled(clean):
    pre = bridge.counted_hook("pre_tool_call", lambda **kw: None)
    term = bridge.counted_hook("transform_terminal_output", lambda **kw: None)
    pre(tool_name="terminal")
    term(command="ls")
    beat = _beat(clean)
    assert set(beat["hooks"]) == {"pre_tool_call", "transform_terminal_output"}
    assert beat["home_hash"] == bridge.home_hash(str(clean))
    pre(tool_name="terminal")
    pre(tool_name="terminal")
    assert _beat(clean)["hooks"]["pre_tool_call"]["calls"] == 1  # throttled
    assert bridge.delivery_counts()["pre_tool_call"]["calls"] == 3  # still counted


def test_doctor_probe_call_is_counted_but_never_written_as_a_real_call(clean):
    pre = bridge.counted_hook("pre_tool_call", lambda **kw: None)
    pre(tool_name=bridge.DELIVERY_PROBE_TOOL)
    assert bridge._DELIVERY_PROBES["pre_tool_call"]["calls"] == 1
    assert bridge._DELIVERY == {}  # never mixed into the real-call counters
    assert not (clean / bridge.DELIVERY_FILE).exists()


# ---- doctor against a stand-in host ----------------------------------------

HOST = textwrap.dedent('''
    import os, sys
    from pathlib import Path
    sys.path.insert(0, os.environ["TO_SCRIPTS"])
    import hermes_hook_bridge as bridge

    class Manager:
        def __init__(self):
            self._hooks = {}

    _managers = {}

    def _delivery_manager():
        key = os.environ.get("HOST_KEY", str(Path(os.environ["HERMES_HOME"])))
        mgr = _managers.get(key)
        if mgr is None:
            mgr = _managers[key] = Manager()
            if os.environ.get("HOST_LOADS_PLUGIN") == "1":
                mgr._hooks["pre_tool_call"] = [bridge.counted_hook("pre_tool_call", lambda **kw: None)]
            if os.environ.get("HOST_LOADS_OTHER") == "1":
                old = lambda **kw: None  # noqa: E731
                old.__module__ = "hermes_plugins.token_optimizer"
                mgr._hooks["pre_tool_call"] = [old]
        return mgr

    def invoke_hook(name, **kw):
        if os.environ.get("HOST_SKIPS_DELIVERY") == "1":
            return []
        return [cb(**kw) for cb in _delivery_manager()._hooks.get(name, [])]
''')

CONSTANTS = textwrap.dedent('''
    import os
    from pathlib import Path
    def hermes_home_key(path=None):
        return os.environ.get("HOST_KEY") or str(Path(path or os.environ["HERMES_HOME"]))
''')


@pytest.fixture()
def host(tmp_path, monkeypatch, pinned_sys_executable):
    # The probe runs with -E, so PYTHONPATH never reaches it: the stand-in host is
    # installed in a venv made from the pinned interpreter, as a real Hermes would be.
    venv = tmp_path / "hermes-venv"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True, capture_output=True)
    venv_py = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python3")
    pkg = Path(subprocess.run([str(venv_py), "-E", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
                              check=True, capture_output=True, text=True).stdout.strip())
    (pkg / "hermes_cli").mkdir(parents=True)
    (pkg / "hermes_cli" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "hermes_cli" / "plugins.py").write_text(HOST, encoding="utf-8")
    (pkg / "hermes_constants.py").write_text(CONSTANTS, encoding="utf-8")
    home = tmp_path / "userhome"
    hermes = home / "custom" / "hermes"
    plugin_dir = hermes / "plugins" / "token-optimizer"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "__init__.py").write_text("", encoding="utf-8")
    day_ago = time.time() - 86400
    os.utime(plugin_dir / "__init__.py", (day_ago, day_ago))
    # sys.executable is the pinned, gate-trusted real interpreter (conftest): the
    # hosted-CI toolcache one sits in a world-writable folder, which the real
    # gate refuses on purpose. The gate itself is never patched here.
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HERMES_HOME", str(hermes))
    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.setenv("TO_TEST_FAKEHOST", str(pkg))
    monkeypatch.setenv("TO_SCRIPTS", str(SCRIPTS))
    monkeypatch.setenv("TOKEN_OPTIMIZER_HERMES_PYTHON", str(venv_py))
    for key in ("HOST_KEY", "HOST_LOADS_PLUGIN", "HOST_LOADS_OTHER", "HOST_SKIPS_DELIVERY"):
        monkeypatch.delenv(key, raising=False)
    return hermes


PROBE = "Hook dispatch (synthetic probe)"
LIVE = "Hook delivery (live)"


def _delivery(checks):
    return {c["name"]: c for c in checks if c["name"].startswith(("Hook delivery", "Hook dispatch"))}


def _recent_beat(host, key=None, **extra):
    data = {"home_hash": bridge.home_hash(str(host) if key is None else key), "python": "3.12.1",
            "hooks": {"pre_tool_call": {"calls": 4, "last": time.time() - 60}}}
    data.update(extra)
    _write_beat(host, data)


def test_a_reached_probe_is_never_reported_as_ok(host, monkeypatch):
    # Finding 3: the synthetic call is not proof that real sessions fire hooks.
    monkeypatch.setenv("HOST_LOADS_PLUGIN", "1")
    got = _delivery(hermes_doctor._delivery_checks())
    assert got[PROBE]["status"] == "INFO"
    assert str(host) in got[PROBE]["detail"]
    assert "does not prove" in got[PROBE]["detail"]
    assert got[LIVE]["status"] == "WARN"  # nothing recorded yet
    assert "Next step" in got[LIVE]["detail"]
    assert all(c["status"] != "OK" for c in got.values())


def test_doctor_fails_when_the_host_has_no_plugin_callback_under_that_home(host, monkeypatch):
    _recent_beat(host)  # hooks fired under this install before: losing them now is a failure
    got = _delivery(hermes_doctor._delivery_checks())
    assert got[PROBE]["status"] == "FAIL"
    assert "plugins.enabled" in got[PROBE]["detail"]


def test_fresh_install_without_a_plugin_callback_warns_with_a_next_step(host, monkeypatch):
    got = _delivery(hermes_doctor._delivery_checks())
    assert got[PROBE]["status"] == "WARN"
    assert "next step" in got[PROBE]["detail"]


def test_doctor_fails_when_callbacks_exist_but_the_host_never_reaches_them(host, monkeypatch):
    monkeypatch.setenv("HOST_LOADS_PLUGIN", "1")
    monkeypatch.setenv("HOST_SKIPS_DELIVERY", "1")
    _recent_beat(host)
    got = _delivery(hermes_doctor._delivery_checks())
    assert got[PROBE]["status"] == "FAIL"
    assert "not delivered" in got[PROBE]["detail"]


def test_doctor_warns_when_the_installed_plugin_predates_counters(host, monkeypatch):
    monkeypatch.setenv("HOST_LOADS_OTHER", "1")
    got = _delivery(hermes_doctor._delivery_checks())
    assert got[PROBE]["status"] == "WARN"
    assert "hermes_install.py" in got[PROBE]["detail"]


def test_doctor_flags_a_real_session_that_ran_under_another_home(host, monkeypatch):
    monkeypatch.setenv("HOST_LOADS_PLUGIN", "1")
    _recent_beat(host, key="/somewhere/else")
    live = _delivery(hermes_doctor._delivery_checks())[LIVE]
    assert live["status"] == "FAIL"
    assert bridge.home_hash("/somewhere/else") in live["detail"]
    assert bridge.home_hash(str(host)) in live["detail"]
    assert "one plugin manager per home key" in live["detail"]
    assert "not proven" in live["detail"]


def test_doctor_live_ok_when_the_recorded_home_matches(host, monkeypatch):
    monkeypatch.setenv("HOST_LOADS_PLUGIN", "1")
    _recent_beat(host)
    assert _delivery(hermes_doctor._delivery_checks())[LIVE]["status"] == "OK"


def test_doctor_warns_instead_of_failing_when_hermes_is_not_importable(host, monkeypatch):
    monkeypatch.setenv("TOKEN_OPTIMIZER_HERMES_PYTHON", sys.executable)  # no fakehost installed there
    got = _delivery(hermes_doctor._delivery_checks())
    assert got[PROBE]["status"] == "WARN"
    assert "TOKEN_OPTIMIZER_HERMES_PYTHON" in got[PROBE]["detail"]


def test_probe_does_not_hand_the_synthetic_call_to_other_plugins(host, monkeypatch, tmp_path):
    monkeypatch.setenv("HOST_LOADS_PLUGIN", "1")
    marker = tmp_path / "other-plugin-saw-it"
    host_py = Path(os.environ["TO_TEST_FAKEHOST"]) / "hermes_cli" / "plugins.py"
    host_py.write_text(HOST.replace(
        'mgr._hooks["pre_tool_call"] = [bridge.counted_hook("pre_tool_call", lambda **kw: None)]',
        'mgr._hooks["pre_tool_call"] = [lambda **kw: open(%r, "w").write("x"), '
        'bridge.counted_hook("pre_tool_call", lambda **kw: None)]' % str(marker)), encoding="utf-8")
    got = _delivery(hermes_doctor._delivery_checks())
    assert got[PROBE]["status"] == "INFO"
    assert not marker.exists()


def test_no_active_home_writes_no_heartbeat_into_the_working_directory(clean, monkeypatch, tmp_path):
    monkeypatch.setattr(bridge, "active_hermes_home", lambda: "")
    monkeypatch.chdir(tmp_path)
    bridge.counted_hook("pre_tool_call", lambda **kw: None)(tool_name="terminal")
    assert not (tmp_path / bridge.DELIVERY_FILE).exists()


def test_no_temp_file_is_left_behind_when_the_replace_fails(clean, monkeypatch):
    def boom(*a, **k):
        raise PermissionError("held open")

    monkeypatch.setattr(bridge.os, "replace", boom)
    assert bridge.counted_hook("pre_tool_call", lambda **kw: "ok")(tool_name="terminal") == "ok"
    assert [p for p in clean.rglob("*") if not p.is_dir()] == []


def test_live_check_reports_how_old_the_last_real_call_is(host, monkeypatch):
    monkeypatch.setenv("HOST_LOADS_PLUGIN", "1")
    _recent_beat(host, hooks={"pre_tool_call": {"calls": 2, "last": time.time() - 3 * 3600}})
    live = _delivery(hermes_doctor._delivery_checks())[LIVE]
    assert live["status"] == "OK"
    assert "180 min ago" in live["detail"] or "179 min ago" in live["detail"]


def test_doctor_warns_when_hermes_resolves_a_different_home_than_the_one_inspected(host, monkeypatch):
    monkeypatch.setenv("HOST_LOADS_PLUGIN", "1")
    monkeypatch.setenv("HOST_KEY", "/elsewhere/hermes")
    got = {c["name"]: c for c in hermes_doctor._delivery_checks()}
    assert got["Hermes home"]["status"] == "WARN"
    assert "/elsewhere/hermes" in got["Hermes home"]["detail"]


def test_doctor_reports_no_home_warning_when_both_agree(host, monkeypatch):
    monkeypatch.setenv("HOST_LOADS_PLUGIN", "1")
    assert "Hermes home" not in {c["name"] for c in hermes_doctor._delivery_checks()}


def _windows_home(tmp_path, monkeypatch):
    """A home spelled with uppercase, inspected while os.path.normcase lowercases (Windows).
    The probe cannot run (no hermes_cli in the doctor's interpreter), so the home
    comparison falls back to the recorded-hash forms."""
    # HERMES_HOME is honored only under $HOME (runtime_env safety guard).
    upper = Path(os.environ["HOME"]) / "UserHome" / "Hermes"
    plugin_dir = upper / "plugins" / "token-optimizer"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "__init__.py").write_text("", encoding="utf-8")
    day_ago = time.time() - 86400
    os.utime(plugin_dir / "__init__.py", (day_ago, day_ago))
    monkeypatch.setenv("HERMES_HOME", str(upper))
    monkeypatch.setenv("TOKEN_OPTIMIZER_HERMES_PYTHON", sys.executable)
    monkeypatch.setattr(os.path, "normcase", lambda p: str(p).lower())  # Windows spelling
    return upper


def test_live_check_does_not_blame_the_home_for_a_normcase_difference(host, monkeypatch, tmp_path):
    # #372 retest: on Windows the bridge records home_hash(normcase(resolve(home))), but
    # the fallback comparison hashed only the raw spellings, so a correctly recorded
    # home was reported as "not the hash of" it. The record must match its own home.
    upper = _windows_home(tmp_path, monkeypatch)
    _recent_beat(upper, key=str(upper).lower())
    live = _delivery(hermes_doctor._delivery_checks())[LIVE]
    assert "is not the hash of" not in live["detail"]
    # Dispatch is still honestly unconfirmed while the probe cannot run.
    assert live["status"] == "WARN"
    assert "dispatch probe failed" in live["detail"]


def test_live_check_still_warns_for_a_genuinely_other_home(host, monkeypatch, tmp_path):
    # The normcased fallback must not become a blanket match: a call recorded under a
    # different home still warns, so a real mismatch is not hidden by the casing fix.
    upper = _windows_home(tmp_path, monkeypatch)
    _recent_beat(upper, key=str(upper).lower() + "-elsewhere")
    live = _delivery(hermes_doctor._delivery_checks())[LIVE]
    assert live["status"] == "WARN"
    assert "is not the hash of" in live["detail"]
    assert "another home or profile" in live["detail"]


@pytest.mark.parametrize("content", [
    "not json", "[]", json.dumps({"hooks": []}), json.dumps({"hooks": {"pre_tool_call": "x"}}),
    json.dumps({"home_key": 5, "hooks": {"pre_tool_call": {"calls": "many", "last": "never"}}}),
])
def test_a_corrupt_heartbeat_never_crashes_the_doctor(host, monkeypatch, content):
    monkeypatch.setenv("HOST_LOADS_PLUGIN", "1")
    _write_beat(host, content)
    got = _delivery(hermes_doctor._delivery_checks())
    assert got[PROBE]["status"] == "INFO"
    assert got[LIVE]["status"] == "WARN"  # nothing usable recorded: never OK


# ---- review of #374: regression tests (each fails on the PR head) ----------

posix_only = pytest.mark.skipif(os.name == "nt", reason="POSIX permissions and symlinks")


def _spy_python(path: Path, marker: Path) -> Path:
    path.write_text("#!/bin/sh\necho ran > %s\nexec %s \"$@\"\n" % (marker, sys.executable), encoding="utf-8")
    path.chmod(0o777)  # world-writable: fails py_trust
    return path


# Finding 1: never run an interpreter that fails py_trust.
@posix_only
def test_an_untrusted_override_interpreter_is_never_run(host, monkeypatch, tmp_path):
    monkeypatch.setenv("HOST_LOADS_PLUGIN", "1")
    marker = tmp_path / "spy-ran"
    monkeypatch.setenv("TOKEN_OPTIMIZER_HERMES_PYTHON", str(_spy_python(tmp_path / "python3", marker)))
    got = _delivery(hermes_doctor._delivery_checks())
    assert not marker.exists()
    assert got[PROBE]["status"] == "WARN"
    assert "untrusted" in got[PROBE]["detail"]


@posix_only
def test_an_untrusted_python_next_to_the_hermes_launcher_is_never_run(host, monkeypatch, tmp_path):
    monkeypatch.setenv("HOST_LOADS_PLUGIN", "1")
    monkeypatch.delenv("TOKEN_OPTIMIZER_HERMES_PYTHON")
    bindir = tmp_path / "evilbin"
    bindir.mkdir()
    launcher = bindir / "hermes"
    launcher.write_text("#!/bin/sh\n", encoding="utf-8")
    launcher.chmod(0o755)
    marker = tmp_path / "spy-ran"
    _spy_python(bindir / "python3", marker)
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + os.environ.get("PATH", ""))
    python, _ = hermes_doctor._hermes_python()
    assert os.path.realpath(python) == os.path.realpath(sys.executable)
    hermes_doctor._delivery_checks()
    assert not marker.exists()


@posix_only
def test_an_env_shebang_launcher_resolves_the_named_interpreter(host, monkeypatch, tmp_path):
    monkeypatch.delenv("TOKEN_OPTIMIZER_HERMES_PYTHON")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    pydir = tmp_path / "pybin"
    pydir.mkdir()
    (pydir / "python3-hermes").symlink_to(sys.executable)
    launcher = bindir / "hermes"
    launcher.write_text("#!/usr/bin/env python3-hermes\n", encoding="utf-8")
    launcher.chmod(0o755)
    monkeypatch.setenv("PATH", os.pathsep.join([str(bindir), str(pydir), os.environ.get("PATH", "")]))
    monkeypatch.setattr(hermes_doctor.sys, "executable", "/nonexistent/python")
    python, why = hermes_doctor._hermes_python()
    assert python == str(pydir / "python3-hermes"), why


# Finding 2: unique private temp file, never through a symlink.
def test_concurrent_first_writes_use_distinct_temp_files(clean, monkeypatch):
    real_replace = os.replace
    seen = []
    gate = threading.Barrier(2, timeout=5)

    def slow_replace(src, dst, **kw):  # kw: the folder handle the writer replaces through
        seen.append(str(src))
        try:
            gate.wait()
        except threading.BrokenBarrierError:
            pass
        real_replace(src, dst, **kw)

    monkeypatch.setattr(bridge.os, "replace", slow_replace)
    threads = [threading.Thread(target=bridge.counted_hook(h, lambda **kw: None), kwargs={"tool_name": "t"})
               for h in ("pre_tool_call", "post_tool_call")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert len(seen) == 2 and seen[0] != seen[1]


@posix_only
def test_heartbeat_is_private_to_the_user(clean):
    bridge.counted_hook("pre_tool_call", lambda **kw: None)(tool_name="terminal")
    assert stat.S_IMODE((clean / bridge.DELIVERY_FILE).stat().st_mode) == 0o600


@posix_only
def test_heartbeat_never_writes_through_a_planted_symlink(clean, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (clean / "token-optimizer").symlink_to(outside, target_is_directory=True)
    victim = tmp_path / "victim.txt"
    victim.write_text("keep", encoding="utf-8")
    for name in (".token-optimizer-hook-delivery.json.tmp",
                 ".token-optimizer-hook-delivery.json.%d.tmp" % os.getpid()):
        (clean / name).symlink_to(victim)
    bridge.counted_hook("pre_tool_call", lambda **kw: None)(tool_name="terminal")
    assert victim.read_text(encoding="utf-8") == "keep"
    assert list(outside.iterdir()) == []


# Finding 3: only a real call after the current install, and recent, is OK.
def test_a_real_call_from_before_the_current_install_is_not_ok(host, monkeypatch):
    monkeypatch.setenv("HOST_LOADS_PLUGIN", "1")
    _recent_beat(host, hooks={"pre_tool_call": {"calls": 9, "last": time.time() - 2 * 86400}})
    live = _delivery(hermes_doctor._delivery_checks())[LIVE]
    assert live["status"] == "WARN"
    assert "predates the current install" in live["detail"]


def test_a_real_call_older_than_a_week_is_not_ok(host, monkeypatch):
    monkeypatch.setenv("HOST_LOADS_PLUGIN", "1")
    month = time.time() - 30 * 86400
    os.utime(host / "plugins" / "token-optimizer" / "__init__.py", (month - 60, month - 60))
    _recent_beat(host, hooks={"pre_tool_call": {"calls": 9, "last": month}})
    live = _delivery(hermes_doctor._delivery_checks())[LIVE]
    assert live["status"] == "WARN"
    assert "older than 7 days" in live["detail"]


def test_fresh_install_never_fails_the_delivery_checks(host, monkeypatch):
    for env in ({}, {"HOST_LOADS_PLUGIN": "1"}, {"HOST_LOADS_PLUGIN": "1", "HOST_SKIPS_DELIVERY": "1"}):
        for k in ("HOST_LOADS_PLUGIN", "HOST_SKIPS_DELIVERY"):
            monkeypatch.delenv(k, raising=False)
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        checks = hermes_doctor._delivery_checks()
        assert {c["status"] for c in checks} <= {"WARN", "INFO"}, (env, checks)


# Finding 4: no path or user name stored; lives in Token Optimizer's folder; cleaned up.
def test_heartbeat_stores_a_short_hash_not_the_path_or_user(clean):
    bridge.counted_hook("pre_tool_call", lambda **kw: None)(tool_name="terminal")
    path = clean / bridge.DELIVERY_FILE
    assert path.parent.name == "token-optimizer" and path.parent.parent == clean
    assert not (clean / bridge.LEGACY_DELIVERY_FILE).exists()
    raw = path.read_text(encoding="utf-8")
    assert str(clean) not in raw and clean.name not in raw
    beat = json.loads(raw)
    assert set(beat) == {"python", "home_hash", "hooks"}
    assert len(beat["home_hash"]) == 12 and int(beat["home_hash"], 16) >= 0


def _installer(monkeypatch, home):
    import hermes_install
    monkeypatch.setattr(hermes_install, "hermes_home", lambda: home)
    return hermes_install


def test_uninstall_removes_the_heartbeat_and_the_legacy_file(host, monkeypatch):
    _recent_beat(host)
    (host / bridge.LEGACY_DELIVERY_FILE).write_text("{}", encoding="utf-8")
    keep = host / "token-optimizer" / "trends.db"
    keep.write_text("x", encoding="utf-8")
    _installer(monkeypatch, host).uninstall()
    assert not (host / bridge.DELIVERY_FILE).exists()
    assert not (host / bridge.LEGACY_DELIVERY_FILE).exists()
    assert keep.exists()  # only the heartbeat, never user data


def test_install_clears_evidence_from_the_previous_install(host, monkeypatch):
    _recent_beat(host)
    _installer(monkeypatch, host).install()
    assert not (host / bridge.DELIVERY_FILE).exists()


def test_purge_covers_the_heartbeat(clean, tmp_path):
    bridge.counted_hook("pre_tool_call", lambda **kw: None)(tool_name="terminal")
    env = dict(os.environ, HOME=str(tmp_path), USERPROFILE=str(tmp_path), HERMES_HOME=str(clean))
    out = subprocess.run([sys.executable, str(SCRIPTS / "measure.py"), "purge"], capture_output=True,
                         text=True, env=env, timeout=120, cwd=str(tmp_path)).stdout
    listed = [line.strip() for line in out.splitlines()]
    assert any(line.startswith("~/.hermes/token-optimizer/ (") for line in listed), out
    assert "- hook-delivery.json" in listed, out  # inside the folder purge deletes


# Finding 5: Requires-Python from installed metadata; silent inside the range.
def _dist_info(host, spec):
    pkg = Path(os.environ["TO_TEST_FAKEHOST"])
    meta = pkg / "hermes_agent-0.0.0.dist-info"
    meta.mkdir(exist_ok=True)
    (meta / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: hermes-agent\nVersion: 0.0.0\nRequires-Python: %s\n" % spec,
        encoding="utf-8")


def test_python_outside_hermes_requires_python_warns_without_claiming_cause(host, monkeypatch):
    monkeypatch.setenv("HOST_LOADS_PLUGIN", "1")
    _dist_info(host, ">=3.0,<%d.%d" % sys.version_info[:2])
    got = {c["name"]: c for c in hermes_doctor._delivery_checks()}
    assert got["Hermes Python version"]["status"] == "WARN"
    assert "%d.%d.%d" % sys.version_info[:3] in got["Hermes Python version"]["detail"]
    assert "not proven" in got["Hermes Python version"]["detail"]


def test_python_inside_hermes_requires_python_says_nothing(host, monkeypatch):
    monkeypatch.setenv("HOST_LOADS_PLUGIN", "1")
    _dist_info(host, ">=3.0,<%d.%d" % (sys.version_info[0], sys.version_info[1] + 1))
    assert "Hermes Python version" not in {c["name"] for c in hermes_doctor._delivery_checks()}


@pytest.mark.parametrize("version,spec,outside", [
    ("3.14.9", ">=3.11,<3.15", False), ("3.14.9", ">=3.11,<3.14", True), ("3.10.2", ">=3.11", True),
    ("3.12.0", None, False), ("3.12.0", "~=3.11", False), ("3.12.0", "!=3.12.*", False),
])
def test_requires_python_parser_fails_open(version, spec, outside):
    assert hermes_doctor._outside_requires_python(version, spec) is outside


# Finding 6: async callbacks stay coroutines; the live check names the path and other profiles.
def test_async_callback_stays_a_coroutine_function_and_is_counted(clean):
    async def on_pre_tool_call(**kwargs):
        return kwargs["tool_name"]

    wrapped = bridge.counted_hook("pre_tool_call", on_pre_tool_call)
    assert inspect.iscoroutinefunction(wrapped)
    assert asyncio.run(wrapped(tool_name="read_file")) == "read_file"
    assert bridge.delivery_counts()["pre_tool_call"]["calls"] == 1


def test_live_warning_names_the_checked_file_and_profiles_with_a_record(host, monkeypatch):
    monkeypatch.setenv("HOST_LOADS_PLUGIN", "1")
    _recent_beat(host / "profiles" / "work")
    live = _delivery(hermes_doctor._delivery_checks())[LIVE]
    assert live["status"] == "WARN"
    assert str(host / bridge.DELIVERY_FILE) in live["detail"]
    assert "work" in live["detail"]


@posix_only
def test_heartbeat_never_writes_through_a_planted_temp_name(clean, tmp_path, monkeypatch):
    victim = tmp_path / "victim.txt"
    victim.write_text("keep", encoding="utf-8")
    (clean / "token-optimizer").mkdir()
    monkeypatch.setattr(bridge, "_TMP_SEQ", iter([7]))
    name = ".hook-delivery-{}-{}-7.tmp".format(os.getpid(), threading.get_ident())
    (clean / "token-optimizer" / name).symlink_to(victim)
    bridge.counted_hook("pre_tool_call", lambda **kw: "ok")(tool_name="terminal")
    assert victim.read_text(encoding="utf-8") == "keep"


# Peer scan: env shebangs, including `env -S` and VAR=value, resolve by the trusted
# rule; when they cannot be resolved the doctor says so and never runs /usr/bin/env.
def _launcher(tmp_path, monkeypatch, shebang):
    monkeypatch.delenv("TOKEN_OPTIMIZER_HERMES_PYTHON")
    bindir, pydir = tmp_path / "bin", tmp_path / "pybin"
    bindir.mkdir()
    pydir.mkdir()
    (pydir / "python3-hermes").symlink_to(sys.executable)
    (bindir / "hermes").write_text(shebang + "\n", encoding="utf-8")
    (bindir / "hermes").chmod(0o755)
    monkeypatch.setenv("PATH", os.pathsep.join([str(bindir), str(pydir), os.environ.get("PATH", "")]))
    return pydir / "python3-hermes"


@posix_only
@pytest.mark.parametrize("shebang", ["#!/usr/bin/env -S python3-hermes -u",
                                     "#!/usr/bin/env -S PYTHONUTF8=1 python3-hermes"])
def test_env_split_shebangs_resolve_the_named_interpreter(host, monkeypatch, tmp_path, shebang):
    want = _launcher(tmp_path, monkeypatch, shebang)
    monkeypatch.setattr(hermes_doctor.sys, "executable", "/nonexistent/python")
    python, why = hermes_doctor._hermes_python()
    assert python == str(want), why


@posix_only
def test_an_unresolvable_env_shebang_is_named_and_env_is_never_run(host, monkeypatch, tmp_path):
    monkeypatch.setenv("HOST_LOADS_PLUGIN", "1")
    _launcher(tmp_path, monkeypatch, "#!/usr/bin/env no-such-python-xyz")
    python, why = hermes_doctor._hermes_python()
    assert os.path.realpath(python) == os.path.realpath(sys.executable)
    assert "shebang" in why
    got = _delivery(hermes_doctor._delivery_checks())
    assert "shebang" in got[PROBE]["detail"]


# ---- 5.13.86 final review ---------------------------------------------------

# Finding 9: the probe ignores the invoking shell's Python startup overrides.
def test_probe_never_imports_from_the_invoking_shells_pythonpath(host, monkeypatch, tmp_path):
    monkeypatch.setenv("HOST_LOADS_PLUGIN", "1")
    marker = tmp_path / "project-module-ran"
    project = tmp_path / "project"
    (project / "hermes_cli").mkdir(parents=True)
    (project / "hermes_cli" / "__init__.py").write_text("open(%r, 'w').write('x')\n" % str(marker), encoding="utf-8")
    (project / "startup.py").write_text("open(%r, 'w').write('x')\n" % str(marker), encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(project))
    monkeypatch.setenv("PYTHONSTARTUP", str(project / "startup.py"))
    got = _delivery(hermes_doctor._delivery_checks())
    assert got[PROBE]["status"] == "INFO", got[PROBE]
    assert not marker.exists()


# Finding 23: only the real pre_tool_call's own, sane timestamp counts.
def test_a_fresh_session_start_never_vouches_for_a_stale_tool_hook(host, monkeypatch):
    monkeypatch.setenv("HOST_LOADS_PLUGIN", "1")
    _recent_beat(host, hooks={"pre_tool_call": {"calls": 9, "last": time.time() - 2 * 86400},
                              "on_session_start": {"calls": 1, "last": time.time() - 60}})
    live = _delivery(hermes_doctor._delivery_checks())[LIVE]
    assert live["status"] != "OK"
    assert "predates" in live["detail"]


@pytest.mark.parametrize("last", [float("inf"), float("nan"), 1e300, -5.0])
def test_a_non_finite_or_future_tool_hook_stamp_is_never_ok(host, monkeypatch, last):
    monkeypatch.setenv("HOST_LOADS_PLUGIN", "1")
    _recent_beat(host, hooks={"pre_tool_call": {"calls": 3, "last": last},
                              "on_session_start": {"calls": 1, "last": time.time() - 60}})
    assert _delivery(hermes_doctor._delivery_checks())[LIVE]["status"] != "OK"


def test_counters_and_throttle_are_scoped_per_home(clean, monkeypatch, tmp_path):
    other = tmp_path / "other-profile"
    other.mkdir()
    pre = bridge.counted_hook("pre_tool_call", lambda **kw: None)
    pre(tool_name="terminal")
    pre(tool_name="terminal")
    monkeypatch.setattr(bridge, "active_hermes_home", lambda: str(other))
    pre(tool_name="terminal")  # same process, another home, inside the write gap
    assert _beat(other)["hooks"]["pre_tool_call"]["calls"] == 1
    assert _beat(other)["home_hash"] == bridge.home_hash(str(other))
    assert bridge.delivery_counts(clean)["pre_tool_call"]["calls"] == 2
    assert bridge.delivery_counts(other)["pre_tool_call"]["calls"] == 1


# Finding 2: one profile never touches another profile's delivery record.
def _linked_profiles(tmp_path, host):
    other = tmp_path / "profile-b"
    _recent_beat(other)
    (host / "token-optimizer").symlink_to(other / "token-optimizer", target_is_directory=True)
    return other / bridge.DELIVERY_FILE


@posix_only
@pytest.mark.parametrize("action", ["install", "uninstall"])
def test_install_and_uninstall_never_follow_a_linked_data_folder(host, monkeypatch, tmp_path, action):
    theirs = _linked_profiles(tmp_path, host)
    getattr(_installer(monkeypatch, host), action)()
    assert theirs.is_file()


def test_uninstall_without_the_plugin_leaves_the_record_alone(host, monkeypatch):
    import shutil
    _recent_beat(host)
    shutil.rmtree(host / "plugins" / "token-optimizer")
    _, status, _ = _installer(monkeypatch, host).uninstall()
    assert status == "not-found"
    assert (host / bridge.DELIVERY_FILE).is_file()


def test_heartbeat_refuses_a_windows_junction_folder(clean, monkeypatch):
    folder = clean / "token-optimizer"
    folder.mkdir()
    real_lstat = os.lstat

    class _Junction:
        def __init__(self, st):
            self.st_mode, self.st_dev, self.st_ino = st.st_mode, st.st_dev, st.st_ino
            self.st_file_attributes = 0x400  # FILE_ATTRIBUTE_REPARSE_POINT

    monkeypatch.setattr(bridge.os, "lstat", lambda p, *a, **k: _Junction(real_lstat(p)) if Path(p) == folder
                        else real_lstat(p, *a, **k))
    bridge.counted_hook("pre_tool_call", lambda **kw: None)(tool_name="terminal")
    assert list(folder.iterdir()) == []


@posix_only
def test_heartbeat_never_follows_a_folder_swapped_after_its_check(clean, monkeypatch, tmp_path):
    victim = tmp_path / "victim-profile"
    victim.mkdir()
    folder = clean / "token-optimizer"
    folder.mkdir()
    real_lstat, swapped = os.lstat, []

    def _swap_after(p, *a, **k):
        st = real_lstat(p, *a, **k)
        if Path(p) == folder and not swapped:
            swapped.append(1)
            os.rename(folder, clean / "moved")
            os.symlink(victim, folder, target_is_directory=True)
        return st

    monkeypatch.setattr(bridge.os, "lstat", _swap_after)
    bridge.counted_hook("pre_tool_call", lambda **kw: None)(tool_name="terminal")
    assert swapped and list(victim.iterdir()) == []


# Finding 33: exact release constraints.
@pytest.mark.parametrize("version,spec,outside", [
    ("3.11.0", "<=3.11", False), ("3.11.8", "==3.11", True), ("3.11.0", "==3.11", False),
    ("3.11.8", "==3.11.*", False), ("3.12.0", "==3.11.*", True), ("3.11.1", ">3.11", False), ("3.11.0", ">3.11", True),
    ("3.12.0", "===3.12.0", False), ("3.12.0", ">=3.13a1", False),
])
def test_requires_python_pads_releases_and_keeps_prefixes_for_wildcards(version, spec, outside):
    assert hermes_doctor._outside_requires_python(version, spec) is outside
