"""The save before a compaction and the restore after it keep what the work needs.

One test per finding (C1 to C10) of the review of the merged build. Synthetic
transcripts only.
"""
from __future__ import annotations

import json
import sys

import pytest

from test_checkpoint_task_state import (  # noqa: F401  (m is a fixture)
    SCRIPTS, SID, _assistant, _text, _tool_result, _tool_use, _transcript, _user, m,
)

sys.path.insert(0, str(SCRIPTS))
import postcompact_restore as pcr  # noqa: E402


def _capture(m, records):
    mod, _cp_dir, tmp = m
    path = _transcript(tmp, records)
    out = mod.compact_capture(transcript_path=str(path), session_id=SID, trigger="auto")
    assert out, "no checkpoint was written"
    with open(out, encoding="utf-8") as fh:
        return fh.read()


def _lean(body, **kw):
    return pcr.build_lean_restore(body, **{"host_summary": "", "host_restored_files": (), **kw})["lean_body"]


def _call(n, name, inp, result="ok", is_error=False, text=None):
    blocks = ([_text(text)] if text else []) + [_tool_use(f"t{n}", name, inp)]
    return [_assistant(blocks, f"a{n}"), _tool_result(f"t{n}", result, is_error)]


# C1 -----------------------------------------------------------------------

@pytest.mark.parametrize("prompt,working,resumes", [
    ("continue with the next one", True, False),
    ("continue with the next one", False, True),
    ("continue the last session about the parser", True, True),
])
def test_continue_in_a_working_session_does_not_pull_in_another(m, prompt, working, resumes):
    import context_delivery
    mod, _cp, tmp = m
    records = [_user("build the exporter")] + (_call(1, "Bash", {"command": "ls"}) if working else [])
    path = _transcript(tmp, records, SID + ".jsonl")
    mod.hook_input = {"session_id": SID, "transcript_path": str(path)}
    named = context_delivery.names_other_session(prompt)
    assert mod._resume_intent(prompt)
    assert (named or not context_delivery.has_own_work(mod, SID)) is resumes


# C2 -----------------------------------------------------------------------

def test_a_plan_written_outside_the_project_does_not_hide_the_save(m):
    import context_delivery
    mod, _cp, tmp = m
    proj = tmp / "proj"
    proj.mkdir()
    plan = str(tmp / "home" / ".claude" / "plans" / "v2.md")
    saved = {"project_cwd": str(proj), "modified_files": [str(proj / "a.py"), plan]}
    ok, withheld = context_delivery.restore_scope(mod, saved, str(proj), SID)
    assert ok and plan in withheld
    # Known bad: with no recorded owner the same save proves nothing.
    assert context_delivery.restore_scope(mod, {"modified_files": saved["modified_files"]}, str(proj), SID)[0] is False


# C3 -----------------------------------------------------------------------

def test_tasks_from_the_task_list_tools_are_restored(m):
    body = _capture(m, [
        _user("ship the exporter"),
        *_call(1, "TaskCreate", {"subject": "Write the CSV writer", "description": "d"}, "Task #1 created successfully: Write the CSV writer"),
        *_call(2, "TaskCreate", {"subject": "Drop the old shim", "description": "d"}, "Task #2 created successfully: Drop the old shim"),
        *_call(3, "TaskCreate", {"subject": "Never needed", "description": "d"}, "Task #3 created successfully: Never needed"),
        *_call(4, "TaskUpdate", {"taskId": "1", "status": "in_progress"}, "Updated task #1"),
        *_call(5, "TaskUpdate", {"taskId": "3", "status": "deleted"}, "Updated task #3"),
    ])
    assert "Write the CSV writer" in body and "Drop the old shim" in body
    assert "Never needed" not in body


# C4 -----------------------------------------------------------------------

def test_open_items_after_twenty_done_ones_survive(m):
    todos = [{"content": f"done item {i:02d}", "status": "completed"} for i in range(20)]
    todos += [{"content": "wire the flag", "status": "in_progress"}, {"content": "update the docs", "status": "pending"}]
    body = _capture(m, [_user("ship it"), *_call(1, "TodoWrite", {"todos": todos})])
    assert "wire the flag" in body and "update the docs" in body


def test_open_items_that_do_not_fit_are_counted(m):
    todos = [{"content": f"open item {i:02d}", "status": "pending"} for i in range(60)]
    body = _capture(m, [_user("ship it"), *_call(1, "TodoWrite", {"todos": todos})])
    shown = sum(f"open item {i:02d}" in body for i in range(60))
    assert shown < 60 and f"{60 - shown} more open items are not listed here" in body


# C5 -----------------------------------------------------------------------

def _error_run(claim, result, is_error):
    return [_user("get the build green"),
            _assistant([_text("The build failed: ld cannot find symbol _foo_init in libfoo.")]),
            *_call(1, "Bash", {"command": "make"}, result, is_error, claim)]


