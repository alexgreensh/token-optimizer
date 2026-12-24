"""A saving never shows below zero, on any surface (Alex, 2026-12-23).

Only the text is floored, and only after netting: the ledger, the JSON and the
brakes keep the signed amount, and a total is the floor of the net, never the sum
of floored lines, which would hide what Token Optimizer itself cost.
"""
import copy
import json
from pathlib import Path
import re

import pytest

from test_action_savings_components import measure  # noqa: F401  (fixture)
from test_savings_render import render
from test_savings_story_render import ASSETS, ESC, STORY, _node, base, story
from _measure import (counted_closes, counted_headline, headline, keepwarm_economics,  # noqa: E402
                      lever_savings, pilot_report, savings_headline)

REPO = Path(__file__).resolve().parents[1]
MINUS = re.compile(r"(?:[-\u2212]|&minus;)\s?\$|\$\s?[-\u2212]|net loss|[Ee]xtra cost|[Nn]et change", re.I)


def summary(measure, logged, cost):  # noqa: F811
    """`logged` dollars of measured savings, and keep-warm that cost `cost` more than it saved."""
    s = {"period_days": 30, "total_cost_usd": logged, "total_tokens": 1000, "total_events": 5, "by_category": {},
         "daily_avg_usd": logged / 30, "keepwarm_estimated": {"events": 2, "cost_saved_usd": -cost}}
    s["action_savings"] = measure._action_savings_components(s, {"available": True, "reread_usd": 0})
    return s


def page(measure, logged, cost):  # noqa: F811
    s = base()
    s.update(action_savings=summary(measure, logged, cost)["action_savings"], since_install={}, structural_potential={},
             model_routing={}, keepwarm_estimated={"events": 2, "cost_saved_usd": -cost})
    return story({"runtime": "claude", "savings": s})


def terminal(measure, monkeypatch, capsys, logged, cost):  # noqa: F811
    source = summary(measure, logged, cost)
    monkeypatch.setattr(measure, "_get_merged_savings", lambda **kw: copy.deepcopy(source))
    monkeypatch.setattr(measure, "_counted_cumulative_summary", lambda **kw: {"available": True, "reread_usd": 0, "reread_tokens": 0})
    monkeypatch.setattr(measure, "_savings_since_install", lambda: {"days": 90})
    monkeypatch.setattr(measure, "_install_date", lambda: None)
    measure.savings_report()
    return capsys.readouterr().out


def pilot(monkeypatch, logged, cost):
    monkeypatch.setattr(pilot_report, "_dashboard", lambda f, days: {
        "since_install": {"all_in": {"measured_usd": logged, "estimated_usd": -cost, "routing_usd": 0}},
        "action_savings": {"logged_usd": logged, "estimated_usd": -cost}})
    return pilot_report.collect(object())


def balance(usd, delta=None):
    correction = delta and {"date": counted_headline._today().isoformat(), "delta_usd": delta, "reason": "A recount."}
    return {"usd": usd, "tokens": 0, "since": "2026-11-01", "held_days": 0, "last_correction": correction}


def test_ten_saved_and_four_spent_is_six_everywhere(measure, monkeypatch, capsys):  # noqa: F811
    s = summary(measure, 10.0, 4.0)
    assert s["action_savings"]["net_total_usd"] == 6 and s["action_savings"]["display"]["total_cents"] == 600
    assert savings_headline.build(s)["usd_30d"] == 6
    out = terminal(measure, monkeypatch, capsys, 10.0, 4.0)
    assert "= ALL IN: ~$6.00/mo" in out and "Costs are already taken off the total." in out
    assert "Keep-warm net, last 30 days: $0 " in out and not MINUS.search(out)
    html = page(measure, 10.0, 4.0)
    assert re.search(r'st-tip-total">\$6<', html) and "$10.00" in html and not MINUS.search(html)
    assert "Costs are already taken off the total." in html
    old = render(s)  # the page of an older payload
    assert '"savings-amount">$6.00<' in old and not MINUS.search(old)
    text = "\n".join(pilot_report.render(pilot(monkeypatch, 10.0, 4.0)))
    assert "Saved since install: $6.00" in text and "measured $10.00 / estimated $0.00" in text and not MINUS.search(text)


def test_a_payload_without_a_total_still_nets_before_the_floor():
    s = {"period_days": 30, "total_cost_usd": 10.0, "attachment_waste_estimated": {"events": 1, "cost_saved_usd": -4.0}}
    html = render(s)
    assert '"savings-amount">$6.00<' in html and not MINUS.search(html)


