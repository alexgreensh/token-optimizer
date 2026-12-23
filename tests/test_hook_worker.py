"""The warm hook worker against the ordinary path, which is the oracle.

A probe stands in for the PostToolUse runner in a copy of the plugin and is
fired through the literal shipped manifest command, so sh, the client, the
launcher, run.py and module_runner are all the real ones. The probe records in
a side file whether it ran in a worker child: a test that means to test the
worker fails if the hook quietly took the ordinary path.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
pytestmark = [
    pytest.mark.skipif(sys.platform not in ("darwin", "linux"), reason="the worker is macOS and Linux only"),
    pytest.mark.skipif(not os.access("/usr/bin/perl", os.X_OK), reason="the client needs /usr/bin/perl"),
]
PROBE = r'''
import hashlib, json, os, subprocess, sys, time
LEAK = globals().get("LEAK", 0) + 1
raw = sys.stdin.buffer.read()
try: order = json.loads(raw[:4000].split(b"\n")[0])
except ValueError: order = {}
worker = hasattr(sys, "_token_optimizer_adopted_parent")
with open(os.environ["PROBE_LOG"], "a") as f:
    f.write(json.dumps({"id": order.get("id"), "worker": worker, "pid": os.getpid()}) + "\n")
mask = os.umask(0); os.umask(mask)
if order.get("regex"):
    import re
    ready = (str, order["regex"], int(re.I)) in re._cache
    print(json.dumps([ready, bool(re.search(order["regex"], "CAF\u00c9 12", re.I)), re.compile(order["regex"], re.I).flags])); sys.exit(0)
if order.get("child"):
    subprocess.Popen(["sleep", str(order["child"])], stdin=subprocess.DEVNULL)
if order.get("sleep"):
    time.sleep(order["sleep"])
    open(os.environ["PROBE_LOG"] + ".finished", "a").write("x")
if order.get("hard_exit"):
    print("said", flush=True); os._exit(0)
sys.stderr.write("err\u00e9\n")
env = {k: v for k, v in os.environ.items() if k not in ("_", "SHLVL", "OLDPWD", "TOKEN_OPTIMIZER_HOOK_STARTED_WALL", "TOKEN_OPTIMIZER_HOOK_WORKER")}
print(json.dumps({"id": order.get("id"), "len": len(raw), "sha": hashlib.sha256(raw).hexdigest(), "env": env, "cwd": os.getcwd(),
  "ppid": os.getppid(), "umask": mask, "argv": sys.argv, "nice": os.getpriority(os.PRIO_PROCESS, 0), "leak": LEAK,
  "path": sys.path, "flags": str(sys.flags), "enc": [sys.stdin.encoding, sys.stdin.errors, sys.stdout.errors, sys.stderr.errors],
  "leader": os.getsid(0) == os.getpid(), "tz": time.tzname, "main": sys.modules["__main__"].__name__, "version": "VERSION-1", "python": sys.executable,
  "bytecode": sys.dont_write_bytecode, "prefix": sys.pycache_prefix, "started": abs(time.time() - float(os.environ["TOKEN_OPTIMIZER_HOOK_STARTED_WALL"])) < 30}))
'''


def _wait(check, seconds=90.0, what="condition"):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        found = check()
        if found:
            return found
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


def _alive(pid):
    out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(out) and not out.startswith("Z")


class Rig:
    """One temp home, one copy of the plugin, at most one worker."""

    def __init__(self, base: Path):
        self.home = base / "home"
        self.project = base / "project"
        self.root = base / "plugin"
        self.log = base / "probe.log"
        self.home.mkdir(parents=True)
        self.project.mkdir()
        config = self.home / ".claude" / "token-optimizer"
        config.mkdir(parents=True)
        (config / "config.json").write_text('{"v5_welcome_shown": true, "enterprise_consent_shown": true}')
        ignore = shutil.ignore_patterns("__pycache__", "*.pyc")
        shutil.copytree(REPO / "hooks", self.root / "hooks", ignore=ignore)
        shutil.copytree(REPO / "skills/token-optimizer/scripts", self.root / "skills/token-optimizer/scripts", ignore=ignore)
        shutil.copytree(REPO / ".claude-plugin", self.root / ".claude-plugin")
        (self.root / "hooks/posttooluse_runner.py").write_text(PROBE)
        # The short route for tool results goes straight to the probe too.
        (self.root / "skills/token-optimizer/scripts/hook_posttool_fast.py").write_text(
            "import sys\n\n\ndef main(hooks_dir):\n    sys.path.insert(0, hooks_dir)\n    import posttooluse_runner\n")
        self.edit("hooks/hook_worker.py", "CHECK_S = 15.0", "CHECK_S = 0.3")
        self.dir = self.home / ".cache/token-optimizer/hook-worker"
        manifest = json.loads((REPO / "hooks/hooks.json").read_text())["hooks"]["PostToolUse"]
        self.command = next(h["command"] for g in manifest for h in g["hooks"] if "posttooluse_runner" in h["command"])
        self.env = {
            "PATH": os.environ["PATH"], "HOME": str(self.home), "TMPDIR": str(base), "PROBE_LOG": str(self.log),
            "CLAUDE_PLUGIN_ROOT": str(self.root), "CLAUDE_CONFIG_DIR": str(self.home / ".claude"), "TOKEN_OPTIMIZER_HOOK_WORKER": "1",
        }

    def edit(self, rel, old, new):
        path = self.root / rel
        text = path.read_text()
        assert text.count(old) == 1, (rel, old, text.count(old))
        path.write_text(text.replace(old, new))

    def start(self, data=b"{}", env=None, **extra):
        proc = subprocess.Popen(["/bin/sh", "-c", self.command], cwd=self.project, env={**self.env, **(env or {})},
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **extra)
        if data is not None:
            threading.Thread(target=self._feed, args=(proc, data), daemon=True).start()
        return proc

    @staticmethod
    def _feed(proc, data):
        try:
            proc.stdin.write(data)
            proc.stdin.close()
        except (BrokenPipeError, ValueError):
            pass

    def fire(self, data=b"{}", env=None, timeout=40, **extra):
        proc = subprocess.run(["/bin/sh", "-c", self.command], cwd=extra.pop("cwd", self.project), env={**self.env, **(env or {})},
                              input=data, capture_output=True, timeout=timeout, **extra)
        return proc.returncode, proc.stdout, proc.stderr

    def runs(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def sockets(self):
        if not self.dir.is_dir():
            return []
        return [p for p in self.dir.iterdir() if re.fullmatch(r"w[0-9a-f]{8}", p.name)]

    def workers(self):
        pids = []
        for lock in self.dir.glob("*.lock") if self.dir.is_dir() else ():
            text = lock.read_text().strip()
            if text and _alive(int(text)) and str(self.dir) in subprocess.run(
                    ["ps", "-ww", "-o", "command=", "-p", text], capture_output=True, text=True).stdout:
                pids.append(int(text))
        return pids

    def warm(self, env=None):
        self.fire(env=env)
        _wait(self.sockets, what="a worker socket")
        if self.log.exists():
            self.log.unlink()
        return self.workers()[0]

    def stop(self):
        for pid in self.workers():
            os.kill(pid, signal.SIGTERM)
            _wait(lambda: not _alive(pid), what="the worker to stop")


@pytest.fixture
def rig(tmp_path):
    made = Rig(tmp_path)
    yield made
    made.stop()


def _both(rig, data=b"{}", env=None, **extra):
    """(direct, worker) results of the same firing, proven to be what they say."""
    direct = rig.fire(data, {**(env or {}), "TOKEN_OPTIMIZER_HOOK_WORKER": "0"}, **extra)
    worker = rig.fire(data, env, **extra)
    assert [r["worker"] for r in rig.runs()[-2:]] == [False, True]
    return direct, worker


# --- identical effects ----------------------------------------------------- #

def test_a_hook_sees_exactly_what_the_ordinary_path_shows_it(rig):
    rig.warm()
    extra = {"FOO": "a=b\nc", "EMPTY": "", "TZ": "Asia/Tokyo", "CLAUDE_CODE_SESSION_ID": "s-2", "ODD": "caf\u00e9"}
    direct, worker = _both(rig, b'{"id": 1}\nrest', extra, umask=0o027)
    assert direct[0] == worker[0] == 0 and direct[2] == worker[2]
    a, b = json.loads(direct[1]), json.loads(worker[1])
    assert a.pop("ppid") == b.pop("ppid") == os.getpid()
    assert a == b
    assert a["umask"] == 0o027 and a["env"]["FOO"] == "a=b\nc" and a["leader"] and a["started"]


@pytest.mark.parametrize("size", [0, 1, 65536, 65537, 9 * 1024 * 1024])
def test_input_arrives_whole_at_every_size(rig, size):
    rig.warm()
    data = bytes(range(256)) * (size // 256 + 1)
    data = data[:size]
    direct, worker = _both(rig, data)
    assert json.loads(worker[1])["len"] == size
    assert json.loads(worker[1])["sha"] == json.loads(direct[1])["sha"] == hashlib.sha256(data).hexdigest()


def test_input_that_arrives_in_pieces_is_not_cut(rig):
    rig.warm()
    proc = rig.start(None)
    for piece in (b'{"id": 7', b'}\n', b"tail"):
        time.sleep(0.3)
        proc.stdin.write(piece)
        proc.stdin.flush()
    proc.stdin.close()
    proc.stdin = None
    out, _ = proc.communicate(timeout=20)
    assert json.loads(out)["len"] == 14 and rig.runs() == [{**rig.runs()[0], "id": 7, "worker": True}]


def test_no_state_leaks_from_one_firing_to_the_next(rig):
    rig.warm()
    seen = [json.loads(rig.fire(env={"N": str(i)})[1]) for i in range(8)]
    assert [s["leak"] for s in seen] == [1] * 8 and [s["env"]["N"] for s in seen] == [str(i) for i in range(8)]
    runs = rig.runs()
    assert all(r["worker"] for r in runs) and len({r["pid"] for r in runs}) == 8


def test_a_pattern_one_firing_compiled_is_ready_for_later_ones(rig):
    rig.warm()
    order = json.dumps({"regex": "caf\u00e9 (\\d+)$"}).encode()
    first = json.loads(rig.fire(order)[1])
    direct = json.loads(rig.fire(order, env={"TOKEN_OPTIMIZER_HOOK_WORKER": "0"})[1])
    assert first == direct and first[:2] == [False, True]
    # The children that were already waiting do not have it yet.
    later = _wait(lambda: [f for f in [json.loads(rig.fire(order)[1])] if f[0]], what="a child that has the pattern")[0]
    assert later[1:] == direct[1:]


def test_parallel_hooks_each_run_once_with_their_own_input(rig):
    rig.warm()
    with ThreadPoolExecutor(24) as pool:
        out = list(pool.map(lambda i: json.loads(rig.fire(b'{"id": %d}' % i)[1])["id"], range(72)))
    assert out == list(range(72))
    assert sorted(r["id"] for r in rig.runs()) == list(range(72))
    assert any(r["worker"] for r in rig.runs())


def test_a_hook_that_exits_hard_while_a_background_job_holds_its_output(rig):
    rig.warm()
    for env in ({"TOKEN_OPTIMIZER_HOOK_WORKER": "0"}, {}):
        started = time.monotonic()
        proc = rig.start(b'{"hard_exit": 1, "child": 6}', env)
        assert proc.wait(timeout=5) == 0, "the host would wait for the background job"
        assert proc.stdout.readline() == b"said\n" and time.monotonic() - started < 5
    assert [r["worker"] for r in rig.runs()] == [False, True]


# --- never twice, never lost ----------------------------------------------- #

def test_a_killed_worker_costs_one_ordinary_run(rig):
    pid = rig.warm()
    os.kill(pid, signal.SIGKILL)
    _wait(lambda: not _alive(pid), what="the worker to die")
    code, out, _ = rig.fire(b'{"id": 5}')
    assert code == 0 and json.loads(out)["id"] == 5
    assert [r["id"] for r in rig.runs()] == [5]


def _fake_worker(rig, behave):
    """Take the real worker's place on its socket."""
    rig.warm()
    name = rig.sockets()[0]
    rig.stop()
    server = socket.socket(socket.AF_UNIX)
    here = os.getcwd()
    os.chdir(rig.dir)
    try:
        server.bind(name.name)
    finally:
        os.chdir(here)
    server.listen(8)

    def loop():
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            behave(conn)

    threading.Thread(target=loop, daemon=True).start()
    return server


