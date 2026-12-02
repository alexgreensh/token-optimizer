"""A keep-warm reservation holds until a real receipt, covers a realistic reply, and undo restores the exact choice."""
import json
import subprocess
from types import SimpleNamespace

import pytest

from test_keepwarm_arm_dedup import m, REPO  # noqa: F401
from test_keepwarm_auto import ready_install, MODEL, SID, TOKENS  # noqa: F401
from test_keepwarm_default_on import fresh, told, at_one_dollar, api_key, ping, WORST, RAISED, raise_limit  # noqa: F401
from _measure import keepwarm_auto as auto, keepwarm_budget as budget, keepwarm_safety as safety

# Sonnet 4.5 card: $3 input, $0.30 read, $6 1h write, $15 output per MTok.
# Full rewrite without headroom: 120,000 x $6/M + 1,000 x $3/M = $0.723.
FALLBACK = .723


def budget_of(argv):
    return float(argv[argv.index('--max-budget-usd') + 1])


def fire(fresh, runner):
    return safety.fire_headless(fresh.f, fresh.record, now=fresh.now, live=lambda: True,
                                meters=(20, 20), runner=runner)


# Finding 9: the hand-worked ordinary ping at the default limit.

def test_an_ordinary_subscription_ping_is_still_sent_at_the_default_limit(fresh):
    """Subscription proven, Sonnet 4.5, 120,000-token prefix, nothing spent today, $3 default limit.

    Ping: 1,000 x $3/M + 126,000 x $0.30/M = $0.0408, below $3. Plan meters 20% and 20%.
    Ledger reservation: the full rewrite, $0.723. Host budget: min($0.723, $3.00 left) = $0.723.
    """
    told(fresh.f)
    assert budget.daily_limit(fresh.f) == budget.DEFAULT_DAILY_USD == 3.0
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
    at_one_dollar(fresh.f)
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
    at_one_dollar(fresh.f)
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
    at_one_dollar(fresh.f)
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
    assert budget.left(fresh.f, rows, fresh.now + 60) == pytest.approx(1.0 - WORST)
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


# A setting that was never saved is removed again, not saved as null.

def saved(f):
    return {key: value for key, value in json.loads(f.CONFIG_PATH.read_text(encoding='utf-8')).items() if key != auto.MARK}


@pytest.fixture
def team_off(fresh, monkeypatch):
    """A cloud session whose repository turns keep-warm off; call it to commit that setting."""
    import runtime_env
    root = fresh.f.CONFIG_PATH.parent / 'checkout'
    (root / '.claude').mkdir(parents=True)
    monkeypatch.setenv('CLAUDE_PROJECT_DIR', str(root))
    monkeypatch.setattr(runtime_env, 'is_claude_code_cloud', lambda: True)

    def commit():
        (root / '.claude' / 'token-optimizer.json').write_text('{"v5_keepwarm": false}', encoding='utf-8')
        runtime_env._project_config_file.cache_clear()
    runtime_env._project_config_file.cache_clear()
    yield commit
    runtime_env._project_config_file.cache_clear()


def test_undo_removes_every_setting_the_approval_added(fresh):
    told(fresh.f)
    before = saved(fresh.f)
    assert not set(before) & set(auto.CHOICE_KEYS)
    receipt = json.loads(json.dumps(approve(fresh.f)))
    assert saved(fresh.f)['keepwarm_auto'] is True
    assert auto.undo_item(fresh.f, receipt) is True
    assert saved(fresh.f) == before


def test_undo_keeps_a_null_that_really_was_saved(fresh):
    told(fresh.f)
    fresh.f._write_config_flag('v5_keepwarm', None)
    before = saved(fresh.f)
    receipt = json.loads(json.dumps(approve(fresh.f)))
    assert auto.undo_item(fresh.f, receipt) is True
    assert saved(fresh.f) == before and before['v5_keepwarm'] is None


def test_a_team_off_committed_after_the_approval_counts_again_after_undo(fresh, team_off):
    told(fresh.f)
    receipt = json.loads(json.dumps(approve(fresh.f)))
    team_off()
    assert auto.undo_item(fresh.f, receipt) is True
    assert 'v5_keepwarm' not in saved(fresh.f)
    assert fresh.f._read_config_flag('v5_keepwarm', None) is False
    assert paths_off(fresh.f)


def test_undo_never_copies_the_team_off_into_the_users_file(fresh, team_off):
    told(fresh.f)
    team_off()
    before = saved(fresh.f)
    assert paths_off(fresh.f)
    receipt = json.loads(json.dumps(approve(fresh.f)))
    # The approval really did override the repository's setting.
    assert fresh.f._read_config_flag('v5_keepwarm', None) is None
    assert auto.undo_item(fresh.f, receipt) is True
    assert saved(fresh.f) == before and paths_off(fresh.f)


def paths_off(f):
    return not auto._enabled(f) and safety.headless_disabled(f) == 'consent-declined'


def test_undo_that_could_not_be_saved_is_reported(fresh, monkeypatch):
    told(fresh.f)
    receipt = approve(fresh.f)
    monkeypatch.setattr(fresh.f, '_write_config_flag', lambda *a: None)
    with pytest.raises(OSError, match='could not be restored'):
        auto.undo_item(fresh.f, receipt)


def test_undo_waits_for_the_config_lock(fresh, monkeypatch):
    from contextlib import contextmanager
    told(fresh.f)
    receipt = approve(fresh.f)
    held = saved(fresh.f)

    @contextmanager
    def busy():
        yield False
    monkeypatch.setattr(fresh.f, '_config_lock', busy)
    with pytest.raises(OSError, match='could not be restored'):
        auto.undo_item(fresh.f, receipt)
    assert saved(fresh.f) == held


def test_undo_swaps_the_file_in_one_step(fresh, monkeypatch):
    told(fresh.f)
    receipt = approve(fresh.f)
    real, swapped = fresh.f.os.replace, []

    def replace(source, target):
        if str(target) == str(fresh.f.CONFIG_PATH):
            assert 'keepwarm_auto' in saved(fresh.f) or swapped
            swapped.append(json.loads(open(source, encoding='utf-8').read()))
        return real(source, target)
    monkeypatch.setattr(fresh.f.os, 'replace', replace)
    assert auto.undo_item(fresh.f, receipt) is True
    assert swapped and swapped[-1] == json.loads(fresh.f.CONFIG_PATH.read_text(encoding='utf-8'))
    assert not set(swapped[-1]) & set(auto.CHOICE_KEYS)


@pytest.mark.parametrize('before', [False, True])
def test_a_receipt_from_an_older_version_keeps_its_undo(fresh, before):
    told(fresh.f)
    fresh.f._write_config_flag('keepwarm_auto', True)
    assert auto.undo_item(fresh.f, {'ok': True, 'before': before, 'after': True}) is True
    assert saved(fresh.f)['keepwarm_auto'] is before


def test_a_receipt_with_settings_but_no_mark_cannot_prove_its_write(fresh):
    """An unreleased shape: the config carries a choice this receipt does not name."""
    told(fresh.f)
    approve(fresh.f)
    before = saved(fresh.f)
    receipt = {'ok': True, 'before': False, 'after': True, 'settings': {
        'before': {key: [False, None] for key in auto.CHOICE_KEYS},
        'after': {'keepwarm_auto': [True, True], 'v5_keepwarm': [False, None],
                  'keepwarm_consent': [False, None]}}}
    assert auto.undo_item(fresh.f, receipt) is False
    assert saved(fresh.f) == before
