"""The dashboard shows the same capacity gain pilot-report leads with."""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "skills" / "token-optimizer" / "scripts"))

from _measure import capacity_gain, pilot_report  # noqa: E402


def test_before_after_ratio_wins(monkeypatch):
    monkeypatch.setattr(pilot_report, "_capacity", lambda ba: (21, "your 30 days before install"))
    monkeypatch.setattr(pilot_report, "_capacity_alt", lambda d, days=30: {"capacity_pct": 3})
    gain = capacity_gain.compute({"period_days": 30, "since_install": {"days": 200}})
    assert gain == {"pct": 21, "basis": "your 30 days before install",
                    "window_days": 30, "kind": "before_after", "itemized_pct": 3}


def test_same_budget_formula_when_no_before_after(monkeypatch):
    seen = {}
    monkeypatch.setattr(pilot_report, "_capacity", lambda ba: (None, None))

    def alt(data, days=30):
        seen["days"] = days
        return {"capacity_pct": 53, "basis": "same budget, 1/(1-s) the work"}

    monkeypatch.setattr(pilot_report, "_capacity_alt", alt)
    gain = capacity_gain.compute({"period_days": 30, "since_install": {"days": 12}})
    assert gain["pct"] == 53 and gain["kind"] == "same_budget"
    # A young install is measured over its own life, like pilot-report.
    assert seen["days"] == 12 and gain["window_days"] == 12


def test_nothing_honest_to_show_leaves_payload_alone(monkeypatch):
    monkeypatch.setattr(pilot_report, "_capacity", lambda ba: (None, None))
    monkeypatch.setattr(pilot_report, "_capacity_alt", lambda d, days=30: None)
    payload = {"period_days": 30}
    assert capacity_gain.attach(payload) is payload
    assert "capacity_gain" not in payload


def test_attach_never_raises(monkeypatch):
    def boom(ba):
        raise RuntimeError("bad payload")
    monkeypatch.setattr(pilot_report, "_capacity", boom)
    payload = {"period_days": 30}
    assert capacity_gain.attach(payload) == {"period_days": 30}
    assert capacity_gain.attach(None) is None


def test_real_payload_matches_pilot_report_formula():
    # 35% of spend saved -> +54% (Serge's example rounds to 53-54%).
    payload = {
        "period_days": 30,
        "before_after": {"actual_monthly_usd": 65.0, "transformation_state": "net_negative"},
        "action_savings": {"x": 1},
    }
    gain_alt = pilot_report._capacity_alt(payload, 30)
    gain = capacity_gain.compute(payload)
    if gain_alt is None:
        assert gain is None
    else:
        assert gain["pct"] == gain_alt["capacity_pct"]


def test_dashboard_renders_the_line():
    html = (ROOT / "skills/token-optimizer/assets/dashboard.html").read_text(encoding="utf-8")
    assert "capacityLine(s.capacity_gain)" in html
    assert "more work from the same budget" in html


def test_visible_savings_hero_renders_capacity_gain(tmp_path):
    # The hero card users see is drawn by savings_story.js, not the legacy
    # card in dashboard.html; the capacity number must be in that hero.
    import subprocess
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    js = (root / "skills/token-optimizer/assets/savings_story.js").read_text(encoding="utf-8")
    # esc() is a page global in dashboard.html; stub it for the bare file.
    probe = "function esc(s){return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;');}\n" + js + """
;var out = [savingsCapacityMega({pct: 53, window_days: 30}),
            savingsCapacityMega({pct: 0}), savingsCapacityMega(null),
            savingsCapacityNote({pct: 19, window_days: 30, kind: 'before_after',
              basis: 'your earliest tracked month (fallback window)', itemized_pct: 3, unit: 'message'})];
process.stdout.write(JSON.stringify(out));
"""
    import json, shutil
    import pytest
    node = shutil.which("node")
    if not node:
        pytest.skip("node not installed")
    # A file, not ``node -e``: the script exceeds Windows' 32K command line.
    script = tmp_path / "probe.js"
    script.write_text(probe, encoding="utf-8")
    res = subprocess.run([node, str(script)], capture_output=True, text=True, timeout=30)
    assert res.returncode == 0, res.stderr
    shown, zero, missing, ba = json.loads(res.stdout)
    assert "+53%" in shown and "more work from the same budget, last 30 days" in shown
    assert zero == "" and missing == ""
    assert "Cost per message vs your earliest tracked month (fallback window). This is a difference between two periods, not attributed to Token Optimizer. Token Optimizer itemizes +3% on its own (measured, estimated and routing)." in ba
    # the explanation is its own full-width line (cells stay equal height); the cell keeps the number only
    assert "cache, context" not in ba and "Cost per message" not in shown
    assert "savingsCapacityMega(s.capacity_gain)" in js and "savingsCapacityNote(s.capacity_gain)" in js
