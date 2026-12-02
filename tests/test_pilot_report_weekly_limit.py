"""pilot-report shows the same weekly-limit figure as the dashboard card."""
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
ASSETS = REPO / "skills" / "token-optimizer" / "assets"
sys.path.insert(0, str(SCRIPTS))

from _measure import pilot_report  # noqa: E402

ESC = ("const esc = x => String(x == null ? '' : x).replace(/[&<>\"']/g, "
       "c => ({'&':'&amp;','<':'&lt;','>':'&gt;','\"':'&quot;',\"'\":'&#39;'}[c]));\n")


def card_html(savings):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node required to execute the dashboard renderer")
    script = (ESC + (ASSETS / "savings_story.js").read_text(encoding="utf-8") + "\n" +
              (ASSETS / "weekly_limit_card.js").read_text(encoding="utf-8") +
              "\nconst data = JSON.parse(process.argv[2]);\nprocess.stdout.write(weeklyLimitCardHtml(data, ''));")
    result = subprocess.run([node, "-", json.dumps({"savings": savings})], input=script,
                            capture_output=True, text=True, encoding="utf-8", check=True)
    return result.stdout


def collect_with_payload(monkeypatch, savings):
    monkeypatch.setattr(pilot_report, "_dashboard", lambda _facade, _days: savings)
    monkeypatch.setattr(pilot_report, "_install", lambda _facade: (None, None))
    monkeypatch.setattr(pilot_report, "_routing", lambda _facade: {"on": False, "since": None})
    monkeypatch.setattr(pilot_report, "_trims", lambda _facade, _data: None)
    monkeypatch.setattr(pilot_report, "_nudges", lambda _facade: {"followed": None, "total": None})
    return pilot_report.collect(object())


def test_the_same_payload_gives_the_card_and_report_the_same_numbers(monkeypatch):
    savings = {
        "overall_headline": {"usd": 800.0},
        "since_install": {"install_date": "2026-03-03", "total_usd": 100.0, "spend_usd": 10000.0},
    }
    html = card_html(savings)
    report = collect_with_payload(monkeypatch, savings)
    text = "\n".join(pilot_report.render(report))

    assert "+13 hours" in html
    assert "+8% more work" in html
    assert report["weekly_limit"]["label"] == "+13 hours"
    assert report["weekly_limit"]["pct"] == 8.0
    assert ("Weekly limit since install: +13 hours of work in every weekly limit "
            "(about +8% more work, estimated)") in text
    assert "Capacity since install: not measured yet" not in text


@pytest.mark.parametrize("savings", [
    {"since_install": {"total_usd": 0.0, "spend_usd": 10000.0}},
    {"since_install": {"total_usd": 800.0, "spend_usd": 0.0}},
    {"since_install": {"total_usd": 800.0}},
    {"since_install": {"spend_usd": 10000.0}},
    {"since_install": {"total_usd": 5.0, "spend_usd": 10000.0}},
])
def test_missing_zero_or_too_small_figures_stay_unmeasured(monkeypatch, savings):
    report = collect_with_payload(monkeypatch, savings)
    assert report["weekly_limit"] is None
    assert "Capacity since install: not measured yet" in "\n".join(pilot_report.render(report))


def test_the_since_install_total_is_used_when_no_headline_exists(monkeypatch):
    savings = {"since_install": {"total_usd": 800.0, "spend_usd": 10000.0}}
    report = collect_with_payload(monkeypatch, savings)
    assert report["weekly_limit"]["label"] == "+13 hours"
