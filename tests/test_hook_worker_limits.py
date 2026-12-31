"""What a hook pays when its worker is in trouble, and how many workers there can be."""
from __future__ import annotations

import json
import os
import signal
import socket
import time

import pytest

from test_hook_worker import HELD, _fake_worker, _wait, pytestmark, rig  # noqa: F401

# As much as fits: macOS allows 1 MB for arguments and environment together.
SIZES = [1_000, 64_000, 900_000]


def _padded(size):
    """An environment of this size. One Linux variable holds at most 128 KB."""
    return {f"PAD_{i}": "x" * min(100_000, size - i * 100_000) for i in range((size + 99_999) // 100_000)}


@pytest.mark.parametrize("size", SIZES)
def test_a_worker_that_never_reads_costs_a_moment_at_every_request_size(rig, size):  # noqa: F811
    server = _fake_worker(rig, HELD.append)
    try:
        code, out, _ = rig.fire(b'{"id": 1}\nall of it', env=_padded(size), timeout=15)
    finally:
        server.close()
    assert code == 0 and json.loads(out)["len"] == 19
    assert [(r["id"], r["worker"]) for r in rig.runs()] == [(1, False)]


def test_a_worker_that_reads_slowly_does_not_stretch_the_limit(rig):  # noqa: F811
    """Two rules end it, and either is enough here: the limit on the whole, and
    the one on a silence. (A socket counts as writable only once a good part of
    its buffer is free, so a slow reader looks silent to select().)"""
    held = []

    def behave(conn):
        started = time.monotonic()
        while conn.recv(4096):
            time.sleep(0.02)
        held.append(time.monotonic() - started)

    server = _fake_worker(rig, behave)
    try:
        code, _, _ = rig.fire(b'{"id": 2}', env=_padded(900_000), timeout=40)
        _wait(lambda: held, 30, "the client to hang up")
    finally:
        server.close()
    assert code == 0 and [r["worker"] for r in rig.runs()] == [False]
    assert held[0] < 3  # 900 KB in 4 KB pieces takes at least 4.4 s


def test_a_clock_that_stands_still_does_not_hold_the_hook(rig):  # noqa: F811
    rig.edit("hooks/hook_client.pl", "return $s + $us / 1e6;", "return 1000;")
    server = _fake_worker(rig, HELD.append)
    try:
        code, _, _ = rig.fire(b'{"id": 6}', env=_padded(900_000), timeout=15)
    finally:
        server.close()
    assert code == 0 and [(r["id"], r["worker"]) for r in rig.runs()] == [(6, False)]


def test_a_large_request_still_goes_to_a_healthy_worker(rig):  # noqa: F811
    rig.warm()
    out = json.loads(rig.fire(b'{"id": 3}', env=_padded(300_000))[1])
    assert rig.runs()[-1]["worker"] is True and len(out["env"]["PAD_2"]) == 100_000


def test_a_full_queue_does_not_hold_the_hook(rig):  # noqa: F811
    """On Linux a blocking connect waits for a place in the queue."""
    server = _fake_worker(rig, HELD.append)
    server.close()
    name = rig.sockets()[0]
    name.unlink()
    here, waiting = os.getcwd(), []
    os.chdir(rig.dir)
    server = socket.socket(socket.AF_UNIX)
    try:
        server.bind(name.name)
        server.listen(0)
        for _ in range(8):
            one = socket.socket(socket.AF_UNIX)
            one.setblocking(False)
            waiting.append(one)
            try:
                one.connect(name.name)
            except OSError:
                break
        os.chdir(here)
        code, _, _ = rig.fire(b'{"id": 4}', timeout=15)
    finally:
        os.chdir(here)
        for one in [server, *waiting]:
            one.close()
    assert code == 0 and [(r["id"], r["worker"]) for r in rig.runs()] == [(4, False)]


def test_a_stopped_real_worker_does_not_hold_the_hook(rig):  # noqa: F811
    """The whole process group frozen, as when a debugger or a sleeping disk holds it."""
    pid = rig.warm()
    group = os.getpgid(pid)
    assert group != os.getpgid(0)
    os.killpg(group, signal.SIGSTOP)
    try:
        code, _, _ = rig.fire(b'{"id": 5}', env=_padded(64_000), timeout=15)
    finally:
        os.killpg(group, signal.SIGCONT)
    assert code == 0 and [(r["id"], r["worker"]) for r in rig.runs()] == [(5, False)]


# --- one hook waits, not every hook ---------------------------------------- #

def _silent_worker(rig):  # noqa: F811
    asked = []
    return _fake_worker(rig, lambda conn: asked.append(conn)), asked


def test_only_one_of_twenty_hooks_waits_for_a_frozen_worker(rig):  # noqa: F811
    server, asked = _silent_worker(rig)
    try:
        for number in range(20):
            assert rig.fire(json.dumps({"id": number}).encode())[0] == 0
    finally:
        server.close()
    assert len(asked) == 1
    assert [(r["id"], r["worker"]) for r in rig.runs()] == [(n, False) for n in range(20)]


def test_after_the_rest_one_hook_tries_again(rig):  # noqa: F811
    server, asked = _silent_worker(rig)
    try:
        rig.fire()
        mark = next(rig.dir.glob("*.slow"))
        os.utime(mark, (time.time() - 170,) * 2)
        rig.fire()
        assert len(asked) == 1
        os.utime(mark, (time.time() - 190,) * 2)
        for _ in range(3):
            rig.fire()
    finally:
        server.close()
    assert len(asked) == 2


def test_a_worker_that_is_well_is_used_again(rig):  # noqa: F811
    """A busy worker also misses the limit. It must not be left out for minutes."""
    pid = rig.warm()
    group = os.getpgid(pid)
    assert group != os.getpgid(0)
    os.killpg(group, signal.SIGSTOP)
    try:
        rig.fire()
        assert list(rig.dir.glob("*.slow"))
    finally:
        os.killpg(group, signal.SIGCONT)
    _wait(lambda: not list(rig.dir.glob("*.slow")), 10, "the worker to remove the mark")

    def served():
        rig.fire()  # on a busy machine one call can miss the limit again
        return rig.runs()[-1]["worker"]

    _wait(served, 10, "the worker to be used again")
    assert rig.runs()[0]["worker"] is False and rig.workers() == [pid]


def test_a_retry_that_works_ends_the_rest(rig):  # noqa: F811
    rig.warm()
    mark = rig.dir / (rig.sockets()[0].name + ".slow")
    mark.touch()
    os.utime(mark, (1, 1))
    rig.fire()
    rig.fire()
    assert [r["worker"] for r in rig.runs()] == [True, True] and not mark.exists()


# --- how many workers ------------------------------------------------------ #

def _other_worker(rig, number, used):  # noqa: F811
    """The socket of another project's worker, last used at this time."""
    path = rig.dir / f"wffff000{number}"
    here = os.getcwd()
    os.chdir(rig.dir)
    try:
        with socket.socket(socket.AF_UNIX) as sock:
            sock.bind(path.name)
    finally:
        os.chdir(here)
    os.utime(path, (used, used))
    return path


def test_the_least_recently_used_worker_leaves_when_there_are_too_many(rig):  # noqa: F811
    rig.edit("hooks/hook_worker.py", "IN_USE_S = 60.0", "IN_USE_S = 1.0")
    pid = rig.warm()
    later = time.time() + 5
    for number in range(3):
        _other_worker(rig, number, later)
    time.sleep(2.5)
    assert rig.workers() == [pid]  # four in all is fine
    _other_worker(rig, 3, later)
    _wait(lambda: not rig.workers(), 10, "the worker to make room")
    assert len(rig.sockets()) == 4  # it took only its own socket along


def test_a_worker_in_use_stays_when_there_are_many(rig):  # noqa: F811
    rig.edit("hooks/hook_worker.py", "IN_USE_S = 60.0", "IN_USE_S = 4.0")
    pid = rig.warm()
    sock = rig.sockets()[0]
    for number in range(6):
        _other_worker(rig, number, time.time() + 1)
    before = sock.stat().st_mtime
    for _ in range(4):
        time.sleep(1.1)
        rig.fire()
    assert rig.workers() == [pid] and rig.runs()[-1]["worker"] is True
    assert sock.stat().st_mtime > before


def test_no_worker_starts_while_enough_others_are_in_use(rig):  # noqa: F811
    rig.dir.mkdir(parents=True, mode=0o700)
    for folder in (rig.dir, rig.dir.parent, rig.dir.parent.parent):
        folder.chmod(0o700)
    others = [_other_worker(rig, number, time.time() + 60) for number in range(4)]
    assert rig.fire()[0] == 0
    time.sleep(4)
    assert sorted(rig.sockets()) == sorted(others) and not list(rig.dir.glob("*.lock"))
    # Used long ago: they do not count.
    for path in others:
        os.utime(path, (1, 1))
    for stamp in rig.dir.glob("*.try"):
        stamp.unlink()
    rig.fire()
    _wait(lambda: len(rig.sockets()) == 5, what="a worker of our own")


def test_a_launcher_that_is_gone_is_not_an_error(rig):  # noqa: F811
    """An update replaces the file while the client is already running."""
    client = rig.root / "hooks/hook_client.pl"
    client.write_text(client.read_text().replace("my ($root, $cwd, @hook) = @ARGV;\n",
                      "my ($root, $cwd, @hook) = @ARGV;\nunlink \"$root/hooks/python-launcher.sh\";\n"))
    code, out, err = rig.fire()
    assert not (rig.root / "hooks/python-launcher.sh").exists()
    assert (code, out, err) == (0, b"", b"")
