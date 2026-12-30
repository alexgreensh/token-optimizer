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
