"""The keep-warm gate prices both sides from the exact card, with a rewrite haircut."""
import pytest
from test_keepwarm_arm_dedup import m  # noqa: F401  isolated measure facade fixture
from test_keepwarm_auto import policy, decide, history, NOW, MODEL  # noqa: F401

from _measure import keepwarm_auto as auto


def test_priced_model_pings_at_its_exact_card_not_the_family_row(m):
    facade, _ = m
    ping, avoided = auto._priced_value(facade, 200_000, 'claude-opus-5-5')
    # 210,000 reads at $0.20/M, 100 fresh inputs at $4/M and 100 reply tokens at $20/M.
    # Live pings used 14 and 4. The money reservation keeps its 4,096-token reply.
    assert ping == pytest.approx(0.042 + 0.0004 + 0.002)
    # Avoided: 200,000 x ($8.00 - $0.20)/M = $1.56, times 0.73 = $1.1388.
    assert avoided == pytest.approx(1.1388)
    # The older watchdog budgets 1,000 fresh inputs and no reply, and uses the same card. It used the family's ($0.11).
    assert facade._keepwarm_ping_cost_est(200_000, 'claude-opus-5-5') == pytest.approx(0.046)


def test_unpriced_model_keeps_the_watchdog_estimate(policy):
    policy._is_priced_model = lambda model: False
    policy._keepwarm_ping_cost_est = lambda tokens, model: 5.0
    assert auto._priced_value(policy, 120_000, 'x')[0] == 5.0


def test_rewrite_haircut_decides_the_gate(policy):
    # Fixture card: ping 1, full reload 10 - 1 = 9, haircut 9 x 0.73 = 6.57.
    # 13 returns of 20: 13/30 x 6.57 = 2.847, below 3 x 1, so stop.
    # Without the haircut 13/30 x 9 = 3.9 would have pinged.
    history(policy, returned=13)
    assert decide(policy)['reason'] == 'not-worth-it'
    # 14/30 x 6.57 = 3.066, at or above 3, so ping.
    history(policy, returned=14)
    assert decide(policy)['action'] == 'ping'


def test_avoided_reload_itself_is_not_haircut(policy):
    # Other callers (savings_story) price a known cold reload, not an expected one.
    assert auto.avoided_reload(policy, 120_000, MODEL) == 9


def test_thresholds_are_unchanged():
    assert (auto.MIN_CONTEXT, auto.MARGIN, auto.MAX_PER_PAUSE, auto.MAX_PER_SESSION_DAY, auto.MAX_PER_DAY,
            auto.TRIP_PINGS, auto.LCB_BREAK_EVEN_MARGIN) == (100_000, 3, 2, 4, 8, 5, 1.25)
    assert auto._probability(19, 19) is None
