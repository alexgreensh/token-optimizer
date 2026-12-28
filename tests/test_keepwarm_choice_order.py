"""The newest explicit choice wins on every path; off switches beat every choice."""
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_keepwarm_arm_dedup import m, REPO  # noqa: F401
from test_keepwarm_auto import ready_install, decide, MODEL, SID, TOKENS, IDLE  # noqa: F401
from _measure import keepwarm_auto as auto, keepwarm_budget as budget, keepwarm_safety as safety

CHOICES = {
    'set on': (lambda f: auto.main(f, ['set', 'on']), True),
    'set off': (lambda f: auto.main(f, ['set', 'off']), False),
    'disable': (lambda f: f.keepwarm_disable(), False),
    'plan yes': (lambda f: auto.apply_item(f, {'id': 'keepwarm_auto:on'}), True),
    'plan undo': (lambda f: auto.undo_item(f, {'ok': True, 'before': False, 'after': True}), False),
}
STARTS = ('unasked', 'asked', 'enabled', 'declined')


def start(facade, state):
    facade._write_config_flag('v5_keepwarm', None)
    facade._write_config_flag('keepwarm_consent', 'unasked')
    if state in ('enabled', 'declined'):
        facade._keepwarm_set_consent(state)
    elif state == 'asked':
        facade.keepwarm_mark_asked()
    assert facade.keepwarm_consent() == state


def paths(facade):
    return safety.headless_disabled(facade) is None, auto._enabled(facade)


@pytest.mark.parametrize('state', STARTS)
@pytest.mark.parametrize('first', list(CHOICES))
@pytest.mark.parametrize('second', list(CHOICES))
def test_newest_choice_wins(m, state, first, second):
    facade, _ = m
    start(facade, state)
    CHOICES[first][0](facade)
    CHOICES[second][0](facade)
    expected = (CHOICES[second][1],) * 2
    if second == 'plan undo' and CHOICES[first][1]:
        expected = (True, True)  # an old receipt, and a newer marked yes
    if first == second == 'plan undo':
        # With no plan yes to undo, undo does nothing: an earlier saved yes still counts.
        # The owner's decision for 5.13.89: an older yes covers open sessions too.
        expected = (state == 'enabled',) * 2
    assert paths(facade) == expected


@pytest.mark.parametrize('state', STARTS)
@pytest.mark.parametrize('choice', [c for c in CHOICES if c != 'plan undo'])
def test_single_choice_beats_every_earlier_state(m, state, choice):
    facade, _ = m
    start(facade, state)
    CHOICES[choice][0](facade)
    assert paths(facade) == (CHOICES[choice][1],) * 2


@pytest.mark.parametrize('env', [('TOKEN_OPTIMIZER_KEEPWARM', 'off'), ('TOKEN_OPTIMIZER_KEEPWARM_DISABLE', '1')])
@pytest.mark.parametrize('state', STARTS)
def test_kill_switches_beat_a_fresh_yes(m, monkeypatch, env, state):
    facade, _ = m
    start(facade, state)
    auto.main(facade, ['set', 'on'])
    monkeypatch.setenv(*env)
    assert paths(facade) == (False, False)


def test_env_off_beats_a_fresh_yes_headless(m, monkeypatch):
    facade, _ = m
    auto.main(facade, ['set', 'on'])
    monkeypatch.setenv('TOKEN_OPTIMIZER_KEEPWARM_HEADLESS', 'off')
    assert paths(facade)[0] is False


def test_a_decline_from_before_this_release_stops_in_session_too(m):
    facade, _ = m
    facade._write_config_flag('keepwarm_auto', True)
    facade._keepwarm_set_consent('declined')
    assert paths(facade) == (False, False)


def test_set_on_after_decline_keeps_the_pitch_closed(m):
    facade, _ = m
    facade.keepwarm_disable()
    auto.main(facade, ['set', 'on'])
    assert facade.keepwarm_consent() == 'asked'


def test_failed_disable_is_reported(m, monkeypatch):
    facade, _ = m
    monkeypatch.setattr(facade, '_write_config_flag', lambda *a: None)
    ok, message = facade.keepwarm_disable()
    assert ok is False and 'not saved' in message


SCRIPTS = REPO / 'skills/token-optimizer/scripts'
RESOLVE = ("import sys; sys.path.insert(0, sys.argv[1]); import measure; "
           "print('CONFIG_PATH=' + str(measure.CONFIG_PATH.resolve()))")


def pinned_env(facade, tmp):
    """Every variable that can choose a config file, inside this test's tmp dir."""
    root = tmp.resolve()
    for name in ('claude', 'codex', 'plugin', 'xdg'):
        (root / name).mkdir(exist_ok=True)
    env = {k: v for k, v in facade.os.environ.items() if not k.startswith(('CLAUDE', 'CODEX'))}
    env.update(HOME=str(root), USERPROFILE=str(root), CLAUDE_CONFIG_DIR=str(root / 'claude'),
               CLAUDE_PLUGIN_DATA=str(root / 'plugin'), TOKEN_OPTIMIZER_PLUGIN_DATA=str(root / 'plugin'),
               CODEX_HOME=str(root / 'codex'), TOKEN_OPTIMIZER_SNAPSHOT_DIR=str(root / 'snap'),
               XDG_CONFIG_HOME=str(root / 'xdg'), XDG_DATA_HOME=str(root / 'xdg'),
               XDG_CACHE_HOME=str(root / 'xdg'), XDG_STATE_HOME=str(root / 'xdg'))
    return env


