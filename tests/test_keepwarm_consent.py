"""No automatic warm-up, watcher or arm record without a yes or the notice."""
import io
import json
import os
import time
from types import SimpleNamespace

import pytest

from test_keepwarm_arm_dedup import m, _write_transcript, _sidecar_records  # noqa: F401
from test_keepwarm_auto import policy, decide, ready_install, SID, TOKENS, MODEL, NOW, IDLE  # noqa: F401
from _measure import keepwarm_auto as auto, keepwarm_linux, keepwarm_safety as safety

HEADLESS = 'TOKEN_OPTIMIZER_KEEPWARM_HEADLESS'
# (consent, keepwarm_auto, HEADLESS env, expected reason; None means allowed)
CASES = [
    ('unasked', None, None, 'notice-needed'),
    ('asked', None, None, 'notice-needed'),
    # An environment value we do not know is off.
    ('asked', None, 'maybe', 'settings-unknown'),
    ('unasked', None, '', 'notice-needed'),
    ('enabled', None, None, None),
    ('unasked', True, None, None),
    ('asked', True, None, None),
    # The environment was a yes until 5.13.86. A repository's settings can set it, and
    # nothing tells that apart from the user, so it can only turn pings off.
    ('unasked', None, 'on', 'notice-needed'),
    ('asked', None, ' ON ', 'notice-needed'),
    ('unasked', None, '1', 'notice-needed'),
    ('unasked', None, 'true', 'notice-needed'),
    ('asked', None, 'yes', 'notice-needed'),
    ('enabled', None, 'on', None),
    ('unasked', True, 'on', None),
    # Every off switch still wins over every yes.
    ('declined', None, None, 'consent-declined'),
    ('declined', True, 'on', 'consent-declined'),
    ('enabled', False, 'on', 'settings-disabled'),
    ('enabled', True, 'off', 'settings-disabled'),
]
NO_YES = [('unasked', None, None), ('asked', None, None), ('unasked', None, 'on'), ('asked', None, 'on')]
YES = [('enabled', None, None), ('unasked', True, None)]


def set_state(facade, monkeypatch, consent, flag, env):
    monkeypatch.setattr(facade, 'keepwarm_consent', lambda: consent)
    read = facade._read_config_flag
    # The daily limit stays whatever the install saved: these cases are about the yes, not money.
    monkeypatch.setattr(facade, '_read_config_flag',
                        lambda key, default=None: flag if key == 'keepwarm_auto' and flag is not None
                        else read(key, default) if key == 'keepwarm_daily_usd' else default)
    monkeypatch.delenv(HEADLESS, raising=False)
    facade.os.environ.pop(HEADLESS, None)
    if env is not None:
        monkeypatch.setitem(facade.os.environ, HEADLESS, env)


@pytest.mark.parametrize('consent,flag,env,expected', CASES)
def test_gate_by_consent_state(policy, monkeypatch, consent, flag, env, expected):
    set_state(policy, monkeypatch, consent, flag, env)
    # The fixture card bills $10 a rewrite, above the $1 default. Money has its own tests.
    read = policy._read_config_flag
    monkeypatch.setattr(policy, '_read_config_flag',
                        lambda key, default=None: 1000 if key == 'keepwarm_daily_usd' else read(key, default))
    assert safety.headless_disabled(policy) == expected
    assert decide(policy, headless=True)['reason'] == (expected or 'due')


@pytest.mark.parametrize('consent,flag,env,reason', [(*c, 'off') for c in NO_YES] + [(*c, 'due') for c in YES])
def test_mod_in_session_warmup_needs_a_yes_of_either_kind(policy, monkeypatch, consent, flag, env, reason):
    # An older yes covered only the resumed-copy ping. That one is off now, so the yes covers this one.
    set_state(policy, monkeypatch, consent, flag, env)
    monkeypatch.setattr(policy, 'keepwarm_consent', lambda: consent)
    read = policy._read_config_flag
    monkeypatch.setattr(policy, '_read_config_flag',
                        lambda key, default=None: 1000 if key == 'keepwarm_daily_usd' else read(key, default))
    assert decide(policy)['reason'] == reason