def test_a_fix_that_failed_is_not_restored_as_resolved(m):
    bad = _capture(m, _error_run("Let me try to fix that by adding -lfoo.", "ld: symbol _foo_init not found", True))
    assert "Tried, not confirmed" in bad and "_foo_init" in _lean(bad)
    assert "resolved error" not in _lean(bad)


def test_a_fix_that_worked_is_still_summed_up(m):
    good = _capture(m, _error_run("Fixed by adding -lfoo.", "===== 12 passed in 0.31s =====", False))
    assert "  Fix: Fixed by adding -lfoo." in good
    assert "1 resolved error" in _lean(good)


def test_codex_errors_and_files_follow_the_same_rules(m):
    import codex_session
    _mod, _cp, tmp = m

    def item(**payload):
        return {"type": "response_item", "payload": payload}

    def patch(i, path):
        return item(type="custom_tool_call", name="apply_patch", call_id=f"p{i}",
                    arguments=json.dumps({"patch": f"*** Begin Patch\n*** Update File: {path}\n*** End Patch"}))

    records = [
        item(type="message", role="user", content=[{"type": "input_text", "text": "get the build green"}]),
        item(type="function_call_output", call_id="c1", output="error: symbol _foo_init not found"),
        item(type="message", role="assistant", content=[{"type": "output_text", "text": "Let me try to fix that."}]),
        item(type="exec_command_end", call_id="c2", exit_code=1, aggregated_output="error: symbol _foo_init not found"),
        *(patch(i, f"/w/f{i:02d}.py") for i in range(14)),
    ]
    state = codex_session.extract_session_state(_transcript(tmp, records, "rollout.jsonl"))
    assert state["error_context"][-1][1].startswith("tried, not confirmed: ")
    assert [row[0] for row in state["active_files"]][-1] == "/w/f13.py"


# C6 -----------------------------------------------------------------------

def test_only_the_recorded_status_makes_an_agent_finished(m):
    body = _capture(m, [
        _user("export everything"),
        *_call(1, "Agent", {"subagent_type": "claude", "description": "Export completed orders to S3"},
               "Async agent launched successfully. agentId: x1"),
        *_call(2, "Agent", {"subagent_type": "claude", "description": "Map the schema"}, "The schema has 4 tables."),
        *_call(3, "Agent", {"subagent_type": "claude", "description": "Check the bucket"},
               "Async agent launched successfully. agentId: x3"),
        _user("<task-notification><tool-use-id>t3</tool-use-id><status>completed</status></task-notification>", "u9"),
    ])
    assert "Export completed orders to S3 [no result yet]" in body
    assert "Map the schema [finished]" in body and "Check the bucket [finished]" in body
    lean = _lean(body)
    assert "Export completed orders to S3" in lean and "2 completed agents" in lean


# C7 -----------------------------------------------------------------------

def test_a_running_job_is_kept_unless_already_said():
    said = "The import job 4412 is still running in the background. Wait for it before touching the table."
    body = f"## Active Task\nLoad the table\n\n## Continuation\n{said}\n"
    assert said in _lean(body, pinned="Next: verify the row count")
    assert said not in _lean(body, pinned=said)


# C8 -----------------------------------------------------------------------

def test_the_end_of_the_last_instruction_survives(m):
    long_ask = "Rework the exporter. " + "It must keep the column order of the source table. " * 9 + "Rename the CLI flag to --stream-all."
    assert len(long_ask) > 400
    assert "--stream-all" in _capture(m, [_user("start"), _user(long_ask, "u2")])
    huge = "Rework the exporter. " + "Background detail follows here. " * 200 + "Rename the CLI flag to --stream-all."
    body = _capture(m, [_user("start"), _user(huge, "u2")])
    assert "--stream-all" in body and "[cut]" in body


# C9 -----------------------------------------------------------------------

def _rules(n, size=0):
    return [_user(f"Never edit file_{i:02d}.py" + " because it is generated" * size, f"u{i}") for i in range(n)]


def test_ten_short_rules_are_all_restored(m):
    body = _capture(m, _rules(10))
    assert [i for i in range(10) if f"file_{i:02d}.py" not in body] == []
    assert "older rules" not in body


def test_rules_that_do_not_fit_are_announced(m):
    assert "older rules from this session are not listed here" in _capture(m, _rules(40))


# C10 ----------------------------------------------------------------------

def test_a_file_read_then_edited_counts_as_modified(m):
    mod, _cp, tmp = m
    records = [_user("fix app.py")]
    for i in range(12):
        records += _call(i, "Read", {"file_path": f"/w/old_{i:02d}.py"})
    records += _call(20, "Read", {"file_path": "/w/app.py"}) + _call(21, "Edit", {"file_path": "/w/app.py"})
    state = mod._extract_session_state(str(_transcript(tmp, records)))
    assert [row[0] for row in state["active_files"]] == ["/w/app.py"]
    assert "/w/app.py" not in state["recent_reads"] and state["recent_reads"][-1] == "/w/old_11.py"