def test_a_total_below_zero_shows_zero_and_is_stored_as_it_is(measure, monkeypatch, capsys):  # noqa: F811
    s = summary(measure, 4.0, 10.0)
    assert s["action_savings"]["net_total_usd"] == -6 and s["action_savings"]["display"]["total_cents"] == -600
    line = savings_headline.build(s)
    assert line["usd_30d"] == -6 and line["display"]["short"] == "Saved $0 in the last 30 days"
    out = terminal(measure, monkeypatch, capsys, 4.0, 10.0)
    assert "= ALL IN: ~$0.00/mo" in out and not MINUS.search(out)
    html = page(measure, 4.0, 10.0)
    assert re.search(r'st-tip-total">\$0<', html) and not MINUS.search(html)
    old = render(s)
    assert '"savings-amount">$0.00<' in old and not MINUS.search(old)
    report = pilot(monkeypatch, 4.0, 10.0)
    assert report["saved_since_install_usd"] == report["saved_7d_usd"] == -6
    assert report["capacity_pct"] is None and report["capacity_alt"] is None  # no capacity claim at a loss
    text = "\n".join(pilot_report.render(report))
    assert "Saved since install: $0.00" in text and not MINUS.search(text)


@pytest.mark.parametrize("overall", [True, False])
def test_the_since_install_line(overall):
    out = counted_headline._headline(balance(-6.0), "u", overall=overall)
    assert out["usd"] == -6.0 and out["display"]["short"].startswith("Saved $0 since ") and not MINUS.search(out["display"]["long"])
    # The status line never reads as a drop; the correction stays in the data and its reason in the long form.
    fixed = counted_headline._headline(balance(100.0, -31.0), "u", overall=overall)
    assert re.fullmatch(r"Saved \$100 since [A-Za-z0-9 ]+", fixed["display"]["short"])
    assert fixed["last_correction"]["delta_usd"] == -31.0 and fixed["last_correction"]["reason"] in fixed["display"]["long"]


def test_the_since_install_command(monkeypatch, capsys):
    monkeypatch.setattr(counted_closes, "total", lambda db: balance(-6.0))
    monkeypatch.setattr(counted_closes, "total_overall", lambda db: {"estimated_usd": -3.0, "last_30d_usd": -2.0})
    monkeypatch.setattr(counted_closes, "corrections", lambda db, today: [{"date": "2026-12-01", "delta_usd": -4.0, "reason": "A recount."}])
    assert counted_headline.main(object(), []) == 0
    out = capsys.readouterr().out
    assert out.count("$0") == 3 and "$4.00 lower" in out and not MINUS.search(out)
    assert counted_headline.main(object(), ["--json"]) == 0
    assert json.loads(capsys.readouterr().out)["usd"] == -6.0


def test_each_saving_line(capsys):
    import cache_ttl_policy, mcp_cache_stability, postcompact_reread_savings, postcompact_savings  # noqa: E401,F401
    from _measure import cold_guard, savings
    money = savings._format_cents
    row = {"key": "x", "label": "X", "status": "ok", "events": 1, "tier": "estimated", "cost_saved_usd": -3.5}
    lines = [lever_savings.format_pilot_line(dict(row, avoided_rewrite_usd=1.0, ping_cost_usd=4.5)),
             postcompact_savings.format_pilot_line(row), postcompact_reread_savings.format_pilot_line(row),
             lever_savings._format_display_value(-3.5, "estimated")]
    assert lines[0] == "X: $0.00 (avoided $1.00, pings $4.50) [estimated]"  # what the pings cost stays in sight
    postcompact_savings.print_savings_line({postcompact_savings.SUMMARY_KEY: row}, {postcompact_savings.SUMMARY_KEY: -350}, "/mo", money)
    postcompact_reread_savings.print_savings_line({postcompact_reread_savings.SUMMARY_KEY: row}, {}, "/mo", money)
    cold_guard.print_estimate({cold_guard.ESTIMATE_KEY: row}, {cold_guard.ESTIMATE_KEY: -350}, money, "/mo")
    mcp_cache_stability.print_savings_lines({"by_category": {mcp_cache_stability.MCP_MEASURED_EVENT_TYPE: row},
                                             "cache_prefix_stabilized_estimated": row}, {}, "/mo", money)
    lines += capsys.readouterr().out.splitlines()
    assert len(lines) == 9
    for line in lines:
        assert "$0.00" in line and "3.5" not in line and not MINUS.search(line), line


