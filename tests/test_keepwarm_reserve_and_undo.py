"""A keep-warm reservation holds until a real receipt, covers a realistic reply, and undo restores the exact choice."""
import json
import subprocess
from types import SimpleNamespace

import pytest

from test_keepwarm_arm_dedup import m, REPO  # noqa: F401
from test_keepwarm_auto import ready_install, MODEL, SID, TOKENS  # noqa: F401
from test_keepwarm_default_on import fresh, told, api_key, ping, WORST, RAISED, raise_limit  # noqa: F401
from _measure import keepwarm_auto as auto, keepwarm_budget as budget, keepwarm_safety as safety

# Sonnet 4.5 card: $3 input, $0.30 read, $6 1h write, $15 output per MTok.
# Full rewrite without headroom: 120,000 x $6/M + 1,000 x $3/M = $0.723.
FALLBACK = .723


def budget_of(argv):
    return float(argv[argv.index('--max-budget-usd') + 1])


def fire(fresh, runner):
    return safety.fire_headless(fresh.f, fresh.record, now=fresh.now, live=lambda: True,
                                meters=(20, 20), runner=runner)


# Finding 9: the hand-worked ordinary ping at the $1 default.

def test_an_ordinary_subscription_ping_is_still_sent_at_the_one_dollar_default(fresh):
    """Subscription proven, Sonnet 4.5, 120,000-token prefix, nothing spent today, $1 limit.

    Ping: 1,000 x $3/M + 126,000 x $0.30/M = $0.0408, below $1. Plan meters 20% and 20%.
    Ledger reservation: the full rewrite, $0.723. Host budget: min($0.723, $1.00 left) = $0.723.
    """
    told(fresh.f)
    assert budget.daily_limit(fresh.f) == budget.DEFAULT_DAILY_USD == 1.0
    seen = []

    def runner(argv, cwd, env, timeout):
        seen.append(argv)
        return SimpleNamespace(returncode=0, stdout=json.dumps({'total_cost_usd': .05, 'usage': {
            'cache_read_input_tokens': TOKENS, 'cache_creation_input_tokens': 0}}))
    result = fire(fresh, runner)
    assert result['fired'] is True and result['proof'] is True and len(seen) == 1
    assert budget_of(seen[0]) == pytest.approx(FALLBACK)
    rows = fresh.f._keepwarm_load_ledger_rows()
    assert rows[0]['est_cost_usd'] == pytest.approx(FALLBACK)
    # The receipt settles it at what the host billed.
    assert budget.spent(fresh.f, rows, fresh.now + 60) == pytest.approx(.05)


def test_a_paid_ping_that_cannot_afford_its_reservation_is_skipped_at_one_dollar(fresh, monkeypatch):
    told(fresh.f)
    api_key(fresh.f, monkeypatch)
    # $0.20 spent leaves $0.80, below the $0.82044 reservation.
    fresh.f._keepwarm_ledger_path().write_text(json.dumps(ping(1, fresh.now, .2)) + '\n', encoding='utf-8')
    result = fire(fresh, lambda *a: pytest.fail('a paid ping that reserves $0.82044 went out with $0.80 left'))
    assert result == {'fired': False, 'reason': 'cap-money'}
    assert budget.worst_case(fresh.f, TOKENS, MODEL) == pytest.approx(WORST)


def test_the_host_budget_is_the_reservation_never_a_fixed_floor(fresh, monkeypatch):
    told(fresh.f)
    raise_limit(fresh.f)
    api_key(fresh.f, monkeypatch)
    fresh.f._keepwarm_ledger_path().write_text(json.dumps(ping(1, fresh.now, .3)) + '\n', encoding='utf-8')
    seen = []

    def runner(argv, cwd, env, timeout):
        seen.append(argv)
        return SimpleNamespace(returncode=0, stdout=json.dumps({'total_cost_usd': .05, 'usage': {
            'cache_read_input_tokens': TOKENS, 'cache_creation_input_tokens': 0}}))
    assert fire(fresh, runner)['fired'] is True
    # $3.00 - $0.30 leaves $2.70; the reservation is $0.82044, above the $0.723 rewrite, so that is the host's limit.
    assert budget_of(seen[0]) == pytest.approx(WORST)


def test_the_host_budget_never_exceeds_what_is_left(fresh):
    told(fresh.f)
    # Subscription: $0.40 spent leaves $0.60, below the $0.723 reservation.
    fresh.f._keepwarm_ledger_path().write_text(json.dumps(ping(1, fresh.now, .4)) + '\n', encoding='utf-8')
    seen = []

    def runner(argv, cwd, env, timeout):
        seen.append(argv)
        return SimpleNamespace(returncode=0, stdout=json.dumps({'total_cost_usd': .05, 'usage': {
            'cache_read_input_tokens': TOKENS, 'cache_creation_input_tokens': 0}}))
    assert fire(fresh, runner)['fired'] is True
    assert budget_of(seen[0]) == pytest.approx(.6)


