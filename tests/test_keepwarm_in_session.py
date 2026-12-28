"""The open session's own ping: which models, what clears the margin, and what a missed ping stops."""
from datetime import datetime, timezone
import json
import os
from types import SimpleNamespace

import pytest
from test_keepwarm_arm_dedup import m  # noqa: F401  isolated measure facade fixture
from test_keepwarm_auto import decide, policy  # noqa: F401

from _measure import keepwarm_auto as auto, keepwarm_economics as economics, keepwarm_safety as safety
from _measure import mod_action_booking, savings_story

MODELS = ('claude-opus-5-6', 'claude-opus-5-5', 'claude-sonnet-5-6', 'claude-sonnet-5-5', 'claude-fable-5-2')
OPUS, OTHER = MODELS[0], MODELS[1]
TOKENS, MIN = 150_000, 60
START = 1_800_000_000.0


class Terminal:
    """Made-up sessions on a made-up clock, booked through the real reservation, ledger and gate."""

    def __init__(self, facade, root, monkeypatch):
        self.facade, self.root, self.now = facade, root, START
        monkeypatch.setattr(facade, 'time', SimpleNamespace(time=lambda: self.now, sleep=lambda s: None))
        facade._write_config_flag('keepwarm_consent', None)
        facade._write_config_flag('keepwarm_auto', True)
        facade._write_config_flag('keepwarm_daily_usd', 1000)  # the dollar limit has its own tests
        self.returns(400, 60)

    def returns(self, at_risk, returned, second=None):
        counts = {str(b): {'at_risk': at_risk, 'returned': returned} for b in auto.BUCKETS}
        if second:
            counts['6900'] = {'at_risk': second[0], 'returned': second[1]}
        path = auto._history_path(self.facade)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({'built_at': self.now, 'buckets': counts}))

    def path(self, sid):
        return self.root / f'{sid}.jsonl'

    def request(self, sid, model=OPUS, read=TOKENS, write=100):
        stamp = datetime.fromtimestamp(self.now, timezone.utc).isoformat().replace('+00:00', 'Z')
        with self.path(sid).open('a') as stream:
            for row in ({'type': 'user', 'timestamp': stamp, 'message': {'role': 'user', 'content': 'made up'}},
                        {'type': 'assistant', 'timestamp': stamp, 'requestId': f'{sid}-{self.now}', 'message': {
                            'id': f'{sid}-{self.now}', 'role': 'assistant', 'model': model,
                            'content': [{'type': 'text', 'text': 'made up'}],
                            'usage': {'input_tokens': 5, 'output_tokens': 9, 'cache_read_input_tokens': read,
                                      'cache_creation_input_tokens': write,
                                      'cache_creation': {'ephemeral_1h_input_tokens': write}}}}):
                stream.write(json.dumps(row) + '\n')
        os.utime(self.path(sid), (self.now, self.now))

    def decide(self, sid='next', model=OPUS, tokens=TOKENS, idle=55 * MIN):
        """What the terminal's timer does: book the returns so far, then ask."""
        self.facade.keepwarm_detect_realized(now=self.now)
        return auto.decide(self.facade, sid, tokens, idle, model, 3600, 20, 20, now=self.now)['reason']

    def book(self, sid, action, **fields):
        stat = self.path(sid).stat()
        return mod_action_booking.record(self.facade, {
            'action': action, 'action_id': f'{sid}-ping', 'session_id': sid, 'timestamp': self.now, 'auto': True,
            'transcript_path': str(self.path(sid)), 'byte_size': stat.st_size, 'transcript_mtime': stat.st_mtime,
            'five_hour_pct': 20, 'week_pct': 20, 'context_tokens': TOKENS + 100, **fields})

    def ping(self, sid, model=OPUS, missed=False):
        """One turn, 55 minutes of pause, one ping."""
        self.request(sid, model)
        self.now += 55 * MIN
        assert self.book(sid, 'warm-prepare')['ok']
        read, write = (0, TOKENS) if missed else (TOKENS, 0)
        assert self.book(sid, 'warm', proof=not missed, usage={
            'input_tokens': 14, 'output_tokens': 4, 'cache_read_input_tokens': read,
            'cache_creation_input_tokens': write})['ok']

    def back(self, sid, minutes, model=OPUS, cold=True):
        """The person's next request, so many minutes after the ping."""
        self.now += minutes * MIN
        self.request(sid, model, *((0, TOKENS) if cold else (TOKENS, 100)))
        self.now += MIN

    def net(self):
        return economics.headline_pool(self.facade, datetime.fromtimestamp(START - 60, timezone.utc).isoformat())


@pytest.fixture
def terminal(m, monkeypatch):
    facade, root = m
    return Terminal(facade, root, monkeypatch)


