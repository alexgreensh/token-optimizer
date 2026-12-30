#!/usr/bin/env python3
"""#401: a Read made by a Code Mode script is not a Read the model made.

In Code Mode the model writes JavaScript that calls tools, so a Read's bytes land in a script
variable and reach the model only if the script returns them. Code Mode writes a script's inner
calls to the transcript when the script ends, so the cache cannot know what the model holds.
Answering such a Read with the "unchanged and already in context" deny throws inside the script,
which stops every statement after it, and Code Mode's edit() reads a file before it writes it.

Claude Code documents that a call made from code carries a tool_use_id starting with `repl_` or
`toolu_cc_`; the REPL call that runs the code has neither prefix. A Read with one of those ids is
allowed and leaves the cache untouched, so a later direct Read is still answered from scratch.

Run: python3 -m pytest tests/test_read_cache_code_mode.py -v
"""
from __future__ import annotations

import json
import os
import subprocess
import sys

from read_delivery_fixture import finish_allowed
from test_delta_negative_savings_guard import READ_CACHE, SCRIPTS, _run_read_cache
from test_delta_reread_after_external_change import SESSION, _make

SCRIPT_IDS = ("repl_01abc", "toolu_cc_01abc")


def _read(tmp_path, path, tool_use_id, **tool_input):
    payload = {
        "hookEventName": "PreToolUse",
        "tool_name": "Read",
        "tool_input": {"file_path": str(path), **tool_input},
        "tool_use_id": tool_use_id,
        "session_id": SESSION,
        "agent_id": SESSION,
    }
    out = _run_read_cache(tmp_path, ["--quiet"], payload)
    assert out.returncode == 0, out.stderr
    finish_allowed(out, payload, {**os.environ, "TOKEN_OPTIMIZER_SNAPSHOT_DIR": str(tmp_path)})
    if not out.stdout.strip():
        return {}
    return json.loads(out.stdout.strip()).get("hookSpecificOutput", {})


def _decisions(tmp_path):
    log = tmp_path / "read-cache" / "decisions" / f"{SESSION}.jsonl"
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_script_reread_of_an_unchanged_file_is_allowed(tmp_path):
    path, _ = _make(tmp_path)
    assert _read(tmp_path, path, "toolu_01direct").get("permissionDecision") != "deny"
    # The model saw this file, and a script still needs its text: the deny must not fire.
    for script_id in SCRIPT_IDS:
        assert _read(tmp_path, path, script_id).get("permissionDecision") != "deny", script_id


def test_script_reread_with_a_range_is_allowed(tmp_path):
    path, _ = _make(tmp_path)
    assert _read(tmp_path, path, "toolu_01direct").get("permissionDecision") != "deny"
    assert _read(tmp_path, path, "repl_01range", offset=5, limit=10).get("permissionDecision") != "deny"


def test_script_read_does_not_mark_the_file_as_delivered(tmp_path):
    path, _ = _make(tmp_path)
    # A script read first: the model never received these bytes, so a direct Read must go through.
    assert _read(tmp_path, path, "repl_01first").get("permissionDecision") != "deny"
    assert _read(tmp_path, path, "toolu_01model").get("permissionDecision") != "deny"


def test_direct_reread_still_denies(tmp_path):
    path, _ = _make(tmp_path)
    assert _read(tmp_path, path, "toolu_01first").get("permissionDecision") != "deny"
    assert _read(tmp_path, path, "toolu_02second").get("permissionDecision") == "deny"


def test_script_read_is_logged_as_a_script_read(tmp_path):
    path, _ = _make(tmp_path)
    _read(tmp_path, path, "repl_01log")
    rows = [row for row in _decisions(tmp_path) if row.get("reason_code") == "script_read"]
    assert rows, _decisions(tmp_path)
    assert rows[-1]["decision"] == "allow"


def test_contextignore_still_blocks_a_script_read(tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("do not read me\n", encoding="utf-8")
    (tmp_path / ".contextignore").write_text("secret.txt\n", encoding="utf-8")
    payload = {
        "hookEventName": "PreToolUse",
        "tool_name": "Read",
        "tool_input": {"file_path": str(secret)},
        "tool_use_id": "repl_01ignore",
        "session_id": SESSION,
        "agent_id": SESSION,
    }
    import os

    env = dict(os.environ, TOKEN_OPTIMIZER_SNAPSHOT_DIR=str(tmp_path),
               TOKEN_OPTIMIZER_READ_CACHE="1", TOKEN_OPTIMIZER_CONTEXT_PRESSURE_LEVEL="normal")
    out = subprocess.run([sys.executable, str(READ_CACHE), "--quiet"], input=json.dumps(payload),
                         capture_output=True, text=True, env=env, cwd=str(tmp_path), timeout=60)
    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"
