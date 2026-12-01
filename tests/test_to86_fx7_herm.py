"""Hermes bar engine trust, profile and deadline checks, and the interpreter
primary-group rule (to86 findings H3, H4, H18, N11).

Imports py_trust and the bar's dashboard backend directly; FastAPI is stubbed
when absent. Never runs the bar installer."""
from __future__ import annotations

import importlib.util
import os
import sqlite3
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "token-optimizer" / "scripts"
PLUGIN_API = ROOT / "hermes" / "desktop" / "token-optimizer-bar" / "dashboard" / "plugin_api.py"
posix_only = pytest.mark.skipif(os.name == "nt" or not hasattr(os, "geteuid"), reason="POSIX ownership rules")


@pytest.fixture(autouse=True)
def _pinned_env(tmp_path, monkeypatch):
    for var, sub in (("HOME", "home"), ("CLAUDE_CONFIG_DIR", "claude"), ("CODEX_HOME", "codex"),
                     ("TOKEN_OPTIMIZER_PLUGIN_DATA", "plugin-data")):
        (tmp_path / sub).mkdir()
        monkeypatch.setenv(var, str(tmp_path / sub))


def _load_py_trust():
    spec = importlib.util.spec_from_file_location("py_trust_to86", SCRIPTS / "py_trust.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_plugin_api():
    if "fastapi" not in sys.modules:
        try:
            import fastapi  # noqa: F401
        except ImportError:
            stub = types.ModuleType("fastapi")

            class APIRouter:
                def post(self, *_a, **_k):
                    return lambda fn: fn

            stub.APIRouter, stub.Request = APIRouter, object
            sys.modules["fastapi"] = stub
    spec = importlib.util.spec_from_file_location("plugin_api_to86", PLUGIN_API)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# --- H3: a user-owned, group-writable interpreter in the user's primary group ---

def _fake_accounts(monkeypatch, members):
    import grp
    import pwd
    me = types.SimpleNamespace(pw_name="me", pw_uid=4242, pw_gid=4242)
    monkeypatch.setattr(pwd, "getpwuid", lambda uid: me if uid == 4242 else pwd.struct_passwd(("root", "x", 0, 0, "", "/", "")))
    monkeypatch.setattr(pwd, "getpwall", lambda: [me])
    monkeypatch.setattr(grp, "getgrgid", lambda gid: types.SimpleNamespace(gr_mem=list(members)))


@posix_only
@pytest.mark.skipif(os.geteuid() != 0 if hasattr(os, "geteuid") else True, reason="needs chown")
@pytest.mark.parametrize("members,trusted", [(["me", "other"], False), (["me"], True)])
def test_primary_group_writable_interpreter_needs_the_user_as_only_writer(tmp_path, monkeypatch, members, trusted):
    py_trust = _load_py_trust()
    d = tmp_path / "toolcache"
    d.mkdir()
    exe = d / "python3"
    exe.write_bytes(b"#!/bin/sh\n")
    os.chmod(exe, 0o775)
    os.chown(exe, 4242, 4242)
    os.chown(d, 4242, 4242)
    os.chmod(d, 0o755)
    monkeypatch.setattr(os, "geteuid", lambda: 4242)
    monkeypatch.setattr(os, "getegid", lambda: 4242)
    _fake_accounts(monkeypatch, members)
    reason = py_trust.py_trust_reason(str(exe))
    assert (reason is None) is trusted, reason
    # The same rule for the containing folder.
    os.chmod(exe, 0o755)
    os.chmod(d, 0o775)
    reason = py_trust.py_trust_reason(str(exe))
    assert (reason is None) is trusted, reason


# --- Hermes backend fixtures ---

def _engine(tmp_path):
    """A profile home with a locator naming an engine folder of this user's files."""
    home = tmp_path / "hermes"
    (home / "plugins" / "token-optimizer").mkdir(parents=True)
    engine = tmp_path / "engine"
    engine.mkdir(mode=0o755)
    for name in ("measure.py", "credential_patterns.py"):
        (engine / name).write_text("# engine\n", encoding="utf-8")
        os.chmod(engine / name, 0o644)
    locator = home / "plugins" / "token-optimizer" / "measure-path"
    locator.write_text(str(engine / "measure.py"), encoding="utf-8")
    os.chmod(locator, 0o600)
    return home, engine


class _Launches:
    def __init__(self):
        self.calls = []

    def __call__(self, argv, **kw):
        self.calls.append(kw)
        return types.SimpleNamespace(stdout='{"texts": ["redacted"]}\n')


# --- H4: a cached tree approval must not cover a launch that receives private text ---

@posix_only
def test_engine_tree_is_rechecked_before_each_launch_with_private_text(tmp_path, monkeypatch):
    api = _load_plugin_api()
    home, engine = _engine(tmp_path)
    launches = _Launches()
    monkeypatch.setattr(api.subprocess, "run", launches)
    assert api._run_engine(str(home), 0, 0, "", ("secret one",)).get("texts") == ["redacted"]
    os.chmod(engine / "credential_patterns.py", 0o666)  # another account can now change an imported module
    assert api._run_engine(str(home), 0, 0, "", ("secret two",)) == {}
    assert len(launches.calls) == 1


# --- H18: legacy single-profile fallback only when hermes_constants is absent ---

def test_profile_module_without_the_resolver_is_unavailable(tmp_path, monkeypatch):
    api = _load_plugin_api()
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "launch-profile"))
    monkeypatch.setitem(sys.modules, "hermes_constants", types.ModuleType("hermes_constants"))
    assert api._home() is None


