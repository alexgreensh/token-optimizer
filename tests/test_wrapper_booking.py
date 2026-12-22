"""The command wrapper hands over the output first and books the saving after."""
import os
import runpy
import sqlite3
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"
SESSION = "0123456789abcdef01234567"
pytestmark = pytest.mark.skipif(os.name == "nt", reason="hosts with the wrapper are POSIX only")

# On a busy machine the archive lookup may run out of time and the output then
# stays whole, with nothing to book. That limit is not the subject here.
PATIENT = """
import os, runpy, sys, time
sys.path.insert(0, sys.argv[1])
import bash_compress, visibility_rule
visibility_rule.LOOKUP_WALL_S = visibility_rule.LOOKUP_CPU_S = 30
"""

# The real wrapper, with a writer that cannot finish until the test allows it.
GATED = PATIENT + """
gate, done = sys.argv[2:4]; detach = sys.argv[4] == "detach"
def write(*_):
    end = time.time() + 30
    while not os.path.exists(gate) and time.time() < end: time.sleep(0.02)
    open(done, "w").write("%d %d" % (os.getpgrp(), os.path.exists(gate)))
bash_compress._book_saving = write
sys.argv[:] = ["bash_compress.py", *sys.argv[5:]]
bash_compress.main(detach=detach)
"""


@pytest.fixture
def box(tmp_path):
    many = tmp_path / "many"
    many.mkdir()
    for i in range(300):
        (many / f"some_file_number_{i:03d}.txt").write_text("x")
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("CLAUDE_CODE_", "TOKEN_OPTIMIZER_", "CLAUDE_PLUGIN"))}
    env.update(HOME=str(tmp_path / "home"), CLAUDE_SESSION_ID=SESSION,
               TOKEN_OPTIMIZER_RUNTIME="cursor", PYTHONDONTWRITEBYTECODE="1",
               TOKEN_OPTIMIZER_SNAPSHOT_DIR=str(tmp_path / "data"))
    (tmp_path / "home").mkdir()
    return tmp_path, many, env


def _until(check, seconds):
    end = time.time() + seconds
    while time.time() < end:
        got = check()
        if got:
            return got
        time.sleep(0.05)
    return check()


def _gated(box, mode, **extra):
    tmp, many, env = box
    gate, done = tmp / "gate", tmp / "done"
    argv = [sys.executable, "-c", GATED, str(SCRIPTS), str(gate), str(done), mode, "ls", "-la", str(many)]
    return subprocess.Popen(argv, env={**env, **extra}, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT), gate, done


def test_output_is_complete_and_the_wrapper_gone_before_the_row_is_written(box):
    proc, gate, done = _gated(box, "detach")
    # communicate() ends only when no process holds the pipe any more.
    out, _ = proc.communicate(timeout=25)
    assert proc.returncode == 0
    assert b"some_file_number_" in out and b"expand" in out
    assert not done.exists()
    gate.write_text("")
    assert _until(lambda: done.exists() and done.read_text(), 25)
    group, opened = done.read_text().split()
    assert opened == "1" and int(group) != os.getpgrp()


def test_a_cloud_machine_books_before_the_wrapper_ends(box):
    proc, gate, done = _gated(box, "detach", CLAUDE_CODE_REMOTE="true", CLAUDE_CODE_REMOTE_SESSION_ID="cse_1")
    assert proc.stdout.readline()
    time.sleep(0.5)
    assert proc.poll() is None, "the wrapper left before its row was written"
    gate.write_text("")
    proc.communicate(timeout=40)
    assert done.read_text().endswith(" 1")


def test_the_host_entry_asks_for_booking_after_the_output(monkeypatch):
    calls = []
    monkeypatch.setitem(sys.modules, "bash_compress", types.SimpleNamespace(main=lambda **kw: calls.append(kw)))
    monkeypatch.setattr(sys, "argv", ["adapter", "grok", SESSION, "ls"])
    monkeypatch.setenv("TOKEN_OPTIMIZER_RUNTIME", "x")
    monkeypatch.setenv("CLAUDE_SESSION_ID", "x")
    runpy.run_path(str(SCRIPTS / "adapter_bash_compress.py"), run_name="__main__")
    assert calls == [{"detach": True}]


def _rows(data):
    try:
        with sqlite3.connect(f"file:{data / 'trends.db'}?mode=ro", uri=True) as db:
            return db.execute("SELECT session_id, session_uuid, feature, command_pattern, original_tokens, "
                              "compressed_tokens, quality_preserved, verified, detail, model, tier, origin "
                              "FROM compression_events").fetchall()
    except sqlite3.Error:
        return []


def test_the_host_entry_books_the_same_row_once(box):
    tmp, many, env = box
    inline = {**env, "TOKEN_OPTIMIZER_SNAPSHOT_DIR": str(tmp / "inline")}
    code = PATIENT + "del sys.argv[1]; bash_compress.main()"
    entry = PATIENT + "sys.argv[:2] = []; runpy.run_path(sys.argv[0], run_name='__main__')"
    argv = ["ls", "-la", str(many)]
    before = subprocess.Popen([sys.executable, "-c", code, str(SCRIPTS), *argv], env=inline,
                              stdout=subprocess.PIPE)
    after = subprocess.Popen([sys.executable, "-c", entry, str(SCRIPTS), str(SCRIPTS / "adapter_bash_compress.py"),
                              "cursor", SESSION, *argv], env=env, stdout=subprocess.PIPE)
    assert before.communicate(timeout=60)[0] == after.communicate(timeout=60)[0]
    want = _rows(tmp / "inline")
    assert len(want) == 1 and want[0][4] > want[0][5] > 0
    assert _until(lambda: _rows(tmp / "data"), 60) == want


@pytest.mark.parametrize("host", ["antigravity", "copilot", "cursor", "grok"])
def test_every_host_with_the_wrapper_gets_the_booking_file(host):
    text = (SCRIPTS / f"{host}_install.py").read_text(encoding="utf-8")
    assert '"adapter_bash_compress.py"' in text and '"wrapper_booking.py"' in text
