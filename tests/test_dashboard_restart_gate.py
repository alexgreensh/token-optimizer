"""Two plugin versions must not fight over one dashboard, and a live one is never killed.

Seen live on 2026-12-22: a session opened before an update kept its 5.13.87
hooks. At every compaction it wrote its script over 5.13.88 and restarted the
job, and the next new session did the same the other way round.

The dashboards here are real processes on a spare port. Only the service
manager is replaced, by a small fake that behaves like launchd.
"""
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "skills" / "token-optimizer" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import measure  # noqa: E402

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="lsof and SIGTERM")

SERVER = '''
import json, sys, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
port, version, delay = int(sys.argv[1]), sys.argv[2], float(sys.argv[3])
class H(BaseHTTPRequestHandler):
    def do_GET(self):
        time.sleep(delay)
        body = (%r if self.path == "/__to_ping" else
                json.dumps({"server": "token-optimizer-daemon", "version": version})).encode()
        self.send_response(200); self.end_headers()
        try: self.wfile.write(body)
        except OSError: pass
    def log_message(self, *a): pass
ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
'''


class Launchd:
    """KeepAlive job: comes back by itself after a signal, once per stop."""

    def __init__(self, folder, port):
        self.script, self.port, self.proc, self.runs, self.kills = folder / "dashboard-server.py", port, None, 0, 0
        self.script.write_text(SERVER % measure.DAEMON_IDENTITY_MAGIC)
        self.version, self.delay = measure.TOKEN_OPTIMIZER_VERSION, 0

    def start(self, wait=True):
        self.proc = subprocess.Popen([sys.executable, str(self.script), str(self.port), self.version, str(self.delay)],
                                     env={**os.environ, "HOME": str(self.script.parent), "CLAUDE_CONFIG_DIR": str(self.script.parent)})
        self.runs += 1
        deadline = time.time() + 60
        while wait and time.time() < deadline:
            try:
                socket.create_connection(("127.0.0.1", self.port), 1).close()
                return
            except OSError:
                time.sleep(0.05)

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def stop(self):
        if self.alive():
            self.proc.kill()
        if self.proc:
            self.proc.wait()

    def run(self, cmd, *args, **kwargs):
        if cmd[0] != "launchctl":
            return self.real_run(cmd, *args, **kwargs)
        if cmd[1] == "kickstart":
            if "-k" in cmd and self.alive():
                self.kills += 1
                self.stop()
            if not self.alive():
                self.start()
        return subprocess.CompletedProcess(cmd, 0, "", "")


@pytest.fixture
def job(monkeypatch, tmp_path):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setattr(measure, "_HOME_REDIRECTED", False)
    monkeypatch.setattr(measure, "_SNAPSHOT_DIR_OVERRIDE", None)
    monkeypatch.setattr(measure, "_scheduler_install_refused", lambda: False)
    monkeypatch.setattr(measure, "DAEMON_PORT", port)
    monkeypatch.setattr(measure, "SNAPSHOT_DIR", data)
    monkeypatch.setattr(measure, "RUNTIME_DIR", tmp_path / "runtime")
    monkeypatch.setattr(measure, "DAEMON_LOG_DIR", data / "logs")
    reclaim = measure._reclaim_posix_daemon_port
    monkeypatch.setattr(measure, "_reclaim_posix_daemon_port", lambda port=port, **k: reclaim(port=port, **k))
    fake = Launchd(tmp_path, port)
    fake.data = data
    fake.real_run = subprocess.run
    monkeypatch.setattr(measure.subprocess, "run", fake.run)
    yield fake
    fake.stop()


def _own_script(job, version, owner="/nowhere"):
    owner = owner if Path(owner).exists() else str(Path(measure.__file__).resolve())
    (job.data / "dashboard-server.py").write_text(
        f'TOKEN_OPTIMIZER_DAEMON_VERSION = "{version}"\nMEASURE_PY_FALLBACK = {owner!r}\n')