def test_profile_module_that_fails_inside_is_unavailable(tmp_path, monkeypatch):
    api = _load_plugin_api()
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "launch-profile"))
    mod_dir = tmp_path / "mods"
    mod_dir.mkdir()
    (mod_dir / "hermes_constants.py").write_text("import a_dependency_that_is_missing_to86\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(mod_dir))
    monkeypatch.delitem(sys.modules, "hermes_constants", raising=False)
    assert api._home() is None


def test_absent_profile_module_keeps_the_single_profile_home(tmp_path, monkeypatch):
    api = _load_plugin_api()
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "only-profile"))
    monkeypatch.delitem(sys.modules, "hermes_constants", raising=False)
    if importlib.util.find_spec("hermes_constants") is not None:
        pytest.skip("a real hermes_constants is installed")
    assert api._home() == tmp_path / "only-profile"


def _state_db(path, branch):
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE sessions (id TEXT, started_at REAL, tool_call_count INT, git_branch TEXT)")
        db.execute("INSERT INTO sessions VALUES ('s1', 1.0, 2, ?)", (branch,))


def test_database_swapped_after_the_check_is_not_read(tmp_path, monkeypatch):
    api = _load_plugin_api()
    home = tmp_path / "hermes"
    home.mkdir()
    _state_db(home / "state.db", "branch-of-this-profile")
    _state_db(tmp_path / "other.db", "branch-of-another-profile")
    real_connect = api.sqlite3.connect

    def swap_then_connect(*a, **kw):
        os.replace(tmp_path / "other.db", home / "state.db")
        return real_connect(*a, **kw)

    monkeypatch.setattr(api.sqlite3, "connect", swap_then_connect)
    details = api._session_details(home, "s1")
    assert details is None or details["branch"] == "branch-of-this-profile"


def test_unswapped_database_still_reads(tmp_path):
    api = _load_plugin_api()
    home = tmp_path / "hermes"
    home.mkdir()
    _state_db(home / "state.db", "main")
    assert api._session_details(home, "s1") == {"started_at": 1.0, "tool_calls": 2, "branch": "main"}


# --- N11: the child's allowance is computed after the engine scan ---

@posix_only
def test_recovery_child_timeout_is_what_is_left_after_the_scan(tmp_path, monkeypatch):
    api = _load_plugin_api()
    if not api._DIR_FDS:
        pytest.skip("recovery needs folder handles")
    home, _ = _engine(tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delitem(sys.modules, "hermes_constants", raising=False)
    if importlib.util.find_spec("hermes_constants") is not None:
        pytest.skip("a real hermes_constants is installed")
    cps = home / "token-optimizer" / "checkpoints"
    cps.mkdir(parents=True)
    (cps / "s1-20260101-000000.md").write_text("# cp\n" + "real recovered work\n" * 20, encoding="utf-8")
    clock = [1000.0]
    monkeypatch.setattr(api.time, "monotonic", lambda: clock[0])
    real_locate = api._locate_measure

    def slow_scan(h, *a, **kw):
        clock[0] += api._RECOVERY_BUDGET_S - 1  # a cold scan on a slow disk
        return real_locate(h, *a, **kw)

    monkeypatch.setattr(api, "_locate_measure", slow_scan)
    launches = _Launches()
    monkeypatch.setattr(api.subprocess, "run", launches)
    out = api._checkpoint_recovery("s1")
    assert out["text"] is not None
    assert [c["timeout"] for c in launches.calls] == [pytest.approx(1.0)]
    # A scan that uses up the whole budget launches nothing.
    launches.calls.clear()
    monkeypatch.setattr(api, "_locate_measure", lambda h, *a, **kw: (clock.__setitem__(0, clock[0] + 60), real_locate(h, *a, **kw))[1])
    assert api._checkpoint_recovery("s1") == {"text": None}
    assert launches.calls == []
