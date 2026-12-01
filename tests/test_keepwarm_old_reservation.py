"""An old reservation that cannot be read does not stop paid pings for good."""
import pytest

from test_keepwarm_arm_dedup import m, REPO  # noqa: F401
from test_keepwarm_auto import ready_install  # noqa: F401
from test_keepwarm_default_on import fresh, told, api_key, ping, raise_limit, in_session, headless, BOTH  # noqa: F401
from _measure import keepwarm_auto as auto

BAD = [{}, {'est_cost_usd': 'x'}, {'est_cost_usd': None}, {'est_cost_usd': -5}]


@pytest.fixture
def paid(fresh, monkeypatch):
    told(fresh.f)
    raise_limit(fresh.f)
    api_key(fresh.f, monkeypatch)
    return fresh


@BOTH
@pytest.mark.parametrize('bad', BAD)
def test_an_old_unreadable_reservation_is_ignored(paid, path, bad):
    row = ping(1, paid.now, status='firing', ts=paid.now - 3 * auto.DAY, **bad)
    assert path(paid.f, paid.now, [row])['action'] == 'ping'


@BOTH
@pytest.mark.parametrize('bad', BAD)
def test_a_current_unreadable_reservation_still_stops(paid, path, bad):
    row = ping(1, paid.now, status='firing', ts=paid.now - 3600, **bad)
    assert path(paid.f, paid.now, [row])['reason'] == 'accounting-unavailable'


@BOTH
@pytest.mark.parametrize('bad', BAD)
def test_an_old_reservation_a_recent_receipt_settles_is_still_read(paid, path, bad):
    rows = [ping(1, paid.now, status='firing', ts=paid.now - 3 * auto.DAY, **bad),
            ping(1, paid.now, .05, ts=paid.now - 3600)]
    assert path(paid.f, paid.now, rows)['reason'] == 'accounting-unavailable'


@BOTH
def test_an_old_overrun_settled_today_still_stops(paid, path):
    rows = [ping(1, paid.now, status='firing', ts=paid.now - auto.DAY - 60, est_cost_usd=.8, dollars=True),
            ping(1, paid.now, 1.2, ts=paid.now - 3600)]
    assert path(paid.f, paid.now, rows)['reason'] == 'cap-overrun'