def _log(job):
    path = job.data / "logs" / "dashboard-restarts.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_an_older_session_leaves_a_newer_dashboard_alone(job, monkeypatch):
    job.version = "99.0.0"
    _own_script(job, "99.0.0")
    job.start()
    first = job.proc.pid
    assert measure._restart_dashboard_daemon("Darwin") == "noop-newer"
    assert job.alive() and job.proc.pid == first and job.runs == 1


def test_an_older_session_does_not_write_over_a_newer_script(job):
    from _measure import dashboard_restart
    script = job.data / "dashboard-server.py"
    _own_script(job, "99.0.0")
    assert not dashboard_restart.refresh_due(measure, {script})
    _own_script(job, "0.0.1")
    assert dashboard_restart.refresh_due(measure, {script})
    _own_script(job, measure.TOKEN_OPTIMIZER_VERSION)
    assert not dashboard_restart.refresh_due(measure, {script})


def test_a_slow_dashboard_is_not_killed(job):
    job.delay = 8
    job.start()
    first = job.proc.pid
    assert measure._restart_dashboard_daemon("Darwin") == "noop-busy"
    assert job.alive() and job.proc.pid == first and job.runs == 1
    assert _log(job) == []


def test_a_dead_dashboard_comes_back_and_the_reason_is_logged(job):
    assert measure._restart_dashboard_daemon("Darwin") == "restarted"
    assert job.alive() and job.runs == 1 and job.kills == 0
    entry = _log(job)[-1]
    assert (entry["action"], entry["reason"]) == ("start", "not running")
    assert "_restart_dashboard_daemon" in entry["caller"] and entry["ts"] and entry["pid"]


def test_an_update_replaces_an_old_dashboard_once(job):
    job.version = "0.0.1"
    _own_script(job, measure.TOKEN_OPTIMIZER_VERSION)
    job.start()
    old, job.version = job.proc, measure.TOKEN_OPTIMIZER_VERSION
    assert measure._restart_dashboard_daemon("Darwin") == "restarted"
    assert old.wait(10) is not None and job.alive()
    assert job.runs == 2, "one update is one restart"
    assert any(e["reason"].startswith("update 0.0.1 to") for e in _log(job))


def test_an_update_left_for_a_busy_moment_is_finished_later(job, monkeypatch):
    from _measure import dashboard_restart
    job.version, job.delay = "0.0.1", 8
    _own_script(job, measure.TOKEN_OPTIMIZER_VERSION)
    job.start()
    assert measure._restart_dashboard_daemon("Darwin") == "noop-busy"
    job.stop()
    job.delay = 0
    job.start()
    job.version = measure.TOKEN_OPTIMIZER_VERSION
    assert dashboard_restart.settle(measure, "Darwin") == "restarted"
    assert measure._daemon_served_version() == measure.TOKEN_OPTIMIZER_VERSION
    assert dashboard_restart.settle(measure, "Darwin") == "noop-healthy"


def _cut_off(job):
    """The new script is on disk, the old process still serves."""
    job.version = "0.0.1"
    _own_script(job, measure.TOKEN_OPTIMIZER_VERSION)
    job.start()
    job.version = measure.TOKEN_OPTIMIZER_VERSION


def test_an_update_that_was_cut_off_is_finished_later(job, monkeypatch):
    from _measure import dashboard_restart

    class Stopped(BaseException):
        pass

    def stopped(*args, **kwargs):
        raise Stopped

    _cut_off(job)
    assert not dashboard_restart.refresh_due(measure, {job.data / "dashboard-server.py"}), "the script looks finished"
    with monkeypatch.context() as patch, pytest.raises(Stopped):  # the next session is cut off too
        patch.setattr(measure, "_reclaim_posix_daemon_port", stopped)
        dashboard_restart.settle(measure, "Darwin")
    assert dashboard_restart.settle(measure, "Darwin") == "restarted"
    assert measure._daemon_served_version() == measure.TOKEN_OPTIMIZER_VERSION
    runs = job.runs
    assert dashboard_restart.settle(measure, "Darwin") == "noop-healthy" and job.runs == runs