@pytest.mark.parametrize('consent,flag,env,allowed',
                         [(*c, False) for c in NO_YES] + [(*c, True) for c in YES])
class TestPaths:
    def test_scheduler_tick(self, m, monkeypatch, consent, flag, env, allowed):
        facade, now, _ = ready_install(m, monkeypatch)
        set_state(facade, monkeypatch, consent, flag, env)
        tick = facade.keepwarm_tick(now=now, dry_run=True)
        assert tick['allowed'] is allowed
        assert any(d['action'] == 'ping' for d in tick['decisions']) is allowed

    def test_fire_spends_nothing_without_a_yes(self, m, monkeypatch, consent, flag, env, allowed):
        facade, now, record = ready_install(m, monkeypatch)
        set_state(facade, monkeypatch, consent, flag, env)
        calls = []

        def runner(*args):
            calls.append(args)
            return SimpleNamespace(returncode=0, stdout=json.dumps({'total_cost_usd': .1, 'usage': {
                'cache_read_input_tokens': TOKENS, 'cache_creation_input_tokens': 0}}))
        result = safety.fire_headless(facade, record, now=now, runner=runner, live=lambda: True, meters=(20, 20))
        assert result['fired'] is allowed and bool(calls) is allowed
        assert bool(facade._keepwarm_load_ledger_rows()) is allowed

    def test_terminal_watcher_step(self, m, monkeypatch, consent, flag, env, allowed):
        facade, now, record = ready_install(m, monkeypatch)
        set_state(facade, monkeypatch, consent, flag, env)
        fired = []
        monkeypatch.setattr(safety, 'fire_headless',
                            lambda *a, **kw: fired.append(1) or {'fired': True, 'proof': True, 'reason': 'proved'})
        monkeypatch.setattr(safety, '_headless_decision', lambda *a: {'action': 'ping', 'reason': 'due'})
        assert safety._watch_delay(facade, record, -1) == (0 if allowed else None)
        assert bool(fired) is allowed

    @pytest.mark.skipif(os.name != 'posix', reason='terminal keep-warm requires POSIX')
    def test_stop_arms_and_starts_a_watcher(self, m, tmp_path, monkeypatch, consent, flag, env, allowed):
        facade, _ = m
        set_state(facade, monkeypatch, consent, flag, env)
        transcript = _write_transcript(tmp_path, 100)
        turn = json.loads(transcript.read_text())
        turn['message']['usage'].update(cache_read_input_tokens=100_000,
                                        cache_creation={'ephemeral_1h_input_tokens': 1000})
        transcript.write_text(json.dumps(turn) + '\n')
        watched = []
        monkeypatch.setattr(facade, '_run_session_end_flush_worker', lambda args: None)
        monkeypatch.setattr(facade, '_daemon_snapshot_sandboxed', lambda: False)
        monkeypatch.setattr(safety, 'watch_armed_terminal', lambda *a: watched.append(1))
        safety.run_flush_worker(facade, [
            'session-end-flush-worker', '--trigger', 'stop', '--session-id', 'abc123',
            '--transcript-path', str(transcript), '--keepwarm-parent-pid', '456',
            '--keepwarm-parent-start', 'x', '--keepwarm-stop-at', str(time.time())])
        assert bool(_sidecar_records(facade)) is allowed
        assert bool(watched) is allowed

    def test_desktop_fallback(self, m, monkeypatch, capsys, consent, flag, env, allowed):
        facade, now, record = ready_install(m, monkeypatch)
        from _measure import mod_action_booking
        projects = facade.CLAUDE_DIR / 'projects'
        projects.mkdir(parents=True, exist_ok=True)
        path = projects / (SID + '.jsonl')
        path.write_text('x' * 100)
        set_state(facade, monkeypatch, consent, flag, env)
        stat = path.stat()
        monkeypatch.setattr(mod_action_booking, '_snapshot', lambda *a: {
            'model': MODEL, 'last_turn': now - IDLE - 10, 'byte_size': stat.st_size, 'mtime': stat.st_mtime,
            'path': str(path), 'prefix': TOKENS, 'ttl': '1h'})
        monkeypatch.setattr(mod_action_booking, '_snapshot_still_usable', lambda snap: True)
        ran = []
        monkeypatch.setattr(safety, '_run_ping', lambda *a: ran.append(1) or {
            'status': 'ok', 'reason': 'proved', 'proof': True, 'cost_usd': .1,
            'cache_read': TOKENS, 'cache_write': 0})
        monkeypatch.setattr(facade.sys, 'stdin', io.StringIO(json.dumps({'transcript_path': str(path)})))
        auto.main(facade, ['headless', '--session', SID, '--context-tokens', str(TOKENS), '--idle-seconds', str(IDLE),
                           '--model', MODEL, '--lifetime', '3600', '--five-hour-pct', '20', '--week-pct', '20'])
        out = json.loads(capsys.readouterr().out)
        assert out['fired'] is allowed and bool(ran) is allowed

    @pytest.mark.parametrize('system', ['Linux', 'Darwin', 'Windows'])
    def test_scheduler_install(self, m, monkeypatch, system, consent, flag, env, allowed):
        facade, _ = m
        set_state(facade, monkeypatch, consent, flag, env)
        installs = []
        monkeypatch.setattr(facade, '_normalized_platform', lambda: system)
        monkeypatch.setattr(keepwarm_linux, 'install', lambda f: installs.append('linux') or (True, ''))
        monkeypatch.setattr(facade, '_keepwarm_scheduler_install_macos', lambda quiet=None: installs.append('mac') or (True, ''))
        ok, message = facade.keepwarm_scheduler_install(quiet=True)
        assert ok is (allowed and system != 'Windows')
        assert bool(installs) is ok
        assert ('notice-needed' in message) is (not allowed)

    def test_linux_repair(self, m, monkeypatch, consent, flag, env, allowed):
        facade, _ = m
        set_state(facade, monkeypatch, consent, flag, env)
        result = keepwarm_linux.repair(facade, lambda: safety.scheduler_gate(facade))
        assert (result == 'noop-gate') is (not allowed)


