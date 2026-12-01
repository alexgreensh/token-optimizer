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

