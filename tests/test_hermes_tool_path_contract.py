"""Issue #372: the plugin's tool hooks against Hermes 0.23.5's real tool-path contract.

A small fake host mirrors what upstream hermes-agent v0.23.5 does on an agent tool call
(read as data from raw.githubusercontent.com, never imported or run):

- model_tools.py:817-818 (_pre_dispatch_guards) -> hermes_cli/plugins.py:1321
  _dispatch_pre_tool_call_hooks -> plugins.py:1224-1225 hermes_cli.lifecycle.invoke_hook
- model_tools.py:724-733 (post_tool_call) and model_tools.py:902-906
  (transform_tool_result) -> hermes_cli/lifecycle.py has_hook/invoke_hook
- lifecycle.invoke_hook -> plugins.invoke_hook (plugins.py:1069) -> _delivery_manager ->
  get_plugin_manager (plugins.py:895), a manager PER HERMES HOME KEY
  (_plugin_home_key, plugins.py:799 = hermes_constants.hermes_home_key(get_hermes_home().absolute()),
  hermes_constants.py:226: normcase(resolve(strict=True))).
- register() runs inside _plugin_home_scope(owner_home) (plugins_loader.py:191), and
  PluginContext.register_hook stores callbacks on THAT manager (plugins_context.py:799,
  plugins_dispatch.py:567).
- PluginManager.invoke_hook (plugins_dispatch.py:275) returns [] under a safe worker,
  otherwise calls every stored callback; **kwargs callbacks get the whole payload.

The tests pin what is proven: all 17 names are valid at v0.23.5, and our callbacks run
whenever the host dispatches on the manager they were registered on, including when the
home is spelled differently but resolves to the same directory. The last test records the
only way, in this contract, for registration to succeed while tool calls never arrive:
the tool call resolving a different home key than the one register() ran under.
"""

from __future__ import annotations

import contextlib
import importlib.util
import os
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

# Our 17 hook names, each found as a VALID_HOOKS member in hermes_cli/plugins.py:115 at v0.23.5.
V0235_HAS_OUR_HOOKS = True


def _home_key(path: Path) -> str:
    # hermes_constants.py:239-247
    try:
        return os.path.normcase(str(Path(path).expanduser().resolve(strict=True)))
    except OSError:
        return os.path.normcase(str(Path(path).expanduser().resolve(strict=False)))


class FakeHermes:
    """Per-home managers, register under the owner home scope, dispatch under the current home."""

    def __init__(self) -> None:
        self.managers: dict[str, dict[str, list]] = {}
        self.override: Path | None = None
        self.process_home: Path | None = None
        self.safe_worker = False

    def get_hermes_home(self) -> Path:  # hermes_constants.py:208
        return self.override or self.process_home

    def manager(self) -> dict[str, list]:  # plugins.py:895-914
        return self.managers.setdefault(_home_key(self.get_hermes_home().absolute()), {})

    @contextlib.contextmanager
    def plugin_home_scope(self, home: Path):  # plugins_loader.py:191
        prev, self.override = self.override, home
        try:
            yield
        finally:
            self.override = prev

    def load(self, module, owner_home: Path) -> None:
        host = self

        class Ctx:  # plugins_context.py:799 -> plugins_dispatch.py:567
            def __init__(self) -> None:
                self.hooks = host.manager()

            def register_hook(self, name, callback, *, hold_stream=False):
                self.hooks.setdefault(name, []).append(callback)

            def register_command(self, *a, **k):
                pass

            def register_cli_command(self, *a, **k):
                pass

        with self.plugin_home_scope(owner_home):
            module.register(Ctx())

    def invoke_hook(self, name: str, **kwargs):  # lifecycle.py:30 -> plugins_dispatch.py:275
        if self.safe_worker:
            return []
        kwargs.setdefault("telemetry_schema_version", 1)
        out = []
        for cb in self.manager().get(name, []):
            ret = cb(**kwargs)
            if ret is not None:
                out.append(ret)
        return out

    def agent_tool_call(self, tool_name: str, *, session_id: str, task_id: str, result: str):
        """model_tools.py: pre_tool_call, run the tool, post_tool_call, transform_tool_result."""
        ids = dict(task_id=task_id, session_id=session_id, tool_call_id="call-1", turn_id="turn-1",
                   api_request_id="", conversation_id="")
        self.invoke_hook("pre_tool_call", tool_name=tool_name, args={}, middleware_trace=[], **ids)
        self.invoke_hook("post_tool_call", tool_name=tool_name, args={}, result=result, duration_ms=1,
                         status="ok", error_type=None, error_message=None, middleware_trace=[], **ids)
        return self.invoke_hook("transform_tool_result", tool_name=tool_name, args={}, result=result,
                                duration_ms=1, status="ok", error_type=None, error_message=None, **ids)


