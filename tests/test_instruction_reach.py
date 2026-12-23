"""What must be searched before a skill description is hidden everywhere.

KNOWN-BAD CONTROL: on 4ad248c1 every "keeps" test here fails, because the skill
was cut. The first test shows the same setup does cut when nothing names it.
Synthetic fixtures only.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time

import pytest

from tests.test_skill_listing_delivery import _make_env, slp  # puts the scripts folder on sys.path
from _measure import cleanup_targets

RAW = '{\n  "theme": "dark",\n  "skillOverrides": {\n    "user-pinned-workflow": "on"\n  }\n}\n'
NAMED, UNNAMED = "quarterly-chart-renderer", "legacy-invoice-formatter"
RULE = f"# Finance\n\nBoard numbers: always use the {NAMED} skill.\n"


@pytest.fixture
def setup(tmp_path, monkeypatch, aged_by_mtime):
    return _make_env(tmp_path, monkeypatch, raw_settings=RAW)


def cut(env):
    return set(slp.apply_policy(env["measure"], automatic=False, cwd=env["work_dir"])["owned_keys"])


def worked_in(env, folder, *, record_name=None):
    """A session transcript that says Claude worked in ``folder``."""
    encoded = record_name or "".join(c if c.isalnum() else "-" for c in str(folder))
    pdir = env["claude_dir"] / "projects" / encoded
    pdir.mkdir(parents=True, exist_ok=True)
    row = {"type": "user", "cwd": str(folder), "timestamp": "2026-01-01T00:00:00Z",
           "message": {"role": "user", "content": "hello"}}
    (pdir / "s.jsonl").write_text(json.dumps({"type": "summary"}) + "\n" + json.dumps(row) + "\n", encoding="utf-8")


def plugin(env, *, present):
    root = env["claude_dir"] / "plugins" / "cache" / "shop" / "helper" / "1.0.0"
    root.parent.mkdir(parents=True)
    if present:
        root.mkdir()
    (env["claude_dir"] / "plugins" / "installed_plugins.json").write_text(json.dumps(
        {"version": 2, "plugins": {"helper@shop": [{"scope": "user", "installPath": str(root)}]}}))


def test_unused_skills_that_nothing_names_are_still_shortened(setup):
    plugin(setup, present=True)
    assert cut(setup) == {NAMED, UNNAMED}


def test_failed_reference_scan_keeps_every_description(setup):
    plugin(setup, present=False)
    assert cut(setup) == set()


def test_unreadable_instructions_keep_every_description(setup, monkeypatch):
    (setup["claude_dir"] / "CLAUDE.md").write_text(RULE)
    real = type(setup["claude_dir"]).read_text

    def denied(self, *args, **kwargs):
        if self.name == "CLAUDE.md":
            raise PermissionError(13, "denied", str(self))
        return real(self, *args, **kwargs)

    monkeypatch.setattr(type(setup["claude_dir"]), "read_text", denied)
    assert cut(setup) == set()


@pytest.mark.parametrize("where", ["CLAUDE.md", "CLAUDE.local.md", ".claude/CLAUDE.md",
                                   ".claude/rules/money.md", ".claude/agents/cfo.md"])
def test_another_projects_instructions_keep_the_skill(setup, tmp_path, where):
    other = tmp_path / "finance"
    target = other / where
    target.parent.mkdir(parents=True)
    target.write_text(RULE)
    worked_in(setup, other)
    assert cut(setup) == {UNNAMED}


def test_project_known_only_from_the_claude_config_keeps_the_skill(setup, tmp_path):
    other = tmp_path / "finance"
    other.mkdir()
    (other / "CLAUDE.md").write_text(RULE)
    (setup["measure"].HOME / ".claude.json").write_text(json.dumps({"projects": {str(other): {}}}))
    assert cut(setup) == {UNNAMED}


def test_imported_instruction_file_keeps_the_skill(setup, tmp_path):
    other = tmp_path / "finance"
    (other / "docs").mkdir(parents=True)
    (other / "CLAUDE.md").write_text("# Finance\n\nSee @docs/money.md for numbers.\n")
    (other / "docs" / "money.md").write_text("Loop back: @../CLAUDE.md\n\n" + RULE)
    worked_in(setup, other)
    assert cut(setup) == {UNNAMED}


def test_our_own_entry_does_not_count_as_a_mention_when_home_is_a_project(setup):
    """Working in the home folder must not make yesterday's cut look like a reference."""
    worked_in(setup, setup["measure"].HOME)
    first = cut(setup)
    assert first == {NAMED, UNNAMED}
    assert cut(setup) == first