def _read_request(conn):
    head = conn.recv(4, socket.MSG_WAITALL)
    return conn.recv(struct.unpack("!I", head)[0], socket.MSG_WAITALL)


HELD = []


@pytest.mark.parametrize("name", ["hangs_up", "silent", "refuses", "garbage", "ran_nothing"])
def test_every_failure_before_the_hook_starts_runs_it_the_ordinary_way_once(rig, name):
    def behave(conn):
        if name == "hangs_up":
            conn.close()
        elif name == "silent":
            HELD.append(conn)
        else:
            _read_request(conn)
            conn.sendall({"refuses": b"N", "garbage": b"?"}.get(name, b"R"))
            if name == "garbage":  # a client that trusted it would hand over the hook here
                conn.settimeout(10)
                conn.recv(1)
            if name == "ran_nothing":
                _, fds, _, _ = socket.recv_fds(conn, 1, 3)
                for fd in fds:
                    os.close(fd)
                conn.sendall(b"X")
            conn.close()

    server = _fake_worker(rig, behave)
    try:
        code, out, _ = rig.fire(b'{"id": 9}\nall of it')
    finally:
        server.close()
    assert code == 0 and json.loads(out)["len"] == 19
    assert [(r["id"], r["worker"]) for r in rig.runs()] == [(9, False)]


