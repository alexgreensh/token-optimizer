"""A choice saved while an undo is running wins over that undo."""
import contextvars
import json

import pytest

from test_keepwarm_arm_dedup import m, REPO  # noqa: F401
from test_keepwarm_auto import ready_install  # noqa: F401
from test_keepwarm_default_on import fresh, told, paths  # noqa: F401
from test_keepwarm_undo_stops import approved, project, saved, BEFORE, ITEM  # noqa: F401
from _measure import keepwarm_auto as auto

OFFS = {'set off': lambda f: auto.main(f, ['set', 'off']), 'disable': lambda f: f.keepwarm_disable()}
CASES = [*BEFORE, 'default on', 'older yes']


def race(f, monkeypatch, count, off):
    """The other session's off lands after undo's `count` writes, just before its next one."""
    real, seen = f._write_config_flag, []

    def write(key, value):
        seen.append(key)
        if len(seen) == count + 1:
            monkeypatch.setattr(f, '_write_config_flag', real)
            contextvars.Context().run(OFFS[off], f)  # another process holds no guard
            assert f._read_config_flag('keepwarm_auto', None) is False and paths(f) == (False, False)
        real(key, value)
    monkeypatch.setattr(f, '_write_config_flag', write)
    return seen


@pytest.mark.parametrize('off', list(OFFS))
@pytest.mark.parametrize('count', [0, 1, 2])
@pytest.mark.parametrize('name', CASES)
def test_an_off_saved_during_an_undo_stays_off(fresh, project, monkeypatch, name, count, off):
    if name in BEFORE:
        before, receipt = approved(fresh, project, name)
    else:
        told(fresh.f)
        if name == 'older yes':
            fresh.f._write_config_flag('keepwarm_consent', 'enabled')
        receipt = json.loads(json.dumps(auto.apply_item(fresh.f, ITEM)))
    seen = race(fresh.f, monkeypatch, count, off)
    try:
        auto.undo_item(fresh.f, receipt)
    except OSError:
        pass
    if len(seen) > count:
        assert fresh.f._read_config_flag('keepwarm_auto', None) is False
    assert name not in BEFORE and len(seen) <= count or paths(fresh.f) == (False, False)


def test_the_default_on_before_state_is_not_restored_over_a_newer_off(fresh, monkeypatch):
    told(fresh.f)
    receipt = auto.apply_item(fresh.f, ITEM)
    assert race(fresh.f, monkeypatch, 0, 'set off') == []
    assert auto.undo_item(fresh.f, receipt) is False
    assert saved(fresh.f)['keepwarm_auto'] is False and paths(fresh.f) == (False, False)


@pytest.mark.parametrize('off', list(OFFS))
def test_an_older_receipt_never_turns_keep_warm_back_on(fresh, monkeypatch, off):
    told(fresh.f)
    fresh.f._write_config_flag('keepwarm_auto', True)
    real = fresh.f._read_config_flag
    raced = []

    def read(key, default=None):
        value = real(key, default)
        if key == 'keepwarm_auto' and not raced:
            raced.append(key)
            OFFS[off](fresh.f)
        return value
    monkeypatch.setattr(fresh.f, '_read_config_flag', read)
    auto.undo_item(fresh.f, {'ok': True, 'before': True, 'after': True})
    assert raced and paths(fresh.f) == (False, False)


def test_an_undisturbed_undo_still_restores_exactly(fresh):
    told(fresh.f)
    before = saved(fresh.f)
    receipt = auto.apply_item(fresh.f, ITEM)
    assert auto.undo_item(fresh.f, receipt) is True
    assert saved(fresh.f) == before