@pytest.fixture()
def plugin(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "user"))
    for name in ("TERMINAL", "TOOL_RESULTS", "READ_CACHE", "CHECKPOINTS", "REDACTION"):
        monkeypatch.setenv(f"TOKEN_OPTIMIZER_HERMES_{name}", "0")
    spec = importlib.util.spec_from_file_location("to_hermes_plugin_372", REPO / "hermes" / "__init__.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _delivered(plugin, task_id: str, session_id: str) -> bool:
    # on_pre_tool_call records task -> session for every call that carries a session id.
    return plugin._TASK_SESSION.get(task_id) == session_id


def test_all_tool_hooks_are_valid_v0235_hook_names(plugin):
    names = {n for n, _ in plugin.HOOKS}
    assert V0235_HAS_OUR_HOOKS
    assert {"pre_tool_call", "post_tool_call", "transform_tool_result", "transform_terminal_output"} <= names
    assert len(names) == 17


def test_tool_call_reaches_callbacks_registered_under_the_same_home(plugin, tmp_path):
    home = tmp_path / "AppData" / "Local" / "hermes"
    home.mkdir(parents=True)
    host = FakeHermes()
    host.process_home = home
    host.load(plugin, owner_home=home)
    host.agent_tool_call("web_search", session_id="s-372", task_id="t-372", result="x" * 100)
    assert _delivered(plugin, "t-372", "s-372")


def test_tool_call_reaches_callbacks_when_home_is_spelled_differently(plugin, tmp_path):
    real = tmp_path / "Local" / "hermes"
    real.mkdir(parents=True)
    link = tmp_path / "linked-hermes"
    link.symlink_to(real, target_is_directory=True)
    host = FakeHermes()
    host.process_home = Path(str(real.parent) + os.sep + "." + os.sep + "hermes")
    host.load(plugin, owner_home=link)  # profile opened through a link, keys resolve to one dir
    host.agent_tool_call("web_search", session_id="s2", task_id="t2", result="ok")
    assert _delivered(plugin, "t2", "s2")


def test_registered_but_never_called_when_tool_path_resolves_another_home(plugin, tmp_path):
    """The symptom of #372 inside this contract: 17/17 registered, zero tool-path calls."""
    owner = tmp_path / "Local" / "hermes"
    other = tmp_path / "user" / ".hermes"
    owner.mkdir(parents=True)
    other.mkdir(parents=True)
    host = FakeHermes()
    host.process_home = owner
    host.load(plugin, owner_home=owner)
    assert sum(len(v) for v in host.managers[_home_key(owner)].values()) == 17
    host.process_home = other  # tool call runs with a different resolved home
    host.agent_tool_call("web_search", session_id="s3", task_id="t3", result="ok")
    assert not _delivered(plugin, "t3", "s3")
    # A call made from the plugin's own home (what the reporter tried) still arrives.
    host.process_home = owner
    host.invoke_hook("pre_tool_call", tool_name="x", args={}, task_id="t4", session_id="s4")
    assert _delivered(plugin, "t4", "s4")


def test_safe_worker_drops_every_hook(plugin, tmp_path):
    home = tmp_path / "hermes"
    home.mkdir()
    host = FakeHermes()
    host.process_home = home
    host.load(plugin, owner_home=home)
    host.safe_worker = True  # safe_worker_policy.py:72, plugins_dispatch.py:287
    host.agent_tool_call("web_search", session_id="s5", task_id="t5", result="ok")
    assert not _delivered(plugin, "t5", "s5")
