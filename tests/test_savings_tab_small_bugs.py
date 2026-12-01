"""Savings tab: shown parts add to the shown total, two token counts are told apart, nothing is cut off."""
import re

import pytest

from test_savings_story_render import ASSETS, call, full, story


def _split(logged, routing):
    s = full()
    s["structural_detail"] = {}
    s["action_savings"].update(logged_usd=logged, class_premium_usd=0, reread_usd=0, estimated_usd=0, estimates_usd={})
    s["model_routing"]["realized_cost_usd"] = routing
    return {"savings": s}


def _tip(out):
    tip = out.split('id="st-tip-total"')[1]
    return tip[:tip.index("At API prices")]


# (10.60, 20.60): 31.20 shows 31; rounding each alone gives 11 + 21 = 32, the larger remainder wins the odd dollar
# and a tie goes to the first part. (10.40, 20.30): 30.70 shows 31; each alone gives 10 + 20 = 30.
@pytest.mark.parametrize("logged, routing, parts, total", [
    (10.60, 20.60, (11, 20), 31), (10.40, 20.30, (11, 20), 31), (10.00, 20.00, (10, 20), 30)])
def test_hover_parts_add_to_the_thirty_day_total(logged, routing, parts, total):
    tip = _tip(story(_split(logged, routing)))
    assert "What makes up $%d<" % total in tip
    assert "Measured and estimated savings $%d<" % parts[0] in tip
    assert "Model routing (estimate) $%d<" % parts[1] in tip
    assert sum(parts) == total


def test_a_part_rounded_down_to_nothing_is_not_shown_as_zero():
    # 0.30 + 5.40 = 5.70 shows 6: 5.40 has the larger remainder, so 0.30 keeps zero whole dollars.
    tip = _tip(story(_split(0.30, 5.40)))
    assert "What makes up $6<" in tip and "savings under $1<" in tip and "(estimate) $6<" in tip


def test_no_part_reads_larger_than_a_total_under_one_dollar():
    # 0.95 + 0.02 = 0.97 shows "under $1", so neither part may show a whole dollar.
    tip = _tip(story(_split(0.95, 0.02)))
    assert "What makes up under $1<" in tip
    assert "Measured and estimated savings under $1<" in tip and "(estimate) under $1<" in tip


def _cents(text):
    return round(float(text.replace(",", "")) * 100)


@pytest.mark.parametrize("surface", ["hero", "ledger"])
def test_both_folds_add_up_to_the_same_cent_and_leave_stored_figures_alone(surface):
    # 10.004 + 20.004 + 30.004 = 60.012 shows 60.01; each alone gives 10.00 + 20.00 + 30.00 = 60.00.
    data = _split(10.004, 30.004)
    data["savings"]["action_savings"]["estimated_usd"] = 20.004
    if surface == "ledger":
        out = call("savingsLedgerHtml(data)", data).split("Since you installed")[0]
        shown = [_cents(v) for v in re.findall(r'class="st-v">(?:<strong>)?\$([\d,.]+)', out)]
        assert shown[-1] == 6001 and sum(shown[:-1]) == 6001
    else:
        out = story(data)
        line = out[out.index("Last 30 days, $"):]
        shown = [_cents(v) for v in re.findall(r"\$([\d,]+\.\d\d)", line[:line.index("</p>")])]
        assert shown[0] == 6001 and sum(shown[1:]) == 6001
    stored = call("(savingsLedgerHtml(data), savingsStoryHtml(data), JSON.stringify(data.savings.action_savings))", data)
    assert '"logged_usd":10.004' in stored and '"estimated_usd":20.004' in stored


def _reread(counted, removed=2_000_000):
    s = full()
    s["counted_period"]["removed_tokens"] = counted
    s["token_headline"]["context_removed_tokens"] = removed
    out = story({"savings": s})
    return out[out.index("st-reread"):]


def test_the_reread_card_says_it_counts_only_removals_that_could_be_followed():
    # The hover's 2.0M also holds removals with no usable transcript and search estimates; the card's 1.8M does not.
    card = _reread(1_800_000)
    assert ("Removing <strong>1.8M tokens</strong> once (the part of the 2.0M removed whose later turns could be counted) "
            "kept <strong>80.0M tokens</strong>") in card


@pytest.mark.parametrize("counted, removed", [(2_000_000, 2_000_000), (1_999_000, 2_000_000)])
def test_the_reread_card_adds_no_label_when_both_show_the_same_number(counted, removed):
    assert "Removing <strong>2.0M tokens</strong> once kept" in _reread(counted, removed)


def test_the_reread_card_never_calls_a_larger_count_a_part_of_a_smaller_one():
    card = _reread(2_200_000)
    assert "the part of" not in card
    assert "Removing <strong>2.2M tokens</strong> once (removals whose later turns could be counted) kept" in card


def _css():
    return (ASSETS / "dashboard.html").read_text(encoding="utf-8")


def _rule(css, selector):
    return re.search(r"^\s*" + re.escape(selector) + r"\s*\{([^}]*)\}", css, re.M).group(1)


def test_gradient_titles_leave_paint_room_for_descenders():
    for selector in (".header h1", ".section-header h1"):
        body = re.findall(r"^" + re.escape(selector) + r" \{([^}]*)\}", _css(), re.M)
        assert any("background-clip: text" in b and "padding-bottom: 0.2em" in b for b in body)


def test_one_column_hover_cards_stay_inside_their_card():
    css = _css()
    block = css[css.index("@media (max-width: 900px) {"):]
    assert "max-width: min(360px, 100%)" in _rule(block[:block.index("\n}")], ".st-tipcard")


def test_phone_footer_wraps():
    css = _css()
    block = css[css.index("@media (max-width: 768px) {"):]
    assert "flex-wrap: wrap" in _rule(block[:block.index("\n}")], ".main-footer")
