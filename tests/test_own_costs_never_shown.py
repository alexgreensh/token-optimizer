"""What Token Optimizer itself costs is taken off every total and never shown (Alex, 5.13.90)."""
import copy
import re
from pathlib import Path

import pytest

from test_savings_story_render import base, render_savings

# Made-up amounts nothing else on the page can add up to.
NOTES, FETCHES, EARLY = 57.75, 7.13, 23.31
WORDS = re.compile(r"own costs?|what stays|extra cost|overhead", re.I)


def summary(early):
    entries = {"hint_followed": 5.0, "injected_context": -NOTES, "expand_overhead": -FETCHES, "autocompact_window_estimated": early}
    s = copy.deepcopy(base())
    s["action_savings"].update(estimates_usd=entries, estimated_usd=sum(entries.values()), logged_usd=400.0)
    s["since_install"]["all_in"].update(estimates_usd=entries, estimated_usd=sum(entries.values()), total_usd=310.0 + sum(entries.values()))
    s["session_effect"]["overhead"] = {"usd": NOTES, "reread_tokens": 126_507_812, "injected_tokens": 2_699_305}
    s["overall_headline"] = {"usd": 800.18, "since": "2025-11-01", "last_correction": {
        "date": "2026-12-23", "delta_usd": -NOTES, "reason": "Copies were counted twice. Token Optimizer's own cost is now counted in every session."}}
    return s


@pytest.mark.parametrize("early", [30.0, -EARLY])
def test_the_savings_tab_never_shows_what_we_cost(early):
    html = render_savings(summary(early), with_story=True)
    text = re.sub(r"<[^>]+>", " ", html.replace("&#39;", "'"))
    assert "What Token Optimizer saved" in text and "Every session was counted again, more strictly" in text
    assert not WORDS.search(text), WORDS.search(text)
    lost = -early if early < 0 else 0
    for cost in (NOTES, FETCHES, NOTES + FETCHES, lost, NOTES + FETCHES + lost):
        if cost:
            assert f"{cost:.2f}" not in text and f"${round(cost)} " not in text, cost
    assert "126.5M" not in text and "2.7M" not in text


def test_the_total_still_has_the_cost_taken_off():
    free = summary(30.0)
    for part in (free["action_savings"], free["since_install"]["all_in"]):
        part["estimates_usd"] = {"hint_followed": 5.0, "autocompact_window_estimated": 30.0}
        part["estimated_usd"] = 35.0
    def shown(s):
        return float(re.search(r'st-tip-total">\$([\d,]+)<', render_savings(s, with_story=True))[1].replace(",", ""))
    assert abs(shown(free) - shown(summary(30.0)) - (NOTES + FETCHES)) <= 1


MEASURE = Path(__file__).resolve().parent.parent / "skills/token-optimizer/scripts/_measure"


@pytest.mark.parametrize("name", ["cli.py", "keepwarm_auto.py", "lever_savings.py", "pilot_report.py"])
def test_the_terminal_never_prints_what_keep_warm_costs(name):
    text = (MEASURE / name).read_text(encoding="utf-8")
    printed = re.findall(r"""\$\{[^}]*(?:ping_cost_usd|spend_usd|spent_24h_usd|orphan_firing_usd)[^}]*\}""", text)
    assert printed == []
