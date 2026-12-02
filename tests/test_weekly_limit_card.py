"""The weekly limit card: how much longer a weekly limit lasts, from the
since-install saving against the since-install spend. Synthetic payloads only."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / 'skills/token-optimizer/assets'
ESC = ("const esc = x => String(x == null ? '' : x).replace(/[&<>\"']/g, "
       "c => ({'&':'&amp;','<':'&lt;','>':'&gt;','\"':'&quot;',\"'\":'&#39;'}[c]));\n"
       "const fn = n => String(Math.round(Number(n) || 0));\n")


def limits(data):
    node = shutil.which('node')
    if not node:
        pytest.skip('Node required to execute the dashboard renderer')
    script = (ESC + (ASSETS / 'savings_story.js').read_text(encoding='utf-8') + '\n' +
              (ASSETS / 'weekly_limit_card.js').read_text(encoding='utf-8') +
              '\nconst data = JSON.parse(process.argv[2]);\nprocess.stdout.write(savingsLimitsHtml(data));')
    r = subprocess.run([node, '-', json.dumps(data)], input=script, capture_output=True,
                       text=True, encoding='utf-8', check=True)
    return r.stdout


def payload(saved=800.0, spend=10000.0, windows=None, last=None):
    return {'savings': {'since_install': {'install_date': '2026-03-03', 'total_usd': saved, 'spend_usd': spend,
                                          'spend_basis': 'reference card'}},
            'runway': {'windows': windows or [], 'last_known_windows': last or []}}


def test_hours_and_share_come_from_saved_over_spend():
    html = limits(payload(windows=[{'key': 'seven_day', 'used_pct': 50}]))
    # 800 / 10000 = 8% more work; 168 h x 0.08 = 13.4 h.
    assert 'Your weekly limit lasts longer' in html
    assert '+13 hours' in html and '+8% more work' in html
    assert 'Your week now' in html and '50% used' in html
    assert 'about 54% used' in html
    assert 'estimate' in html


def test_a_large_share_reads_in_days_and_an_overflow_is_named():
    html = limits(payload(saved=3000, windows=[{'key': 'seven_day', 'used_pct': 90}]))
    assert '+2.1 days' in html
    assert 'over your limit' in html


def test_no_weekly_reading_shows_the_number_without_bars():
    html = limits(payload())
    assert '+13 hours' in html and 'Your week now' not in html


def test_a_stored_reading_is_used_and_said():
    html = limits(payload(last=[{'key': 'seven_day', 'used_pct': 40}]))
    assert '40% used' in html and 'last weekly limit reading' in html


@pytest.mark.parametrize('saved,spend', [(0, 10000), (800, 0), (None, 10000), (800, None), (-5, 10000)])
def test_missing_or_zero_figures_fall_back_to_the_older_card(saved, spend):
    html = limits(payload(saved=saved, spend=spend))
    assert 'Your weekly limit lasts longer' not in html


def test_the_generator_inlines_the_card():
    template = (ASSETS / 'dashboard.html').read_text(encoding='utf-8')
    assert '/*@include weekly_limit_card.js*/' in template


def test_the_hero_total_wins_so_both_cards_agree():
    data = payload(saved=100)
    data['savings']['overall_headline'] = {'usd': 800}
    assert '+13 hours' in limits(data)


def test_the_short_window_capacity_line_hides_when_the_card_shows():
    node = shutil.which('node')
    if not node:
        pytest.skip('Node required')
    script = (ESC +
              (ASSETS / 'savings_story.js').read_text(encoding='utf-8') + '\n' +
              (ASSETS / 'weekly_limit_card.js').read_text(encoding='utf-8') +
              '\nconst data = JSON.parse(process.argv[2]);\nprocess.stdout.write(String(weeklyLimitShown(data)));')
    def shown(d):
        return subprocess.run([node, '-', json.dumps(d)], input=script, capture_output=True,
                              text=True, encoding='utf-8', check=True).stdout
    assert shown(payload()) == 'true'
    assert shown(payload(spend=None)) == 'false'
    story = (ASSETS / 'savings_story.js').read_text(encoding='utf-8')
    template = (ASSETS / 'dashboard.html').read_text(encoding='utf-8')
    assert 'weeklyLimitShown(data)' in story and 'weeklyLimitShown(data)' in template


def test_under_an_hour_falls_back_to_the_older_card():
    # 5 / 10000 = 0.05% -> 0.08 hours a week, too small to headline.
    assert 'Your weekly limit lasts longer' not in limits(payload(saved=5))
