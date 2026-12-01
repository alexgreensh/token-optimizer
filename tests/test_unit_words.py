"""Every percentage names its unit, and the unit comes from the data."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"))

import pytest  # noqa: E402
from test_savings_story_render import full, limits_card, ok_transformation, runway, story  # noqa: E402
from _measure import baseline_provenance as bp  # noqa: E402


def _html(unit):
    s = full()
    s["before_after"] = dict(ok_transformation(), session_weight_pool={"work_unit": unit} if unit else None)
    s["capacity_gain"] = {"pct": 17, "kind": "before_after", "window_days": 30, "basis": "your earliest tracked month",
                          **({"unit": unit} if unit else {})}
    return story({"savings": s, "runway": runway()})


@pytest.mark.parametrize("unit,words", [("message", "message"), ("api_call", "API call")])
def test_hero_and_limits_name_the_data_unit(unit, words):
    html = _html(unit)
    assert "Cost per %s vs your earliest tracked month" % words in html
    assert "more work fits in your weekly limit, per %s" % words in limits_card(html)
    assert "cost per %s" % words in limits_card(html)
    assert "api_call" not in html


def test_no_unit_in_the_data_means_no_unit_on_the_hero():
    html = _html(None)
    assert "Cost per message" not in html and "Compared with your earliest tracked month" in html


def test_baseline_label_uses_the_pool_unit():
    class Facade:
        SNAPSHOT_DIR = Path("/nonexistent")
    prov = bp.transformation(Facade, {}, {"anchor_month": "x (2026-01-06 to 2026-02-05)", "work_unit": "api_call"})
    assert "request" not in str(prov.get("versus", "")) and "api_call" not in str(prov)
    assert "every API call this period" in bp.weight_pool_caveat("x", prov, "api_call")
    assert "every message this period" in bp.weight_pool_caveat("x", prov, "message")