def test_set_on_is_a_yes_and_set_off_wins(policy, monkeypatch, capsys):
    monkeypatch.setattr(policy, 'keepwarm_consent', lambda: 'unasked')
    auto.main(policy, ['set', 'on'])
    on = capsys.readouterr().out
    assert safety.headless_disabled(policy) is None
    assert 'spends' in on and 'keepwarm-decide set off' in on
    auto.main(policy, ['set', 'off'])
    assert safety.headless_disabled(policy) == 'settings-disabled'


def test_health_says_off_until_the_notice(policy, monkeypatch):
    set_state(policy, monkeypatch, 'unasked', None, None)
    block = auto.health_block(policy)
    assert (block['state'], block['headless_state'], block['headless_reason']) == ('off', 'off', 'notice-needed')


@pytest.mark.parametrize('runtime', ['claude', 'codex', 'antigravity'])
def test_the_environment_is_not_a_yes_on_any_runtime(m, monkeypatch, runtime):
    facade, _ = m
    monkeypatch.setattr(facade, 'detect_runtime', lambda: runtime)
    monkeypatch.setattr(facade, '_remote_lean_profile', lambda: False)
    set_state(facade, monkeypatch, 'unasked', None, 'on')
    # Only Claude Code has the notice, so nowhere else is there a default to wait for.
    expected = 'notice-needed' if runtime == 'claude' else 'platform-gap'
    assert safety.headless_disabled(facade) == expected
    assert safety.scheduler_gate(facade) == (False, expected)
    # The control: a saved yes is what opens the gate, and only where pings exist.
    set_state(facade, monkeypatch, 'unasked', True, 'on')
    assert safety.scheduler_gate(facade)[0] is (runtime == 'claude')


