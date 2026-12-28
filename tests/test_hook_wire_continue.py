"""On the wire: "continue" means the session it is typed in, once that session has work of its own."""
import json

import pytest

from test_hook_wire_contract import (  # noqa: F401  shared fixtures
    OTHER_SID, SID, TALKATIVE, _prior_session, fire_entry, harness_entries, harness_env, pick, pytestmark, sandbox,
    warm, wire_shared)


@pytest.mark.parametrize("harness", TALKATIVE)
def test_continue_in_a_session_with_its_own_work_stays_in_that_session(harness, sandbox):
    warm(sandbox, harness)
    _prior_session(sandbox, harness)
    e = pick(harness_entries(harness, sandbox), "UserPromptSubmit")
    r = fire_entry(sandbox, e, harness_env(harness, sandbox), prompt="continue where we left off")
    assert r.rc == 0, r
    # Cowork may still tell the person that another checkpoint exists. The model gets nothing.
    context = (json.loads(r.out).get("hookSpecificOutput") or {}).get("additionalContext", "") if r.out.strip() else ""
    assert OTHER_SID[:8] not in context and "wire contract" not in context, r


def test_continue_early_in_a_session_does_not_pull_in_another_one(sandbox):
    """One prompt and one tool call in, the hint window is still open."""
    warm(sandbox, "claude")
    _prior_session(sandbox, "claude")
    path = sandbox.transcript_for("claude", SID)
    path.write_text("".join(path.read_text(encoding="utf-8").splitlines(True)[:3]), encoding="utf-8")
    e = pick(harness_entries("claude", sandbox), "UserPromptSubmit")
    r = fire_entry(sandbox, e, harness_env("claude", sandbox), prompt="continue where we left off")
    assert r.rc == 0 and OTHER_SID[:8] not in r.out and "wire contract" not in r.out, r
