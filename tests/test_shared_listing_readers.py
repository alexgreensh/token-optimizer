"""Meters that read the skill list from a transcript, when the list rode in the system prompt.

The row then says "(no content)". Read as it stands, that looks like a list that shrank to
nothing, and a before/after meter would book the whole list as saved. Synthetic text only.
"""
from __future__ import annotations

import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"))
from _measure import first_call_context, setup_attachment_counter as counter, shared_prefix_savings as line, structural_listing  # noqa: E402

LIST = "\n".join(f"- skill-{i}: " + "words " * 20 for i in range(30)).rstrip()
SECTION = line.SECTION_HEAD + "Use the later one.\n\nAgents:\n- helper: an agent\n\nSkills:\n\n" + LIST
CHANGE = "2026-07-17T10:30:00Z"


def row(at, kind, **fields):
    return {"type": kind, "timestamp": f"2026-07-17T{at}:00Z", **fields}


def listing(at, content):
    return row(at, "attachment", attachment={"type": "skill_listing", "isInitial": True, "content": content,
                                             "names": [f"skill-{i}" for i in range(30)]})


def snapshot(at):
    return row(at, "attachment", attachment={"type": "prompt_snapshot", "systemPrompt": ["core", SECTION]})


def reply(at):
    return row(at, "assistant", requestId="r" + at, message={"id": "m" + at, "model": "m", "usage": {
        "input_tokens": 1, "output_tokens": 1, "cache_read_input_tokens": 90000, "cache_creation_input_tokens": 0}})


def write(path, rows):
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return str(path)


def estimate(text):
    return len(text) // 4


def card(model, prompt):
    return {"input": 1.0, "cache_read": 0.1, "cache_write": 1.25, "cache_write_1h": 2.0, "output": 5.0}


WHOLE = [listing("10:01", LIST), snapshot("10:02"), reply("10:03")]
SHARED = [listing("11:01", "(no content)"), snapshot("11:02"), reply("11:03")]


def test_a_shared_list_is_not_booked_as_a_setup_that_shrank(tmp_path):
    before, after = write(tmp_path / "a", WHOLE), write(tmp_path / "b", SHARED)
    got = counter.measure(counter.read_transcript(before), counter.read_transcript(after), CHANGE,
                          "skill_listing", estimate, card)
    assert (got["calls"], got["read_tokens"]) == (0, 0)


def test_a_list_that_did_shrink_is_still_credited_when_it_is_shared(tmp_path):
    longer = [listing("10:01", LIST + " more" * 400), reply("10:03")]
    before, after = write(tmp_path / "a", longer), write(tmp_path / "b", SHARED)
    got = counter.measure(counter.read_transcript(before), counter.read_transcript(after), CHANGE,
                          "skill_listing", estimate, card)
    assert got["read_tokens"] == 500


def test_the_size_of_a_shared_list_is_its_size_in_the_system_prompt(tmp_path):
    whole, shared = write(tmp_path / "a", WHOLE), write(tmp_path / "b", SHARED)
    assert structural_listing._read_listing(whole) == structural_listing._read_listing(shared) == len(LIST)


def test_a_missing_list_that_nothing_explains_has_no_size(tmp_path):
    assert structural_listing._read_listing(write(tmp_path / "a", [SHARED[0], SHARED[2]])) is None


def test_the_first_request_breakdown_still_shows_the_skills(tmp_path):
    whole, shared = (first_call_context.observe(first_call_context.transcript(write(tmp_path / n, rows)), estimate)
                     for n, rows in (("a", WHOLE), ("b", SHARED)))
    assert whole["components"]["skills"] == shared["components"]["skills"] == estimate(LIST)


def test_rows_stream_in_order_and_few_are_held_back():
    taken = []

    def source():
        for r in SHARED + [reply(f"12:{n:02d}") for n in range(50)]:
            taken.append(r)
            yield r

    stream = line.shared_skills(source())
    first = next(stream)
    assert first["attachment"]["content"] == LIST and len(taken) == 2
    assert [first, *stream][1:] == taken[1:]


def test_a_list_nothing_explains_is_let_go_at_the_first_reply():
    rows = [SHARED[0], reply("11:03"), reply("11:04")]
    assert list(line.shared_skills(iter(rows))) == rows