def test_a_worker_that_dies_right_after_offering_never_makes_the_hook_run_twice(rig):
    """The one place a firing can be lost: the commit is in flight as the child
    dies. Nothing can tell that from a hook killed in its first instant, so it
    is not replayed. Closing before the commit lands is seen, and is replayed."""
    def behave(conn):
        _read_request(conn)
        conn.sendall(b"R")
        conn.close()

    server = _fake_worker(rig, behave)
    try:
        codes = [rig.fire(b'{"id": %d}' % i)[0] for i in range(6)]
    finally:
        server.close()
    ids = [r["id"] for r in rig.runs()]
    assert codes == [0] * 6 and len(ids) == len(set(ids))


def test_a_child_killed_after_commit_is_not_replayed(rig):
    rig.warm()
    proc = rig.start(b'{"id": 3, "sleep": 30}')
    run = _wait(rig.runs, what="the hook to start")[0]
    assert run["worker"]
    os.kill(run["pid"], signal.SIGKILL)
    assert proc.wait(timeout=10) == 0
    time.sleep(0.5)
    assert len(rig.runs()) == 1


# --- cancellation ---------------------------------------------------------- #

# By name: Windows skips this test, but has to load it, and has no SIGKILL.
@pytest.mark.parametrize("sig", ["SIGTERM", "SIGKILL"], ids=["term", "kill"])
def test_stopping_the_hook_stops_its_work_and_its_children(rig, sig):
    sig = getattr(signal, sig)
    rig.warm()
    proc = rig.start(b'{"sleep": 30, "child": 47}')
    pid = _wait(rig.runs, what="the hook to start")[0]["pid"]
    assert rig.runs()[0]["worker"]
    kids = _wait(lambda: subprocess.run(["pgrep", "-g", str(pid), "sleep"], capture_output=True, text=True).stdout.split(), what="its child")
    os.kill(proc.pid, sig)
    assert proc.wait(timeout=10) == (0 if sig == signal.SIGTERM else -sig)
    _wait(lambda: not _alive(pid) and not any(_alive(k) for k in kids), 10, "the hook and its child to stop")
    assert not Path(str(rig.log) + ".finished").exists()