@pytest.mark.parametrize('model', MODELS)
def test_every_model_with_a_price_card_is_pinged_when_it_pays(terminal, monkeypatch, model):
    assert auto.MODELS_OFF == ()
    assert terminal.decide(model=model) == 'due'
    # 5 of 400 come back: the expected saving is below the cost of the ping itself.
    terminal.returns(400, 5)
    assert terminal.decide(model=model) == 'not-worth-it'
    terminal.returns(400, 60)
    monkeypatch.setattr(auto, 'MODELS_OFF', (model,))
    for spelled in (model, model + '[1m]', model + '-20261101'):
        assert auto.model_off(spelled)
    assert terminal.decide(model=model) == 'model-off'
    assert terminal.decide(model=next(other for other in MODELS if other != model)) == 'due'


@pytest.mark.parametrize('model', ['claude-made-up-9', 'some-other-model', ''])
def test_a_model_without_a_price_card_is_never_pinged(terminal, model):
    assert terminal.decide(model=model) == 'unpriced'


def test_the_gate_prices_a_ping_as_it_is_and_not_as_its_reservation(terminal, monkeypatch):
    # With the reservation's 4,096 reply tokens the same normal case never pinged.
    assert terminal.decide() == 'due'
    monkeypatch.setattr(auto, 'PING_REPLY_TOKENS', 4_096)
    assert terminal.decide() == 'not-worth-it'


@pytest.mark.parametrize('model', MODELS)
@pytest.mark.parametrize('tokens', [100_000, 150_000, 350_000])
def test_no_ping_whose_expected_saving_is_below_its_cost(terminal, model, tokens):
    pinged = 0
    for returned in range(0, 401, 4):
        terminal.returns(400, returned)
        out = auto.decide(terminal.facade, 'next', tokens, 3300, model, 3600, 20, 20, now=terminal.now)
        if out['action'] == 'ping':
            pinged += 1
            assert out['p_return'] * out['avoided_usd'] >= 3 * out['ping_cost_usd'] > 0
    assert pinged


def test_a_second_ping_in_a_pause_has_to_pay_for_itself(terminal):
    terminal.ping('one')
    terminal.returns(400, 60, second=(400, 5))
    terminal.now += 60 * MIN
    assert terminal.decide('one', idle=115 * MIN) == 'not-worth-it'
    terminal.returns(400, 60)
    assert terminal.decide('one', idle=115 * MIN) == 'due'


def test_a_ping_that_wrote_the_cache_is_a_loss_and_stops_the_session(terminal):
    terminal.ping('one', missed=True)
    pool = terminal.net()
    assert pool['net_usd'] < 0 and pool['loss_count'] == 1 and pool['spend_usd'] > 0
    terminal.back('one', 10, cold=False)
    terminal.now += 2 * auto.DAY  # not only for a day: this session has shown its cache does not hold
    assert terminal.decide('one') == 'failed-proof'
    assert terminal.decide('two') == 'due'


def test_a_return_that_wrote_the_cache_again_is_a_loss_and_stops_the_session(terminal):
    terminal.ping('one')
    terminal.back('one', 20)
    assert terminal.decide('one') == 'failed-proof'
    pool = terminal.net()
    assert pool['net_usd'] < 0 and pool['loss_count'] == 1 and pool['realized_count'] == 0
    assert terminal.decide('two') == 'due'


@pytest.mark.parametrize('first', [True, False])
@pytest.mark.parametrize('second', [True, False])
def test_the_second_miss_on_a_model_stops_that_model_for_a_week(terminal, first, second):
    for sid, missed in (('one', first), ('two', second)):
        assert terminal.decide('next') == 'due'
        terminal.ping(sid, missed=missed)
        terminal.back(sid, 20, cold=not missed)
    assert terminal.decide('next') == 'model-stopped'
    assert terminal.decide('next', OPUS + '[1m]') == 'model-stopped'
    # Opus 5.5 shares the family name in the ledger's short label, and is another model.
    assert terminal.decide('next', OTHER) == 'due'
    assert auto.health_block(terminal.facade)['models_stopped'] == [OPUS]
    terminal.now += 8 * auto.DAY
    terminal.returns(400, 60)
    assert terminal.decide('next') == 'due'


def test_one_miss_each_on_two_models_stops_neither(terminal):
    for sid, model in (('one', OPUS), ('two', OTHER)):
        terminal.ping(sid, model)
        terminal.back(sid, 20, model)
    assert terminal.decide('next', OPUS) == terminal.decide('next', OTHER) == 'due'


@pytest.mark.parametrize('minutes,model,cold', [(70, OPUS, True), (20, OTHER, True), (20, OPUS, False)])
def test_no_miss_after_the_kept_hour_a_model_switch_or_a_warm_return(terminal, minutes, model, cold):
    terminal.ping('one')
    terminal.back('one', minutes, model, cold)
    assert terminal.decide('one') == 'due'
    assert not [row for row in terminal.facade._keepwarm_load_ledger_rows() if row.get('missed')]


