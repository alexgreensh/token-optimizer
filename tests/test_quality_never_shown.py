"""#377: reasons the bar shows "Quality --" forever, or a hook outlives its host.

Run: python3 -m pytest tests/test_quality_never_shown.py -v
"""
from __future__ import annotations

import errno
import hashlib
import importlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
sys.path.insert(0, str(SCRIPTS))
hook_runtime = importlib.import_module("hook_runtime")

SID = "11111111-2222-4333-8444-555555555555"
OTHER = "99999999-2222-4333-8444-555555555555"
STAMP = "TOKEN_OPTIMIZER_HOOK_STARTED_WALL"


def _no_links(code):
    def link(*_a, **_k):
        raise OSError(code, "no hard links here")
    return link


@pytest.mark.parametrize("code", [errno.EPERM, errno.ENOTSUP, errno.ENOSYS, errno.EINVAL])
def test_lease_works_where_the_filesystem_has_no_hard_links(tmp_path, monkeypatch, code):
    monkeypatch.setattr(hook_runtime.os, "link", _no_links(code))
    path = tmp_path / "a.qlease"
    first = hook_runtime.LeaseLock(path, acquire_timeout=0.0)
    assert first.acquire() is True
    assert json.loads(path.read_text())["nonce"] == first.nonce
    assert hook_runtime.LeaseLock(path, acquire_timeout=0.0).acquire() is False, "not exclusive"
    first.release()
    again = hook_runtime.LeaseLock(path, acquire_timeout=0.0)
    assert again.acquire() is True, "a released lease must be free again"
    again.release()
    assert list(tmp_path.iterdir()) == []


def test_lease_without_hard_links_never_removes_a_successor(tmp_path, monkeypatch):
    monkeypatch.setattr(hook_runtime.os, "link", _no_links(errno.EPERM))
    path = tmp_path / "a.qlease"
    lease = hook_runtime.LeaseLock(path)
    assert lease.acquire() is True
    path.write_text(json.dumps({"nonce": "someone-else"}))
    lease.release()
    assert path.exists()


def _dead_lease(path, ended_ago, text=None):
    now = time.time()
    end = now - ended_ago
    path.write_text(text if text is not None else json.dumps(
        {"pid": 1, "nonce": "dead", "released": 0, "created_wall": end - 10,
         "reuse_wall": end - 10, "expires_wall": end}))
    os.utime(path, (end, end))


@pytest.mark.parametrize("text", [None, '{"nonce"'], ids=["lease", "torn"])
@pytest.mark.parametrize("ago", [-5, 61, 7200])
def test_a_lease_without_hard_links_is_never_moved(tmp_path, monkeypatch, text, ago):
    """Nothing pins a name without hard links, so moving or removing even a dead
    lease could let a second holder in. Only the daily sweep clears it."""
    def moved(*_a, **_k):
        raise AssertionError("a lease was moved")
    monkeypatch.setattr(hook_runtime.os, "link", _no_links(errno.EPERM))
    monkeypatch.setattr(hook_runtime.os, "rename", moved)
    path = tmp_path / "a.qlease"
    _dead_lease(path, ago, text)
    before = path.read_bytes()
    assert hook_runtime.LeaseLock(path, acquire_timeout=0.0).acquire() is False
    assert path.read_bytes() == before
    assert [p.name for p in tmp_path.iterdir()] == ["a.qlease"]


def test_the_sweep_frees_a_dead_lease_where_there_are_no_hard_links(tmp_path, monkeypatch):
    monkeypatch.setattr(hook_runtime.os, "link", _no_links(errno.EPERM))
    path = tmp_path / "a.qlease"
    for ago, gone in ((3500, 0), (3700, 1)):
        _dead_lease(path, ago)
        assert hook_runtime._sweep_stale_leases(tmp_path) == gone
    assert hook_runtime.LeaseLock(path, acquire_timeout=0.0).acquire() is True


def test_a_real_storage_error_still_denies_the_lease(tmp_path, monkeypatch):
    monkeypatch.setattr(hook_runtime.os, "link", _no_links(errno.ENOSPC))
    lease = hook_runtime.LeaseLock(tmp_path / "a.qlease")
    assert lease.acquire() is False and lease.storage_error
    assert list(tmp_path.iterdir()) == []


