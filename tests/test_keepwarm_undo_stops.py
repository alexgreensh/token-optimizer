"""An undo, or an off, that stops half way never leaves keep-warm on, and a retry finishes it."""
import itertools
import json

import pytest

from test_keepwarm_arm_dedup import m, REPO  # noqa: F401
from test_keepwarm_auto import ready_install  # noqa: F401
from test_keepwarm_default_on import fresh, told, paths, NOTICE  # noqa: F401
from _measure import keepwarm_auto as auto, keepwarm_budget as budget

ITEM = {'id': 'keepwarm_auto:on'}
ABSENT = object()
OFF = (False, False)


class Stop(Exception):
    pass


def saved(f):
    return json.loads(f.CONFIG_PATH.read_text(encoding='utf-8'))


def stop_after(f, monkeypatch, count, drop=False):
    """Let `count` writes through. The next one stops the process, or is silently dropped once."""
    real, seen = f._write_config_flag, []

    def write(key, value):
        seen.append(key)
        if len(seen) == count + 1:
            if drop:
                return
            raise Stop
        real(key, value)
    monkeypatch.setattr(f, '_write_config_flag', write)
    return lambda: monkeypatch.setattr(f, '_write_config_flag', real)


# The real config file, for each way keep-warm can have been off before the approval.

BEFORE = {
    'declined': {'v5_keepwarm': False, 'keepwarm_consent': 'declined'},
    'declined, old key only': {'keepwarm_consent': 'declined'},
    'off': {'keepwarm_auto': False, 'v5_keepwarm': False},
    'off and declined': {'keepwarm_auto': False, 'v5_keepwarm': False, 'keepwarm_consent': 'declined'},
    'unsaved, project false': {},
}


@pytest.fixture
def project(fresh, monkeypatch):
    import runtime_env
    root = fresh.f.CONFIG_PATH.parent / 'checkout'
    (root / '.claude').mkdir(parents=True)
    monkeypatch.setenv('CLAUDE_PROJECT_DIR', str(root))
    monkeypatch.setattr(runtime_env, 'is_claude_code_cloud', lambda: True)

    def commit(value):
        (root / '.claude' / 'token-optimizer.json').write_text(json.dumps(value), encoding='utf-8')
        runtime_env._project_config_file.cache_clear()
    commit({})
    yield commit
    runtime_env._project_config_file.cache_clear()


def approved(fresh, project, name):
    told(fresh.f)
    for key, value in BEFORE[name].items():
        fresh.f._write_config_flag(key, value)
    if 'project false' in name:
        project({'v5_keepwarm': False})
    before = saved(fresh.f)
    assert paths(fresh.f) == OFF
    receipt = json.loads(json.dumps(auto.apply_item(fresh.f, ITEM)))
    assert paths(fresh.f) == (True, True)
    return before, receipt


@pytest.mark.parametrize('drop', [False, True])
@pytest.mark.parametrize('count', [1, 2])
@pytest.mark.parametrize('name', list(BEFORE))
def test_a_stopped_undo_is_already_off_and_a_retry_finishes_it(fresh, project, monkeypatch, name, count, drop):
    before, receipt = approved(fresh, project, name)
    resume = stop_after(fresh.f, monkeypatch, count, drop)
    try:
        assert auto.undo_item(fresh.f, receipt) is True
        finished = True
    except (Stop, OSError):
        finished = False
    assert paths(fresh.f) == OFF
    resume()
    if not finished:
        assert auto.undo_item(fresh.f, receipt) is True
    assert saved(fresh.f) == before and paths(fresh.f) == OFF


@pytest.mark.parametrize('name', list(BEFORE))
def test_a_first_write_that_is_dropped_changes_nothing_and_can_be_retried(fresh, project, monkeypatch, name):
    before, receipt = approved(fresh, project, name)
    held = saved(fresh.f)
    resume = stop_after(fresh.f, monkeypatch, 0, drop=True)
    with pytest.raises(OSError, match='could not be restored'):
        auto.undo_item(fresh.f, receipt)
    assert saved(fresh.f) == held
    resume()
    assert auto.undo_item(fresh.f, receipt) is True
    assert saved(fresh.f) == before


@pytest.mark.parametrize('key,value', [
    ('keepwarm_auto', False), ('v5_keepwarm', True), ('keepwarm_consent', 'enabled'),
    ('keepwarm_consent', 'unasked'), ('keepwarm_auto', None)])