# Finding 8: no receipt, no release.

@pytest.mark.parametrize('outcome', ['timeout', 'no price', 'zero price', 'not json'])
def test_without_a_receipt_the_whole_reservation_holds_for_the_day(fresh, monkeypatch, outcome):
    told(fresh.f)
    api_key(fresh.f, monkeypatch)

    def runner(argv, cwd, env, timeout):
        if outcome == 'timeout':
            raise subprocess.TimeoutExpired(argv, timeout)
        if outcome == 'not json':
            return SimpleNamespace(returncode=0, stdout='ok')
        data = {'usage': {'cache_read_input_tokens': TOKENS, 'cache_creation_input_tokens': 0}}
        if outcome == 'zero price':
            data['total_cost_usd'] = 0
        return SimpleNamespace(returncode=0, stdout=json.dumps(data))
    assert fire(fresh, runner)['fired'] is True
    rows = fresh.f._keepwarm_load_ledger_rows()
    assert [row['status'] for row in rows][0] == 'firing'
    assert 'cost_usd' not in rows[-1] and rows[-1]['fallback_cost_usd'] == pytest.approx(FALLBACK)
    for later in (60, 3600, auto.DAY - 1):
        assert budget.spent(fresh.f, rows, fresh.now + later) == pytest.approx(WORST)
    # Another eligible session finds no released headroom: $1 - $0.82044 cannot hold a second miss.
    assert budget.left(fresh.f, rows, fresh.now + 60) == pytest.approx(budget.DEFAULT_DAILY_USD - WORST)
    assert budget.left(fresh.f, rows, fresh.now + 60) < WORST


def test_a_real_receipt_still_settles_the_reservation(fresh, monkeypatch):
    told(fresh.f)
    raise_limit(fresh.f)
    api_key(fresh.f, monkeypatch)
    assert fire(fresh, lambda *a: SimpleNamespace(returncode=0, stdout=json.dumps({
        'total_cost_usd': .06, 'usage': {'cache_read_input_tokens': TOKENS,
                                         'cache_creation_input_tokens': 0}})))['proof'] is True
    rows = fresh.f._keepwarm_load_ledger_rows()
    assert rows[-1]['cost_usd'] == .06
    assert budget.spent(fresh.f, rows, fresh.now + 60) == pytest.approx(.06)


# Finding 20: undo restores the exact earlier choice.

def approve(f):
    return auto.apply_item(f, {'id': 'keepwarm_auto:on'})


def state(f):
    return {key: f._read_config_flag(key, None) for key in auto.CHOICE_KEYS}


def test_undo_on_a_notified_default_on_install_does_not_turn_it_off(fresh):
    told(fresh.f)
    before = state(fresh.f)
    assert auto._enabled(fresh.f) and safety.headless_disabled(fresh.f) is None
    receipt = json.loads(json.dumps(approve(fresh.f)))
    assert auto.undo_item(fresh.f, receipt) is True
    assert state(fresh.f) == before
    assert auto._enabled(fresh.f) and safety.headless_disabled(fresh.f) is None


def test_undo_keeps_an_earlier_headless_only_yes(fresh):
    told(fresh.f)
    fresh.f._keepwarm_set_consent('enabled')
    fresh.f._write_config_flag('keepwarm_auto', None)
    before = state(fresh.f)
    receipt = json.loads(json.dumps(approve(fresh.f)))
    assert auto.undo_item(fresh.f, receipt) is True
    assert state(fresh.f) == before and fresh.f.keepwarm_consent() == 'enabled'
    assert safety.headless_disabled(fresh.f) is None


def test_undo_puts_back_an_earlier_decline(fresh):
    told(fresh.f)
    fresh.f._keepwarm_set_consent('declined')
    before = state(fresh.f)
    receipt = approve(fresh.f)
    assert fresh.f.keepwarm_consent() != 'declined'
    assert auto.undo_item(fresh.f, receipt) is True
    assert state(fresh.f) == before and fresh.f.keepwarm_consent() == 'declined'


@pytest.mark.parametrize('later', [
    lambda f: f._write_config_flag('keepwarm_consent', 'unasked'),
    lambda f: f._keepwarm_set_consent('enabled'),
])
def test_undo_refuses_after_any_choice_setting_changed(fresh, later):
    told(fresh.f)
    receipt = approve(fresh.f)
    later(fresh.f)
    after = state(fresh.f)
    assert auto.undo_item(fresh.f, receipt) is False
    assert state(fresh.f) == after
