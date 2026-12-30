"""#401 through the real hooks.json commands, on both launcher routes.

tests/test_read_cache_code_mode.py runs read_cache.py directly. Nearly every user gets the
short route, which answers most calls without that file, so a fix there alone left the bug in:
a script's Read was recorded, and the model's own first Read was then refused as "already in
context". Results are the other half: a script needs the exact bytes the tool returned.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _hook_harness import (  # noqa: E402,F401
    REPO, consented_home, hook_command, hook_route, payload, run_hook, transcript)

pytestmark = [
    pytest.mark.skipif(os.name == "nt", reason="drives the hooks.json command through /bin/sh"),
    pytest.mark.usefixtures("hook_route"),
]

SCRIPT_IDS = ["repl_", "toolu_cc_"]
LISTING = "\n".join(f"./src/module_{i % 40}/file_{i}.py" for i in range(700))
PATHS = [f"src/deeply/nested/workspace/module/file_{i:03d}.ts" for i in range(200)]
RESULTS = {
    "Bash": ({"command": "find . -name '*.py'"}, {"stdout": LISTING, "stderr": ""}),
    "Glob": ({"pattern": "**/*.ts"}, {"durationMs": 1, "numFiles": 200, "filenames": PATHS, "truncated": False}),
    "mcp__db__query": ({"q": "select"}, LISTING),
}


class Host:
    def __init__(self, base: Path):
        self.base, self.home, self.project = base, consented_home(base), base / "proj"
        self.project.mkdir()
        self.transcript, self.calls = transcript(self.project, self.home), 0
        self.source = self.project / "mod.py"
        self.source.write_text("".join(
            f"def func_{i}(a, b):\n    value_{i} = a + b + {i}\n    return value_{i}\n\n" for i in range(60)))

    def fire(self, event, tool, prefix, tool_input, **more):
        self.calls += 1
        body = {**payload(event, tool, self.transcript, self.project), "tool_name": tool, "tool_input": tool_input,
                "tool_use_id": f"{prefix}{self.calls:02d}", **more}
        proc = run_hook(hook_command(event, "read_cache" if event == "PreToolUse" else ""), REPO, body, self.home,
                        self.base / "raises.jsonl", extra_env={"TOKEN_OPTIMIZER_COLD_COMPILE_WAIT_S": "300"})
        assert proc.returncode == 0, proc.stderr[-2000:]
        return json.loads(proc.stdout)["hookSpecificOutput"] if proc.stdout.strip() else {}

    def read(self, prefix):
        """A whole Read as the host runs it. Returns the decision, or None when it was let through."""
        args = {"file_path": str(self.source)}
        decision = self.fire("PreToolUse", "Read", prefix, args).get("permissionDecision")
        if decision != "deny":
            self.calls -= 1  # both hooks of one call carry the same id
            self.fire("PostToolUse", "Read", prefix, args, tool_response={
                "type": "text", "file": {"filePath": str(self.source), "content": self.source.read_text()}})
        return decision

    def archived(self):
        root = self.home / ".claude" / "_backups" / "token-optimizer" / "tool-archive"
        return [p.name for p in root.glob("*/*.json")]


@pytest.fixture
def host(tmp_path):
    return Host(tmp_path)


@pytest.mark.parametrize("script", SCRIPT_IDS)
def test_a_script_read_never_refuses_a_read(host, script):
    assert host.read(script) != "deny"
    assert host.read(script) != "deny"
    assert host.read("toolu_") != "deny", "the model never saw what the script read"
    assert host.read(script) != "deny", "a script needs the text even when the model has it"
    assert host.read("toolu_") == "deny", "control: the model's own repeat is still answered"


def test_a_script_read_does_not_disturb_the_models_read_in_flight(host):
    args = {"file_path": str(host.source)}
    text = {"type": "text", "file": {"filePath": str(host.source), "content": host.source.read_text()}}
    host.fire("PreToolUse", "Read", "toolu_", args)
    started = host.calls
    host.fire("PreToolUse", "Read", "repl_", args)
    host.calls = started - 1  # the model's Read, which began first, now returns
    host.fire("PostToolUse", "Read", "toolu_", args, tool_response=text)
    host.calls = 50
    assert host.read("toolu_") == "deny", "the model's own Read was not recorded"


@pytest.mark.parametrize("tool", sorted(RESULTS))
def test_a_script_gets_the_result_untouched(host, tool):
    args, response = RESULTS[tool]
    for script in SCRIPT_IDS:
        assert host.fire("PostToolUse", tool, script, args, tool_response=response) == {}
    assert host.archived() == [], "the model never had it, so nothing was saved out of its context"
    changed = host.fire("PostToolUse", tool, "toolu_", args, tool_response=response)
    assert {"updatedToolOutput", "updatedMCPToolOutput"} & set(changed), "control: the model's own call is shortened"


@pytest.mark.parametrize("event,more", [
    ("PostToolUse", {"tool_response": {"stdout": "same output here\n", "stderr": "", "interrupted": False, "exit_code": 0}}),
    ("PostToolUseFailure", {"error": "Exit code 2\nbroken here\n"}),
])
def test_a_script_loop_is_not_nudged(host, event, more):
    command = {"command": "make check"}
    assert [host.fire(event, "Bash", "repl_", command, **more) for _ in range(4)] == [{}] * 4
    assert any(host.fire(event, "Bash", "toolu_", command, **more) for _ in range(3)), "control: the model is"


def test_an_edit_made_by_a_script_still_drops_the_cached_read(host):
    assert host.read("toolu_") != "deny"
    host.source.write_text(host.source.read_text().replace("value_3 ", "changed_3 "))
    host.fire("PostToolUse", "Edit", "repl_", {"file_path": str(host.source), "old_string": "a", "new_string": "b"},
              tool_response="ok")
    (db,) = (host.home / ".claude" / "_backups" / "token-optimizer" / "session-store").glob("*.db")
    with sqlite3.connect(db) as conn:
        rows = conn.execute("SELECT ranges_seen FROM file_reads WHERE file_path = ?",
                            (os.path.realpath(host.source),)).fetchall()
    assert all(seen == "[]" for (seen,) in rows), rows
