"""No dollar figure is shown for full-file writes: nothing measures how many could have been edits."""
import json
import sys
from pathlib import Path
from types import SimpleNamespace

from test_savings_card_young_install import measure  # noqa: F401

ROOT = Path(__file__).resolve().parents[1] / "skills" / "token-optimizer"
sys.path.insert(0, str(ROOT / "scripts"))
from _measure import next_actions  # noqa: E402

OLD_SUMMARY = {
    "period_days": 30, "total_cost_usd": 10.0, "total_events": 1, "by_category": {}, "daily_avg_usd": 0.33,
    "output_waste": {"cost_saved_usd": 29.70, "avoidable_writes": 870, "writes": 2903},
    "structural_potential": {"cost_saved_usd": 10.0, "unused_skills": 2},
}


def test_a_summary_stored_by_an_older_version_shows_no_figure(measure, monkeypatch, capsys):
    monkeypatch.setattr(measure, "_get_merged_savings", lambda **kw: json.loads(json.dumps(OLD_SUMMARY)))
    monkeypatch.setattr(measure, "_counted_cumulative_summary", lambda **kw: {"available": False})
    monkeypatch.setattr(measure, "_savings_since_install", lambda: {"days": 90})
    monkeypatch.setattr(measure, "_install_date", lambda: None)
    measure.savings_report()
    out = capsys.readouterr().out
    assert "~$10.00/mo structural" in out
    assert "29.70" not in out and "Edit" not in out and "39.70" not in out


def test_next_does_not_offer_it(tmp_path):
    facade = SimpleNamespace(SNAPSHOT_DIR=tmp_path, _get_merged_savings=lambda days: OLD_SUMMARY)
    assert "writes" not in [a["id"] for a in next_actions.build(facade, show_all=True)["actions"]]


def test_no_page_or_command_reads_the_figure(measure):
    assert not hasattr(measure, "_estimate_output_waste")
    for name in ("assets/dashboard.html", "scripts/measure.py", "scripts/_measure/savings.py", "scripts/_measure/next_actions.py"):
        assert "output_waste" not in (ROOT / name).read_text(encoding="utf-8"), name
