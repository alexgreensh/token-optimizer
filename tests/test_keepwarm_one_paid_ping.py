"""Two sessions never have a paid keep-warm reply out at the same time."""
import json

import pytest

from test_keepwarm_arm_dedup import m, REPO  # noqa: F401
from test_keepwarm_auto import ready_install, MODEL, SID, TOKENS  # noqa: F401
from test_keepwarm_default_on import (  # noqa: F401
    fresh, told, api_key, ping, prepared, raise_limit, in_session, headless, BOTH)
from test_keepwarm_output_allowance import SONNET_120K, fire, receipt
from _measure import keepwarm_auto as auto, keepwarm_budget as budget, keepwarm_safety as safety


@pytest.fixture
def paid(fresh, monkeypatch):
    told(fresh.f)
    raise_limit(fresh.f)
    api_key(fresh.f, monkeypatch)
    return fresh


def out(now, age=60, n=1, **extra):
    return ping(n, now, status='firing', ts=now - age, est_cost_usd=SONNET_120K, **{'dollars': True, **extra})


@BOTH
def test_a_second_paid_ping_waits_for_the_first_receipt(paid, path):
    """$3 limit. One reservation of $0.82044 leaves $2.17956, room for a second. If both replies
    then billed $2, the day would reach $4 with two replies past the limit's promise."""
    rows = [out(paid.now)]
    assert budget.left(paid.f, rows, paid.now) == pytest.approx(3 - SONNET_120K)
    assert path(paid.f, paid.now, rows)['reason'] == 'paid-in-flight'
    done = rows + [ping(1, paid.now, .05, ts=paid.now - 30)]
    assert path(paid.f, paid.now, done)['action'] == 'ping'


@BOTH
@pytest.mark.parametrize('status', ['unproved', 'timeout', 'error'])
def test_an_outcome_without_a_receipt_does_not_free_the_slot_early(paid, path, status):
    rows = [out(paid.now), ping(1, paid.now, status=status, ts=paid.now - 30)]
    assert path(paid.f, paid.now, rows)['reason'] == 'paid-in-flight'


@BOTH
def test_a_cancelled_or_old_or_plan_reservation_does_not_hold_the_slot(paid, path):
    cancelled = [out(paid.now), ping(1, paid.now, status='cancelled', ts=paid.now - 30)]
    for rows in (cancelled, [out(paid.now, age=601)], [out(paid.now, dollars=False)]):
        assert path(paid.f, paid.now, rows)['action'] == 'ping'
    legacy = {k: v for k, v in out(paid.now).items() if k != 'dollars'}
    assert path(paid.f, paid.now, [legacy])['reason'] == 'paid-in-flight'


@BOTH
def test_a_plan_ping_does_not_wait(fresh, path):
    told(fresh.f)
    raise_limit(fresh.f)
    assert path(fresh.f, fresh.now, [out(fresh.now)])['action'] == 'ping'


def test_the_headless_path_sends_nothing_while_a_paid_reply_is_out(paid):
    paid.f._keepwarm_ledger_path().write_text(json.dumps(out(paid.now)) + '\n', encoding='utf-8')
    result = fire(paid, lambda *a: pytest.fail('a second paid ping went out'))
    assert result == {'fired': False, 'reason': 'paid-in-flight'}


def test_the_mod_reserves_nothing_while_a_paid_reply_is_out(paid, tmp_path):
    from _measure import mod_action_booking
    event, now = prepared(tmp_path)
    ledger = paid.f._keepwarm_ledger_path()
    ledger.write_text(json.dumps(out(now)) + '\n', encoding='utf-8')
    assert mod_action_booking.record(paid.f, event) == {'ok': False, 'reason': 'paid-in-flight'}
    assert len(paid.f._keepwarm_load_ledger_rows()) == 1


def test_a_long_first_reply_stops_the_waiting_session(paid):
    """$2 billed on a $0.82044 reservation, so the waiting session is stopped for the day."""
    seen = []
    long = receipt(2.0)

    def runner(*args):
        rows = auto.read_ledger(paid.f._keepwarm_ledger_path())
        seen.append(auto.decide(paid.f, 'b', TOKENS, 3310, MODEL, 3600, 20, 20, paid.f.time.time(), rows=rows))
        return long(*args)
    assert fire(paid, runner)['fired'] is True
    assert seen[0]['reason'] == 'paid-in-flight'
    rows = paid.f._keepwarm_load_ledger_rows()
    later = auto.decide(paid.f, 'b', TOKENS, 3310, MODEL, 3600, 20, 20, paid.now + 60, rows=rows)
    assert later['reason'] == 'cap-overrun'


def test_a_waiting_watcher_retries(paid, monkeypatch):
    monkeypatch.setattr(safety, 'session_ended', lambda *a: False)
    monkeypatch.setattr(safety, 'owner_alive', lambda *a: True)
    monkeypatch.setattr(safety, '_headless_meters', lambda *a: (20, 20))
    monkeypatch.setattr(safety, '_cache_age', lambda *a: 3310)
    monkeypatch.setattr(paid.f, 'classify_keepwarm_record', lambda *a, **k: 'still_paused')
    monkeypatch.setattr(safety, '_headless_decision', lambda *a: {'action': 'stop', 'reason': 'paid-in-flight'})
    assert safety._watch_delay(paid.f, dict(paid.record, owner={'pid': 1}, last_turn_ts=paid.now - 3310), 0) == 5