def test_an_older_open_session_does_not_stop_the_update_from_finishing(job, monkeypatch):
    from _measure import dashboard_restart
    _cut_off(job)
    with monkeypatch.context() as patch:
        patch.setattr(measure, "TOKEN_OPTIMIZER_VERSION", "0.0.1")
        assert dashboard_restart.settle(measure, "Darwin") == "noop-healthy"
        patch.setattr(measure, "TOKEN_OPTIMIZER_VERSION", "0.0.2")
        assert dashboard_restart.settle(measure, "Darwin") == "noop-healthy"
    assert job.runs == 1
    assert dashboard_restart.settle(measure, "Darwin") == "restarted"


def test_a_return_to_an_older_version_is_finished_too(job):
    from _measure import dashboard_restart
    _cut_off(job)
    job.stop()
    job.version = "99.0.0"
    job.start()
    job.version = measure.TOKEN_OPTIMIZER_VERSION
    assert dashboard_restart.settle(measure, "Darwin") == "restarted"
    assert measure._daemon_served_version() == measure.TOKEN_OPTIMIZER_VERSION


@pytest.mark.parametrize("why", ["script not replaced", "one of two not replaced", "another session is on it", "turned off"])
def test_a_working_dashboard_is_left_alone_when_a_restart_cannot_help(job, monkeypatch, why):
    from _measure import dashboard_restart
    _cut_off(job)
    first = job.proc.pid
    if why == "script not replaced":
        _own_script(job, "0.0.1")
    elif why == "one of two not replaced":
        other = measure.RUNTIME_DIR / "_backups" / "token-optimizer" / "dashboard-server.py"
        other.parent.mkdir(parents=True)
        other.write_text('TOKEN_OPTIMIZER_DAEMON_VERSION = "0.0.1"\n')
    elif why == "another session is on it":
        lock = job.data / ".setup-daemon.lock"
        lock.mkdir()
        (lock / "pid").write_text(str(os.getpid()))
    else:
        monkeypatch.setattr(measure, "_daemon_resurrection_blocked", lambda: "tombstoned")
    assert dashboard_restart.settle(measure, "Darwin") == "noop-healthy"
    assert job.alive() and job.proc.pid == first and job.runs == 1


def test_an_update_that_never_lands_stops_trying(job):
    from _measure import dashboard_restart
    _cut_off(job)
    job.version = "0.0.1"  # whatever we do, the old one comes back
    for _ in range(dashboard_restart.MAX_TRIES):  # an install is not a failed try
        dashboard_restart.record(measure, "replace", "install")
    for _ in range(dashboard_restart.MAX_TRIES):
        assert dashboard_restart.settle(measure, "Darwin") == "restart-stale"
    runs = job.runs
    assert dashboard_restart.settle(measure, "Darwin") == "noop-throttled"
    assert measure._restart_dashboard_daemon("Darwin") == "noop-throttled", "the same limit for every caller"
    assert job.alive() and job.runs == runs


@pytest.mark.parametrize("runtime", ["claude", "codex"])
def test_the_real_update_is_finished_by_the_next_session(job, monkeypatch, runtime):
    """run_ensure_health itself: cut off after the script, then a second session."""
    from test_cloud_parity import _record_ensure_health

    class Stopped(BaseException):
        pass

    def stopped(*args, **kwargs):
        raise Stopped

    ensure = measure._ensure_dashboard_daemon
    monkeypatch.setattr(measure, "is_claude_code_cloud", lambda: False)
    _record_ensure_health(monkeypatch)
    monkeypatch.setattr(measure, "_ensure_dashboard_daemon", ensure)
    monkeypatch.setattr(measure, "_daemon_service_installed", lambda system: True)
    monkeypatch.setattr(measure, "_normalized_platform", lambda: "Darwin")
    monkeypatch.setattr(measure, "detect_runtime", lambda: runtime)
    _cut_off(job)
    _own_script(job, "0.0.1")
    with monkeypatch.context() as patch, pytest.raises(Stopped):
        patch.setattr(measure, "_reclaim_posix_daemon_port", stopped)
        measure.run_ensure_health()
    script = (job.data / "dashboard-server.py").read_text()
    assert f'TOKEN_OPTIMIZER_DAEMON_VERSION = "{measure.TOKEN_OPTIMIZER_VERSION}"' in script
    assert measure._daemon_served_version() == "0.0.1"
    measure.run_ensure_health()
    assert measure._daemon_served_version() == measure.TOKEN_OPTIMIZER_VERSION
    runs = job.runs
    measure.run_ensure_health()
    assert job.runs == runs