def _runner(name):
    spec = importlib.util.spec_from_file_location("_377_" + name, REPO / "hooks" / (name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def measure_home(tmp_path, monkeypatch):
    (tmp_path / "cfg").mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(tmp_path / "snap"))
    saved = sys.modules.pop("measure", None)
    yield tmp_path
    sys.modules.pop("measure", None)
    if saved is not None:
        sys.modules["measure"] = saved


def _host_timeout(event):
    hooks = json.loads((REPO / "hooks" / "hooks.json").read_text(encoding="utf-8"))["hooks"]
    return hooks[event][0]["hooks"][0]["timeout"]


@pytest.mark.parametrize("name,event", [("sessionstart_runner", "SessionStart"),
                                        ("userpromptsubmit_runner", "UserPromptSubmit")])
@pytest.mark.parametrize("spent", [0.0, 12.0, 17.0])
def test_runner_deadline_counts_the_time_before_it(measure_home, monkeypatch, name, event, spent):
    """The 12 s compile wait runs first; 12 + 18 was past the host's 20."""
    runner = _runner(name)
    monkeypatch.setenv(STAMP, repr(time.time() - spent))
    deadline = runner._install_runner_deadline()
    try:
        left = deadline.remaining()
        assert left > 0.5
        assert spent + left <= _host_timeout(event) - 1.0
    finally:
        runner._clear_runner_deadline()


@pytest.mark.parametrize("raw", ["", "junk", "nan", "inf", "-1", "future"])
def test_a_bad_start_stamp_leaves_the_full_budget(monkeypatch, raw):
    monkeypatch.setenv(STAMP, repr(time.time() + 900) if raw == "future" else raw)
    assert hook_runtime.budget_after_start(18.0) == 18.0


def test_a_late_start_still_leaves_a_small_budget(monkeypatch):
    monkeypatch.setenv(STAMP, repr(time.time() - 30))
    assert hook_runtime.budget_after_start(18.0) == 1.0


def test_dispatcher_stamps_its_own_start_over_an_inherited_one(tmp_path):
    root = tmp_path / "root"
    (root / "hooks").mkdir(parents=True)
    scripts = root / "skills" / "token-optimizer" / "scripts"
    scripts.mkdir(parents=True)
    for f in ("run.py", "module_runner.py"):
        shutil.copy2(REPO / "hooks" / f, root / "hooks" / f)
    for f in ("plugin_env.py", "runtime_env.py", "hook_runtime.py"):
        shutil.copy2(SCRIPTS / f, scripts / f)
    (scripts / "probe.py").write_text("import os\nprint(os.environ.get(%r))\n" % STAMP)
    before = time.time()
    env = {**os.environ, "CLAUDE_PLUGIN_ROOT": str(root), "HOME": str(tmp_path), "USERPROFILE": str(tmp_path),
           "CLAUDE_CONFIG_DIR": str(tmp_path), "TOKEN_OPTIMIZER_RUNTIME": "claude",
           "TOKEN_OPTIMIZER_NO_PROC_SCAN": "1", STAMP: "5.0"}
    p = subprocess.run([sys.executable, str(root / "hooks" / "run.py"), "skills/token-optimizer/scripts/probe.py"],
                       env=env, input="", capture_output=True, text=True, timeout=60)
    assert p.stdout.strip(), p.stderr[-800:]
    assert before - 1 <= float(p.stdout.strip()) <= time.time() + 1


@pytest.mark.skipif(shutil.which("node") is None, reason="node not available")
@pytest.mark.parametrize("sep", ["/", "\\"])
def test_bar_finds_the_score_stored_under_the_transcript_name(tmp_path, sep):
    """Hooks key the cache by transcript file name; the bar only tried session_id."""
    d = tmp_path / ".claude" / "token-optimizer"
    d.mkdir(parents=True)
    (d / f"quality-cache-{OTHER}.json").write_text(json.dumps(
        {"score": 72.0, "grade": "B", "resource_health": 72.0, "session_file": f"p-{OTHER}.jsonl",
         "transcript_hash": _hash("C:/x/%s.jsonl" % OTHER)}))
    out = _bar(tmp_path, sep.join(["C:", "x", OTHER + ".jsonl"]))
    assert "Quality --" not in out and "72" in out


def _hash(path):
    return hashlib.sha256(path.encode()).hexdigest()[:32]


@pytest.mark.skipif(shutil.which("node") is None, reason="node not available")
@pytest.mark.parametrize("extra", [{}, {"transcript_hash": _hash("/other/%s.jsonl" % OTHER)},
                                   {"transcript_hash": None}], ids=["old cache", "other project", "null"])
def test_bar_shows_no_score_of_a_transcript_that_only_shares_the_name(tmp_path, extra):
    d = tmp_path / ".claude" / "token-optimizer"
    d.mkdir(parents=True)
    (d / f"quality-cache-{OTHER}.json").write_text(json.dumps(
        {"score": 72.0, "grade": "B", "resource_health": 72.0, "session_file": f"{OTHER}.jsonl", **extra}))
    out = _bar(tmp_path, f"/x/{OTHER}.jsonl")
    assert "Quality --" in out and "72" not in out


def test_the_score_names_its_transcript_the_way_the_bar_does(measure_home):
    import measure
    import quality_silence
    assert quality_silence.transcript_hash(Path("/x/a b.jsonl")) == _hash("/x/a b.jsonl")
    assert quality_silence.transcript_hash("C:\\x\\a.jsonl") == _hash("C:/x/a.jsonl")
    log = measure_home / f"{OTHER}.jsonl"
    log.write_text("".join(json.dumps(
        {"type": role, "timestamp": "2026-01-01T00:00:0%d.000Z" % i, "sessionId": OTHER,
         "message": {"role": role, "content": "hello", "model": "m",
                     "usage": {"input_tokens": 10, "output_tokens": 5}}}) + "\n"
        for i, role in enumerate(["user", "assistant", "user", "assistant"])))
    measure.quality_cache(session_jsonl=str(log), force=True, quiet=True)
    written = [json.loads(p.read_text()) for p in Path(measure.QUALITY_CACHE_DIR).glob(f"quality-cache-*{OTHER}*.json")]
    assert [d["transcript_hash"] for d in written] == [_hash(log.as_posix())]  # the bar writes "\\" as "/" too


@pytest.mark.skipif(shutil.which("node") is None, reason="node not available")
def test_bar_prefers_its_own_session_and_ignores_unsafe_names(tmp_path):
    d = tmp_path / ".claude" / "token-optimizer"
    d.mkdir(parents=True)
    (d / f"quality-cache-{SID}.json").write_text(json.dumps({"score": 61.0, "grade": "C", "session_file": SID}))
    os.utime(d / f"quality-cache-{SID}.json", (1, 1))
    (d / f"quality-cache-{OTHER}.json").write_text(json.dumps({"score": 72.0, "grade": "B", "session_file": OTHER}))
    out = _bar(tmp_path, f"/x/{OTHER}.jsonl")
    assert "61" in out and "72" not in out
    (d / f"quality-cache-{SID}.json").unlink()
    assert "Quality --" in _bar(tmp_path, "/x/..%2f..jsonl")


def _bar(home, transcript):
    env = {**os.environ, "HOME": str(home), "USERPROFILE": str(home)}
    for k in ("CLAUDE_PLUGIN_DATA", "CLAUDE_CONFIG_DIR"):
        env.pop(k, None)
    payload = {"session_id": SID, "model": {"display_name": "M"}, "transcript_path": transcript,
               "workspace": {"current_dir": str(home)}, "cost": {"total_duration_ms": 1000}}
    p = subprocess.run(["node", str(SCRIPTS / "statusline.js")], input=json.dumps(payload), env=env,
                       capture_output=True, text=True, encoding="utf-8", timeout=60)
    return re.sub(r"\x1b\[[0-9;]*m", "", p.stdout)


class _Facade:
    def __init__(self, home):
        self.QUALITY_CACHE_DIR = home / "token-optimizer"
        self.SETTINGS_PATH = home / "settings.json"
    _is_foreign_runtime = staticmethod(lambda: False)
    detect_runtime = staticmethod(lambda: "claude")


@pytest.fixture()
def silence(tmp_path, monkeypatch):
    mod = importlib.import_module("quality_silence")
    monkeypatch.setattr(mod, "_hook_python_reason", lambda launcher: None)
    return mod, _Facade(tmp_path)


def _row(silence):
    mod, facade = silence
    [(status, name, detail)] = mod.rows(facade)
    assert name == "Quality score"
    return status, detail


def test_doctor_says_when_no_score_was_ever_written(silence):
    status, detail = _row(silence)
    assert status == "WARN" and "no score has ever been written" in detail
    silence[1].QUALITY_CACHE_DIR.mkdir(exist_ok=True)
    (silence[1].QUALITY_CACHE_DIR / "quality-cache-abc.json").write_text("{}")
    assert _row(silence) == ("OK", "last written within the hour")


@pytest.mark.parametrize("settings,said", [
    ({"disableAllHooks": True}, "disableAllHooks is on"),
    ({"enabledPlugins": {"token-optimizer@m": False}}, "switched off")])
def test_doctor_names_a_settings_reason(silence, settings, said):
    silence[1].SETTINGS_PATH.write_text(json.dumps(settings))
    status, detail = _row(silence)
    assert status == "WARN" and said in detail


@pytest.mark.parametrize("settings", ["{", "[]", '{"enabledPlugins": {"token-optimizer@m": true, "x@m": false}}'])
def test_doctor_invents_no_reason(silence, settings):
    silence[1].SETTINGS_PATH.write_text(settings)
    assert "because" not in _row(silence)[1]


def test_doctor_names_a_folder_it_cannot_write(silence):
    silence[1].QUALITY_CACHE_DIR.write_text("a file in the way")
    status, detail = _row(silence)
    assert status == "WARN" and "cannot be written" in detail


def test_doctor_survives_a_score_deleted_while_it_looks(silence):
    folder = silence[1].QUALITY_CACHE_DIR
    folder.mkdir()
    (folder / "quality-cache-gone.json").symlink_to(folder / "nowhere")
    (folder / "quality-cache-abc.json").write_text("{}")
    assert _row(silence) == ("OK", "last written within the hour")


def test_doctor_does_not_write_through_a_link(silence, tmp_path):
    (tmp_path / "elsewhere").mkdir()
    silence[1].QUALITY_CACHE_DIR.symlink_to(tmp_path / "elsewhere")
    status, detail = _row(silence)
    assert status == "WARN" and "is a link" in detail


def test_doctor_does_not_make_the_folder(silence):
    _row(silence)
    assert not silence[1].QUALITY_CACHE_DIR.exists()


def test_doctor_leaves_no_probe_when_closing_it_fails(silence, monkeypatch):
    mod, facade = silence
    facade.QUALITY_CACHE_DIR.mkdir()
    real = os.close

    def close(fd):
        real(fd)
        raise OSError(errno.EIO, "disk trouble")
    monkeypatch.setattr(mod.os, "close", close)
    assert "cannot be written" in mod._folder_reason(facade.QUALITY_CACHE_DIR)
    assert list(facade.QUALITY_CACHE_DIR.iterdir()) == []


def test_doctor_shows_home_as_a_tilde(silence, tmp_path, monkeypatch):
    mod, facade = silence
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    launcher = tmp_path / "python-launcher.sh"
    launcher.write_text(f"echo py=3.8 '{tmp_path}/bin/python3'\n")
    facade.SETTINGS_PATH.write_text(json.dumps({"disableAllHooks": True, "enabledPlugins": {"token-optimizer@m": False}}))
    facade.QUALITY_CACHE_DIR.write_text("in the way")
    said = _row(silence)[1]
    facade.SETTINGS_PATH.unlink()
    facade.QUALITY_CACHE_DIR.unlink()
    said += _row(silence)[1]
    if os.name != "nt":
        said += importlib.reload(mod)._hook_python_reason(launcher)
    assert "~" in said and str(tmp_path) not in said


@pytest.mark.skipif(os.name == "nt" or shutil.which("bash") is None, reason="needs a POSIX bash")
@pytest.mark.parametrize("body,said", [
    ("echo py=3.8 /opt/old/python3", "Python 3.8"), ("exit 0", "no working Python 3"),
    ("echo py=3.12 /x/python3", None), ("echo py=3.10 /x/python3", None)])
def test_doctor_names_the_python_the_hooks_start(tmp_path, body, said):
    mod = importlib.import_module("quality_silence")
    launcher = tmp_path / "python-launcher.sh"
    launcher.write_text("#!/bin/bash\n" + body + "\n")
    reason = mod._hook_python_reason(launcher)
    assert (said in reason) if said else reason is None


def test_doctor_row_stays_out_of_the_way_elsewhere_and_on_errors(silence, monkeypatch):
    mod, facade = silence
    monkeypatch.setattr(facade, "detect_runtime", lambda: "codex", raising=False)
    assert mod.rows(facade) == []
    assert mod.rows(object()) == []
