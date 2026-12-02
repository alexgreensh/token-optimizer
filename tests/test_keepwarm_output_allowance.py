"""A paid miss reserves a realistic reply, and a reply past its reservation stops paid pings for a day."""
import json
from types import SimpleNamespace

import pytest

from test_keepwarm_arm_dedup import m, REPO  # noqa: F401
from test_keepwarm_auto import ready_install, MODEL, SID, TOKENS  # noqa: F401
from test_keepwarm_default_on import fresh, told, at_one_dollar, api_key, ping, raise_limit  # noqa: F401
from _measure import keepwarm_auto as auto, keepwarm_budget as budget, keepwarm_safety as safety

# Cards (per MTok): Sonnet 4.5 $3 input, $15 output, $6 1h write. Opus 5.5 $4 input, $20 output, $8 1h write.
# Sonnet 4.5, 120,000 prefix: 126,000 x $6/M + 1,000 x $3/M + 4,096 x $15/M = 0.756 + 0.003 + 0.06144.
SONNET_120K = .82044
# Opus 5.5, 200,000 prefix: 210,000 x $8/M + 1,000 x $4/M + 4,096 x $20/M = 1.68 + 0.004 + 0.08192.
OPUS = 'claude-opus-5-5'
OPUS_200K = 1.76592
# Full rewrite, no headroom, no reply: 120,000 x $6/M + 1,000 x $3/M.
REWRITE_120K = .723


def fire(fresh, runner):
    return safety.fire_headless(fresh.f, fresh.record, now=fresh.now, live=lambda: True,
                                meters=(20, 20), runner=runner)


def budget_of(argv):
    return float(argv[argv.index('--max-budget-usd') + 1])


def receipt(cost):
    def runner(argv, cwd, env, timeout):
        runner.seen.append(argv)
        return SimpleNamespace(returncode=0, stdout=json.dumps({'total_cost_usd': cost, 'usage': {
            'cache_read_input_tokens': TOKENS, 'cache_creation_input_tokens': 0}}))
    runner.seen = []
    return runner


def decide(f, now, rows, model=MODEL, tokens=TOKENS, sid='other-session'):
    return auto.decide(f, sid, tokens, 3310, model, 3600, 20, 20, now, rows=rows)


def test_the_allowance_is_one_named_constant():
    assert budget.OUTPUT_ALLOWANCE_TOKENS == 4096
    assert not hasattr(budget, 'WORST_OUTPUT_TOKENS')


def test_a_paid_sonnet_ping_at_120k_is_sent_at_a_one_dollar_limit(fresh, monkeypatch):
    told(fresh.f)
    at_one_dollar(fresh.f)
    api_key(fresh.f, monkeypatch)
    assert budget.daily_limit(fresh.f) == 1.0
    assert budget.worst_case(fresh.f, TOKENS, MODEL) == pytest.approx(SONNET_120K)
    runner = receipt(.05)
    result = fire(fresh, runner)
    assert result['fired'] is True and len(runner.seen) == 1
    # Host budget: min(max($0.723 rewrite, $0.82044 reservation), $1.00 left), no floor.
    assert budget_of(runner.seen[0]) == pytest.approx(SONNET_120K)
    rows = fresh.f._keepwarm_load_ledger_rows()
    assert rows[0]['status'] == 'firing' and rows[0]['est_cost_usd'] == pytest.approx(SONNET_120K)
    assert rows[0]['dollars'] is True


@pytest.mark.parametrize('limit,action', [(1.0, 'stop'), (3.0, 'ping')])
def test_a_paid_opus_ping_at_200k_fits_three_dollars_but_not_one(fresh, monkeypatch, limit, action):
    told(fresh.f)
    api_key(fresh.f, monkeypatch)
    fresh.f._write_config_flag(budget.LIMIT_KEY, limit)
    assert budget.worst_case(fresh.f, 200_000, OPUS) == pytest.approx(OPUS_200K)
    result = decide(fresh.f, fresh.now, [], model=OPUS, tokens=200_000)
    assert result['action'] == action
    assert result['reason'] == ('cap-money' if action == 'stop' else 'due')
    if action == 'ping':
        assert result['reserve_usd'] == pytest.approx(OPUS_200K)


def overrun_rows(now, at, dollars=True, reserved=SONNET_120K, billed=1.2):
    return [ping(1, now, status='firing', ts=at, est_cost_usd=reserved, dollars=dollars),
            ping(1, now, billed, ts=at + 30)]