def test_codex_does_not_wait_for_a_dashboard_that_is_not_running(job, monkeypatch):
    from _measure import dashboard_restart
    _cut_off(job)
    monkeypatch.setattr(measure, "detect_runtime", lambda: "codex")
    paths = [job.data / "dashboard-server.py"]
    _own_script(job, measure.TOKEN_OPTIMIZER_VERSION)
    assert dashboard_restart.refresh_due(measure, paths)
    job.stop()
    monkeypatch.setattr(measure, "_daemon_served_version", lambda *a, **k: pytest.fail("waited for it"))
    assert not dashboard_restart.refresh_due(measure, paths)


def test_only_the_repair_child_may_call_a_dashboard_hung(job, monkeypatch):
    from _measure import dashboard_restart
    monkeypatch.setattr(dashboard_restart, "inspect", lambda m, timeout=3: ("busy", None))
    monkeypatch.setattr(measure.time, "sleep", lambda s: None)
    state = job.data / dashboard_restart.STATE_NAME
    state.write_text(json.dumps({"first": time.time() - 3600, "checks": 5}))
    monkeypatch.setattr(sys, "argv", ["measure.py", "ensure-health"])
    assert dashboard_restart.decide(measure, None) == ("leave", "noop-busy")
    monkeypatch.setattr(sys, "argv", ["measure.py", "daemon-revive"])
    assert dashboard_restart.decide(measure, None)[0] == "replace"
    state.unlink()
    assert dashboard_restart.decide(measure, None) == ("leave", "noop-busy")


def test_two_versions_never_swap_back_and_forth():
    from _measure.dashboard_restart import version_key
    names = ["", "junk", "0.0.0", "5.13.9", "5.13.87", "5.13.88", "5.14.0-rc1", "5.14.0", "5.14"]
    for a in names:
        for b in names:
            assert not (version_key(a) > version_key(b) and version_key(b) > version_key(a))
    assert version_key("5.13.9") < version_key("5.13.87") < version_key("5.14.0-rc1") < version_key("5.14.0")


def test_a_removed_newer_install_gives_way(job, tmp_path):
    from _measure import dashboard_restart
    root = tmp_path / "99.0.0"
    owner = root / "skills" / "token-optimizer" / "scripts" / "measure.py"
    owner.parent.mkdir(parents=True)
    owner.write_text("")
    _own_script(job, "99.0.0", str(owner))
    assert dashboard_restart.outranked(measure)
    (root / ".orphaned_at").write_text("1")
    assert not dashboard_restart.outranked(measure)


def test_sessions_of_older_releases_find_their_line_in_the_new_script(monkeypatch):
    """5.13.87 and 5.13.88 rewrite the script when their own line is missing."""
    monkeypatch.setattr(measure, "TOKEN_OPTIMIZER_VERSION", "5.13.89")
    script = measure._generate_daemon_script()
    for old in ("5.13.86", "5.13.87", "5.13.88"):
        assert f'TOKEN_OPTIMIZER_DAEMON_VERSION = "{old}"' in script
    compile(script, "dashboard-server.py", "exec")
    from _measure.dashboard_restart import _VERSION_LINE
    assert _VERSION_LINE.findall(script) == ["5.13.89"]


def test_the_restart_log_stays_small(job):
    from _measure import dashboard_restart
    for _ in range(900):
        dashboard_restart.record(measure, "start", "not running")
    path = job.data / "logs" / dashboard_restart.LOG_NAME
    assert path.stat().st_size <= dashboard_restart.LOG_MAX_BYTES + 2000
    assert _log(job)[-1]["reason"] == "not running"