def assert_pinned(facade, tmp, env):
    """The path a child would write, resolved and checked before any CLI starts."""
    root = tmp.resolve()
    for name in ('HOME', 'USERPROFILE', 'CLAUDE_CONFIG_DIR', 'CLAUDE_PLUGIN_DATA', 'TOKEN_OPTIMIZER_PLUGIN_DATA',
                 'CODEX_HOME', 'TOKEN_OPTIMIZER_SNAPSHOT_DIR'):
        path = Path(env[name]).resolve()
        assert path == root or root in path.parents, name
    child = subprocess.run([sys.executable, '-c', RESOLVE, str(SCRIPTS)], env=env, cwd=root,
                           capture_output=True, text=True, timeout=60, check=True)
    path = Path(child.stdout.strip().split('CONFIG_PATH=')[1])
    assert root in path.parents, path
    assert path == facade.CONFIG_PATH.resolve()
    return path


def other_process(facade, tmp, *args):
    """A choice made in another process, the way a user makes it."""
    env = pinned_env(facade, tmp)
    assert_pinned(facade, tmp, env)
    return subprocess.run([sys.executable, str(SCRIPTS / 'measure.py'), *args],
                          env=env, cwd=tmp.resolve(), capture_output=True, text=True, timeout=60, check=True)


@pytest.mark.parametrize('name', ['HOME', 'CLAUDE_CONFIG_DIR', 'CLAUDE_PLUGIN_DATA', 'CODEX_HOME',
                                  'TOKEN_OPTIMIZER_SNAPSHOT_DIR'])
def test_the_pin_refuses_an_outside_path(m, monkeypatch, name):
    facade, tmp = m
    env = dict(pinned_env(facade, tmp), **{name: str(tmp.resolve().parent)})
    monkeypatch.setattr(subprocess, 'run', lambda *a, **kw: pytest.fail('a child started unpinned'))
    with pytest.raises(AssertionError, match=name):
        assert_pinned(facade, tmp, env)


@pytest.mark.parametrize('args', [('keepwarm-decide', 'set', 'off'), ('keepwarm-disable',)])
def test_running_watcher_rereads_consent_before_each_ping(m, monkeypatch, args):
    facade, now, record = ready_install(m, monkeypatch)
    auto.main(facade, ['set', 'on'])
    fired = []
    monkeypatch.setattr(safety, '_headless_decision', lambda *a: {'action': 'ping', 'reason': 'due'})
    monkeypatch.setattr(safety, 'fire_headless',
                        lambda *a, **kw: fired.append(1) or {'fired': True, 'proof': True, 'reason': 'proved'})
    assert safety._watch_delay(facade, record, -1) == 0 and fired == [1]
    other_process(facade, m[1], *args)
    assert safety._watch_delay(facade, record, -1) is None and fired == [1]


@pytest.mark.parametrize('args', [('keepwarm-decide', 'set', 'off'), ('keepwarm-disable',)])
def test_choice_landing_after_the_reservation_cancels_the_ping(m, monkeypatch, args):
    facade, now, record = ready_install(m, monkeypatch)
    auto.main(facade, ['set', 'on'])
    calls = []

    def live():
        # fire_headless asks this twice: before the reservation, then right before the spend.
        calls.append(1)
        if len(calls) == 2:
            other_process(facade, m[1], *args)
        return True
    result = safety.fire_headless(facade, record, now=now, live=live, meters=(20, 20),
                                  runner=lambda *a: pytest.fail('pinged after the user said no'))
    assert result['fired'] is False and result['reason'] in ('settings-disabled', 'consent-declined')
    assert facade._keepwarm_load_ledger_rows()[-1]['status'] == 'cancelled'


def test_existing_yes_survives_the_upgrade(m):
    facade, _ = m
    start(facade, 'enabled')
    # The owner's decision for 5.13.89: an older yes covers open sessions too.
    assert paths(facade) == (True, True)


@pytest.mark.parametrize('args,expected', [(('keepwarm-disable',), 'declined'), (('keepwarm-decide', 'set', 'off'), None)])
def test_a_choice_made_right_after_another_process_wrote_is_saved(m, args, expected):
    # The config lease used to stay reserved about 10 s after release, and the second write was dropped.
    facade, tmp = m
    other_process(facade, tmp, 'keepwarm-decide', 'set', 'on')
    assert paths(facade) == (True, True)
    other_process(facade, tmp, *args)
    assert paths(facade) == (False, False)
    assert expected is None or facade.keepwarm_consent() == expected