def test_a_receipt_over_its_reservation_stops_paid_pings_that_day_and_not_the_next(fresh, monkeypatch):
    told(fresh.f)
    raise_limit(fresh.f)
    api_key(fresh.f, monkeypatch)
    runner = receipt(1.2)
    assert fire(fresh, runner)['fired'] is True
    rows = fresh.f._keepwarm_load_ledger_rows()
    # Booked in full, not at the reservation.
    assert budget.spent(fresh.f, rows, fresh.now + 60) == pytest.approx(1.2)
    # $3 - $1.20 leaves $1.80, room for a $0.82 reservation, yet the lane is stopped.
    for later in (60, 3600, auto.DAY - 60):
        assert decide(fresh.f, fresh.now + later, rows)['reason'] == 'cap-overrun'
    assert decide(fresh.f, fresh.now + auto.DAY + 60, rows)['action'] == 'ping'


def test_a_receipt_within_its_reservation_does_not_stop_the_lane(fresh, monkeypatch):
    told(fresh.f)
    raise_limit(fresh.f)
    api_key(fresh.f, monkeypatch)
    rows = overrun_rows(fresh.now, fresh.now - 600, billed=.8)
    assert decide(fresh.f, fresh.now, rows)['action'] == 'ping'


def test_an_overrun_never_stops_a_subscription(fresh, monkeypatch):
    told(fresh.f)
    raise_limit(fresh.f)
    plan = overrun_rows(fresh.now, fresh.now - 600, dollars=False, reserved=.04, billed=.5)
    # A plan reservation is the read price: an ordinary reply passes it and must not end the day.
    assert decide(fresh.f, fresh.now, plan)['action'] == 'ping'
    paid = overrun_rows(fresh.now, fresh.now - 600)
    assert decide(fresh.f, fresh.now, paid)['action'] == 'ping'
    api_key(fresh.f, monkeypatch)
    assert decide(fresh.f, fresh.now, plan)['action'] == 'ping'
    # A row from before the lane was recorded still stops paid pings.
    legacy = [{k: v for k, v in row.items() if k != 'dollars'} for row in plan]
    assert decide(fresh.f, fresh.now, legacy)['reason'] == 'cap-overrun'


def test_a_missing_receipt_keeps_holding_the_full_reservation(fresh, monkeypatch):
    told(fresh.f)
    api_key(fresh.f, monkeypatch)
    runner = receipt(None)
    assert fire(fresh, runner)['fired'] is True
    rows = fresh.f._keepwarm_load_ledger_rows()
    assert 'cost_usd' not in rows[-1]
    for later in (60, auto.DAY - 60):
        assert budget.spent(fresh.f, rows, fresh.now + later) == pytest.approx(SONNET_120K)
    assert not budget.overrun(rows, fresh.now + 60)


def test_two_racing_sessions_cannot_both_reserve_the_last_dollar(fresh, monkeypatch):
    """Session A reserves $0.82 of the $1 under the spend lock. While its reply is out,
    session B reads the same ledger and finds $0.18 left, less than its own $0.82."""
    told(fresh.f)
    at_one_dollar(fresh.f)
    api_key(fresh.f, monkeypatch)
    seen = {}

    def runner(argv, cwd, env, timeout):
        rows = auto.read_ledger(fresh.f._keepwarm_ledger_path())
        now = fresh.f.time.time()
        seen['left'] = budget.left(fresh.f, rows, now)
        seen['other'] = decide(fresh.f, now, rows)
        seen['again'] = fire(fresh, lambda *a: pytest.fail('a second ping reserved the same dollar'))
        return SimpleNamespace(returncode=0, stdout=json.dumps({'total_cost_usd': .05, 'usage': {
            'cache_read_input_tokens': TOKENS, 'cache_creation_input_tokens': 0}}))
    assert fire(fresh, runner)['fired'] is True
    assert seen['left'] == pytest.approx(1.0 - SONNET_120K)
    assert seen['other']['action'] == 'stop' and seen['other']['reason'] == 'cap-money'
    assert seen['again']['fired'] is False


def test_an_unpriced_model_sends_nothing(fresh, monkeypatch):
    told(fresh.f)
    raise_limit(fresh.f)
    api_key(fresh.f, monkeypatch)
    record = dict(fresh.record, model='claude-fixture-unpriced-9')
    result = safety.fire_headless(fresh.f, record, now=fresh.now, live=lambda: True, meters=(20, 20),
                                  runner=lambda *a: pytest.fail('an unpriced ping went out'))
    assert result['fired'] is False
    assert decide(fresh.f, fresh.now, [], model='claude-fixture-unpriced-9')['reason'] == 'unpriced'
    assert not [row for row in fresh.f._keepwarm_load_ledger_rows() if row.get('status') == 'firing']
