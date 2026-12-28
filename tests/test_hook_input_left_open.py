"""On Windows a hook gets its message, whether or not the host closes the pipe."""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "skills" / "token-optimizer" / "scripts"
# Elsewhere the same question is put to the pipe with select and FIONREAD.
START = """
import sys, time
sys.path.insert(0, sys.argv[1])
import hook_io

def posix_peek():
    import array, fcntl, select, termios
    fd = sys.stdin.fileno()
    def peek():
        if not select.select([fd], [], [], 0)[0]:
            return 0
        waiting = array.array("i", [0])
        fcntl.ioctl(fd, termios.FIONREAD, waiting)
        if not waiting[0]:
            raise BrokenPipeError
        return waiting[0]
    return fd, peek

if sys.platform != "win32":
    hook_io._windows_pipe_peek = posix_peek
"""
READ = START + "text = hook_io._read_stdin_windows(**eval(sys.argv[2]))\nsys.stdout.buffer.write(text.encode())"


def _start(code=READ, **limits):
    return subprocess.Popen([sys.executable, "-B", "-c", code, str(SCRIPTS), repr(limits)],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def _left_open(*parts, code=READ, pause=0.0, **limits):
    """(exit code, output, errors) of a hook that is gone before its input is closed."""
    child = _start(code, **limits)
    try:
        for part in parts:
            child.stdin.write(part)
            child.stdin.flush()
            time.sleep(pause)
        return child.wait(30), child.stdout.read(), child.stderr.read()
    finally:
        child.kill()
        child.communicate()


def test_the_message_arrives_while_the_host_keeps_the_pipe_open():
    assert _left_open(b'{"a": 1}') == (0, b'{"a": 1}', b"")


def test_a_complete_message_does_not_wait_for_the_host_to_close():
    # A wait of 25 s would run into the 30 s limit of the machine, not of the test.
    code = START + ("began = time.perf_counter()\nhook_io._read_stdin_windows(timeout=25, total_cap=25)\n"
                    "print(time.perf_counter() - began < 10)")
    assert _left_open(b'{"a": {"b": 1}}\n', code=code)[1].strip() == b"True"


def test_a_message_that_comes_in_pieces_is_not_cut_at_an_inner_brace():
    parts = b'{"a": {"b": 1}', b', "c": "' + "é".encode()[:1], "é".encode()[1:] + b'"}'
    assert _left_open(*parts, pause=0.1, timeout=5)[1] == b"".join(parts)


@pytest.mark.parametrize("sent", [b'{"a": 1', b'{"a": "' + "é".encode()[:1], b""])
def test_a_message_that_stays_incomplete_is_no_input(sent):
    code, out, err = _left_open(sent, timeout=0.2)
    assert (code, err) == (0, b"")
    with pytest.raises(ValueError):
        json.loads(out.decode())


def test_the_whole_message_arrives_when_the_host_closes_the_pipe():
    sent = b'{"a": "' + b"x" * 200_000 + b'"}'
    assert _start().communicate(sent, timeout=30) == (sent, b"")


def test_no_more_than_the_limit_is_read():
    out, _ = _start(max_bytes=70_000).communicate(b"x" * 200_000, timeout=30)
    assert len(out) == 70_000


def test_a_message_that_is_there_survives_a_clock_step_over_the_limit():
    # The trial waits 10 ms. A busy machine or a coarse clock can use that up at once.
    code = START + ("steps = iter(range(1000))\ntime.perf_counter = lambda: next(steps) * 0.0156\n"
                    "time.sleep(0.3)\nprint(hook_io._read_stdin_windows(total_cap=0.010))")
    assert _left_open(b'{"a": 1}', code=code)[1].strip() == b'{"a": 1}'


def test_a_file_as_input_is_read_too(tmp_path):
    (tmp_path / "in.json").write_bytes(b'{"a": 1}')
    code = ("import sys; sys.path.insert(0, sys.argv[1]); import hook_io; "
            "print(hook_io._read_stdin_windows())")
    with (tmp_path / "in.json").open("rb") as source:
        done = subprocess.run([sys.executable, "-B", "-c", code, str(SCRIPTS)], stdin=source, capture_output=True,
                              timeout=30)
    assert (done.stdout.strip(), done.stderr) == (b'{"a": 1}', b"")


@pytest.mark.skipif(os.name != "nt", reason="Only a waiting read on Windows blocks a program that inherits stdin")
def test_a_program_the_hook_starts_is_not_held_by_the_open_pipe():
    code = START + ("import subprocess\nhook_io._read_stdin_windows()\n"
                    "subprocess.run([sys.executable, '-c', 'pass'], timeout=15, check=True)\nprint('done')")
    assert _left_open(b'{"a": 1}', code=code)[1].strip() == b"done"


def test_the_reader_thread_never_waits_inside_the_buffer(monkeypatch):
    # A thread that waits there holds its lock, and Python then aborts at exit. Looked
    # at from outside: a real abort opens a crash window on the developer's Mac.
    monkeypatch.syspath_prepend(str(SCRIPTS))
    import hook_io
    used = []

    class Reader:
        def __init__(self, name):
            self.name, self.left = name, [b'{"a": 1}']

        def read(self, size=-1):
            used.append(self.name)
            return self.left.pop() if self.left else b""

        read1 = read

    stdin = Reader("text")
    stdin.buffer = Reader("buffer")
    stdin.buffer.raw = Reader("raw")
    monkeypatch.setattr(sys, "stdin", stdin)
    assert hook_io._read_stdin_thread(5, 1000, False, 5, time.perf_counter) == '{"a": 1}'
    assert set(used) == {"raw"}
