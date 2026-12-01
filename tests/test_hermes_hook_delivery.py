"""Hook delivery evidence (#372): doctor said 17/17 registered while no callback ran.

register() against a stand-in context proves nothing about whether the host later
calls the callbacks. Each registered hook is now counted, a heartbeat records the
Hermes home key a real call ran under, and hermes_doctor drives one real dispatch
through the host's own invoke_hook, for the plugin's callback only. The host here is a minimal
stand-in for hermes_cli.plugins / hermes_constants, written to a temp dir and put
on the child's PYTHONPATH; no real Hermes is imported (see the PR for what was run
against a real Hermes).
"""

from __future__ import annotations

import inspect
import json
import os
import sys
import textwrap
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
    monkeypatch.setattr(bridge, "_DELIVERY_LAST_WRITE", [0.0])
    home = tmp_path / "hermes-home"
    home.mkdir()
    monkeypatch.setattr(bridge, "active_hermes_home", lambda: str(home))
    return home


def _beat(home: Path) -> dict:
    return json.loads((home / bridge.DELIVERY_FILE).read_text(encoding="utf-8"))


def test_wrapper_keeps_signature_result_and_counts(clean):
    def on_pre_tool_call(**kwargs):
        return {"seen": kwargs["tool_name"]}

    wrapped = bridge.counted_hook("pre_tool_call", on_pre_tool_call)
    assert inspect.signature(wrapped) == inspect.signature(on_pre_tool_call)
    assert wrapped(tool_name="read_file") == {"seen": "read_file"}
    assert bridge._DELIVERY["pre_tool_call"]["calls"] == 1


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
    assert beat["home"] == str(clean)
    assert beat["home_key"]
    pre(tool_name="terminal")
    pre(tool_name="terminal")
    assert _beat(clean)["hooks"]["pre_tool_call"]["calls"] == 1  # throttled
    assert bridge._DELIVERY["pre_tool_call"]["calls"] == 3  # still counted


