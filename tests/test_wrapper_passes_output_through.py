"""A command the wrapper passes through has to show its output on Windows too.

With "no window" Windows hands a child no stream that the call does not name, so a start that
means to share its output printed nothing there: git diff, --json, --porcelain, watch modes.
"""
import ast
import io
import os
from pathlib import Path
import subprocess
import sys

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
STARTS = {"run", "Popen", "call", "check_call"}
MAC_LINUX_ONLY = {"open", "xdg-open"}


def unnamed_streams(source):
    """Lines that start a process with creation flags and leave its output unnamed."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call) or ast.unparse(node.func).split(".")[-1] not in STARTS:
            continue
        names = {word.arg for word in node.keywords}
        command = node.args[0] if node.args else None
        first = command.elts[0] if isinstance(command, ast.List) and command.elts else None
        if (None in names or "creationflags" not in names or "capture_output" in names
                or {"stdout", "stderr"} <= names or getattr(first, "value", None) in MAC_LINUX_ONLY):
            continue
        found.append(node.lineno)
    return found


def test_the_check_itself_sees_the_fault():
    assert unnamed_streams("subprocess.run(args, creationflags=1)") == [1]
    assert unnamed_streams("subprocess.run(args, stdout=1, stderr=2, creationflags=1)") == []


def test_no_start_leaves_its_output_unnamed():
    found = [f"{path.relative_to(REPO)}:{line}" for base in ("skills", "hooks")
             for path in sorted((REPO / base).rglob("*.py"))
             for line in unnamed_streams(path.read_text(encoding="utf-8"))]
    assert found == []


@pytest.mark.parametrize("code, status", [(0, 0), (3, 3)])
def test_a_passed_through_command_keeps_output_errors_and_status(tmp_path, code, status):
    command = [sys.executable, "-c",
               f"import sys; print('shown'); print('told', file=sys.stderr); sys.exit({code})"]
    done = subprocess.run(
        [sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv.pop(1)); import bash_compress;"
         " bash_compress._run_original(sys.argv[1:])", str(SCRIPTS), *command],
        capture_output=True, text=True, timeout=120, cwd=tmp_path, env=dict(os.environ))
    assert (done.stdout.strip(), done.stderr.strip(), done.returncode) == ("shown", "told", status)


def test_a_replaced_stream_still_gets_the_output(monkeypatch):
    """A stream without a file number is captured and printed, not dropped."""
    monkeypatch.syspath_prepend(str(SCRIPTS))
    import bash_compress
    out, err = io.StringIO(), io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    with pytest.raises(SystemExit) as stopped:
        bash_compress._run_original([sys.executable, "-c",
                                     "import sys; print('shown'); print('told', file=sys.stderr); sys.exit(3)"])
    assert (out.getvalue().strip(), err.getvalue().strip(), stopped.value.code) == ("shown", "told", 3)


def test_a_passed_through_command_still_reads_the_callers_input(tmp_path):
    done = subprocess.run(
        [sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv.pop(1)); import bash_compress;"
         " bash_compress._run_original(sys.argv[1:])", str(SCRIPTS),
         sys.executable, "-c", "print(input().upper())"],
        input="typed\n", capture_output=True, text=True, timeout=120, cwd=tmp_path, env=dict(os.environ))
    assert (done.stdout.strip(), done.returncode) == ("TYPED", 0)