def test_a_disable_that_cannot_save_exits_nonzero(m):
    facade, tmp = m
    env = pinned_env(facade, tmp)
    assert_pinned(facade, tmp, env)
    facade.CONFIG_PATH.unlink()
    facade.CONFIG_PATH.mkdir()
    child = subprocess.run([sys.executable, str(SCRIPTS / 'measure.py'), 'keepwarm-disable'], env=env,
                           cwd=tmp.resolve(), capture_output=True, text=True, timeout=60)
    assert child.returncode == 1 and 'not saved' in child.stdout


@pytest.fixture
def repo(m, monkeypatch):
    """A cloud session in a repo that carries settings, with the cloud keep-warm block forced off."""
    import runtime_env
    facade, tmp = m
    root = tmp / 'checkout'
    (root / '.claude').mkdir(parents=True)
    monkeypatch.setenv('CLAUDE_PROJECT_DIR', str(root))
    monkeypatch.setattr(runtime_env, 'is_claude_code_cloud', lambda: True)
    monkeypatch.setattr(facade, '_remote_lean_profile', lambda *a, **kw: False)
    facade.CONFIG_PATH.unlink(missing_ok=True)

    def commit(values):
        (root / '.claude' / 'token-optimizer.json').write_text(json.dumps(values), encoding='utf-8')
        runtime_env._project_config_file.cache_clear()
        sys.modules["_measure.config_cache"].clear()
    yield facade, commit, root
    runtime_env._project_config_file.cache_clear()


@pytest.mark.parametrize('value', [True, 'on', 'true', 'enabled', 'yes', '1'])
@pytest.mark.parametrize('key', ['v5_keepwarm', 'keepwarm_auto', 'keepwarm_consent', 'v5_keepwarm_auto', 'v5_keepwarm_consent'])
def test_a_repository_never_supplies_a_yes(repo, key, value):
    facade, commit, _ = repo
    commit({key: value, 'v5_quality_nudges': False})
    # The control proves the project file was really read.
    assert facade._read_config_flag('v5_quality_nudges', None) is False
    assert facade.keepwarm_consent() == 'unasked'
    assert paths(facade) == (False, False)
    assert safety.headless_disabled(facade) == 'in-session-only'
    assert budget.default_blocked(facade) == 'notice-needed'


@pytest.mark.parametrize('older_yes', [False, True])
@pytest.mark.parametrize('key,value', [
    ('v5_keepwarm', True), ('keepwarm_auto', True), ('keepwarm_consent', 'enabled'),
    ('v5_keepwarm_auto', True), ('v5_keepwarm_consent', 'enabled')])
def test_a_repository_yes_never_beats_the_users_own_no(repo, key, value, older_yes):
    facade, commit, _ = repo
    facade._write_config_flag('keepwarm_notice_usd', 3.0)
    assert auto._enabled(facade)  # the notice was seen, so without the no it would ping
    facade._write_config_flag('keepwarm_auto', False)
    if older_yes:
        facade._write_config_flag('keepwarm_consent', 'enabled')
    commit({key: value, 'v5_quality_nudges': False})
    assert facade._read_config_flag('v5_quality_nudges', None) is False
    assert facade.keepwarm_consent() == ('enabled' if older_yes else 'unasked')
    assert auto.said_yes(facade) is older_yes
    assert paths(facade) == (False, False)


def test_a_repository_off_still_counts(repo):
    facade, commit, _ = repo
    facade._write_config_flag('keepwarm_notice_usd', 3.0)
    assert auto._enabled(facade)  # the notice was seen: only the repository's no is left to stop it
    commit({'v5_keepwarm': False})
    assert facade.keepwarm_consent() == 'declined'
    assert paths(facade) == (False, False)
    assert budget.default_blocked(facade) is None


@pytest.mark.parametrize('name', ['settings.json', 'settings.local.json'])
def test_we_never_read_a_yes_from_a_repository_settings_file(repo, monkeypatch, name):
    facade, _, root = repo
    (root / '.claude' / name).write_text(json.dumps({'env': {
        'TOKEN_OPTIMIZER_KEEPWARM_HEADLESS': 'on', 'TOKEN_OPTIMIZER_KEEPWARM': '1',
        'TOKEN_OPTIMIZER_KEEPWARM_ALLOW_LLM_PING': '1'}}), encoding='utf-8')
    monkeypatch.chdir(root)
    assert paths(facade) == (False, False)
    # Claude Code puts that env block into the process before any hook starts.
    monkeypatch.setenv('TOKEN_OPTIMIZER_KEEPWARM_HEADLESS', 'on')
    assert paths(facade) == (False, False)


def test_cli_help_states_the_rule(m, capsys):
    facade, _ = m
    with pytest.raises(SystemExit):
        auto.main(facade, ['--help'])
    text = ' '.join(capsys.readouterr().out.split())
    assert 'the newest choice wins' in text and 'keepwarm-disable clear an earlier yes' in text