def test_percentages_and_tokens(capsys):
    pilot_report.print_other_units({"session_weight_pool": {"other_units": [{"unit": "message", "capacity_pct": -12.0}]}})
    assert "no more work for the same budget" in capsys.readouterr().out
    assert "no gain per message" in pilot_report._unit_tail({"capacity_units": {"other_units": [{"unit": "message", "capacity_pct": -12}]}})
    assert "no more work from the same budget" in "\n".join(pilot_report.render({"capacity_pct": -9}))
    assert "no more work for the same budget" in "\n".join(pilot_report.render({"capacity_alt": {"capacity_pct": -9}}))
    from _measure import session_effect
    assert session_effect._pct(-0.04) == "0.0%"
    line = headline.cli_headline({"total_tokens": -400, "removed_tokens": 0, "reread_tokens": 0, "reread_available": True,
                                  "refresh_incomplete_events": 0, "unmeasured_events": 0, "pricing_note": ""}, 30)
    assert line.strip().startswith("0 tokens kept out of context")
    js = ESC + STORY.read_text(encoding="utf-8") + (
        "\nconst f = savingsStoryFmt(); process.stdout.write(JSON.stringify([f.usd(-0.4), f.usd(-9), f.usd(0.4), f.tok(-4000000), savingsCents(-9),"
        " savingsOtherUnits([{unit: 'message', capacity_pct: -12}, {unit: 'api_call', capacity_pct: 5}])]));")
    usd_cents, usd, small, tok, cents, units = json.loads(_node(js, {}))
    assert [usd_cents, usd, small, tok, cents] == ["$0", "$0", "under $1", "0", "$0.00"]
    assert "no gain per message, 5% more work per API call" in units


def test_the_brakes_still_see_the_loss(monkeypatch):
    class Facade:
        class time:
            time = staticmethod(lambda: 100000)

    monkeypatch.setattr(keepwarm_economics, "verified_summary", lambda f, days, now: {"pings": 1, "net_usd": -0.12})
    assert keepwarm_economics.gate_reason(Facade) == "negative-net"
    row = lever_savings._lever_entry("keepwarm", tier="estimated", events=2, tokens_saved=0, cost_saved_usd=-0.8)
    assert row["cost_saved_usd"] == -0.8 and row["is_loss"] is True and row["display_value"] == "$0.00 [estimated]"


# A new surface with its own minus sign turns this red. The two trial files report a comparison the
# person started; a zero there would falsify a measurement.
SURFACES = ["skills/token-optimizer/assets/*.js", "skills/token-optimizer/assets/dashboard.html",
            "skills/token-optimizer/scripts/_measure/*.py", "skills/token-optimizer/scripts/*.py",
            "desktop/token-optimizer-desktop/src/*.ts*", "openclaw/src/dashboard.ts", "opencode/src/dashboard/*.ts",
            "hermes/desktop/token-optimizer-bar/desktop/plugin.js"]
SIGN = re.compile(r"""['"`]-\$|['"][-\u2212]['"] if |\? ?['"]-['"] ?:|['"]&minus;['"]|['"` ]net loss['"` ]|[Ee]xtra cost \$|\$\{[^}]*['"]extra['"]""")


def test_no_surface_formats_a_minus_of_its_own():
    found = []
    for pattern in SURFACES:
        files = [p for p in REPO.glob(pattern) if ".test." not in p.name and not p.name.startswith("holdout")]
        assert files, pattern
        for path in files:
            for number, text in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if SIGN.search(text) and not text.lstrip().startswith(("#", "//", "*")):
                    found.append(f"{path.relative_to(REPO)}:{number}: {text.strip()[:120]}")
    assert not found, "\n".join(found)


def test_the_terminal_names_a_compaction_loss_without_an_amount(capsys):
    from _measure import autocompact_advice
    pool = {'autocompact_window_estimated': {'events': 3}}
    autocompact_advice.print_savings_line(pool, {'autocompact_window_estimated': -412}, '/month', lambda cents: '%.2f' % (cents / 100))
    line = capsys.readouterr().out
    assert 'no saving in this period' in line and '4.12' not in line and 'own cost' not in line
    assert 'extra cost' not in line and '-4.12' not in line and '-$' not in line
