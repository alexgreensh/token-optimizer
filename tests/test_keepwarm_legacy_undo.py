"""Undoing a receipt from before 5.13.86 touches only the switch that receipt records."""
import contextvars
import itertools

import pytest

from test_keepwarm_arm_dedup import m, REPO  # noqa: F401
from test_keepwarm_auto import ready_install  # noqa: F401
from test_keepwarm_default_on import fresh, told, paths  # noqa: F401
from test_keepwarm_undo_stops import saved, settings_of, Memory, ABSENT
from test_keepwarm_undo_race import OFFS
from _measure import keepwarm_auto as auto

OLD = {'ok': True, 'before': False, 'after': True}


@pytest.mark.parametrize('yes', [{'v5_keepwarm': True}, {'keepwarm_consent': 'enabled'}])
def test_a_newer_headless_yes_stays(fresh, yes):
    told(fresh.f)
    fresh.f._write_config_flag('keepwarm_auto', True)
    for key, value in yes.items():
        fresh.f._write_config_flag(key, value)
    before = saved(fresh.f)
    assert auto.undo_item(fresh.f, OLD) is True
    assert saved(fresh.f) == {**before, 'keepwarm_auto': False}
    # An off switch still outranks a consent, so undo turns nothing on; the saved yes is kept.
    assert paths(fresh.f) == (False, False)


@pytest.mark.parametrize('off', list(OFFS))
def test_an_off_saved_after_the_check_stands(fresh, monkeypatch, off):
    told(fresh.f)
    fresh.f._write_config_flag('keepwarm_auto', True)
    real = fresh.f._write_config_flag

    def write(key, value):
        monkeypatch.setattr(fresh.f, '_write_config_flag', real)
        contextvars.Context().run(OFFS[off], fresh.f)
        real(key, value)
    monkeypatch.setattr(fresh.f, '_write_config_flag', write)
    held = []
    try:
        held.append(auto.undo_item(fresh.f, OLD))
    except OSError:
        pass
    assert held == [False] and paths(fresh.f) == (False, False)


def test_a_write_that_is_dropped_is_not_reported_as_undone(fresh, monkeypatch):
    told(fresh.f)
    fresh.f._write_config_flag('keepwarm_auto', True)
    monkeypatch.setattr(fresh.f, '_write_config_flag', lambda *a: None)
    with pytest.raises(OSError):
        auto.undo_item(fresh.f, OLD)


@pytest.mark.parametrize('before', [False, True, None])
@pytest.mark.parametrize('notice', [False, True])
def test_no_state_is_turned_on_and_no_other_setting_moves(fresh, monkeypatch, notice, before):
    f, memory = fresh.f, Memory(fresh.f, monkeypatch, notice)
    base = dict(memory.flags)
    for switch, v5, consent, project_false in itertools.product(
            (ABSENT, None, False, True), (ABSENT, None, False, True),
            (ABSENT, 'unasked', 'asked', 'declined', 'enabled'), (False, True)):
        memory.project = {'v5_keepwarm': False} if project_false else {}
        start = dict(base, **{k: v for k, v in zip(auto.CHOICE_KEYS, (switch, v5, consent)) if v is not ABSENT})
        memory.flags = dict(start)
        begun = paths(f)
        done = auto.undo_item(f, {**OLD, 'before': before})
        assert done is (switch is True), start
        wanted = {**start, 'keepwarm_auto': False} if done and before is not True else start
        assert settings_of(memory.flags) == wanted, start
        assert all(not on or was for on, was in zip(paths(f), begun)), start
        if done and before is not True:
            assert paths(f)[0] is False, start
