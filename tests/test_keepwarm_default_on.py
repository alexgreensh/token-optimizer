"""On by default: only after the notice, only inside the daily dollar limit, and off means off."""
import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_keepwarm_arm_dedup import m, REPO  # noqa: F401
from test_keepwarm_auto import ready_install, decide, MODEL, SID, TOKENS  # noqa: F401
from _measure import keepwarm_auto as auto, keepwarm_budget as budget, keepwarm_safety as safety

NOTICE = 'keepwarm_notice_usd'
LIMIT = 'keepwarm_daily_usd'
START = {'source': 'startup', 'session_id': SID}


@pytest.fixture
def fresh(m, monkeypatch):
    """A person who never answered, with room in every other check."""
    facade, now, record = ready_install(m, monkeypatch)
    monkeypatch.setattr(facade, '_remote_lean_profile', lambda: False)
    facade.CONFIG_PATH.unlink(missing_ok=True)
    sys.modules['_measure.config_cache'].clear()
    facade._write_config_flag('keepwarm_headless', True)
    assert facade.keepwarm_consent() == 'unasked'
    for name in budget.DOLLAR_ENV:
        monkeypatch.delenv(name, raising=False)
    account = m[1] / 'account.json'
    account.write_text('{"oauthAccount": {"id": "fixture"}}')
    monkeypatch.setattr(facade, '_keepwarm_default_claude_json_path', lambda: account)
    monkeypatch.setattr(budget, 'MANAGED', ())
    monkeypatch.chdir(m[1])
    monkeypatch.delenv('CLAUDE_PROJECT_DIR', raising=False)
    assert not budget.bills_dollars(facade, {})
    return SimpleNamespace(f=facade, now=now, record=record)


def told(facade):
    facade._write_config_flag(NOTICE, budget.DEFAULT_DAILY_USD)


def at_one_dollar(facade):
    """The owner set a $1 limit, so the money boundaries below stay at $1 whatever the default is."""
    facade._write_config_flag(LIMIT, 1.0)


def paths(facade):
    return auto._enabled(facade), safety.headless_disabled(facade) is None


def in_session(facade, now, rows=None, tokens=TOKENS):
    return auto.decide(facade, SID, tokens, 3310, MODEL, 3600, 20, 20, now, rows=rows)


def headless(facade, now, rows=None, tokens=TOKENS):
    return auto.decide(facade, SID, tokens, 3310, MODEL, 3600, 20, 20, now, headless=True, rows=rows)


BOTH = pytest.mark.parametrize('path', [in_session, headless])


def ping(n, now, cost=None, status='ok', source='keepwarm-headless', ts=None, **extra):
    row = dict(session_id=f's{n}', action_id=f'a{n}', ts=now - 7200 if ts is None else ts, source=source,
               action='warm', auto=True, status=status, **extra)
    return row if cost is None else dict(row, cost_usd=cost)


# 1 and 3: unanswered is on, but only after the line was shown.

@BOTH
@pytest.mark.parametrize('state', ['unasked', 'asked'])
def test_unanswered_pings_only_after_the_notice(fresh, path, state):
    if state == 'asked':
        fresh.f.keepwarm_mark_asked()
    assert paths(fresh.f) == (False, False) and path(fresh.f, fresh.now)['action'] == 'stop'
    assert safety.headless_disabled(fresh.f) == 'notice-needed'
    told(fresh.f)
    assert paths(fresh.f) == (True, True) and path(fresh.f, fresh.now)['action'] == 'ping'


def test_an_unanswered_fire_spends_only_after_the_notice(fresh):
    calls = []

    def runner(*args):
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout=json.dumps({'total_cost_usd': .1, 'usage': {
            'cache_read_input_tokens': TOKENS, 'cache_creation_input_tokens': 0}}))

    def fire():
        return safety.fire_headless(fresh.f, fresh.record, now=fresh.now, runner=runner,
                                    live=lambda: True, meters=(20, 20))
    assert fire() == {'fired': False, 'reason': 'notice-needed'}
    assert calls == [] and fresh.f._keepwarm_load_ledger_rows() == []
    told(fresh.f)
    assert fire()['fired'] is True and len(calls) == 1


OFFS = {
    'set off': lambda f, mp: auto.main(f, ['set', 'off']),
    'disable': lambda f, mp: f.keepwarm_disable(),
    'decline': lambda f, mp: f._keepwarm_set_consent('declined'),
    'old decline': lambda f, mp: f._write_config_flag('keepwarm_consent', 'declined'),
    'env': lambda f, mp: mp.setenv('TOKEN_OPTIMIZER_KEEPWARM', 'off'),
    'env disable': lambda f, mp: mp.setenv('TOKEN_OPTIMIZER_KEEPWARM_DISABLE', '1'),
    'old env': lambda f, mp: mp.setenv('TOKEN_OPTIMIZER_KEEPWARM_ALLOW_LLM_PING', '0'),
    'tripwire': lambda f, mp: mp.setattr(f, 'keepwarm_tripwire_mode', lambda: 'off'),
    'budget 0': lambda f, mp: auto.main(f, ['set', 'budget', '0']),
}


@BOTH
@pytest.mark.parametrize('off', list(OFFS))
def test_every_off_switch_stops_the_default(fresh, monkeypatch, path, off):
    told(fresh.f)
    assert path(fresh.f, fresh.now)['action'] == 'ping'
    OFFS[off](fresh.f, monkeypatch)
    assert path(fresh.f, fresh.now)['action'] == 'stop'


