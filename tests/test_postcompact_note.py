#!/usr/bin/env python3
"""After a compaction Claude Code gets only the rules its own summary left out, once.

Run: python3 -m pytest tests/test_postcompact_note.py -q
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "skills" / "token-optimizer" / "scripts"))
import postcompact_note as note  # noqa: E402
from _hook_harness import (  # noqa: E402
    REPO, SESSION_ID, consented_home, hook_command, hook_route, payload, run_hook, transcript)  # noqa: F401

posix_only = pytest.mark.skipif(os.name == "nt", reason="drives the hooks.json command through /bin/sh")
MISSING = "Never rename the public functions in app.py."
SUMMED = "Always run the linter before you commit anything."
KEPT = "Do not touch the billing folder, only the parser."
MARK = "Post-compact recovery"

BODY = f"""## Checks Run
- Bash ls -la: completed
- Bash pytest tests/test_parser.py: failed
## User Constraints
- {MISSING}
- {SUMMED}
## Requirements
- [x] write the tokenizer
- [ ] add tests for empty input
## Error Context
- Error: progress report, 3 failed before and all pass now
  Fix: raised the limit
- Error: pytest failed with ImportError in parser
  Tried, not confirmed: reinstalled the package
## Modified Files
- /repo/app.py"""


# The lines worth keeping ------------------------------------------------------

def test_rules_open_work_and_unconfirmed_errors_come_first_then_the_commands():
    text = note.essentials(BODY, "## Next Action\n- wire up the parser\n(basis: todo; source: x)")
    assert text.split("\n") == [
        "## Next Action", "- wire up the parser", "",
        "## User Constraints", f"- {MISSING}", f"- {SUMMED}", "",
        "## Requirements", "- [ ] add tests for empty input", "",
        "## Error Context", "- Error: pytest failed with ImportError in parser",
        "  Tried, not confirmed: reinstalled the package", "",
        "## Checks Run", "- Bash ls -la: completed", "- Bash pytest tests/test_parser.py: failed"]


def test_a_command_the_summary_tells_is_left_out():
    checks = "## Checks Run\n- Bash pytest tests/test_parser.py: failed\n- Bash wc -l src/app.py: completed"
    assert note.only_missing(checks, ["I ran Bash pytest tests/test_parser.py and it failed."]) == (
        "## Checks Run\n- Bash wc -l src/app.py: completed")


def test_nothing_worth_saying_is_an_empty_note():
    assert note.essentials("## Recently Read\n- /repo/app.py\n## Current direction\n- fix it",
                           "## Last assistant statement (no tracked next step)\n- must do it") == ""


@pytest.mark.parametrize("line, rule", [
    ("I don't want any new dependencies", True),
    ("- never push without asking", True),
    ("No site or repo for a prospect.", True),
    ("I don't think it only fails there, but I never checked", True),  # in doubt it stays
    ("I don't think this is right", False),
    ("src/a.rs:12:3: warning: value is never read", False),
    ("[2:27] Speaker 2: we never do that", False),
    ("Them: I must say", False),
    ("job.yml | check | only on Windows | hosted", False),
])
def test_what_counts_as_a_rule(line, rule):
    assert note.is_rule(line) is rule


# What the model still has -----------------------------------------------------

@pytest.mark.parametrize("line, told, known", [
    (MISSING, "The user wants: never rename the public functions in app.py.", True),
    ("Always run the linter before you commit anything", "- run the linter always, before anything you commit", True),
    ("Always run the linter before you commit anything", "- run the tests\n- commit\n- a linter exists\n\n- before noon", False),
    ("Never push the release branch to origin", "Next: push the release branch to origin", False),
    ("Spend at most 4 dollars on the whole test run, only once", "Spend at most 40 dollars on the whole test run, only once", False),
    ("Use only Opus", "Opus wrote the plan", False),
])
def test_known_means_said_in_one_place(line, told, known):
    assert note.Known([told]).says(f"- {line}") is known


def test_error_and_its_attempt_go_or_stay_together():
    block = "## Error Context\n- Error: pytest failed with ImportError in parser\n  Tried, not confirmed: reinstalled it"
    assert note.only_missing(block, ["other"]) == block
    assert note.only_missing(block, ["pytest failed with ImportError in parser"]) == ""


# Once per compaction ----------------------------------------------------------

def _rows(*rows):
    return "".join(json.dumps(r) + "\n" for r in rows)


def _user(uid, text, **more):
    return dict({"type": "user", "uuid": uid, "message": {"role": "user", "content": text}}, **more)


def _boundary(uid, kept=()):
    return {"type": "system", "subtype": "compact_boundary", "uuid": uid,
            "compactMetadata": {"trigger": "auto", "preservedMessages": {"uuids": list(kept)}}}


def _pending(tmp_path, rows, text=f"## User Constraints\n- {MISSING}\n- {SUMMED}\n- {KEPT}"):
    log = tmp_path / "t.jsonl"
    log.write_text(rows, encoding="utf-8")
    assert note.put_aside(tmp_path, "s-1", text, label="[Token Optimizer] Post-compact recovery (auto checkpoint):",
                          checkpoint_path="/ckpt/one.md", transcript=log)
    return log


def test_summary_and_kept_messages_are_known_and_the_rest_is_delivered(tmp_path):
    _pending(tmp_path, _rows(_user("u1", KEPT), _user("u2", MISSING), _boundary("b", ["u1"]),
                             _user("s", f"Summary: {SUMMED}", isCompactSummary=True)))
    text, claim = note.take(tmp_path, "s-1")
    assert text.split("\n") == ["[Token Optimizer] Post-compact recovery (auto checkpoint):", note.DATA_LINE,
                                "## User Constraints", f"- {MISSING}", "",
                                "Everything else from before the compaction: /ckpt/one.md"]
    note.settle(claim)
    assert note.take(tmp_path, "s-1", recover=True) == ("", None)


def test_the_newest_compaction_counts_not_an_earlier_summary(tmp_path):
    _pending(tmp_path, _rows(_boundary("b1"), _user("s1", f"{MISSING}\n{SUMMED}\n{KEPT}", isCompactSummary=True),
                             _boundary("b2"), _user("s2", SUMMED, isCompactSummary=True)))
    text, _ = note.take(tmp_path, "s-1")
    assert MISSING in text and KEPT in text and SUMMED not in text


@pytest.mark.parametrize("rows", ["", _rows(_boundary("b")), _rows(_user("s", SUMMED, isCompactSummary=True)), "{broken\n"])
def test_an_unreadable_summary_sends_all_rules(tmp_path, rows):
    _pending(tmp_path, rows)
    text, _ = note.take(tmp_path, "s-1")
    assert all(rule in text for rule in (MISSING, SUMMED, KEPT))


def test_everything_known_is_no_note_and_no_leftover(tmp_path):
    _pending(tmp_path, _rows(_boundary("b"), _user("s", f"{MISSING}\n{SUMMED}\n{KEPT}", isCompactSummary=True)))
    assert note.take(tmp_path, "s-1") == ("", None)
    assert os.listdir(tmp_path / note.STATE_DIR) == []


def test_side_by_side_hooks_deliver_once(tmp_path):
    for _ in range(20):
        _pending(tmp_path, "")
        got, gate = [], threading.Barrier(6)

        def hook():
            gate.wait()
            got.append(note.take(tmp_path, "s-1")[0])

        threads = [threading.Thread(target=hook) for _ in range(6)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        assert sum(bool(t) for t in got) == 1


def test_side_by_side_hooks_deliver_once_where_two_renames_both_succeed(tmp_path, monkeypatch):
    """Windows: a rename that opened the file before another one finished succeeds too."""
    real = os.replace

    def windows_rename(src, dst):
        with open(src, "rb"):
            time.sleep(0.01)
            try:
                real(src, dst)
            except FileNotFoundError:
                pass

    _pending(tmp_path, "")
    monkeypatch.setattr(os, "rename", windows_rename)
    monkeypatch.setattr(os, "replace", windows_rename)
    got, gate = [], threading.Barrier(6)

    def hook():
        gate.wait()
        got.append(note.take(tmp_path, "s-1")[0])

    threads = [threading.Thread(target=hook) for _ in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(got) == 6 and sum(bool(t) for t in got) == 1


def _refuse(*_args, **_kwargs):
    raise PermissionError(13, "The process cannot access the file because it is being used by another process")


def test_a_refused_rename_does_not_lose_the_note(tmp_path, monkeypatch):
    """Windows refuses to rename a file that a losing hook or a scanner still has open."""
    for _ in range(5):
        _pending(tmp_path, "")
        got, gate = [], threading.Barrier(6)

        def hook():
            gate.wait()
            got.append(note.take(tmp_path, "s-1"))

        with monkeypatch.context() as patch:
            patch.setattr(os, "replace", _refuse)
            threads = [threading.Thread(target=hook) for _ in range(6)]
            [t.start() for t in threads]
            [t.join() for t in threads]
        told = [(text, claim) for text, claim in got if text]
        assert len(got) == 6 and len(told) == 1 and MISSING in told[0][0]
        note.settle(told[0][1])
        assert os.listdir(tmp_path / note.STATE_DIR) == []


@pytest.mark.parametrize("locked", [False, True])
def test_a_note_that_cannot_be_removed_is_not_told_by_every_hook(tmp_path, monkeypatch, locked):
    """Emptied, it is told once. When even that is refused, the transcript stops the third one."""
    log = _pending(tmp_path, "")
    real, path = os.unlink, note.pending_path(tmp_path, "s-1")

    def fake(file, mode="r", **kwargs):
        return _refuse() if locked and file == path and "w" in mode else open(file, mode, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", _refuse)
        patch.setattr(os, "unlink", lambda p, **kw: _refuse() if str(p) == path else real(p, **kw))
        patch.setattr(note, "open", fake, raising=False)
        told = []
        for _ in range(2):
            text, claim = note.take(tmp_path, "s-1", recover=True)
            note.settle(claim)
            told.append(MISSING in text)
        assert told == [True, locked]
        log.write_text(_rows(_boundary("b"), {"type": "attachment", "attachment": {
            "type": "hook_additional_context", "content": [f"{note.HEAD} (auto checkpoint):"]}}), encoding="utf-8")
        assert note.take(tmp_path, "s-1", recover=True) == ("", None)


def test_a_note_that_cannot_be_read_waits_for_a_later_prompt(tmp_path, monkeypatch):
    base = note.pending_path(tmp_path, "s-1")[:-len(note.PENDING)]
    refusals = []

    def busy(limit):
        def fake(file, *args, **kwargs):
            if str(file).startswith(base) and len(refusals) < limit:
                refusals.append(file)
                _refuse()
            return open(file, *args, **kwargs)
        return fake

    _pending(tmp_path, "")
    with monkeypatch.context() as patch:
        patch.setattr(note, "open", busy(2), raising=False)
        assert MISSING in note.take(tmp_path, "s-1")[0], "a short refusal costs a moment, not the note"

    _pending(tmp_path, "")
    old = time.time() - 60
    for left in (note.CLAIMED, note.AGAIN):
        refusals.clear()
        with monkeypatch.context() as patch:
            patch.setattr(note, "open", busy(99), raising=False)
            assert note.take(tmp_path, "s-1", recover=True) == ("", None)
        os.utime(base + left, (old, old))
    assert MISSING in note.take(tmp_path, "s-1", recover=True)[0]


def test_a_crash_after_the_claim_is_made_good_by_the_next_prompt(tmp_path):
    log = _pending(tmp_path, "")
    _, claim = note.take(tmp_path, "s-1")
    assert note.take(tmp_path, "s-1", recover=True) == ("", None), "a running hook still owns it"
    old = time.time() - 60
    os.utime(claim, (old, old))
    assert note.take(tmp_path, "s-1") == ("", None), "tool calls do not look for crashes"
    assert MISSING in note.take(tmp_path, "s-1", recover=True)[0]

    _pending(tmp_path, "")
    _, claim = note.take(tmp_path, "s-1")
    os.utime(claim, (old, old))
    log.write_text(_rows(_boundary("b"), {"type": "attachment", "attachment": {
        "type": "hook_additional_context", "content": [f"{note.HEAD} (auto checkpoint):"]}}), encoding="utf-8")
    assert note.take(tmp_path, "s-1", recover=True) == ("", None), "the transcript shows it arrived"


def test_a_new_compaction_replaces_what_was_waiting(tmp_path):
    _pending(tmp_path, "")
    note.put_aside(tmp_path, "s-1", "", label="", checkpoint_path="", transcript="")
    assert note.take(tmp_path, "s-1", recover=True) == ("", None)


def test_answers_are_merged_into_one(tmp_path, capsys):
    _pending(tmp_path, "")
    said = {"hookSpecificOutput": {"hookEventName": "PostToolUse", "updatedToolOutput": {"stdout": "x"},
                                   "additionalContext": "nudge"}}
    call = {"session_id": "s-1", "hook_event_name": "PostToolUse"}
    assert note.run_with_note(dict(call, agent_id="a1"), tmp_path, lambda: print("{}") or 0) == 0
    assert capsys.readouterr().out == "{}\n"
    note.run_with_note(call, tmp_path, lambda: print(json.dumps(said)) or 0)
    out = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert out["updatedToolOutput"] == {"stdout": "x"}
    assert out["additionalContext"].startswith("nudge\n\n[Token Optimizer]") and MISSING in out["additionalContext"]
    assert os.listdir(tmp_path / note.STATE_DIR) == []


# The real hook commands ---------------------------------------------------------

def _session(tmp_path):
    home = consented_home(tmp_path)
    project = tmp_path / "proj"
    project.mkdir()
    tpath = transcript(project, home)
    rows = tpath.read_text(encoding="utf-8").splitlines()
    first = next(json.loads(r) for r in rows if json.loads(r).get("type") == "user")
    extra = [dict(first, uuid=f"r{i}", message={"role": "user", "content": t}) for i, t in enumerate((MISSING, SUMMED))]
    call = {"type": "tool_use", "id": "toolu_cmd", "name": "Bash", "input": {"command": "wc -l src/only_here.py"}}
    extra += [dict(first, uuid="c1", type="assistant", message={"role": "assistant", "content": [call]}),
              dict(first, uuid="c2", message={"role": "user", "content": [
                  {"type": "tool_result", "tool_use_id": "toolu_cmd", "content": "12 src/only_here.py"}]})]
    tpath.write_text("\n".join(rows + [json.dumps(r) for r in extra]) + "\n", encoding="utf-8")
    log = tmp_path / "raises.jsonl"
    proc = run_hook(hook_command("PreCompact", "compact-capture --trigger auto"), REPO,
                    payload("PreCompact", None, tpath, project), home, log)
    assert proc.returncode == 0, proc.stderr[-2000:]

    def fire(event, matcher=None, **more):
        proc = run_hook(hook_command(event), REPO, dict(payload(event, matcher, tpath, project), **more), home, log)
        assert proc.returncode == 0, proc.stderr[-2000:]
        out = json.loads(proc.stdout) if proc.stdout.strip() else {}
        return (out.get("hookSpecificOutput") or {}).get("additionalContext") or ""

    start = fire("SessionStart", source="compact")
    with tpath.open("a", encoding="utf-8") as fh:
        fh.write(_rows(dict(_boundary("b1"), sessionId=SESSION_ID),
                       _user("s1", f"This session is being continued. {SUMMED}", isCompactSummary=True)))
    return fire, start


@posix_only
@pytest.mark.usefixtures("hook_route")
@pytest.mark.parametrize("event, matcher", [("PostToolUse", "Bash"), ("PostToolUse", "Read"), ("PostToolUseFailure", "Bash"),
                                            ("UserPromptSubmit", None)])
def test_the_first_hook_after_the_compaction_says_it_once(tmp_path, event, matcher):
    fire, start = _session(tmp_path)
    assert MARK not in start and MISSING not in start
    if matcher:
        assert MARK not in fire(event, matcher, agent_id="sub-1"), "a subagent never saw the compaction"
    first = fire(event, matcher)
    assert MARK in first and MISSING in first and SUMMED not in first
    assert first.index(MISSING) < first.index("## Checks Run") < first.index("- Bash wc -l src/only_here.py")
    assert MARK not in fire("PostToolUse", "Bash")
    assert MARK not in fire("UserPromptSubmit")
