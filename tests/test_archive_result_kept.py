"""An archived result holds what the hook says it holds, or the host result stays.

A response over 5 MB with no space near the cap was cut back to its last space,
which could be the first character: the archive held a notice and nothing else,
while the hook replaced the host's result and counted the saving. All data is
invented. Run: python3 -m pytest tests/test_archive_result_kept.py -v
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import archive_result as ar  # noqa: E402

CAP = 5_242_880
SIZE = CAP + 100_000
SID = "33333333-3333-3333-3333-333333333333"
TOKEN = "ghp_" + "Q7r8T9u0V1w2X3y4Z5a6B7c8D9e0F1g2H3i4"


def _payload(body, tid="toolu_kept1"):
    return {"tool_name": "mcp__demo__dump", "tool_use_id": tid, "session_id": SID, "tool_input": {}, "tool_response": body}


def _entry(root, tid="toolu_kept1"):
    path = root / "tool-archive" / SID / f"{tid}.json"
    return json.loads(path.read_text(encoding="utf-8"))["response"] if path.exists() else None


def _run(tmp_path, body):
    env = dict(os.environ, HOME=str(tmp_path / "home"), CLAUDE_CONFIG_DIR=str(tmp_path / "home" / ".claude"),
               TOKEN_OPTIMIZER_SNAPSHOT_DIR=str(tmp_path / "snap"))
    env.pop("TOKEN_OPTIMIZER_REDACT_PATTERNS_FILE", None)
    done = subprocess.run([sys.executable, str(SCRIPTS / "archive_result.py")], input=json.dumps(_payload(body)),
                          capture_output=True, text=True, env=env, timeout=120)
    assert done.returncode == 0, done.stderr
    return done.stdout, _entry(tmp_path / "snap")


@pytest.mark.parametrize("start", ["", '{"rows": "'], ids=["no-space", "space-near-the-start"])
def test_a_single_line_export_keeps_its_first_5mb(tmp_path, start):
    body = start + "abcdefgh," * (SIZE // 9)
    out, kept = _run(tmp_path, body)
    assert out == "", "a truncated diagnostic copy cannot replace the original"
    assert kept[:CAP] == body[:CAP], f"kept {len(kept)} of {CAP} characters"
    assert "TRUNCATED at 5MB" in kept[CAP:]


@pytest.mark.parametrize("before", [1, 18, 39])
def test_a_secret_across_the_cap_is_still_hidden(tmp_path, before):
    body = "abcdefgh," * ((CAP - before) // 9) + "," * ((CAP - before) % 9) + TOKEN + ",abcdefgh" * 10_000
    _out, kept = _run(tmp_path, body)
    assert kept and "Q7r8" not in kept and "ghp" not in kept[-400:]


@pytest.fixture()
def in_process(tmp_path, monkeypatch):
    """archive_result() with a temp archive, and what it printed and credited."""
    monkeypatch.setattr(ar, "SNAPSHOT_DIR", tmp_path)
    monkeypatch.setattr(ar, "TRENDS_DB", tmp_path / "trends.db")
    credited = []
    monkeypatch.setattr(ar, "_log_savings_event", lambda *a, **k: a[0] == "tool_archive" and credited.append(a))

    def run(body):
        monkeypatch.setattr(ar, "read_stdin_hook_input", lambda limit: _payload(body))
        out = io.StringIO()
        with monkeypatch.context() as m:
            m.setattr(sys, "stdout", out)
            ar.archive_result(quiet=True)
        return out.getvalue(), _entry(tmp_path), credited
    return run


def _fails_on_the_long_text(text, **kw):
    if len(text) > CAP:
        raise MemoryError("invented")
    return text


@pytest.mark.parametrize("redact", [_fails_on_the_long_text, lambda text, **kw: "" if len(text) > CAP else text,
                                    lambda text, **kw: " \n" if len(text) > CAP else text], ids=["raises", "empty", "blank"])
def test_nothing_kept_means_the_host_result_stays_and_no_credit(in_process, monkeypatch, redact):
    monkeypatch.setattr(ar, "_redact_credentials", redact)
    assert in_process("abcdefgh," * (SIZE // 9)) == ("", None, [])


def test_a_working_redactor_still_does_not_make_a_partial_copy_recoverable(in_process):
    out, kept, credited = in_process("abcdefgh," * (SIZE // 9))
    assert not out and kept[CAP:].startswith("\n\n[TRUNCATED") and not credited


def test_complete_copy_at_the_cap_is_replaced_and_credited(in_process, tmp_path):
    body = "abcdefgh," * (CAP // 9) + "x" * (CAP % 9)
    out, _, credited = in_process(body)
    assert "Full result archived" in out and credited and credited[0][1] > 1_000_000
    entry, = (tmp_path / "tool-archive" / SID).glob("toolu_kept1_mcp_*.json")
    assert json.loads(entry.read_text())["response"] == body


def test_a_broken_custom_pattern_file_is_still_announced(in_process, monkeypatch):
    def refuse(text, **kw):
        raise ar.RedactionConfigError("invented")
    monkeypatch.setattr(ar, "_redact_credentials", refuse)
    monkeypatch.setattr(ar, "pop_redaction_warning", lambda: "pattern file broken")
    out, kept, credited = in_process("abcdefgh," * (SIZE // 9))
    assert json.loads(out) == {"systemMessage": "pattern file broken"} and kept is None and not credited


def test_the_codex_backfill_keeps_the_first_5mb_too(tmp_path, monkeypatch):
    import measure
    import session_store
    body = "abcdefgh," * (SIZE // 9)
    fake = tmp_path / "rollout.jsonl"
    fake.write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr(session_store, "SessionStore", lambda sid: None)
    monkeypatch.setattr(measure, "_use_codex_session_adapter", lambda *a: True)
    monkeypatch.setattr(measure, "_archive_dir_for_session", lambda sid: tmp_path / "arch")
    (tmp_path / "arch").mkdir(mode=0o700)
    (tmp_path / "arch" / "manifest.jsonl").write_text('{"cut', encoding="utf-8")
    monkeypatch.setattr(measure.codex_session, "iter_tool_outputs", lambda *a, **k: iter([{
        "tool_use_id": "call_1", "tool_name": "shell", "tool_type": "codex", "command_or_path": "demo",
        "output": body, "timestamp": "2026-11-30T00:00:00Z"}]))
    assert measure._codex_backfill_tool_archive(filepath=str(fake), session_id="sess-kept") == 1
    kept = json.loads((tmp_path / "arch" / "call_1.json").read_text(encoding="utf-8"))["response"]
    assert kept[:CAP] == body[:CAP], f"kept {len(kept)}"
    cut, line = (tmp_path / "arch" / "manifest.jsonl").read_text(encoding="utf-8").splitlines()
    assert cut == '{"cut' and json.loads(line)["tool_use_id"] == "call_1"
