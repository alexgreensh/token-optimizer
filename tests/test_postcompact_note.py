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

BODY = f"""## User Constraints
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
## Checks Run
- Bash ls -la: completed
## Modified Files
- /repo/app.py"""


# The lines worth keeping ------------------------------------------------------

def test_only_rules_open_work_and_unconfirmed_errors_survive():
    text = note.essentials(BODY, "## Next Action\n- wire up the parser\n(basis: todo; source: x)")
    assert text.split("\n") == [
        "## Next Action", "- wire up the parser", "",
        "## User Constraints", f"- {MISSING}", f"- {SUMMED}", "",
        "## Requirements", "- [ ] add tests for empty input", "",
        "## Error Context", "- Error: pytest failed with ImportError in parser",
        "  Tried, not confirmed: reinstalled the package"]


def test_nothing_worth_saying_is_an_empty_note():
    assert note.essentials("## Checks Run\n- Bash ls: failed\n## Current direction\n- fix it",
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


# Names from the commands that ran ----------------------------------------------

def _checks(*commands):
    return "## Checks Run\n" + "\n".join(f"- Bash {c}: completed" for c in commands)


def _names(text):
    return text.split(f"## {note._USED}\n")[1].split(", ") if note._USED in text else []


def test_names_come_newest_first_each_once_without_noise():
    body = _checks("cat scripts/old_one.py 2>/dev/null", "cut -c1-200 lib/new_two.py 7654321",
                   "s.replace(x) /tmp/run/out.txt 2026-12-23 snake_name acceded",
                   "diff /repo/scripts/old_one.py ~/.config/tool.toml ../up/b_long.ts 3dfb2c64.")
    assert _names(note.only_missing(note.essentials(body), None)) == [
        "/repo/scripts/old_one.py", "~/.config/tool.toml", "../up/b_long.ts", "3dfb2c64", "lib/new_two.py", "7654321"]


def test_a_name_the_model_still_has_is_left_out_whatever_its_folder():
    text = note.essentials(f"## User Constraints\n- Never edit parser_rules.py by hand\n{_checks('cat a/parser_rules.py b/summed_up.py c/unknown_one.py')}")
    out = note.only_missing(text, ["It changed Summed_Up.py."])
    assert _names(out) == ["c/unknown_one.py"] and "Never edit parser_rules.py" in out
    assert note.only_missing(note.essentials(_checks("cat b/summed_up.py")), ["summed_up.py"]) == ""


@pytest.mark.parametrize("told", [None, ["nothing of it"]])
def test_the_names_keep_to_their_length_and_the_newest_win(monkeypatch, told):
    monkeypatch.setattr(note, "CHECKS_CHARS", 100)
    text = note.essentials("## User Constraints\n- " + MISSING + "\n" + _checks(*(f"cat src/file_{i:03}.py" for i in range(50))))
    out = note.only_missing(text, told)
    assert _names(out) == [f"src/file_{i:03}.py" for i in range(49, 44, -1)]
    assert MISSING in out, "a rule is never cut for a name"


def test_half_a_name_is_no_name():
    long = "cat src/whole_one.py " + "x" * 160 + " src/half_o"
    cut = (long + "ther.py" * 5)[:note._COMMAND_CHARS]
    assert _names(note.essentials(_checks(cut)).replace("\n", ", ").replace(f"{note._USED}, ", f"{note._USED}\n")) == ["src/whole_one.py"]
    assert note._names(["- Read src/whole_two.py src/half…: completed"]) == ["src/whole_two.py"]


def test_the_command_cut_is_the_one_the_checkpoint_makes():
    import checkpoint_state
    state = checkpoint_state.build_task_state(tool_calls=[{"id": "1", "name": "Bash", "target": "y" * 999}])
    assert len(state["checks"][0]["target"]) == note._COMMAND_CHARS


def test_without_a_length_the_section_stays_whole(monkeypatch):
    monkeypatch.setattr(note, "CHECKS_CHARS", 0)
    body = _checks("cat a.py", "ls -la")
    assert note.only_missing(note.essentials(body), None) == body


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
    names = "\n".join(f"src/file_{i:03}.py" for i in range(200))
    _pending(tmp_path, rows, f"## User Constraints\n- {MISSING}\n- {SUMMED}\n- {KEPT}\n\n## {note._USED}\n{names}")
    text, _ = note.take(tmp_path, "s-1")
    assert all(rule in text for rule in (MISSING, SUMMED, KEPT))
    assert "src/file_000.py" in text and "src/file_199.py" not in text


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
    call = {"type": "tool_use", "id": "toolu_cmd", "name": "Bash", "input": {"command": "wc -l src/told_one.py src/only_here.py"}}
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
                       _user("s1", f"This session is being continued. {SUMMED} It read told_one.py.", isCompactSummary=True)))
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
    assert MARK in first and MISSING in first and SUMMED not in first and "Checks Run" not in first
    assert "src/only_here.py" in first and "told_one.py" not in first
    assert MARK not in fire("PostToolUse", "Bash")
    assert MARK not in fire("UserPromptSubmit")
