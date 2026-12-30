"""The state maps cover all saved state, and the check that says so can see a gap."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import check_state_maps as maps  # noqa: E402


def test_every_saved_state_is_on_a_complete_map():
    problems = maps.check()
    assert not problems, "map it in docs/state-machines/, or list it in NOT_OURS:\n" + "\n".join(problems)


def test_a_new_table_and_a_new_state_file_are_seen(tmp_path):
    folder = tmp_path / maps.PYTHON[0]
    folder.mkdir(parents=True)
    (folder / "new.py").write_text(
        '"""Prose about `ignored.json`."""\n'
        'A = "CREATE TABLE IF NOT EXISTS brand_new (x)"\nB = "brand-new.lock"\nC = "package.json"\n')
    assert set(maps.saved_names(tmp_path)) == {"brand_new", "brand-new.lock"}


def test_a_dead_end_and_an_unreachable_state_are_seen():
    text = "```mermaid\nstateDiagram-v2\n  [*] --> A\n  A --> STUCK: fails\n  LOST --> A\n  A --> DONE\n  DONE --> [*]\n```"
    assert maps.diagram_gaps(text) == ["diagram 1: LOST cannot be reached", "diagram 1: STUCK has no way out"]


def test_a_computed_name_and_spaced_sql_are_seen(tmp_path):
    folder = tmp_path / maps.PYTHON[0]
    folder.mkdir(parents=True)
    (folder / "new.py").write_text('A = f"{home}/hint-{sid}.json"\nB = "CREATE  TABLE\\n  IF NOT EXISTS spaced (x)"\nC = f"{sid}.json"\n')
    assert set(maps.saved_names(tmp_path)) == {"hint-*.json", "spaced"}


def test_another_files_entry_does_not_cover_a_computed_name(tmp_path):
    code = tmp_path / maps.PYTHON[0]
    code.mkdir(parents=True)
    (code / "new.py").write_text('A = f"{home}/hint-{sid}.json"\n')
    folder = tmp_path / maps.MAPS
    folder.mkdir(parents=True)
    (folder / "README.md").write_text("[a](a.md)")
    (folder / "DEFECTS.md").write_text("")
    for text, gap in (("`other-hint-cache.json`", True), ("`<data>/hint-<sid>.json`", False)):
        (folder / "a.md").write_text(text)
        assert any("hint-*.json" in p for p in maps.check(tmp_path)) is gap


def test_a_declared_state_without_arrows_is_seen():
    text = '```mermaid\nstateDiagram-v2\n  state "Left over" as LOST\n  [*] --> A\n  A --> [*]\n```'
    assert maps.diagram_gaps(text) == ["diagram 1: LOST cannot be reached", "diagram 1: LOST has no way out"]


def test_an_open_defect_is_seen_in_either_table(tmp_path):
    folder = tmp_path / maps.MAPS
    folder.mkdir(parents=True)
    (folder / "README.md").write_text("")
    (folder / "DEFECTS.md").write_text("| 1 | D1 | OPEN |\n| **D18** | **OPEN** | P2 |\n| **D19** | **FIXED** | P2 |\n")
    assert [p for p in maps.check(tmp_path) if "open defect" in p] == [
        "DEFECTS.md: open defect: | 1 | D1 | OPEN |", "DEFECTS.md: open defect: | **D18** | **OPEN** | P2 |"]
