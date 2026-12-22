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
    """Each piece is taken in under 100 ms, so only a limit on the whole ends it."""
    held = []

    def behave(conn):
        started = time.monotonic()
        while conn.recv(4096):
            time.sleep(0.05)
        held.append(time.monotonic() - started)

    server = _fake_worker(rig, behave)
    try:
        code, _, _ = rig.fire(b'{"id": 2}', env=_padded(900_000), timeout=40)
        _wait(lambda: held, 30, "the client to hang up")
    finally:
        server.close()
    assert code == 0 and [r["worker"] for r in rig.runs()] == [False]
    assert held[0] < 5  # 900 KB in 4 KB pieces would take 11 s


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
