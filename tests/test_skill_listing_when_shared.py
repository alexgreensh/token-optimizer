"""The skill-listing meter in sessions whose skill list rode in the system prompt.

There the listing row says "(no content)" and the list is in the recorded prompt
(shared_prefix_savings.shared_skills writes it back). Synthetic fixtures only.
"""
from __future__ import annotations

from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"))
from _measure import shared_prefix_savings  # noqa: E402
from tests.test_skill_listing_integration_review import DESC, OWNED, _listing, _start, _ts, _turn, ledger, lever, slp  # noqa: E402,F401

pytestmark = pytest.mark.usefixtures("aged_by_mtime")


def _shared(minutes_ago, full=(), short=()):
    """The same listing as _listing, sent in the system prompt."""
    row = _listing(minutes_ago, full=full, short=short)
    text = row["attachment"]["content"]
    row["attachment"].update(content="(no content)", names=[*full, *short])
    prompt = {"type": "attachment", "timestamp": _ts(minutes_ago), "attachment": {
        "type": "prompt_snapshot", "systemPrompt": ["core", shared_prefix_savings.SECTION_HEAD + "Use the later one.\n\nSkills:\n\n" + text]}}
    return [row, prompt]


def _use(minutes_ago, name, words):
    return [{"type": "assistant", "timestamp": _ts(minutes_ago), "message": {"content": [
                {"type": "tool_use", "id": "tu-1", "name": "Skill", "input": {"skill": name}}]}},
            {"type": "user", "timestamp": _ts(minutes_ago), "message": {"content": [
                {"type": "tool_result", "tool_use_id": "tu-1", "content": "body " * words}]}}]


TURNS = [_turn(30, first=True)] + [_turn(29 - n) for n in range(25)]


def _applied(env):
    env["record"]("before", TURNS, [_listing(31, full=OWNED)])
    assert slp.apply_policy(env["measure"], automatic=False, cwd=env["work_dir"])["state"] == slp.STATE_APPLIED


def test_a_shared_session_earns_what_an_unshared_one_does(lever):  # noqa: F811
    _applied(lever)
    _start(lever, "plain")
    _start(lever, "shared")
    plain = lever["record"]("plain", TURNS, [_listing(31, short=OWNED)])
    shared = lever["record"]("shared", TURNS, _shared(31, short=OWNED))
    assert plain["tokens_saved"] == shared["tokens_saved"] > 0


def test_using_a_shortened_skill_in_a_shared_session_keeps_the_lever_on(lever):  # noqa: F811
    _applied(lever)
    _start(lever, "plain")
    _start(lever, "shared")
    use = _use(28, OWNED[0], 40)
    plain = lever["record"]("plain", TURNS, [_listing(31, short=OWNED), *use])
    assert plain["cost_saved_usd"] > 0 and slp.load_active_policy(lever["snap_dir"])["state"] == slp.STATE_APPLIED
    shared = lever["record"]("shared", TURNS, [*_shared(31, short=OWNED), *use])
    assert slp.load_active_policy(lever["snap_dir"])["state"] == slp.STATE_APPLIED
    assert shared["cost_saved_usd"] == plain["cost_saved_usd"]


def test_a_shared_session_can_be_the_recorded_full_listing(lever):  # noqa: F811
    lever["record"]("first", TURNS, _shared(31, full=OWNED))
    assert set((ledger.load_baseline_listing(lever["snap_dir"]) or {}).get("entries", {})) == set(OWNED)