def test_a_ping_nobody_came_back_for_stays_a_cost_on_the_dashboard(terminal):
    terminal.ping('one')
    terminal.now += 5 * auto.DAY
    pool = terminal.net()
    assert pool['pings'] == 1 and pool['realized_count'] == 0
    assert pool['net_usd'] == pytest.approx(-pool['spend_usd']) and pool['net_usd'] < 0
    since = datetime.fromtimestamp(START - 60, timezone.utc).isoformat()
    shown = terminal.facade._get_savings_summary(since=since)
    assert shown['keepwarm_estimated']['cost_saved_usd'] == pytest.approx(pool['net_usd'], abs=1e-4)


def off(facade):
    auto.main(facade, ['set', 'off'])


def declined(facade):
    facade._write_config_flag('keepwarm_auto', None)
    facade._write_config_flag('keepwarm_consent', 'declined')


NO = {'set off': off, 'keepwarm-disable': auto.disable, 'declined': declined,
      'no after an older yes': lambda f: (f._write_config_flag('keepwarm_consent', 'enabled'), off(f)),
      'old switch': lambda f: (declined(f), f._write_config_flag('v5_keepwarm', False)),
      'zero budget': lambda f: auto.main(f, ['set', 'budget', '0'])}


@pytest.mark.parametrize('no', NO)
def test_a_no_beats_the_default_on_every_path(terminal, capsys, no):
    facade = terminal.facade
    # The notice was shown and keep-warm is on by default: the timer already waits.
    facade._write_config_flag('keepwarm_auto', None)
    facade._write_config_flag('keepwarm_notice_usd', 3.0)
    terminal.request('one')
    terminal.now += 55 * MIN
    assert terminal.decide('one') == 'due'
    NO[no](facade)
    assert terminal.decide('one') == 'off'
    assert terminal.book('one', 'warm-prepare')['reason'] == 'off'
    assert safety.headless_disabled(facade) is not None
    assert facade._keepwarm_load_ledger_rows() == []
    capsys.readouterr()
    auto.main(facade, ['status'])
    assert 'Automatic keep-warm is off' in capsys.readouterr().out


@pytest.mark.parametrize('name,value', [('TOKEN_OPTIMIZER_KEEPWARM', 'off'), ('TOKEN_OPTIMIZER_KEEPWARM_DISABLE', '1')])
def test_an_environment_no_beats_a_saved_yes(terminal, monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    assert terminal.decide() == 'off'
    assert safety.headless_disabled(terminal.facade) == 'kill-switch'


@pytest.mark.parametrize('saved', [None, False, 'true', 1])
def test_the_resumed_copy_ping_needs_its_own_saved_switch(m, monkeypatch, saved):
    facade, _ = m
    facade._write_config_flag('keepwarm_headless', saved)
    # Neither a yes nor the environment opens it.
    facade._write_config_flag('keepwarm_auto', True)
    monkeypatch.setenv('TOKEN_OPTIMIZER_KEEPWARM_HEADLESS', 'on')
    assert safety.headless_disabled(facade) == 'in-session-only'
    facade._write_config_flag('keepwarm_headless', True)
    assert safety.headless_disabled(facade) is None


def test_a_return_is_credited_only_for_what_would_have_been_written_again(m):
    facade, _ = m
    record = {'model': OTHER, 'prefix_proxy': 200_000, 'cache_read': 200_000, 'ttl_kind': '1h'}
    whole = savings_story.keepwarm_reload_value(facade, record)
    own = savings_story.keepwarm_reload_value(facade, dict(record, shared_prefix=50_000))
    assert whole > 0 and own == pytest.approx(whole * .75)
    assert not savings_story.keepwarm_reload_value(facade, dict(record, shared_prefix=200_000))


def test_returns_already_seen_are_booked_before_the_tripwire_looks(policy, monkeypatch, capsys):
    order = []
    monkeypatch.setattr(policy, 'keepwarm_detect_realized', lambda *a, **k: order.append('book'), raising=False)
    monkeypatch.setattr(auto, 'decide', lambda *a, **k: order.append('decide') or {'action': 'stop', 'reason': 'off'})
    auto.main(policy, ['--session', 's', '--context-tokens', '120000', '--idle-seconds', '3300',
                       '--model', 'x', '--lifetime', '3600', '--json'])
    assert order == ['book', 'decide'] and json.loads(capsys.readouterr().out)['action'] == 'stop'


@pytest.mark.parametrize('missing', ['five_hour_pct', 'week_pct'])
def test_the_booking_accepts_an_account_with_one_limit_window(terminal, missing):
    """The gate and the booking read the limits separately: a yes from one must not meet a no from the other."""
    terminal.request('s')
    terminal.now += 55 * MIN
    assert terminal.book('s', 'warm-prepare', **{missing: None})['ok']


def test_the_booking_refuses_an_account_without_any_limit_reading(terminal):
    terminal.request('s')
    terminal.now += 55 * MIN
    got = terminal.book('s', 'warm-prepare', five_hour_pct=None, week_pct=None)
    assert got == {'ok': False, 'reason': 'meters-unknown'}
