"""Removing a duplicate rule is only free when the copy that stays is really read, by everyone who reads this file.

Two ways it was not: the other copy sat in an HTML comment (Claude Code strips those) or in an
excluded file, and the other copy was private while this file is shared through git.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from tests.test_instruction_audit import (
    _DUP_PARA_1 as PRIVATE, _DUP_PARA_2 as SHARED, _setup_mac_shaped_instruction_profile, apply_safe, ia, measure,
)

pytestmark = pytest.mark.usefixtures("aged_by_mtime")


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    return _setup_mac_shaped_instruction_profile(tmp_path, monkeypatch)


def _offers(path=None):
    plan = apply_safe.build_plan(measure)
    return plan, [i for i in plan["items"] if i["kind"] == "dedupe_instructions" and (path is None or i["target_scope"]["path"] == str(path))]


def _git(folder, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=str(folder), check=True, capture_output=True)


def _share(folder):
    _git(folder, "init", "-q")
    _git(folder, "add", "-A")
    _git(folder, "commit", "-qm", "one")


# ---------------------------------------------------------------- the other copy is not read

@pytest.mark.parametrize("text, live", [
    ("<!-- moved\n\n{}\n\n-->\n", False),
    ("<!-- {} -->\n", False),
    ("<!-- never closed\n\n{}\n", False),
    ("Some words <!-- then a comment\n\n{}\n\n-->\n", False),
    ("<!--\n```\n\n{}\n\n```\n-->\n", False),
    ("<!-- a --> <!-- b\n\n{}\n\n-->\n", False),
    ("```\nx\n````\n<!-- after the fence\n\n{}\n\n-->\n", False),
    ("{}\n", True),
    ("<!-- a note\n\nmore -->\n\n{}\n", True),
    ("Write `<!--` to open a comment.\n\n{}\n", True),
    ("```html\n<!-- example\n```\n\n{}\n", True),
    ("Use ```x``` inline.\n\n{}\n", True),
])
def test_only_text_the_model_reads_is_a_live_copy(text, live):
    blocks = ia.split_markdown_blocks(text.format(PRIVATE))
    found = [b for b in blocks if not b["blank"] and not b["protected"] and b["hash"] == ia.sha256_text(PRIVATE)]
    assert bool(found) is live
    assert "".join(b["raw"] for b in blocks) == text.format(PRIVATE)


@pytest.mark.parametrize("hidden", [True, False])
def test_a_rule_whose_other_copy_is_commented_out_stays(env, hidden):
    env["global_md"].write_text("# Global\n\n" + ("<!-- moved to the app\n\n%s\n\n-->\n" if hidden else "%s\n") % PRIVATE, encoding="utf-8")
    plan, offers = _offers()
    assert apply_safe.apply(measure, plan, [i["id"] for i in offers], apply_safe.plan_token(offers))["ok"]
    text = env["project_md"].read_text(encoding="utf-8")
    assert (PRIVATE in text) is hidden
    assert SHARED not in text


def test_a_rule_whose_other_copy_is_in_an_excluded_file_stays(env):
    settings = json.loads(measure.SETTINGS_PATH.read_text(encoding="utf-8"))
    settings["claudeMdExcludes"] = ["**/{nothing,.claude}/CLAUDE.md"]
    measure.SETTINGS_PATH.write_text(json.dumps(settings), encoding="utf-8")
    hashes = {h for i in _offers(env["project_md"])[1] for h in i["target_scope"]["paragraph_hashes"]}
    assert hashes == {ia.sha256_text(SHARED)}


# ---------------------------------------------------------------- the file is shared, the other copy is not

def test_a_shared_file_first_gives_up_only_what_its_own_repository_keeps(env):
    _share(env["ancestor_md"].parent)
    plan, (offer,) = _offers(env["project_md"])
    assert offer["target_scope"]["paragraph_hashes"] == [ia.sha256_text(SHARED)]
    assert offer["default_selected"] and "same repository" in offer["basis"]
    assert apply_safe.apply(measure, plan, [offer["id"]], apply_safe.plan_token([offer]))["ok"]

    _, (offer,) = _offers(env["project_md"])            # what is left is only in the person's own file
    assert offer["target_scope"]["paragraph_hashes"] == [ia.sha256_text(PRIVATE)]
    assert offer["default_selected"] is False
    assert "shared through git" in offer["label"] and str(Path("~/.claude/CLAUDE.md")) in offer["basis"]
    assert "teammates, CI and cloud sessions no longer get these rules" in offer["basis"]
    assert "zero loss" not in offer["basis"]


def test_a_plain_yes_leaves_the_shared_rule_and_a_named_yes_takes_it(env, capsys):
    _share(env["project_md"].parent)                    # neither other copy is in this repository
    before = env["project_md"].read_bytes()
    assert apply_safe.main(measure, ["--json"]) == 0
    plan = json.loads(capsys.readouterr().out)
    offer = next(i for i in plan["items"] if i.get("path") == str(env["project_md"]))
    assert offer["default_selected"] is False
    apply_safe.main(measure, ["--yes", "--json", "--token", plan["token"]])
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["ok"], receipt                       # the other offers are not held up by this one
    assert env["project_md"].read_bytes() == before

    assert apply_safe.main(measure, ["--json", "--only", offer["id"]]) == 0
    named = json.loads(capsys.readouterr().out)
    assert apply_safe.main(measure, ["--yes", "--json", "--token", named["token"], "--only", offer["id"]]) == 0
    assert PRIVATE not in env["project_md"].read_text(encoding="utf-8")


@pytest.mark.parametrize("ignored", [True, False])
def test_an_ignored_file_is_not_shared_and_a_new_one_is(env, ignored):
    repo = env["project_md"].parent
    env["project_md"].write_text("# App\n", encoding="utf-8")      # so only the private file has the other copy
    if ignored:
        (repo / ".gitignore").write_text("CLAUDE.local.md\n", encoding="utf-8")
    _git(repo, "init", "-q")
    _, (offer,) = _offers(env["local_md"])
    assert offer["default_selected"] is ignored


def test_a_repository_git_cannot_answer_for_counts_as_shared(env, monkeypatch):
    _share(env["ancestor_md"].parent)
    monkeypatch.setenv("PATH", "/nonexistent")
    _, (offer,) = _offers(env["project_md"])
    assert offer["default_selected"] is False