def test_status_says_how_to_say_yes_when_only_the_environment_is_on(policy, monkeypatch, capsys):
    set_state(policy, monkeypatch, 'unasked', None, 'on')
    assert auto.main(policy, ['status']) == 0
    lines = [line for line in capsys.readouterr().out.splitlines() if 'keepwarm-decide set on' in line]
    assert len(lines) == 1 and 'environment variable is not a yes' in lines[0]


def test_help_says_the_environment_is_not_a_yes(policy, capsys):
    with pytest.raises(SystemExit):
        auto.main(policy, ['--help'])
    assert 'An environment variable is never a yes' in ' '.join(capsys.readouterr().out.split())


@pytest.mark.parametrize('consent', ['unasked', 'asked'])
class TestInstalledScheduler:
    """A unit left by an earlier version must stay inert for someone who never said yes."""

    def forbid(self, facade, monkeypatch, consent, system):
        set_state(facade, monkeypatch, consent, None, None)
        monkeypatch.setattr(facade, '_normalized_platform', lambda: system)
        calls = []
        monkeypatch.setattr(facade.subprocess, 'run', lambda *a, **kw: calls.append(a) or SimpleNamespace(
            returncode=0, stdout='', stderr=''))
        monkeypatch.setattr(facade, '_keepwarm_scheduler_install_macos',
                            lambda quiet=None: calls.append('mac') or (True, ''))
        return calls

    def test_macos_repair(self, m, monkeypatch, consent):
        facade, _ = m
        calls = self.forbid(facade, monkeypatch, consent, 'Darwin')
        monkeypatch.setattr(facade, '_remote_lean_profile', lambda: False)
        monkeypatch.setattr(facade, '_keepwarm_read_scheduler_marker', lambda: {'installed': True})
        assert facade.keepwarm_scheduler_repair() == 'noop-gate'
        assert calls == []

    def test_linux_repair(self, m, monkeypatch, consent):
        facade, tmp = m
        calls = self.forbid(facade, monkeypatch, consent, 'Linux')
        monkeypatch.setattr(facade, '_remote_lean_profile', lambda: False)
        monkeypatch.setenv('XDG_CONFIG_HOME', str(tmp / 'xdg'))
        marker = keepwarm_linux._paths(facade)[2]
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text('enabled\n')
        assert facade.keepwarm_scheduler_repair() == 'noop-gate'
        assert calls == []

    def test_live_tick_spends_nothing(self, m, monkeypatch, consent):
        facade, now, _ = ready_install(m, monkeypatch)
        set_state(facade, monkeypatch, consent, None, None)
        calls = []

        def runner(*args):
            calls.append(args)
            return SimpleNamespace(returncode=0, stdout='{}')
        tick = facade.keepwarm_tick(now=now, runner=runner)
        assert (tick['allowed'], tick['reason'], tick['fired']) == (False, 'notice-needed', 0)
        assert calls == [] and facade._keepwarm_load_ledger_rows() == []


@pytest.mark.parametrize('system', ['Darwin', 'Linux'])
def test_repair_never_installs_where_nothing_was_installed(m, monkeypatch, system):
    facade, tmp = m
    set_state(facade, monkeypatch, 'enabled', None, None)
    monkeypatch.setattr(facade, '_normalized_platform', lambda: system)
    monkeypatch.setattr(facade, '_remote_lean_profile', lambda: False)
    monkeypatch.setenv('XDG_CONFIG_HOME', str(tmp / 'xdg'))
    assert facade.keepwarm_scheduler_repair() == 'noop-no-marker'