@pytest.mark.parametrize("line", ["Fertig \U0001F389", "Caf\u00e9 \u2014 today"])
def test_our_own_entry_does_not_count_as_a_mention_beside_special_characters(tmp_path, monkeypatch, aged_by_mtime, line):
    """settings.json is looked up as a whole in the searched text, so that text must stay in one piece."""
    raw = RAW.replace('"theme": "dark"', '"theme": "dark",\n  "statusMessage": "%s"' % line)
    env = _make_env(tmp_path, monkeypatch, raw_settings=raw)
    other = tmp_path / "finance"
    other.mkdir()
    (other / "CLAUDE.md").write_text(line + "\n", encoding="utf-8")
    worked_in(env, other)
    first = cut(env)
    assert first == {NAMED, UNNAMED}
    assert line in (env["claude_dir"] / "settings.json").read_text(encoding="utf-8")
    assert cut(env) == first


def test_deleted_project_and_transcript_without_a_folder_are_ignored(setup, tmp_path):
    from _measure import instruction_reach
    worked_in(setup, tmp_path / "gone")
    assert cut(setup) == {NAMED, UNNAMED}
    pdir = setup["claude_dir"] / "projects" / "odd"
    pdir.mkdir()
    (pdir / "s.jsonl").write_text('not json "cwd"\n{"cwd": 7}\n["cwd"]\n')
    assert instruction_reach.known_projects(setup["measure"], strict=True) == []


@pytest.mark.parametrize("owner,named", [(NAMED, False), ("", True), (UNNAMED, True)])
def test_the_list_without_a_check_of_its_own_knows_who_owns_a_text(tmp_path, owner, named):
    import skill_listing_classify as classify
    (tmp_path / NAMED).mkdir()
    (tmp_path / NAMED / "SKILL.md").write_text(f"---\nname: {NAMED}\ndescription: Draws charts.\n---\n")
    entry = classify.classify_skills(
        components={"skills": {"names": [NAMED]}}, coverage={}, used_dirs=set(), skills_root=tmp_path,
        docs={None: "", (owner, 0): f"use {NAMED}"})["entries"][0]
    assert ("referenced_in_instructions" in entry["keep_reasons"]) is named


def test_approved_cleanup_sees_other_projects_too(setup, tmp_path):
    other = tmp_path / "finance"
    other.mkdir()
    (other / "CLAUDE.md").write_text(RULE)
    worked_in(setup, other)
    docs = cleanup_targets.dependencies(setup["measure"], {})
    assert cleanup_targets._referenced(docs, NAMED)
    assert not cleanup_targets._referenced(docs, UNNAMED)


@pytest.mark.skipif(os.name == "nt", reason="cp -p is a POSIX command")
def test_skill_copied_today_with_its_old_dates_is_new(tmp_path):
    """Real dates, no fixture: the copy keeps a 200-day-old modification date."""
    import skill_listing_classify as classify
    from datetime import datetime, timezone
    from _measure import apply_safe
    source = tmp_path / "Downloads" / "boardpack"
    source.mkdir(parents=True)
    (source / "SKILL.md").write_text("---\nname: boardpack\n---\n")
    old = time.time() - 200 * 86400
    os.utime(source / "SKILL.md", (old, old))
    os.utime(source, (old, old))
    subprocess.run([shutil.which("cp"), "-pR", str(source), str(tmp_path / "boardpack")], check=True)
    copy = tmp_path / "boardpack"
    assert copy.stat().st_mtime < time.time() - 199 * 86400
    now = datetime.now(timezone.utc)
    assert not classify._skill_age_ok(copy, copy / "SKILL.md", now=now, window_days=30)
    assert not apply_safe._old_enough(copy)
