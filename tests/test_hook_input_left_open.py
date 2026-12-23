"""A host that never closes the hook's input must not crash the hook."""
import subprocess
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "skills" / "token-optimizer" / "scripts"
READ = ("import sys; sys.path.insert(0, sys.argv[1]); import hook_io; "
        "print(repr(hook_io._read_stdin_windows(timeout=0.2)))")


def _start():
    return subprocess.Popen([sys.executable, "-B", "-c", READ, str(SCRIPTS)], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def test_the_windows_reader_ends_cleanly_while_the_host_keeps_the_input_open():
    child = _start()
    try:
        child.stdin.write(b'{"a": 1}')
        child.stdin.flush()
        code = child.wait(30)  # the input stays open until the hook is gone
        assert (code, child.stdout.read().strip(), child.stderr.read()) == (0, b"''", b"")
    finally:
        child.kill()
        child.communicate()


def test_the_windows_reader_returns_the_whole_input_once_it_is_closed():
    sent = b'{"a": "' + b"x" * 200_000 + b'"}'
    out, err = _start().communicate(sent, timeout=30)
    assert (out.strip(), err) == (repr(sent.decode()).encode(), b"")