# --- freshness ------------------------------------------------------------- #

@pytest.mark.parametrize("age", ["newer", "older", "same"])
def test_an_edited_file_takes_effect_when_it_would_on_the_ordinary_path(rig, age):
    rig.warm()
    assert json.loads(rig.fire()[1])["version"] == "VERSION-1"
    path = rig.root / "hooks/posttooluse_runner.py"
    stat = path.stat()
    path.write_text(path.read_text().replace("VERSION-1", "VERSION-2"))  # same size
    shift = {"newer": 5, "older": -5, "same": 0}[age] * 10**9
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + shift))
    said = json.loads(rig.fire()[1])["version"]
    direct = json.loads(rig.fire(env={"TOKEN_OPTIMIZER_HOOK_WORKER": "0"})[1])["version"]
    # Python itself trusts a .pyc by size and mtime, so "same" may stay old there.
    assert said == direct and (said == "VERSION-2" or age == "same")
    assert [r["worker"] for r in rig.runs()] == [True, True, False]


@pytest.mark.parametrize("extra", [{"PYTHONWARNINGS": "error"}, {"__CFBundleIdentifier": "com.example.other"}], ids=["python", "app"])
def test_a_setting_only_a_new_process_can_take_on_is_never_served_by_the_wrong_worker(rig, extra):
    """How Python starts, and which macOS app's privacy permissions apply."""
    rig.warm()
    direct = json.loads(rig.fire(env={**extra, "TOKEN_OPTIMIZER_HOOK_WORKER": "0"})[1])
    first = json.loads(rig.fire(env=extra)[1])
    assert first["flags"] == direct["flags"] and rig.runs()[-1]["worker"] is False
    _wait(lambda: len(rig.sockets()) == 2, what="a second worker for the second setting")
    second = json.loads(rig.fire(env=extra)[1])
    assert second["flags"] == direct["flags"] and second["env"] == direct["env"] and rig.runs()[-1]["worker"] is True


