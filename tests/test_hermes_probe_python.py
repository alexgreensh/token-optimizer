"""hermes-doctor probe interpreter: never one from the current folder or its checkout
(Windows which() searches it first), and on POSIX the path that is run, with every
symlink hop, must pass the owner and write rules. Plus the live-delivery truth rules."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from test_hermes_hook_delivery import (  # noqa: F401  (host is a fixture)
    LIVE, PROBE, SCRIPTS, _delivery, _recent_beat, _write_beat, host,
)

import hermes_doctor  # noqa: E402
import hermes_probe_python as hpp  # noqa: E402
import py_trust  # noqa: E402

posix_only = pytest.mark.skipif(os.name == "nt" or not hasattr(os, "geteuid"), reason="POSIX ownership rules")


def _old_windows_which(cmd, mode=os.F_OK | os.X_OK, path=None):
    """shutil.which as on Windows Python 3.9-3.11 (and 3.12+ without
    NoDefaultCurrentDirectoryInExePath): the current folder goes first, even with path=."""
    dirs = [os.curdir] + [d for d in (path if path is not None else os.environ.get("PATH", "")).split(os.pathsep) if d]
    for d in dirs:
        cand = os.path.join(d, cmd)
        if os.path.isfile(cand) and os.access(cand, mode):
            return cand
    return None


def _plain_python(path: Path, marker: Path) -> Path:
    """A python that passes py_trust (ours, 0755, private folder) and leaves a marker when run."""
    path.write_text("#!/bin/sh\necho ran > %s\nexec %s \"$@\"\n" % (marker, sys.executable), encoding="utf-8")
    path.chmod(0o755)
    return path


@pytest.fixture()
def hostile_repo(tmp_path, monkeypatch, host):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    work = repo / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    monkeypatch.delenv("TOKEN_OPTIMIZER_HERMES_PYTHON")
    monkeypatch.setattr(hpp.shutil, "which", _old_windows_which)
    return work


# Fix 1: the current folder and its checkout are never a source of interpreters.
@posix_only
def test_windows_which_finding_a_launcher_and_python_in_the_current_folder_is_refused(hostile_repo, tmp_path,
                                                                                      monkeypatch):
    monkeypatch.setenv("HOST_LOADS_PLUGIN", "1")
    marker = tmp_path / "hostile-ran"
    (hostile_repo / "hermes").write_text("#!/bin/sh\n", encoding="utf-8")
    (hostile_repo / "hermes").chmod(0o755)
    _plain_python(hostile_repo / "python3", marker)
    assert py_trust.py_exec_trust_reason(str(hostile_repo / "python3")) is None  # only the folder rule stops it
    python, _ = hermes_doctor._hermes_python()
    assert os.path.realpath(python) == os.path.realpath(sys.executable)
    hermes_doctor._delivery_checks()
    assert not marker.exists()


@posix_only
def test_an_env_shebang_never_resolves_to_a_python_in_the_current_folder(hostile_repo, tmp_path, monkeypatch):
    bindir = tmp_path / "safe-bin"
    bindir.mkdir()
    (bindir / "hermes").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
    (bindir / "hermes").chmod(0o755)
    _plain_python(hostile_repo / "python3", tmp_path / "hostile-ran")
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + os.environ.get("PATH", ""))
    python, why = hermes_doctor._hermes_python()
    assert python is None or os.path.dirname(os.path.realpath(python)) != os.path.realpath(hostile_repo), why


@posix_only
def test_a_launcher_anywhere_in_the_checkout_is_refused(hostile_repo, tmp_path, monkeypatch):
    repo_bin = hostile_repo.parent / "bin"
    repo_bin.mkdir()
    (repo_bin / "hermes").write_text("#!/bin/sh\n", encoding="utf-8")
    (repo_bin / "hermes").chmod(0o755)
    _plain_python(repo_bin / "python3", tmp_path / "hostile-ran")
    monkeypatch.setenv("PATH", os.pathsep.join([str(repo_bin), "", ".", "relative/bin", os.environ.get("PATH", "")]))
    search = hpp.safe_search_path()
    assert str(repo_bin) not in search.split(os.pathsep)
    assert not {"", ".", "relative/bin"} & set(search.split(os.pathsep))
    # Even if a lookup returned it, the folder rule refuses it.
    assert "git checkout" in hpp.untrusted_location(str(repo_bin / "python3"), hpp.checkout_roots())
    python, _ = hermes_doctor._hermes_python()
    assert os.path.realpath(python) == os.path.realpath(sys.executable)


@posix_only
def test_the_explicit_override_may_live_in_the_current_folder(hostile_repo, monkeypatch):
    link = hostile_repo / "mypython"
    link.symlink_to(sys.executable)
    monkeypatch.setenv("TOKEN_OPTIMIZER_HERMES_PYTHON", str(link))
    assert hermes_doctor._hermes_python() == (str(link), "")


def test_sys_executable_is_exempt_from_the_folder_rule(host, monkeypatch):
    # Deliberate: it is the interpreter already running this doctor. The exemption
    # is from the current-folder/checkout rule ONLY; it must still pass the trust
    # gate, so sys.executable here is the pinned trusted interpreter (host fixture).
    monkeypatch.delenv("TOKEN_OPTIMIZER_HERMES_PYTHON")
    monkeypatch.setenv("PATH", "")
    monkeypatch.chdir(os.path.dirname(sys.executable))
    assert hpp.untrusted_location(sys.executable, hpp.checkout_roots()) is not None  # the rule it skips
    python, _ = hermes_doctor._hermes_python()
    assert python == sys.executable


@posix_only
def test_sys_executable_in_a_world_writable_folder_is_still_refused(host, tmp_path, monkeypatch):
    # The folder-rule exemption never extends to the trust gate: a sys.executable
    # whose folder is world-writable (the hosted-CI toolcache shape) is not run.
    ww = tmp_path / "ww-bin"
    ww.mkdir()
    ww.chmod(0o777)
    (ww / "python3").symlink_to(sys.executable)
    monkeypatch.setattr(hermes_doctor.sys, "executable", str(ww / "python3"))
    monkeypatch.delenv("TOKEN_OPTIMIZER_HERMES_PYTHON")
    monkeypatch.setenv("PATH", "")
    python, why = hermes_doctor._hermes_python()
    assert python is None and "world-writable" in why, why


def test_drive_relative_entries_are_dropped_on_windows(monkeypatch, tmp_path):
    monkeypatch.setattr(hpp, "_is_windows", lambda: True)
    monkeypatch.setattr(hpp.os.path, "splitdrive", lambda p: ("", p) if p.startswith("/drel") else ("C:", p))
    keep = str(tmp_path)
    got = hpp.safe_search_path(os.pathsep.join(['"%s"' % keep, "/drel/bin"]), (str(tmp_path / "x"), None))
    assert got.split(os.pathsep) == [keep]


# Fix 2: the folder of the path that is run, and of every symlink hop.
@posix_only
def test_a_real_venv_python_is_run_unresolved_and_keeps_the_venv(host, tmp_path, monkeypatch):
    venv = tmp_path / "venv"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True)
    (venv / "bin" / "hermes").write_text("#!%s\n" % (venv / "bin" / "python"), encoding="utf-8")
    (venv / "bin" / "hermes").chmod(0o755)
    monkeypatch.delenv("TOKEN_OPTIMIZER_HERMES_PYTHON")
    monkeypatch.setenv("PATH", str(venv / "bin") + os.pathsep + os.environ.get("PATH", ""))
    python, why = hermes_doctor._hermes_python()
    assert python is not None and os.path.dirname(python) == str(venv / "bin"), why
    assert os.path.islink(python)
    prefix = subprocess.run([python, "-c", "import sys; print(sys.prefix)"], capture_output=True, text=True).stdout
    assert os.path.realpath(prefix.strip()) == os.path.realpath(venv)


@posix_only
def test_a_symlink_in_a_world_writable_folder_is_never_run(host, tmp_path, monkeypatch):
    monkeypatch.setenv("HOST_LOADS_PLUGIN", "1")
    ww = tmp_path / "ww"
    ww.mkdir()
    ww.chmod(0o777)
    link = ww / "python3"
    link.symlink_to(sys.executable)
    assert py_trust.py_trust_reason(str(link)) is None  # the target alone looks fine
    assert "world-writable" in py_trust.py_exec_trust_reason(str(link))
    monkeypatch.setenv("TOKEN_OPTIMIZER_HERMES_PYTHON", str(link))
    got = _delivery(hermes_doctor._delivery_checks())
    assert got[PROBE]["status"] == "WARN" and "world-writable" in got[PROBE]["detail"]


@posix_only
def test_a_second_hop_in_a_world_writable_folder_is_refused(tmp_path):
    ww = tmp_path / "ww"
    ww.mkdir()
    ww.chmod(0o777)
    (ww / "py").symlink_to(sys.executable)
    safe = tmp_path / "safe"
    safe.mkdir()
    (safe / "python3").symlink_to(ww / "py")
    assert "world-writable" in py_trust.py_link_chain_reason(str(safe / "python3"))


@posix_only
def test_a_symlink_in_sticky_tmp_is_refused():
    tmp = "/tmp"
    if not (os.path.isdir(tmp) and os.stat(tmp).st_mode & stat.S_ISVTX and os.stat(tmp).st_mode & stat.S_IWOTH):
        pytest.skip("/tmp is not a sticky world-writable folder here")
    link = os.path.join(tmp, f"to-sticky-python-{os.getpid()}-{time.monotonic_ns()}")
    os.symlink(sys.executable, link)
    try:
        assert "world-writable" in py_trust.py_link_chain_reason(link)
    finally:
        os.unlink(link)


@posix_only
@pytest.mark.parametrize("doctor", ["cursor", "grok"])
def test_cursor_and_grok_probes_refuse_a_symlink_in_a_world_writable_folder(doctor, tmp_path, pinned_real_python):
    import importlib  # noqa: PLC0415

    mod = importlib.import_module(f"{doctor}_doctor")
    ww = Path(tempfile.mkdtemp(dir=tmp_path))
    ww.chmod(0o777)
    # Target is the trusted pinned interpreter, so only the link's folder can refuse it.
    (ww / "python3").symlink_to(pinned_real_python)
    bridge = SCRIPTS / f"{doctor}_hook_bridge.py"
    cmd = f"TOKEN_OPTIMIZER_RUNTIME={doctor} {ww / 'python3'} {bridge} {'Stop' if doctor == 'grok' else 'stop'}"
    result = mod._run_probe_command(cmd, {"hook_event_name": "stop", "hookEventName": "stop"}, tmp_path)
    assert result["status"] == "fail" and "not trusted" in result["detail"], result


@posix_only
@pytest.mark.parametrize("doctor", ["cursor", "grok"])
def test_cursor_and_grok_probes_run_the_pinned_trusted_python(doctor, tmp_path, pinned_real_python):
    # The positive half: the same gate lets a trusted real interpreter fire the bridge.
    import importlib  # noqa: PLC0415

    mod = importlib.import_module(f"{doctor}_doctor")
    bridge = SCRIPTS / f"{doctor}_hook_bridge.py"
    cmd = f"TOKEN_OPTIMIZER_RUNTIME={doctor} {pinned_real_python} {bridge} {'Stop' if doctor == 'grok' else 'stop'}"
    result = mod._run_probe_command(cmd, {"hook_event_name": "stop", "hookEventName": "stop"}, tmp_path)
    assert result["status"] == "ok", result


# Fix 3: live delivery is OK only with real tool calls, a recorded hash, a matching home, a working probe.
def test_pre_tool_call_with_zero_calls_is_not_ok(host, monkeypatch):
    monkeypatch.setenv("HOST_LOADS_PLUGIN", "1")
    _recent_beat(host, hooks={"pre_tool_call": {"calls": 0, "last": time.time() - 60}})
    assert _delivery(hermes_doctor._delivery_checks())[LIVE]["status"] == "WARN"


def test_a_record_without_a_home_hash_is_not_ok(host, monkeypatch):
    monkeypatch.setenv("HOST_LOADS_PLUGIN", "1")
    _write_beat(host, {"python": "3.12.1", "hooks": {"pre_tool_call": {"calls": 3, "last": time.time() - 60}}})
    live = _delivery(hermes_doctor._delivery_checks())[LIVE]
    assert live["status"] == "WARN" and "no home hash" in live["detail"]


def _probe_without_key(monkeypatch):
    monkeypatch.setattr(hermes_doctor, "_probe_checks",
                        lambda name, home, bad, nxt: [hermes_doctor._check("INFO", name, "reached")])


def test_without_a_probe_key_a_foreign_hash_is_not_ok(host, monkeypatch):
    _probe_without_key(monkeypatch)
    _recent_beat(host, key="/somewhere/else")
    live = _delivery(hermes_doctor._delivery_checks())[LIVE]
    assert live["status"] == "WARN" and "another home" in live["detail"]


def test_without_a_probe_key_the_checked_homes_hash_is_ok(host, monkeypatch):
    _probe_without_key(monkeypatch)
    _recent_beat(host)
    assert _delivery(hermes_doctor._delivery_checks())[LIVE]["status"] == "OK"


def test_a_failed_probe_downgrades_an_ok_live_line(host, monkeypatch):
    monkeypatch.setenv("TOKEN_OPTIMIZER_HERMES_PYTHON", sys.executable)  # hermes_cli not importable there
    _recent_beat(host)
    got = _delivery(hermes_doctor._delivery_checks())
    assert got[PROBE]["status"] == "WARN"
    assert got[LIVE]["status"] == "WARN" and "probe failed" in got[LIVE]["detail"]


@pytest.mark.parametrize("keyless", [False, True])
def test_a_valid_profile_stays_ok(host, monkeypatch, keyless):
    profile = host / "profiles" / "work"
    plugin = profile / "plugins" / "token-optimizer"
    plugin.mkdir(parents=True)
    (plugin / "__init__.py").write_text("", encoding="utf-8")
    day_ago = time.time() - 86400
    os.utime(plugin / "__init__.py", (day_ago, day_ago))
    monkeypatch.setenv("HERMES_HOME", str(profile))
    monkeypatch.setenv("HOST_LOADS_PLUGIN", "1")
    if keyless:
        _probe_without_key(monkeypatch)
    _recent_beat(profile)
    assert _delivery(hermes_doctor._delivery_checks())[LIVE]["status"] == "OK"


def test_the_probe_never_imports_modules_from_the_current_folder(host, tmp_path, monkeypatch):
    work = tmp_path / "planted"
    work.mkdir()
    marker = tmp_path / "json-imported"
    (work / "json.py").write_text(f"open({str(marker)!r}, 'w').close()\nfrom _json import *\n", encoding="utf-8")
    monkeypatch.chdir(work)
    monkeypatch.setenv("HOST_LOADS_PLUGIN", "1")
    hermes_doctor._delivery_checks()
    assert not marker.exists()


# 5.13.86 final review, finding 8: every folder on the way to the interpreter counts,
# and a group-writable folder is safe only when no one but us or root is in the group.
@posix_only
def test_a_replaceable_folder_above_a_safe_venv_is_refused(tmp_path):
    shared = tmp_path / "shared"
    (shared / "venv" / "bin").mkdir(parents=True)
    (shared / "venv" / "bin" / "python3").symlink_to(sys.executable)
    for d in (shared / "venv" / "bin", shared / "venv"):
        d.chmod(0o755)
    shared.chmod(0o777)  # anyone can rename venv away and plant their own
    try:
        assert "world-writable" in py_trust.py_exec_trust_reason(str(shared / "venv" / "bin" / "python3"))
    finally:
        shared.chmod(0o755)


@posix_only
def test_a_folder_link_on_the_path_is_checked_where_it_lands(tmp_path):
    ww = tmp_path / "ww"
    (ww / "bin").mkdir(parents=True)
    (ww / "bin" / "python3").symlink_to(sys.executable)
    ww.chmod(0o777)
    (tmp_path / "venv").mkdir()
    (tmp_path / "venv" / "bin").symlink_to(ww / "bin", target_is_directory=True)
    try:
        assert "world-writable" in py_trust.py_link_chain_reason(str(tmp_path / "venv" / "bin" / "python3"))
    finally:
        ww.chmod(0o755)


@pytest.fixture
def fresh_groups():
    py_trust._group_writers_ok.cache_clear()
    yield
    py_trust._group_writers_ok.cache_clear()


@posix_only
def test_a_group_writable_folder_with_other_members_is_refused(tmp_path, monkeypatch, fresh_groups):
    import grp
    import pwd
    held = tmp_path / "held"
    held.mkdir()
    held.chmod(0o775)
    euid, gid = os.geteuid(), 424242
    real = os.stat(held)

    def in_group(path):
        st = list(real[:10])
        st[5] = gid  # a fixed gid: the temp folder's own may be root's group
        return os.stat_result(st)

    monkeypatch.setattr(py_trust.os, "stat", in_group)
    me = pwd.getpwuid(euid).pw_name
    monkeypatch.setattr(grp, "getgrgid", lambda g: grp.struct_group(("g", "x", g, [me, "someone-else"])))

    def no_walk():
        raise AssertionError("another member already decides; the account list is not walked")

    monkeypatch.setattr(pwd, "getpwall", no_walk)
    assert "group-writable" in py_trust._dir_reason(str(held), euid)
    py_trust._group_writers_ok.cache_clear()
    monkeypatch.setattr(grp, "getgrgid", lambda g: grp.struct_group(("g", "x", g, [me])))
    monkeypatch.setattr(pwd, "getpwall", lambda: [pwd.getpwuid(euid)])
    assert py_trust._dir_reason(str(held), euid) is None


@posix_only
@pytest.mark.parametrize("platform, gid, ok", [
    ("darwin", 80, True), ("linux", 80, False), ("darwin", 20, False), ("darwin", 0, True), ("linux", 0, True)])
def test_only_groups_that_can_become_root_pass_with_other_members(monkeypatch, fresh_groups, platform, gid, ok):
    import grp
    monkeypatch.setattr(py_trust.sys, "platform", platform)
    monkeypatch.setattr(grp, "getgrgid", lambda g: grp.struct_group(("g", "x", g, ["someone-else"])))
    assert py_trust._group_writers_ok(gid, os.geteuid()) is ok


@posix_only
def test_a_real_venv_still_passes_the_full_walk(tmp_path, pinned_real_python):
    venv = tmp_path / "venv"
    subprocess.run([str(pinned_real_python), "-m", "venv", "--without-pip", str(venv)], check=True, capture_output=True)
    assert py_trust.py_exec_trust_reason(str(venv / "bin" / "python3")) is None
