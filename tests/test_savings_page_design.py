"""The Savings page as Alex signed off its shape for 5.13.90: three figures on top, plain words, no cost amounts."""
import copy
import re

import pytest

from test_savings_story_render import ASSETS, base, render_savings

COST = 57.25  # what Token Optimizer itself cost in the window; no figure may be derived from it


def summary(story=True):
    s = copy.deepcopy(base())
    s["action_savings"].update(logged_usd=400.0, reread_usd=14.0, estimated_usd=30.0 - COST, total_usd=443.75, routing_usd=0,
                               estimates_usd={"hint_followed": 30.0, "injected_context": -COST})
    s["since_install"] = {"install_date": "2026-03-03", "days": 90, "total_usd": 4000.0, "spend_usd": 70000.0, "spend_basis": "reference card"}
    s["token_headline"]["total_tokens"] = 59_100_000
    s["overall_headline"] = {"usd": 4392.0, "since": "2026-03-03", "last_correction": {
        "date": "2026-12-24", "delta_usd": -246.07, "reason": "New recorded costs reduced since-install savings."}}
    s["lever_savings"] = {
        "tool_loading": {"status": "ok", "tier": "measured", "events": 2, "tokens_saved": 3000, "cost_saved_usd": 0.01},
        "unused_setup": {"status": "ok", "tier": "measured", "events": 21, "tokens_saved": 118_000_000, "cost_saved_usd": 51.96},
        "keepwarm": {"status": "ok", "tier": "estimated", "events": 3, "cost_saved_usd": 2.0, "avoided_rewrite_usd": 5.33, "ping_cost_usd": 3.33},
    }
    s["by_category"] = {
        "tool_schema_deferral": dict(s["lever_savings"]["tool_loading"]),
        "structural_savings": dict(s["lever_savings"]["unused_setup"], label="Unused-setup trims"),
    }
    s["action_savings"]["estimates_usd"]["keepwarm_estimated"] = 2.0
    s["action_savings"]["estimated_usd"] += 2.0
    s["lever_savings"]["listing_trim"] = {"status": "not_measured"}
    if not story:
        s.pop("session_effect")
    return s


def page(story=True):
    return render_savings(summary(story), extra={"runway": {"windows": [{"key": "seven_day", "used_pct": 83}]}})


def text(html):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))


def top(html):
    """The hero card above its fold, without the hover cards."""
    hero = html.split('class="card st-hero"')[1].split("<details")[0]
    return re.sub(r'<span class="st-tipcard".*?</span></span>', "", hero, flags=re.S)


@pytest.mark.parametrize("story", [True, False])
def test_the_hero_is_three_figures_with_their_window(story):
    hero = top(page(story))
    assert "What Token Optimizer saved" in hero and "st-mega__row--hero" in hero
    assert len(re.findall(r'class="st-mega st-mega--(?:usd|tok)', hero)) == 3
    labels = re.findall(r'st-mega__unit">([^<]+)<', hero)
    assert [re.sub("^tokens? ", "", x) for x in labels] == ["saved since you installed", "saved in the last 30 days", "kept out of context in 30 days"]


@pytest.mark.parametrize("story", [True, False])
def test_no_cost_amount_and_no_jargon(story):
    words = text(page(story))
    assert not re.search(r"own costs?|what stays|\u00d7\s?[01]\.\d|API-price model|pings \$", words, re.I)
    for leak in ("57.25", "$57 ", "246.07", "3.33"):
        assert leak not in words, leak
    assert "\u2014" not in words and "-$" not in words


@pytest.mark.parametrize("story", [True, False])
def test_the_weekly_card_shows_hours_once(story):
    html = page(story)
    assert html.count("Your weekly limit lasts longer") == 1 and "+11 hours" in html
    assert "legacy-runway" not in html


def test_the_reread_card_is_a_share_of_the_net_total_on_the_hero():
    html = page()
    month = re.search(r'st-tip-total">(\$[\d,]+)<', html)[1]
    assert f"$14 of your {month} came from re-reads avoided" in html


def test_counted_features_lead_and_the_rest_wait_in_a_fold():
    card = page().split('data-card="lever-savings"')[1]
    seen, folded = card.split("<details", 1)
    assert re.findall(r'data-lever="(\w+)"', seen) == [
        "structural_savings", "routing", "hint_followed", "rereads",
        "class_premium", "keepwarm", "tool_loading",
    ]
    assert "not measured yet" not in seen and "TOKEN_OPTIMIZER_" not in seen
    assert "not measured yet" in folded


def test_every_class_the_hero_needs_has_a_style():
    css = (ASSETS / "dashboard.html").read_text(encoding="utf-8")
    for name in ("st-mega__row--hero", "st-limits-card--week", "st-table__folds", "st-unsure"):
        assert "." + name in css, name
    assert "st-three" not in css
