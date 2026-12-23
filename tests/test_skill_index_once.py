"""The skill index is built once per transcript, and handing it on changes no result.

Reading a transcript asks for skill names on every line. Building the index of all
installed skills again each time made a long session about twenty times slower to read.
"""
import json
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import measure  # noqa: E402
import skill_listing_classify  # noqa: E402
from _measure import usage_evidence  # noqa: E402

AT = "2026-12-20T10:00:00.000Z"
COMPONENTS = {
    "skills": {"names": ["review", "draw-chart"], "name_to_dir": {"review": "review", "chart": "draw-chart"}},
    "plugin_skills": {"names": ["pack:lint"]},
    "commands": {"names": ["ops/deploy"]},
    "plugin_commands": {"names": ["pack:ship"]},
}


def user(content, **more):
    return {"type": "user", "timestamp": AT, "message": {"role": "user", "content": content}, **more}


def tool(number, name, given):
    return {"type": "assistant", "timestamp": AT, "requestId": f"r{number}",
            "message": {"id": f"m{number}", "role": "assistant", "model": "claude-opus-5-5",
                        "usage": {"input_tokens": 5, "output_tokens": 5},
                        "content": [{"type": "tool_use", "id": f"t{number}", "name": name, "input": given}]}}


LINES = {
    "slash": user("<command-name>/review</command-name>"),
    "slash alias": user("<command-name>/chart</command-name>"),
    "plugin slash": user("<command-name>/pack:lint</command-name>"),
    "file path": tool(1, "Read", {"file_path": "/x/skills/draw-chart/SKILL.md"}),
    "shell path": tool(2, "Bash", {"command": "python3 /x/skills/review/scripts/a.py"}),
    "skill text": user([{"type": "text", "text": "Base directory for this skill: /x/skills/review"}], isMeta=True),
    "result only": user([{"type": "tool_result", "tool_use_id": "t9", "content": "Launching skill: pack:lint"}]),
    "hook": {"type": "attachment", "timestamp": AT,
             "attachment": {"type": "hook_success", "command": "/x/skills/review/hook.sh"}},
    "nothing": tool(3, "Bash", {"command": "ls -la"}),
}


@pytest.fixture
def parse(tmp_path, monkeypatch):
    built = []
    real = usage_evidence.build_skill_index
    monkeypatch.setattr(usage_evidence, "build_skill_index", lambda comp: built.append(1) or real(comp))
    path = tmp_path / "00000000-0000-4000-8000-000000000001.jsonl"
    path.write_text("".join(json.dumps(line) + "\n" for line in LINES.values()), encoding="utf-8")

    def run(components):
        built.clear()
        monkeypatch.setattr(measure, "_cached_measure_components", lambda: components)
        return measure._parse_session_jsonl(str(path))["skills_used"], len(built)
    return run


def test_a_transcript_builds_the_index_once_and_finds_every_use(parse):
    used, built = parse(COMPONENTS)
    assert built == 1
    assert used == {"review": 4, "draw-chart": 2, "pack:lint": 2}


def test_another_inventory_gives_another_result(parse):
    parse(COMPONENTS)
    used, built = parse({"skills": {"names": ["review"]}})
    assert (used, built) == ({"review": 4}, 1)


@pytest.mark.parametrize("name", LINES)
def test_a_handed_on_index_gives_the_same_answer(name):
    line, idx = LINES[name], usage_evidence.build_skill_index(COMPONENTS)
    assert usage_evidence.extract_indirect_skills(line, COMPONENTS, set(), idx) == \
        usage_evidence.extract_indirect_skills(line, COMPONENTS, set())
    for command, _ in usage_evidence.extract_slash_commands(line, idx["subdir_cmds"]):
        found = usage_evidence.resolve_slash_targets(command, COMPONENTS)
        assert found and usage_evidence.resolve_slash_targets(command, COMPONENTS, idx=idx) == found


def test_the_check_for_shortened_skills_builds_the_index_once(monkeypatch):
    built = []
    real = usage_evidence.build_skill_index
    monkeypatch.setattr(usage_evidence, "build_skill_index", lambda comp: built.append(1) or real(comp))
    found = skill_listing_classify.detect_shortened_skill_invocations(LINES.values(), ["draw-chart"], COMPONENTS)
    assert (found["invoked"], len(built)) == (["draw-chart"], 1)
