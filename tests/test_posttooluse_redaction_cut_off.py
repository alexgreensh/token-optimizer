"""A 5 MB answer whose redaction the deadline ends: nothing is printed, stored or credited.

The real runner with the real payload, in its own process. Only the redactor is replaced:
it waits for good, once it has been handed the answer, so the result does not depend on
how fast this machine is. Two ends: the handler's alarm, and the watchdog that ends the
process (the alarm switched off, as on Windows). Invented data.
Run: python3 -m pytest tests/test_posttooluse_redaction_cut_off.py -v
"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
SID = "44444444-4444-4444-4444-444444444444"
SIZE = 5_242_880

CHILD = """
import sys, threading
sys.path[:0] = [sys.argv[1], sys.argv[2]]
mode = sys.argv[3]
import signal
if mode == "watchdog" and hasattr(signal, "setitimer"):
    del signal.setitimer
import archive_result as ar, posttooluse_runner as r
r._RUNNER_TOTAL_BUDGET = 2.5
r._subcommand_table = lambda: (("archive_result", r._MATCHER_ARCHIVE, r._sub_archive_result),)
real = ar._redact_credentials
def redact(text, **kw):
    if mode != "works" and len(text) > 1_000_000:
        sys.stderr.write("REDACTING %d\\n" % len(text)); sys.stderr.flush()
        real(text[:100_000])
        threading.Event().wait(60)
        sys.stderr.write("FINISHED\\n")
    return text if mode == "works" else real(text, **kw)
ar._redact_credentials = redact
if mode == "works":  # the control: no deadline in its way
    r._RUNNER_TOTAL_BUDGET = 60
    r._subcommand_budget = lambda name: 60
sys.exit(r.main())
"""


def _run(tmp_path, mode, tool):
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    env = dict(os.environ, HOME=str(home), USERPROFILE=str(home), CLAUDE_CONFIG_DIR=str(home / ".claude"),
               TOKEN_OPTIMIZER_SNAPSHOT_DIR=str(tmp_path / "snap"), PYTHONDONTWRITEBYTECODE="1")
    for name in ("TOKEN_OPTIMIZER_REDACT_PATTERNS_FILE", "TOKEN_OPTIMIZER_HOOK_BUDGET_MS", "MAX_MCP_OUTPUT_TOKENS"):
        env.pop(name, None)
    payload = {"hook_event_name": "PostToolUse", "tool_name": tool, "tool_use_id": "toolu_cut", "session_id": SID,
               "tool_input": {}, "tool_response": ("INVENTED_ANSWER line\n" * (SIZE // 21 + 1))[:SIZE]}
    return subprocess.run([sys.executable, "-c", CHILD, str(SCRIPTS), str(REPO / "hooks"), mode],
                          input=json.dumps(payload), capture_output=True, text=True, env=env, timeout=120)


def _holds_answer(root):
    return [str(p) for p in root.rglob("*") if p.is_file() and b"INVENTED_ANSWER" in p.read_bytes()]


def _archived(root):
    return [p.name for p in root.rglob("*") if p.is_file() and "tool-archive" in p.parts
            and ("toolu_cut" in p.name or p.name == "manifest.jsonl")]


def _credit_rows(root):
    rows = []
    for db in root.rglob("*.db"):
        conn = sqlite3.connect(str(db))
        try:
            for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
                cols = [c[1] for c in conn.execute(f'PRAGMA table_info("{name}")')]
                for col in ("event_type", "tool_use_id", "session_id"):
                    if col in cols:
                        rows += [(db.name, name, v) for (v,) in conn.execute(f'SELECT "{col}" FROM "{name}"')
                                 if v in ("tool_archive", "toolu_cut", SID)]
        finally:
            conn.close()
    return rows


@pytest.mark.parametrize("tool", ["mcp__demo__dump", "Read", "Grep"])
@pytest.mark.parametrize("mode", ["alarm", "watchdog"])
def test_nothing_partial_is_left_when_redaction_is_ended(tmp_path, mode, tool):
    if mode == "alarm" and os.name == "nt":
        pytest.skip("no alarm on Windows")
    done = _run(tmp_path, mode, tool)
    assert f"REDACTING {SIZE}" in done.stderr and "FINISHED" not in done.stderr
    assert ("hook budget exceeded" if mode == "watchdog" else "archive_result budget exceeded") in done.stderr
    assert done.returncode == 0 and done.stdout == ""
    assert "INVENTED_ANSWER" not in done.stderr
    assert _archived(tmp_path) == [] and _holds_answer(tmp_path) == []
    # The skipped run may be logged as skipped; nothing says the answer was saved.
    assert [r for r in _credit_rows(tmp_path) if r[2] in ("tool_archive", "toolu_cut")] == []


def test_the_control_shows_every_one_of_those_places_is_looked_at(tmp_path):
    done = _run(tmp_path, "works", "mcp__demo__dump")
    assert "Full result archived" in done.stdout, done.stderr
    assert _archived(tmp_path) and _holds_answer(tmp_path)
    assert "tool_archive" in [r[2] for r in _credit_rows(tmp_path)]