@pytest.mark.parametrize("kind", ["version_manager", "other_python"])
def test_the_users_choice_of_python_is_respected(rig, kind):
    """The launcher takes the first trusted Python on PATH. A version manager
    puts a stand-in there that picks a version per project (#145)."""
    rig.warm()
    folder, used = rig.home / ".local/share/mise/shims", rig.home / "used"
    folder.mkdir(parents=True)
    for place in (folder, folder.parent, folder.parent.parent):
        place.chmod(0o755)
    if kind == "version_manager":
        (folder / "python3").write_text(f'#!/bin/sh\necho x >> "{used}"\nexec "{sys.executable}" "$@"\n')
        (folder / "python3").chmod(0o755)
    else:
        subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(rig.home / "venv")], check=True)
        folder = rig.home / "venv/bin"
    env = {"PATH": f"{folder}:{rig.env['PATH']}"}
    direct = json.loads(rig.fire(env={**env, "TOKEN_OPTIMIZER_HOOK_WORKER": "0"})[1])
    used.unlink(missing_ok=True)
    first = json.loads(rig.fire(env=env)[1])
    assert rig.runs()[-1]["worker"] is False and first["python"] == direct["python"]
    if kind == "version_manager":
        assert used.exists()
    _wait(lambda: len(rig.sockets()) == 2, what="a worker started by the chosen Python")
    second = json.loads(rig.fire(env=env)[1])
    assert rig.runs()[-1]["worker"] is True and second["python"] == direct["python"]
    # Another project may get another version, but only from a stand-in.
    other = rig.home / "other"
    other.mkdir()
    rig.fire(env=env, cwd=other)
    assert rig.runs()[-1]["worker"] is (kind == "other_python")
    # A relative PATH entry means something else in every folder.
    (rig.project / "python3").symlink_to(sys.executable)
    rig.fire(env={"PATH": f".:{rig.env['PATH']}"})
    assert rig.runs()[-1]["worker"] is False


def test_a_starting_worker_never_compiles_beside_a_running_compile(rig, tmp_path):
    """A cold machine compiles measure.py once. Whoever holds the lock does it."""
    env = {"PYTHONPYCACHEPREFIX": str(tmp_path / "pyc")}
    scripts = (rig.root / "skills/token-optimizer/scripts").resolve()
    cache = tmp_path / "pyc" / scripts.relative_to("/")
    cache.mkdir(parents=True)
    lock = cache / ".token-optimizer-compile.lock"
    lock.write_text("1 0\n")
    rig.fire(env=env)
    _wait(rig.workers, what="the worker process")
    time.sleep(3)
    assert lock.exists() and not list(cache.glob("measure.*.pyc")) and not rig.sockets()
    lock.unlink()
    _wait(rig.sockets, what="the worker, once it may compile")
    assert list(cache.glob("measure.*.pyc")) and not lock.exists()


# --- who may be served, and by whom ---------------------------------------- #