def test_a_persons_own_edit_after_a_stopped_undo_still_refuses(fresh, project, monkeypatch, key, value):
    """Every value here is neither what the approval replaced nor what it wrote."""
    before, receipt = approved(fresh, project, 'declined')
    resume = stop_after(fresh.f, monkeypatch, 1)
    with pytest.raises(Stop):
        auto.undo_item(fresh.f, receipt)
    resume()
    fresh.f._write_config_flag(key, value)
    held = saved(fresh.f)
    assert auto.undo_item(fresh.f, receipt) is False
    assert saved(fresh.f) == held


def test_a_finished_undo_is_not_done_twice(fresh, project):
    before, receipt = approved(fresh, project, 'declined')
    assert auto.undo_item(fresh.f, receipt) is True
    assert auto.undo_item(fresh.f, receipt) is False
    assert saved(fresh.f) == before


# Every combination of the three settings, the notice and the repository, on an in-memory config.

class Memory:
    def __init__(self, f, monkeypatch, notice):
        from _measure import config_cache
        self.flags, self.project, self.put = {}, {}, config_cache.put
        if notice:
            self.flags[NOTICE] = budget.DEFAULT_DAILY_USD
        monkeypatch.setattr(f, 'project_config_value', lambda key, default=None: self.project.get(key, default))
        monkeypatch.setattr(config_cache, 'read', lambda path, json_module: dict(self.flags))
        monkeypatch.setattr(f, '_write_config_flag', lambda key, value: self.put(self.flags, key, value))


@pytest.mark.parametrize('drop', [False, True])
@pytest.mark.parametrize('project_then', ['no project', 'project false', 'project false removed', 'project false added'])
@pytest.mark.parametrize('notice', [False, True])
def test_every_before_state_stopped_after_every_write(fresh, monkeypatch, notice, project_then, drop):
    f = fresh.f
    memory = Memory(f, monkeypatch, notice)
    base = dict(memory.flags)
    checked = 0
    for auto_value, v5, consent in itertools.product(
            (ABSENT, None, False, True), (ABSENT, None, False, True),
            (ABSENT, 'unasked', 'asked', 'declined', 'enabled')):
        start = dict(base, **{k: v for k, v in zip(auto.CHOICE_KEYS, (auto_value, v5, consent)) if v is not ABSENT})
        memory.flags = dict(start)
        memory.project = {'v5_keepwarm': False} if project_then in ('project false', 'project false removed') else {}
        receipt = json.loads(json.dumps(auto.apply_item(f, ITEM)))
        approved_flags = dict(memory.flags)
        memory.project = {'v5_keepwarm': False} if project_then in ('project false', 'project false added') else {}
        begun = paths(f)
        memory.flags = dict(start)
        target = paths(f)
        writes = sum(receipt['settings']['before'][k] != receipt['settings']['after'][k] for k in auto.CHOICE_KEYS)
        for count in range(1, writes):
            where = (start, project_then, count)
            memory.flags = dict(approved_flags)
            with monkeypatch.context() as patch:
                stop_after(f, patch, count, drop)
                with pytest.raises((Stop, OSError)):
                    auto.undo_item(f, receipt)
            now = paths(f)
            assert all(not on or was for on, was in zip(now, begun)), where
            if target == OFF:
                assert now == OFF, where
            assert auto.undo_item(f, receipt) is True, where
            assert memory.flags == start and paths(f) == target, where
            checked += 1
    assert checked


@pytest.mark.parametrize('drop', [False, True])
@pytest.mark.parametrize('project_false', [False, True])
@pytest.mark.parametrize('notice', [False, True])
def test_turning_off_never_turns_anything_on_wherever_it_stops(fresh, monkeypatch, notice, project_false, drop):
    f = fresh.f
    memory = Memory(f, monkeypatch, notice)
    base = dict(memory.flags)
    memory.project = {'v5_keepwarm': False} if project_false else {}
    for auto_value, v5, consent in itertools.product(
            (ABSENT, None, False, True), (ABSENT, None, False, True),
            (ABSENT, 'unasked', 'asked', 'declined', 'enabled')):
        start = dict(base, **{k: v for k, v in zip(auto.CHOICE_KEYS, (auto_value, v5, consent)) if v is not ABSENT})
        for count in range(4):
            memory.flags = dict(start)
            begun = paths(f)
            with monkeypatch.context() as patch:
                stop_after(f, patch, count, drop)
                try:
                    auto._set_flag(f, False)
                except (Stop, OSError):
                    pass
            now = paths(f)
            assert all(not on or was for on, was in zip(now, begun)), (start, count)
            if count:
                assert now == OFF, (start, count)