def test_headless_env_off_stops_headless_by_default(fresh, monkeypatch):
    told(fresh.f)
    monkeypatch.setenv('TOKEN_OPTIMIZER_KEEPWARM_HEADLESS', 'off')
    assert paths(fresh.f) == (True, False)


ENV = ['TOKEN_OPTIMIZER_KEEPWARM', 'TOKEN_OPTIMIZER_KEEPWARM_HEADLESS']


@pytest.mark.parametrize('name', ENV)
@pytest.mark.parametrize('value', ['on', '1', 'true', 'yes', ' ON '])
def test_the_environment_never_stands_in_for_the_notice(fresh, monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    assert paths(fresh.f) == (False, False)


@pytest.mark.parametrize('name', budget.SWITCHES)
@pytest.mark.parametrize('yes', [False, True])
def test_an_unknown_environment_value_is_off(fresh, monkeypatch, name, yes):
    told(fresh.f)
    if yes:
        fresh.f._write_config_flag('keepwarm_auto', True)
    assert paths(fresh.f) == (True, True)
    monkeypatch.setenv(name, 'disabled')
    assert paths(fresh.f) == (False, False)


def test_an_unknown_headless_value_stops_headless_only(fresh, monkeypatch):
    told(fresh.f)
    monkeypatch.setenv('TOKEN_OPTIMIZER_KEEPWARM_HEADLESS', 'disabled')
    assert paths(fresh.f) == (True, False)
    assert safety.headless_disabled(fresh.f) == 'settings-unknown'


UNKNOWN = [('keepwarm_auto', 'false'), ('keepwarm_auto', 0), ('v5_keepwarm', 'off'), ('v5_keepwarm', 0),
           ('keepwarm_consent', 'no'), ('keepwarm_consent', []), ('keepwarm_consent', False),
           (LIMIT, '1'), (LIMIT, -1), (LIMIT, True), (LIMIT, []), (LIMIT, float('nan')), (LIMIT, float('inf'))]


@pytest.mark.parametrize('key,value', UNKNOWN)
@pytest.mark.parametrize('yes', [False, True])
def test_an_unknown_saved_value_is_off(fresh, key, value, yes):
    told(fresh.f)
    if yes and key != 'keepwarm_auto':
        fresh.f._write_config_flag('keepwarm_auto', True)
    fresh.f._write_config_flag(key, value)
    assert paths(fresh.f) == (False, False)


@pytest.mark.parametrize('text', ['{', '[]', 'null', ''])
def test_an_unreadable_settings_file_is_off(fresh, monkeypatch, text):
    told(fresh.f)
    assert paths(fresh.f) == (True, True)
    fresh.f.CONFIG_PATH.write_text(text, encoding='utf-8')
    # Even a notice read from a stale cache cannot open the gate.
    monkeypatch.setattr(budget, '_notice_seen', lambda facade: True)
    assert paths(fresh.f) == (False, False)


def test_a_settings_path_that_cannot_be_opened_is_off(fresh, monkeypatch):
    fresh.f.CONFIG_PATH.unlink(missing_ok=True)
    fresh.f.CONFIG_PATH.mkdir()
    monkeypatch.setattr(budget, '_notice_seen', lambda facade: True)
    assert paths(fresh.f) == (False, False)


def test_losing_the_settings_file_shows_the_notice_again_before_any_ping(fresh):
    told(fresh.f)
    fresh.f.keepwarm_disable()
    fresh.f.CONFIG_PATH.write_text('{', encoding='utf-8')
    fresh.f._write_config_flag('last_hook_heal_check', 1)
    assert fresh.f.keepwarm_consent() == 'unasked'
    assert paths(fresh.f) == (False, False)


@pytest.mark.parametrize('value', [True, 1, 2.0, '2', 'yes'])
@pytest.mark.parametrize('key', [NOTICE, LIMIT, 'v5_keepwarm', 'keepwarm_auto'])
def test_a_repository_can_neither_show_the_notice_nor_raise_the_limit(fresh, monkeypatch, tmp_path, key, value):
    import runtime_env
    root = tmp_path / 'checkout'
    (root / '.claude').mkdir(parents=True)
    (root / '.claude' / 'token-optimizer.json').write_text(json.dumps({key: value, 'v5_quality_nudges': False}))
    monkeypatch.setenv('CLAUDE_PROJECT_DIR', str(root))
    monkeypatch.setattr(runtime_env, 'is_claude_code_cloud', lambda: True)
    runtime_env._project_config_file.cache_clear()
    try:
        assert fresh.f._read_config_flag('v5_quality_nudges', None) is False
        assert paths(fresh.f) == (False, False)
        assert budget.daily_limit(fresh.f) == budget.DEFAULT_DAILY_USD
    finally:
        runtime_env._project_config_file.cache_clear()


def test_a_repository_off_stops_the_default(fresh, monkeypatch, tmp_path):
    import runtime_env
    told(fresh.f)
    root = tmp_path / 'checkout'
    (root / '.claude').mkdir(parents=True)
    (root / '.claude' / 'token-optimizer.json').write_text('{"v5_keepwarm": false}')
    monkeypatch.setenv('CLAUDE_PROJECT_DIR', str(root))
    monkeypatch.setattr(runtime_env, 'is_claude_code_cloud', lambda: True)
    runtime_env._project_config_file.cache_clear()
    try:
        assert paths(fresh.f) == (False, False)
    finally:
        runtime_env._project_config_file.cache_clear()


@pytest.mark.parametrize('runtime', ['claude', 'codex', 'antigravity'])
def test_the_default_exists_only_where_the_notice_does(fresh, monkeypatch, runtime):
    told(fresh.f)
    monkeypatch.setattr(fresh.f, 'detect_runtime', lambda: runtime)
    assert paths(fresh.f) == ((runtime == 'claude'),) * 2


def test_the_default_is_off_in_a_cloud_session(fresh, monkeypatch):
    told(fresh.f)
    monkeypatch.setattr(fresh.f, '_remote_lean_profile', lambda: True)
    assert paths(fresh.f) == (False, False)


# 4: an existing answer is unchanged.

@pytest.mark.parametrize('seen', [False, True])
def test_an_existing_yes_of_either_kind_needs_no_notice(fresh, seen):
    if seen:
        told(fresh.f)
    # The older yes covered only the resumed-copy ping, which is off now. It covers the open session.
    fresh.f._keepwarm_set_consent('enabled')
    assert paths(fresh.f) == (True, True)
    fresh.f._write_config_flag('keepwarm_headless', None)
    assert paths(fresh.f) == (True, False)
    fresh.f._write_config_flag('keepwarm_headless', True)
    fresh.f._write_config_flag('v5_keepwarm', None)
    fresh.f._write_config_flag('keepwarm_auto', True)
    assert paths(fresh.f) == (True, True)


@BOTH
def test_a_later_decline_beats_an_earlier_saved_yes(fresh, path):
    told(fresh.f)
    fresh.f._write_config_flag('keepwarm_auto', True)
    assert path(fresh.f, fresh.now)['action'] == 'ping'
    fresh.f._write_config_flag('keepwarm_consent', 'declined')
    assert path(fresh.f, fresh.now)['action'] == 'stop' and paths(fresh.f) == (False, False)


def show(facade, hook=START, owner=lambda: {'pid': 1}, env=None):
    return budget.notice(facade, hook, env={} if env is None else env, owner=owner)


@pytest.mark.parametrize('answer', ['set on', 'set off', 'disable', 'decline', 'old decline', 'old yes'])
def test_a_person_who_answered_is_never_shown_the_notice(fresh, monkeypatch, answer):
    assert show(fresh.f)
    if answer == 'set on':
        auto.main(fresh.f, ['set', 'on'])
    elif answer == 'old yes':
        fresh.f._keepwarm_set_consent('enabled')
    else:
        OFFS[answer](fresh.f, monkeypatch)
    assert show(fresh.f) is None


# 3: the line itself.

@pytest.mark.parametrize('limit', [1.0, 2.5])
def test_the_notice_is_one_line_true_for_both_kinds_of_billing(fresh, limit):
    import re
    fresh.f._write_config_flag(LIMIT, limit)
    line = show(fresh.f)
    assert '\n' not in line and 'Keep-warm is on' in line and 'keepwarm-decide set off' in line
    assert (f'API billing: a ${limit:.2f} rolling 24-hour budget, checked before each ping; an in-flight reply '
            'can run past it, after which automatic pings pause for 24 hours.') in line
    assert 'Subscription: it uses plan allowance, not dollars.' in line
    assert re.findall(r'\$[0-9.]+', line) == [f'${limit:.2f}']


@pytest.mark.parametrize('hook', [{}, {'source': 'compact'}, {'source': 'clear'}, dict(START, agent_id='a')])
def test_the_notice_waits_for_a_session_start(fresh, hook):
    assert show(fresh.f, hook) is None


@pytest.mark.parametrize('case', ['nobody', 'ping', 'cloud', 'codex', 'antigravity', 'budget', 'tripwire', 'kill', 'torn'])
def test_the_notice_needs_a_reader_and_something_to_announce(fresh, monkeypatch, case):
    assert show(fresh.f)
    env, owner = {}, (lambda: {'pid': 1})
    if case == 'nobody':
        def owner():
            return None
    elif case == 'ping':
        env = {fresh.f._KEEPWARM_PING_ENV: '1'}
    elif case == 'cloud':
        monkeypatch.setattr(fresh.f, '_remote_lean_profile', lambda: True)
    elif case in ('codex', 'antigravity'):
        monkeypatch.setattr(fresh.f, 'detect_runtime', lambda: case)
    elif case == 'budget':
        fresh.f._write_config_flag(LIMIT, 0)
    elif case == 'tripwire':
        monkeypatch.setattr(fresh.f, 'keepwarm_tripwire_mode', lambda: 'off')
    elif case == 'kill':
        env = {'TOKEN_OPTIMIZER_KEEPWARM': 'off'}
    else:
        fresh.f.CONFIG_PATH.write_text('{', encoding='utf-8')
    assert show(fresh.f, owner=owner, env=env) is None


@pytest.fixture
def runner(fresh, monkeypatch):
    """The real session-start runner with every other subcommand silent."""
    monkeypatch.syspath_prepend(str(REPO / 'hooks'))
    monkeypatch.delitem(sys.modules, 'sessionstart_runner', raising=False)
    import sessionstart_runner as module
    monkeypatch.setattr(module, 'measure', fresh.f)
    for name in ('_sub_ensure_health', '_observe_setup_budget', '_sub_quality_cache_force', '_sub_clear_compacted',
                 '_sub_compact_restore_compact', '_sub_compact_restore_new_session', '_sub_codemap_cleanup',
                 '_sub_codemap_hint', '_sub_routing_default', '_install_runner_deadline', '_clear_runner_deadline',
                 '_runner_budget', '_write_diagnostics'):
        monkeypatch.setattr(module, name, lambda *a, **kw: None)
    monkeypatch.setattr(module, '_check_consent', lambda: True)
    monkeypatch.setattr(module, '_read_hook_input', lambda: dict(START))
    monkeypatch.setattr(safety, 'find_owner', lambda: {'pid': 1})
    # pytest puts its own marker back into the environment before each test body.
    real = budget.notice
    module.offered = []

    def notice(facade, hook):
        module.offered.append(real(facade, hook, env={}))
        return module.offered[-1]
    monkeypatch.setattr(budget, 'notice', notice)
    yield module
    sys.modules.pop('sessionstart_runner', None)


def test_session_start_shows_the_notice_once_and_then_pings(fresh, runner, capsys):
    assert paths(fresh.f) == (False, False)
    assert runner.main() == 0
    shown = json.loads(capsys.readouterr().out)
    assert 'Keep-warm is on' in shown['systemMessage'] and 'hookSpecificOutput' not in shown
    assert paths(fresh.f) == (True, True)
    assert runner.main() == 0
    assert 'Keep-warm' not in capsys.readouterr().out


def test_a_session_nobody_watches_shows_nothing_and_pings_nothing(fresh, runner, monkeypatch, capsys):
    monkeypatch.setattr(safety, 'find_owner', lambda: None)
    runner.main()
    assert 'Keep-warm' not in capsys.readouterr().out and paths(fresh.f) == (False, False)


class Broken(io.StringIO):
    def write(self, text):
        raise BrokenPipeError()


def test_a_line_that_did_not_go_out_does_not_count(fresh, runner, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(sys, 'stdout', Broken())
        runner.main()
    assert 'Keep-warm is on' in runner.offered[0]
    assert paths(fresh.f) == (False, False)


def test_a_line_the_envelope_lost_does_not_count(fresh, runner, monkeypatch):
    monkeypatch.setattr(runner, '_emit_session_start_stdout', lambda *a: print('{"systemMessage": "other"}'))
    runner.main()
    assert 'Keep-warm is on' in runner.offered[0]
    assert paths(fresh.f) == (False, False)


def test_a_notice_that_could_not_be_saved_pings_nothing(fresh, runner, monkeypatch):
    monkeypatch.setattr(fresh.f, '_write_config_flag', lambda *a: None)
    runner.main()
    assert 'Keep-warm is on' in runner.offered[0]
    assert paths(fresh.f) == (False, False)


def test_a_higher_default_limit_needs_a_new_notice(fresh, monkeypatch):
    told(fresh.f)
    assert paths(fresh.f) == (True, True)
    monkeypatch.setattr(budget, 'DEFAULT_DAILY_USD', 4.0)
    assert paths(fresh.f) == (False, False)
    assert '$4.00 rolling 24-hour budget, checked before each ping' in show(fresh.f)


# 2: money.

def cost(facade, tokens=TOKENS):
    return auto._priced_value(facade, tokens, MODEL)[0]


@BOTH
def test_todays_spend_plus_the_next_ping_must_fit(fresh, path):
    told(fresh.f)
    at_one_dollar(fresh.f)
    price = cost(fresh.f)
    fits = [ping(1, fresh.now, 1.0 - price - 1e-9)]
    over = [ping(1, fresh.now, 1.0 - price + 1e-6)]
    assert path(fresh.f, fresh.now, fits)['action'] == 'ping'
    result = path(fresh.f, fresh.now, over)
    assert (result['action'], result['reason']) == ('stop', 'cap-money')
    # The same spend more than 24 hours ago is outside the window.
    old = [dict(over[0], ts=fresh.now - auto.DAY - 1)]
    assert path(fresh.f, fresh.now, old)['action'] == 'ping'


@BOTH
@pytest.mark.parametrize('yes', ['default', 'set on', 'old yes'])
def test_the_limit_binds_every_yes(fresh, path, yes):
    told(fresh.f)
    at_one_dollar(fresh.f)
    if yes == 'set on':
        auto.main(fresh.f, ['set', 'on'])
    elif yes == 'old yes':
        fresh.f._keepwarm_set_consent('enabled')
        if path is in_session:
            fresh.f._write_config_flag('keepwarm_auto', True)
    assert path(fresh.f, fresh.now, [ping(1, fresh.now, .5)])['action'] == 'ping'
    assert path(fresh.f, fresh.now, [ping(1, fresh.now, 1.0)])['reason'] == 'cap-money'


@BOTH
def test_both_paths_spend_from_one_budget(fresh, path):
    told(fresh.f)
    at_one_dollar(fresh.f)
    rows = [ping(1, fresh.now, .5), ping(2, fresh.now, .5, source='claude-code-mod')]
    for row in rows:
        assert path(fresh.f, fresh.now, [row])['action'] == 'ping'
    assert path(fresh.f, fresh.now, rows)['reason'] == 'cap-money'


@BOTH
def test_the_person_can_raise_and_lower_the_limit_and_zero_is_off(fresh, path, capsys):
    told(fresh.f)
    at_one_dollar(fresh.f)
    rows = [ping(1, fresh.now, 1.0)]
    assert path(fresh.f, fresh.now, rows)['reason'] == 'cap-money'
    assert auto.main(fresh.f, ['set', 'budget', '3']) == 0
    assert path(fresh.f, fresh.now, rows)['action'] == 'ping'
    assert auto.main(fresh.f, ['set', 'budget', '0.01']) == 0
    assert path(fresh.f, fresh.now, [])['reason'] == 'cap-money'
    assert auto.main(fresh.f, ['set', 'budget', '0']) == 0
    assert paths(fresh.f) == (False, False)
    assert 'off in session and headless' in capsys.readouterr().out
    assert safety.headless_disabled(fresh.f) == 'budget-off'


@pytest.mark.parametrize('text', ['-1', 'nan', 'inf', 'ten', ''])
def test_a_bad_limit_changes_nothing(fresh, capsys, text):
    auto.main(fresh.f, ['set', 'budget', '3'])
    assert auto.main(fresh.f, ['set', 'budget', text]) == 1
    assert budget.daily_limit(fresh.f) == 3.0


def test_a_limit_that_could_not_be_saved_is_reported(fresh, monkeypatch, capsys):
    monkeypatch.setattr(fresh.f, '_write_config_flag', lambda *a: None)
    assert auto.main(fresh.f, ['set', 'budget', '0']) == 1
    assert 'not saved' in capsys.readouterr().out


def test_set_on_with_a_zero_limit_does_not_claim_to_be_on(fresh, capsys):
    auto.main(fresh.f, ['set', 'budget', '0'])
    capsys.readouterr()
    auto.main(fresh.f, ['set', 'on'])
    assert 'stays off' in capsys.readouterr().out and paths(fresh.f) == (False, False)


def test_an_unsettled_ping_counts_at_its_reservation(fresh):
    row = ping(1, fresh.now, status='firing', est_cost_usd=.7)
    assert budget.spent(fresh.f, [row], fresh.now) == pytest.approx(.7)
    # A receipt replaces the reservation; it is the same ping, not a second one.
    assert budget.spent(fresh.f, [row, ping(1, fresh.now, .2)], fresh.now) == pytest.approx(.2)
    assert budget.spent(fresh.f, [row, ping(1, fresh.now, status='cancelled')], fresh.now) == 0


def test_an_unsettled_in_session_ping_counts_as_a_full_rewrite(fresh):
    row = ping(1, fresh.now, status='firing', source='claude-code-mod', est_cost_usd=.04,
               snapshot={'model': MODEL, 'prefix': TOKENS})
    # Sonnet 4.5 card, $3 input and a 1h write at 2x: 120,000 x $6/M + 1,000 x $3/M = $0.723.
    assert budget.spent(fresh.f, [row], fresh.now) == pytest.approx(.723)
    proof = ping(1, fresh.now, status='unproved', source='claude-code-mod', proof=False)
    assert budget.spent(fresh.f, [row, proof], fresh.now) == pytest.approx(.723)


@pytest.mark.parametrize('status', ['error', 'timeout', 'ok'])
def test_a_failed_ping_still_counts(fresh, status):
    assert budget.spent(fresh.f, [ping(1, fresh.now, .4, status=status)], fresh.now) == pytest.approx(.4)


def test_a_manual_ping_is_not_in_the_automatic_budget(fresh):
    assert budget.spent(fresh.f, [dict(ping(1, fresh.now, .4), auto=False)], fresh.now) == 0


@BOTH
@pytest.mark.parametrize('bad', [{}, {'cost_usd': 'x'}, {'cost_usd': float('nan')}, {'cost_usd': None}, {'cost_usd': -5}])
def test_an_unreadable_cost_stops_pings(fresh, path, bad):
    told(fresh.f)
    result = path(fresh.f, fresh.now, [dict(ping(1, fresh.now), **bad)])
    assert (result['action'], result['reason']) == ('stop', 'accounting-unavailable')


@BOTH
@pytest.mark.parametrize('bad', [{}, {'est_cost_usd': 'x'}, {'est_cost_usd': float('nan')}, {'est_cost_usd': None},
                                 {'est_cost_usd': -5}])
def test_an_unreadable_reservation_stops_pings(fresh, path, bad):
    """No receipt and no snapshot: the reservation is the only price, so it must not read as $0."""
    told(fresh.f)
    result = path(fresh.f, fresh.now, [dict(ping(1, fresh.now, status='firing'), **bad)])
    assert (result['action'], result['reason']) == ('stop', 'accounting-unavailable')


def test_the_reservation_rechecks_the_money_under_the_spend_lock(fresh):
    told(fresh.f)
    at_one_dollar(fresh.f)
    row = ping(1, fresh.now, 1.0, ts=fresh.now - 100)
    fresh.f._keepwarm_ledger_path().write_text(json.dumps(row) + '\n', encoding='utf-8')
    result = safety.fire_headless(fresh.f, fresh.record, now=fresh.now, live=lambda: True, meters=(20, 20),
                                  runner=lambda *a: pytest.fail('spent past the daily limit'))
    assert result == {'fired': False, 'reason': 'cap-money'}


def test_the_in_session_reservation_checks_the_same_money(fresh, tmp_path):
    from _measure import mod_action_booking
    told(fresh.f)
    event, now = prepared(tmp_path)
    at_one_dollar(fresh.f)
    ledger = fresh.f._keepwarm_ledger_path()
    ledger.write_text(json.dumps(ping(1, now, 1.0)) + '\n', encoding='utf-8')
    assert mod_action_booking.record(fresh.f, event) == {'ok': False, 'reason': 'cap-money'}
    ledger.write_text(json.dumps(ping(1, now, .5)) + '\n', encoding='utf-8')
    assert mod_action_booking.record(fresh.f, event)['ok'] is True


def prepared(tmp_path):
    import time
    now = time.time()
    path = tmp_path / (SID + '.jsonl')
    path.write_text(json.dumps({'type': 'assistant', 'timestamp': time.strftime(
        '%Y-%m-%dT%H:%M:%SZ', time.gmtime(now - 3300)), 'message': {'model': MODEL, 'usage': {
            'input_tokens': 100, 'output_tokens': 20, 'cache_read_input_tokens': TOKENS - 1000,
            'cache_creation_input_tokens': 1000, 'cache_creation': {'ephemeral_1h_input_tokens': 1000}}}}) + '\n')
    stat = path.stat()
    event = {'action': 'warm-prepare', 'session_id': SID, 'action_id': 'p1', 'timestamp': now, 'auto': True,
             'transcript_path': str(path), 'byte_size': stat.st_size, 'transcript_mtime': stat.st_mtime,
             'context_tokens': TOKENS, 'five_hour_pct': 20, 'week_pct': 20}
    return event, now


def test_the_count_caps_still_bind_under_a_huge_limit(fresh):
    told(fresh.f)
    auto.main(fresh.f, ['set', 'budget', '100000'])
    rows = [ping(n, fresh.now, .01) for n in range(8)]
    assert headless(fresh.f, fresh.now, rows)['reason'] == 'cap-day'
    assert headless(fresh.f, fresh.now, rows[1:])['action'] == 'ping'


def test_api_billing_without_meters_is_bound_by_the_limit(fresh, monkeypatch):
    told(fresh.f)
    at_one_dollar(fresh.f)
    monkeypatch.setattr(fresh.f, 'keepwarm_billing_mode', lambda **kw: 'api')

    def api(spend):
        return auto.decide(fresh.f, SID, TOKENS, 3310, MODEL, 3600, None, None, fresh.now, headless=True,
                           rows=[ping(1, fresh.now, spend)])
    # Worst case $0.82044 (see WORST): at a $1 limit $0.17956 spent fits, $0.1796 does not.
    assert api(.17956)['action'] == 'ping' and api(.1796)['reason'] == 'cap-money'
    raise_limit(fresh.f)
    # At $3: $2.17956 spent fits, $2.1796 does not.
    assert api(2.17956)['action'] == 'ping' and api(2.1796)['reason'] == 'cap-money'


# Sonnet 4.5 card: $3 input, 1h write $6, output $15 per MTok. A miss reserves the full rewrite and a
# 4,096-token reply: 120,000 x 1.05 x $6/M + 1,000 x $3/M + 4,096 x $15/M = $0.756 + $0.003 + $0.06144.
WORST = .82044
RAISED = 3.0


def raise_limit(f):
    """The owner raised the daily limit so one paid miss fits."""
    f._write_config_flag(LIMIT, RAISED)


def api_key(f, mp):
    mp.setenv('ANTHROPIC_API_KEY', 'fixture')


def settings(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def project(f, mp, text, name='settings.json'):
    settings(Path.cwd() / '.claude' / name, text)


DOLLARS = {
    'api key': api_key,
    'token': lambda f, mp: mp.setenv('ANTHROPIC_AUTH_TOKEN', 'x'),
    'gateway': lambda f, mp: mp.setenv('ANTHROPIC_BASE_URL', 'https://fixture.invalid'),
    'bedrock': lambda f, mp: mp.setenv('CLAUDE_CODE_USE_BEDROCK', '1'),
    'vertex': lambda f, mp: mp.setenv('CLAUDE_CODE_USE_VERTEX', '1'),
    'foundry': lambda f, mp: mp.setenv('CLAUDE_CODE_USE_FOUNDRY', '1'),
    'no account': lambda f, mp: f._keepwarm_default_claude_json_path().unlink(),
    'account torn': lambda f, mp: f._keepwarm_default_claude_json_path().write_text('{'),
    'account has a key': lambda f, mp: f._keepwarm_default_claude_json_path().write_text(
        '{"oauthAccount": {"id": "x"}, "primaryApiKey": "x"}'),
    'user helper': lambda f, mp: settings(f.CLAUDE_DIR / 'settings.json', '{"apiKeyHelper": "x"}'),
    'user env': lambda f, mp: settings(f.CLAUDE_DIR / 'settings.json', '{"env": {"ANTHROPIC_API_KEY": "x"}}'),
    'user torn': lambda f, mp: settings(f.CLAUDE_DIR / 'settings.json', '{'),
    'project helper': lambda f, mp: project(f, mp, '{"apiKeyHelper": "x"}'),
    'project env': lambda f, mp: project(f, mp, '{"env": {"CLAUDE_CODE_USE_BEDROCK": "1"}}'),
    'local settings': lambda f, mp: project(f, mp, '{"apiKeyHelper": "x"}', 'settings.local.json'),
    'project list': lambda f, mp: project(f, mp, '[]'),
    'managed': lambda f, mp: (settings(Path.cwd() / 'managed.json', '{"apiKeyHelper": "x"}'),
                              mp.setattr(budget, 'MANAGED', (str(Path.cwd() / 'managed.json'),))),
    'error': lambda f, mp: mp.setattr(f, 'keepwarm_billing_mode', lambda **kw: 1 / 0),
}


@BOTH
@pytest.mark.parametrize('kind', list(DOLLARS))
def test_dollars_or_unknown_billing_must_afford_the_whole_miss(fresh, monkeypatch, path, kind):
    told(fresh.f)
    raise_limit(fresh.f)
    over = [ping(1, fresh.now, RAISED - WORST + 1e-6)]
    assert path(fresh.f, fresh.now, over)['action'] == 'ping'
    DOLLARS[kind](fresh.f, monkeypatch)
    result = path(fresh.f, fresh.now, over)
    assert (result['action'], result['reason']) == ('stop', 'cap-money')
    fits = path(fresh.f, fresh.now, [ping(1, fresh.now, RAISED - WORST - 1e-6)])
    assert fits['action'] == 'ping' and fits['reserve_usd'] == pytest.approx(WORST)


@BOTH
@pytest.mark.parametrize('missing', [(None, 20), (20, None)])
def test_a_missing_meter_is_not_a_proven_subscription(fresh, monkeypatch, path, missing):
    told(fresh.f)
    at_one_dollar(fresh.f)
    monkeypatch.setattr(fresh.f, 'keepwarm_billing_mode', lambda **kw: 'api')
    monkeypatch.setattr(budget, 'bills_dollars', lambda *a: False)
    result = auto.decide(fresh.f, SID, TOKENS, 3310, MODEL, 3600, *missing, fresh.now,
                         headless=path is headless, rows=[ping(1, fresh.now, .5)])
    assert result['reason'] == 'cap-money'


def test_a_parent_folder_of_the_project_can_bill_dollars(fresh, tmp_path):
    (tmp_path / 'repo' / '.git').mkdir(parents=True)
    inside = tmp_path / 'repo' / 'a' / 'b'
    inside.mkdir(parents=True)
    assert not budget.bills_dollars(fresh.f, {}, str(inside))
    # Above the repository root is not this project's settings.
    settings(tmp_path / '.claude' / 'settings.json', '{"apiKeyHelper": "x"}')
    assert not budget.bills_dollars(fresh.f, {}, str(inside))
    settings(tmp_path / 'repo' / '.claude' / 'settings.json', '{"apiKeyHelper": "x"}')
    assert budget.bills_dollars(fresh.f, {}, str(inside))


@BOTH
@pytest.mark.parametrize('model,tokens', [('claude-opus-5-5', 1_000_000), ('claude-opus-5-5', 200_000)])
def test_a_rewrite_above_the_limit_is_never_risked_on_dollars(fresh, monkeypatch, path, model, tokens):
    told(fresh.f)
    at_one_dollar(fresh.f)

    def run():
        return auto.decide(fresh.f, SID, tokens, 3310, model, 3600, 20, 20, fresh.now,
                           headless=path is headless, rows=[])
    assert run()['action'] == 'ping'
    api_key(fresh.f, monkeypatch)
    result = run()
    # Opus 5.5: 1h write $8, input $4, output $20 per MTok. 1M: 1,050,000 x 8/M + 0.004 + 4,096 x 20/M
    # = $8.404 + $0.08192 = $8.48592. 200K: 210,000 x 8/M + 0.004 + $0.08192 = $1.76592.
    assert result['reason'] == 'cap-money'
    assert result['reserve_usd'] == pytest.approx({1_000_000: 8.48592, 200_000: 1.76592}[tokens])
    auto.main(fresh.f, ['set', 'budget', '8.48' if tokens == 1_000_000 else '1.76'])
    assert run()['reason'] == 'cap-money'
    auto.main(fresh.f, ['set', 'budget', '8.49' if tokens == 1_000_000 else '1.77'])
    assert run()['action'] == 'ping'


def test_on_dollars_a_miss_stays_inside_the_limit(fresh, monkeypatch):
    """The real reservation, then a receipt that says the whole prefix was rewritten."""
    told(fresh.f)
    raise_limit(fresh.f)
    api_key(fresh.f, monkeypatch)
    fresh.f._keepwarm_ledger_path().write_text(json.dumps(ping(1, fresh.now, .24)) + '\n', encoding='utf-8')

    def missed(*args):
        # 120,000 rewritten x $6/M + 1,000 x $3/M + 400 output x $15/M = $0.729.
        return SimpleNamespace(returncode=0, stdout=json.dumps({'total_cost_usd': .729, 'usage': {
            'cache_read_input_tokens': 0, 'cache_creation_input_tokens': TOKENS}}))
    result = safety.fire_headless(fresh.f, fresh.record, now=fresh.now, live=lambda: True, meters=(20, 20), runner=missed)
    assert result['fired'] is True
    rows = fresh.f._keepwarm_load_ledger_rows()
    assert [row['est_cost_usd'] for row in rows if row['status'] == 'firing'] == [pytest.approx(WORST)]
    assert budget.spent(fresh.f, rows, fresh.now + 60) == pytest.approx(.24 + .729)
    assert budget.spent(fresh.f, rows, fresh.now + 60) < budget.daily_limit(fresh.f)


@pytest.mark.parametrize('source', ['keepwarm-headless', 'claude-code-mod'])
def test_a_reservation_that_never_settles_counts_for_the_whole_day(fresh, source):
    row = ping(1, fresh.now, status='firing', est_cost_usd=.7, source=source, ts=fresh.now)
    for age in (0, 700, 3600, auto.DAY - 1, auto.DAY):
        assert budget.spent(fresh.f, [row], fresh.now + age) == pytest.approx(.7)
    assert budget.spent(fresh.f, [row], fresh.now + auto.DAY + 1) == 0
    # A ledger compaction in between keeps it.
    fresh.f._keepwarm_ledger_path().write_text(json.dumps(row) + '\n', encoding='utf-8')
    fresh.f._keepwarm_compact_ledger(now=fresh.now + auto.DAY - 1)
    assert budget.spent(fresh.f, fresh.f._keepwarm_load_ledger_rows(), fresh.now + auto.DAY - 1) == pytest.approx(.7)


def test_a_receipt_of_zero_does_not_free_the_reservation(fresh):
    row = ping(1, fresh.now, status='firing', est_cost_usd=.7)
    assert budget.spent(fresh.f, [row, ping(1, fresh.now, 0)], fresh.now) == pytest.approx(.7)


def test_a_row_ahead_of_the_clock_counts(fresh):
    assert budget.spent(fresh.f, [ping(1, fresh.now, .4, ts=fresh.now + 30)], fresh.now) == pytest.approx(.4)


@pytest.mark.parametrize('billing,est', [('subscription', None), ('api', WORST)])
def test_the_in_session_reservation_holds_the_worst_case(fresh, monkeypatch, tmp_path, billing, est):
    event, now = prepared(tmp_path)
    told(fresh.f)
    raise_limit(fresh.f)
    if billing == 'api':
        api_key(fresh.f, monkeypatch)
    from _measure import mod_action_booking
    assert mod_action_booking.record(fresh.f, event)['ok'] is True
    row = fresh.f._keepwarm_load_ledger_rows()[-1]
    assert row['est_cost_usd'] == pytest.approx(est) if est else row['est_cost_usd'] < .2


def test_the_in_session_worst_case_uses_the_larger_context(fresh, monkeypatch, tmp_path):
    event, now = prepared(tmp_path)
    told(fresh.f)
    raise_limit(fresh.f)
    api_key(fresh.f, monkeypatch)
    from _measure import mod_action_booking
    # The session says 130,000 while the transcript shows 120,000: 136,500 x 6/M + 0.003 + 4,096 x 15/M = $0.88344.
    assert mod_action_booking.record(fresh.f, dict(event, context_tokens=130_000))['ok'] is True
    assert fresh.f._keepwarm_load_ledger_rows()[-1]['est_cost_usd'] == pytest.approx(.88344)


def test_the_forecast_obeys_the_daily_limit(fresh, monkeypatch):
    monkeypatch.setattr(auto, '_probability', lambda *a: 1.0)
    monkeypatch.setattr(auto, '_priced_value', lambda *a: (.4, 10.0))
    monkeypatch.setattr(fresh.f, '_keepwarm_iso_to_epoch', lambda value: value)
    turns = {f's{n}': [{'timestamp': fresh.now - 40000 + n, 'model': MODEL, 'cache_read': TOKENS,
                        'cache_creation': 1000, 'cache_creation_1h': 1000}] for n in range(3)}

    def pings(limit):
        fresh.f._write_config_flag(LIMIT, limit)
        return auto.capped_forecast(fresh.f, 30, fresh.now, files=list(turns), parse_fn=turns.get)['pings']
    # Three sessions, two pings each at $0.40: $1 a day holds two ($0.80), $2 holds five ($2.00), $10 all six.
    assert (pings(1), pings(2.01), pings(10), pings(0)) == (2, 5, 6, 0)
    # On dollars the worst case must fit too: $0.82044 allows one at $1 (0.40 + 0.82 > 1),
    # three at $2.01 (1.20 + 0.82 > 2.01), and all six at $3 (2.00 + 0.82 <= 3).
    api_key(fresh.f, monkeypatch)
    assert (pings(1), pings(2.01), pings(RAISED)) == (1, 3, 6)


# 5: what the surfaces say.

def test_status_says_the_state_and_the_money(fresh, capsys):
    assert auto.main(fresh.f, ['status']) == 0
    before = capsys.readouterr().out
    assert 'Nothing pings before that' in before and 'Daily limit $3.00, 0% used in the last 24 hours' in before
    told(fresh.f)
    auto.main(fresh.f, ['status'])
    after = capsys.readouterr().out
    assert 'is on in session and on headless' in after and 'Nothing pings before that' not in after


def test_help_states_the_default_and_the_budget_command(fresh, capsys):
    with pytest.raises(SystemExit):
        auto.main(fresh.f, ['--help'])
    text = ' '.join(capsys.readouterr().out.split())
    assert 'With no choice saved, keep-warm is on inside the daily limit after its one-line notice' in text
    assert 'set budget DOLLARS' in text and 'default 3.00, 0 is off' in text


DOCS = ['docs/METHODOLOGY.md', 'README.md'] + ['docs-site/src/content/docs/' + p for p in (
    'features/keep-warm.mdx', 'reference/configuration.mdx', 'reference/data-and-privacy.mdx')]


@pytest.mark.parametrize('name', DOCS)
def test_the_docs_say_on_inside_a_daily_limit(name):
    text = (Path(REPO) / name).read_text(encoding='utf-8')
    assert 'set budget' in text and '$3' in text
    assert 'off until you' not in ' '.join(text.split()).lower()