def test_doctor_probe_call_is_counted_but_never_written_as_a_real_call(clean):
    pre = bridge.counted_hook("pre_tool_call", lambda **kw: None)
    pre(tool_name=bridge.DELIVERY_PROBE_TOOL)
    assert bridge._DELIVERY["pre_tool_call"]["calls"] == 1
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
def host(tmp_path, monkeypatch):
    pkg = tmp_path / "fakehost"
    (pkg / "hermes_cli").mkdir(parents=True)
    (pkg / "hermes_cli" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "hermes_cli" / "plugins.py").write_text(HOST, encoding="utf-8")
    (pkg / "hermes_constants.py").write_text(CONSTANTS, encoding="utf-8")
    home = tmp_path / "userhome"
    hermes = home / "custom" / "hermes"
    plugin_dir = hermes / "plugins" / "token-optimizer"
    plugin_dir.mkdir(parents=True)
    (plugin_dir / "__init__.py").write_text("", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HERMES_HOME", str(hermes))
    monkeypatch.setenv("PYTHONPATH", str(pkg))
    monkeypatch.setenv("TO_SCRIPTS", str(SCRIPTS))
    monkeypatch.setenv("TOKEN_OPTIMIZER_HERMES_PYTHON", sys.executable)
    for key in ("HOST_KEY", "HOST_LOADS_PLUGIN", "HOST_LOADS_OTHER", "HOST_SKIPS_DELIVERY"):
        monkeypatch.delenv(key, raising=False)
    return hermes


def _delivery(checks):
    return {c["name"]: c for c in checks if c["name"].startswith("Hook delivery")}


def test_doctor_ok_when_the_host_delivers_to_the_plugin(host, monkeypatch):
    monkeypatch.setenv("HOST_LOADS_PLUGIN", "1")
    got = _delivery(hermes_doctor._delivery_checks())
    assert got["Hook delivery"]["status"] == "OK"
    assert str(host) in got["Hook delivery"]["detail"]
    assert got["Hook delivery (live)"]["status"] == "WARN"  # nothing recorded yet


def test_doctor_fails_when_the_host_has_no_plugin_callback_under_that_home(host, monkeypatch):
    got = _delivery(hermes_doctor._delivery_checks())
    assert got["Hook delivery"]["status"] == "FAIL"
    assert "plugins.enabled" in got["Hook delivery"]["detail"]


def test_doctor_fails_when_callbacks_exist_but_the_host_never_reaches_them(host, monkeypatch):
    monkeypatch.setenv("HOST_LOADS_PLUGIN", "1")
    monkeypatch.setenv("HOST_SKIPS_DELIVERY", "1")
    got = _delivery(hermes_doctor._delivery_checks())
    assert got["Hook delivery"]["status"] == "FAIL"
    assert "not delivered" in got["Hook delivery"]["detail"]


def test_doctor_warns_when_the_installed_plugin_predates_counters(host, monkeypatch):
    monkeypatch.setenv("HOST_LOADS_OTHER", "1")
    got = _delivery(hermes_doctor._delivery_checks())
    assert got["Hook delivery"]["status"] == "WARN"
    assert "hermes_install.py" in got["Hook delivery"]["detail"]


def test_doctor_flags_a_real_session_that_ran_under_another_home(host, monkeypatch):
    monkeypatch.setenv("HOST_LOADS_PLUGIN", "1")
    (host / bridge.DELIVERY_FILE).write_text(json.dumps({
        "home_key": "/somewhere/else", "python": "3.14.9",
        "hooks": {"pre_tool_call": {"calls": 4, "last": 1.0}}}), encoding="utf-8")
    live = _delivery(hermes_doctor._delivery_checks())["Hook delivery (live)"]
    assert live["status"] == "FAIL"
    assert "/somewhere/else" in live["detail"]


def test_doctor_live_ok_when_the_recorded_home_matches(host, monkeypatch):
    monkeypatch.setenv("HOST_LOADS_PLUGIN", "1")
    (host / bridge.DELIVERY_FILE).write_text(json.dumps({
        "home_key": str(host), "python": "3.12.1",
        "hooks": {"pre_tool_call": {"calls": 4, "last": 1.0}}}), encoding="utf-8")
    assert _delivery(hermes_doctor._delivery_checks())["Hook delivery (live)"]["status"] == "OK"


def test_doctor_warns_instead_of_failing_when_hermes_is_not_importable(host, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", str(host.parent))  # fakehost not on the path
    got = _delivery(hermes_doctor._delivery_checks())
    assert got["Hook delivery"]["status"] == "WARN"
    assert "TOKEN_OPTIMIZER_HERMES_PYTHON" in got["Hook delivery"]["detail"]


def test_probe_does_not_hand_the_synthetic_call_to_other_plugins(host, monkeypatch, tmp_path):
    monkeypatch.setenv("HOST_LOADS_PLUGIN", "1")
    marker = tmp_path / "other-plugin-saw-it"
    host_py = Path(os.environ["PYTHONPATH"]) / "hermes_cli" / "plugins.py"
    host_py.write_text(HOST.replace(
        'mgr._hooks["pre_tool_call"] = [bridge.counted_hook("pre_tool_call", lambda **kw: None)]',
        'mgr._hooks["pre_tool_call"] = [lambda **kw: open(%r, "w").write("x"), '
        'bridge.counted_hook("pre_tool_call", lambda **kw: None)]' % str(marker)), encoding="utf-8")
    got = _delivery(hermes_doctor._delivery_checks())
    assert got["Hook delivery"]["status"] == "OK"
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
    assert list(clean.iterdir()) == []


def test_live_check_reports_how_old_the_last_real_call_is(host, monkeypatch):
    import time
    monkeypatch.setenv("HOST_LOADS_PLUGIN", "1")
    (host / bridge.DELIVERY_FILE).write_text(json.dumps({
        "home_key": str(host), "python": "3.12.1",
        "hooks": {"pre_tool_call": {"calls": 2, "last": time.time() - 3 * 3600}}}), encoding="utf-8")
    live = _delivery(hermes_doctor._delivery_checks())["Hook delivery (live)"]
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


@pytest.mark.parametrize("content", [
    "not json", "[]", json.dumps({"hooks": []}), json.dumps({"hooks": {"pre_tool_call": "x"}}),
    json.dumps({"home_key": 5, "hooks": {"pre_tool_call": {"calls": "many", "last": "never"}}}),
])
def test_a_corrupt_heartbeat_never_crashes_the_doctor(host, monkeypatch, content):
    monkeypatch.setenv("HOST_LOADS_PLUGIN", "1")
    (host / bridge.DELIVERY_FILE).write_text(content, encoding="utf-8")
    got = _delivery(hermes_doctor._delivery_checks())
    assert got["Hook delivery"]["status"] == "OK"
    assert got["Hook delivery (live)"]["status"] in {"WARN", "FAIL", "OK"}
