"""Only an absent daily limit means the default. Any saved value that is not a valid number stops automatic pings."""
import json

import pytest

from test_keepwarm_arm_dedup import m, REPO  # noqa: F401
from test_keepwarm_auto import ready_install, MODEL, TOKENS  # noqa: F401
from test_keepwarm_default_on import fresh, told, api_key, in_session, headless, show, BOTH, LIMIT, RAISED  # noqa: F401
from _measure import config_cache, keepwarm_auto as auto, keepwarm_budget as budget, keepwarm_safety as safety

BAD = ['null', '"1"', '""', '"NaN"', '[]', '[1]', '{}', 'true', 'false', 'NaN', 'Infinity', '-Infinity', '-1', '-0.01']
CHOICES = {'silence': {}, 'set on': {'keepwarm_auto': True}, 'headless yes': {'v5_keepwarm': True}}


def save(f, text, **more):
    """The raw file, so the value is exactly what a person could have typed."""
    told(f)
    data = {**json.loads(f.CONFIG_PATH.read_text(encoding='utf-8')), **more, LIMIT: 'LIMIT-HERE'}
    f.CONFIG_PATH.write_text(json.dumps(data).replace('"LIMIT-HERE"', text), encoding='utf-8')
    config_cache.clear()


@pytest.mark.parametrize('billing', ['subscription', 'api'])
@pytest.mark.parametrize('choice', list(CHOICES))
@pytest.mark.parametrize('text', BAD)
@BOTH
def test_a_saved_limit_that_is_not_a_number_sends_nothing(fresh, monkeypatch, path, text, choice, billing):
    if billing == 'api':
        api_key(fresh.f, monkeypatch)
        monkeypatch.setattr(budget, 'worst_case', lambda *a: .01)
    save(fresh.f, text, **CHOICES[choice])
    assert path(fresh.f, fresh.now)['action'] == 'stop'


@pytest.mark.parametrize('text', BAD)
def test_the_headless_worker_never_starts_a_ping(fresh, text):
    save(fresh.f, text)
    result = safety.fire_headless(fresh.f, fresh.record, now=fresh.now, live=lambda: True, meters=(20, 20),
                                  runner=lambda *a: pytest.fail('pinged on an unreadable limit'))
    assert result['fired'] is False
    assert safety.headless_disabled(fresh.f) in ('settings-unknown', 'budget-off')


@pytest.mark.parametrize('text', BAD)
def test_status_says_off_and_the_notice_is_not_shown(fresh, text):
    save(fresh.f, text)
    health = auto.health_block(fresh.f)
    assert health['state'] == 'off' and health['headless_state'] == 'off'
    data = json.loads(fresh.f.CONFIG_PATH.read_text(encoding='utf-8'))
    del data['keepwarm_notice_usd']
    fresh.f.CONFIG_PATH.write_text(json.dumps(data), encoding='utf-8')
    config_cache.clear()
    assert show(fresh.f) is None


@pytest.mark.parametrize('text', BAD)
def test_set_on_never_says_it_is_on(fresh, text, capsys):
    save(fresh.f, text)
    auto.main(fresh.f, ['set', 'on'])
    assert 'Automatic keep-warm is on' not in capsys.readouterr().out


@BOTH
def test_an_absent_limit_is_the_default_and_a_valid_one_is_kept(fresh, path):
    told(fresh.f)
    assert LIMIT not in json.loads(fresh.f.CONFIG_PATH.read_text(encoding='utf-8'))
    assert path(fresh.f, fresh.now)['action'] == 'ping' and budget.daily_limit(fresh.f) == budget.DEFAULT_DAILY_USD
    for text in ('1', '1.0', '2.5', '3e0'):
        save(fresh.f, text)
        assert path(fresh.f, fresh.now)['action'] == 'ping'
    save(fresh.f, '0')
    assert path(fresh.f, fresh.now)['action'] == 'stop'


@pytest.mark.parametrize('choice', [{}, {'keepwarm_auto': True}, {'keepwarm_auto': False}, {'v5_keepwarm': False}])
def test_no_figure_moves_for_a_null_limit(fresh, monkeypatch, choice):
    """The forecast, the offer and the status figures are what they are with the limit absent, on and off alike."""
    # Saved before the clock is frozen: the config lock waits on the clock, and on Windows a
    # frozen one left the write undone.
    save(fresh.f, 'null', **choice)
    monkeypatch.setattr(auto, '_probability', lambda *a: 1.0)
    monkeypatch.setattr(auto, '_priced_value', lambda *a: (.4, 10.0))
    monkeypatch.setattr(auto, '_mod_active', lambda *a: True)
    monkeypatch.setattr(fresh.f, '_keepwarm_iso_to_epoch', lambda value: value)
    monkeypatch.setattr(fresh.f.time, 'time', lambda: fresh.now)
    turns = {f's{n}': [{'timestamp': fresh.now - 40000 + n + part, 'model': MODEL, 'cache_read': TOKENS,
                        'cache_creation': 1000, 'cache_creation_1h': 1000} for part in (0, 3650)] for n in range(3)}

    def forecast(**kw):
        return auto.capped_forecast(fresh.f, 30, fresh.now, files=list(turns), parse_fn=turns.get)
    monkeypatch.setattr(fresh.f, 'keepwarm_forecast', forecast)

    def figures():
        health = auto.health_block(fresh.f)
        return forecast(), auto.plan_item(fresh.f), [health.get(key) for key in (
            'net_usd_7d', 'pings_7d', 'proof_failed_7d', 'spent_24h_usd', 'daily_limit_usd', 'caps')]
    with_null = figures()
    data = json.loads(fresh.f.CONFIG_PATH.read_text(encoding='utf-8'))
    del data[LIMIT]
    fresh.f.CONFIG_PATH.write_text(json.dumps(data), encoding='utf-8')
    config_cache.clear()
    absent = figures()
    assert with_null == absent
    assert absent[0]['pings'] and (absent[1] is None) is (choice in ({}, {'keepwarm_auto': True}))