@pytest.mark.parametrize("harm", ["open_to_group", "symlink"])
def test_a_folder_others_could_control_is_never_used(rig, harm):
    rig.warm()
    if harm == "open_to_group":
        rig.dir.chmod(0o770)
    else:
        real = rig.dir.with_name("elsewhere")
        rig.dir.rename(real)
        rig.dir.symlink_to(real)
    rig.fire()
    assert rig.runs()[-1]["worker"] is False
    if harm == "open_to_group":
        rig.dir.chmod(0o700)
    else:
        rig.dir.unlink()
        real.rename(rig.dir)
    rig.fire()
    assert rig.runs()[-1]["worker"] is True


@pytest.mark.parametrize("how", ["variable", "file", "PERL5OPT"])
def test_the_off_switch(rig, how):
    rig.warm()
    env = {"variable": {"TOKEN_OPTIMIZER_HOOK_WORKER": "0"}, "PERL5OPT": {"PERL5OPT": "-w"}}.get(how, {})
    if how == "file":
        (rig.dir / "off").touch()
    rig.fire(env=env)
    assert rig.runs()[-1]["worker"] is False


# --- the worker's own life -------------------------------------------------- #

def test_only_one_worker_survives_a_stampede(rig):
    with ThreadPoolExecutor(12) as pool:
        list(pool.map(lambda _: rig.fire(), range(12)))
    _wait(rig.sockets, what="a worker socket")
    time.sleep(1.0)
    mine = subprocess.run(["pgrep", "-f", f"hook_worker.py {rig.dir}"], capture_output=True, text=True).stdout.split()
    parents = {subprocess.run(["ps", "-o", "ppid=", "-p", p], capture_output=True, text=True).stdout.strip() for p in mine}
    roots = [p for p in mine if p in parents]
    assert len(rig.sockets()) == 1 and len(roots) == 1 and len(rig.workers()) == 1
    # Past the client's limit of one attempt per 20 s, the lock alone decides.
    socket_file, owner = rig.sockets()[0], rig.workers()[0]
    before = socket_file.stat().st_ino
    again = [sys.executable, str(rig.root / "hooks/run.py"), "hooks/hook_worker.py", str(rig.dir), socket_file.name]
    for late in [subprocess.Popen(again, env=rig.env, cwd=rig.project, stdin=subprocess.DEVNULL) for _ in range(3)]:
        late.wait(60)

    def family():
        listed = subprocess.run(["ps", "-axww", "-o", "pid=,ppid=,command="], capture_output=True, text=True).stdout
        rows = [r.split(None, 2) for r in listed.splitlines() if f"hook_worker.py {rig.dir}" in r]
        return {int(p) for p, parent, _ in rows if int(p) != owner and int(parent) != owner}

    _wait(lambda: not family(), 30, "the late workers to give up")
    assert socket_file.stat().st_ino == before and rig.workers() == [owner]


def test_a_stopped_worker_leaves_nothing_running_and_the_next_hook_starts_another(rig):
    pid = rig.warm()

    def idle():
        # Not every child: a cold plugin's background compile may still be running.
        rows = subprocess.run(["ps", "-ww", "-axo", "pid=,ppid=,command="], capture_output=True, text=True).stdout
        found = [r.split(None, 2) for r in rows.splitlines()]
        return [r[0] for r in found if len(r) == 3 and r[1] == str(pid) and str(rig.dir) in r[2]]

    _wait(lambda: len(idle()) == 3, what="exactly three idle children")
    kids = idle()
    started = time.monotonic()
    os.kill(pid, signal.SIGTERM)
    _wait(lambda: not _alive(pid) and not any(_alive(k) for k in kids), 5, "worker and idle children to exit")
    assert time.monotonic() - started < 3 and not rig.sockets()
    assert rig.warm() != pid
    rig.fire()
    assert rig.runs()[-1]["worker"] is True


def test_the_worker_leaves_when_its_folder_is_gone(rig):
    pid = rig.warm()
    rig.dir.rename(rig.home / "moved")
    _wait(lambda: not _alive(pid), 10, "the orphaned worker to leave")


def test_a_worker_that_cannot_start_is_not_tried_again_at_once(rig):
    (rig.root / "hooks/hook_worker.py").write_text("raise RuntimeError('broken')\n")
    rig.fire()
    stamp = _wait(lambda: list(rig.dir.glob("*.try")), what="the attempt stamp")[0]
    first = stamp.stat().st_mtime_ns
    for _ in range(3):
        assert rig.fire()[0] == 0
    assert stamp.stat().st_mtime_ns == first and len(rig.runs()) == 4
