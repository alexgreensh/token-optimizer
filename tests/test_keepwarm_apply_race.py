"""An off saved while an approval is being applied stands, whatever undo does afterwards."""
import contextvars
import json
import subprocess
import sys

import pytest

from test_keepwarm_arm_dedup import m, REPO  # noqa: F401
from test_keepwarm_auto import ready_install  # noqa: F401
from test_keepwarm_choice_order import SCRIPTS, assert_pinned, other_process, pinned_env
from test_keepwarm_default_on import fresh, told, paths  # noqa: F401
from test_keepwarm_undo_stops import project, saved, BEFORE, ITEM  # noqa: F401
from test_keepwarm_undo_race import OFFS
from _measure import apply_safe, config_cache, keepwarm_auto as auto

CASES = {**BEFORE, 'default on': {}, 'older yes': {'keepwarm_consent': 'enabled'}, 'headless yes': {'v5_keepwarm': True},
         'switch on, declined': {'keepwarm_auto': True, 'v5_keepwarm': False}}

# The approval in a process of its own. It stops after the choice was written and read back, before the receipt.
CHILD = """
import json, sys
sys.path.insert(0, sys.argv[1])
import measure
from _measure import keepwarm_auto as auto
real = auto._set_flag
def pause(*args, **kw):
    result = real(*args, **kw)
    print('WRITTEN', flush=True)
    sys.stdin.readline()
    return result
auto._set_flag = pause
print('RECEIPT=' + json.dumps(auto.apply_item(measure, {'id': 'keepwarm_auto:on'})), flush=True)
"""


def begin(fresh, project, name):
    told(fresh.f)
    for key, value in CASES[name].items():
        fresh.f._write_config_flag(key, value)
    if 'project false' in name:
        project({'v5_keepwarm': False})


def undo(f, receipt):
    if receipt:
        try:
            auto.undo_item(f, json.loads(json.dumps(receipt)))
        except OSError:
            pass


@pytest.mark.parametrize('args', [('keepwarm-decide', 'set', 'off'), ('keepwarm-disable',)])
def test_two_processes_an_off_between_the_write_and_the_receipt_survives_undo(fresh, m, args):
    told(fresh.f)
    env = pinned_env(fresh.f, m[1])
    assert_pinned(fresh.f, m[1], env)
    child = subprocess.Popen([sys.executable, '-c', CHILD, str(SCRIPTS)], env=env, cwd=m[1].resolve(), text=True,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        assert 'WRITTEN' in child.stdout.readline()
        assert saved(fresh.f)['keepwarm_auto'] is True
        other_process(fresh.f, m[1], *args)
        out, _ = child.communicate('\n', timeout=60)
    finally:
        child.kill()
    assert child.returncode == 0
    undo(fresh.f, json.loads(out.split('RECEIPT=')[1]))
    assert saved(fresh.f)['keepwarm_auto'] is False and paths(fresh.f) == (False, False)


@pytest.mark.parametrize('off', list(OFFS))
@pytest.mark.parametrize('after', [False, True])
@pytest.mark.parametrize('count', [0, 1, 2])
@pytest.mark.parametrize('name', list(CASES))
def test_an_off_at_any_write_of_the_approval_stands(fresh, project, monkeypatch, name, count, after, off):
    begin(fresh, project, name)
    f, real, seen, changed = fresh.f, fresh.f._write_config_flag, [], []

    def write(key, value):
        seen.append(key)
        now = len(seen) == count + 1
        if now and not after:
            real_off()
        real(key, value)
        if now and after:
            real_off()

    def real_off():
        monkeypatch.setattr(f, '_write_config_flag', real)
        before = saved(f)
        contextvars.Context().run(OFFS[off], f)
        changed.append(saved(f) != before)
        monkeypatch.setattr(f, '_write_config_flag', write)
    monkeypatch.setattr(f, '_write_config_flag', write)
    try:
        receipt = auto.apply_item(f, ITEM)
    except (OSError, config_cache.Changed):
        receipt = None
    monkeypatch.setattr(f, '_write_config_flag', real)
    if len(seen) > count:
        # An off that saved nothing new leaves nothing to see: the approval is over that very off, and undo restores it.
        assert not changed[0] or paths(f) == (False, False), 'the approval won over the off'
        undo(f, receipt)
        assert paths(f) == (False, False) and saved(f)['keepwarm_auto'] is False


@pytest.mark.parametrize('off', list(OFFS))
def test_an_off_during_a_read_before_the_write_stands(fresh, monkeypatch, off):
    told(fresh.f)
    f, real, raced = fresh.f, fresh.f._read_config_flag, []

    def read(key, default=None):
        value = real(key, default)
        if key == 'keepwarm_auto' and not raced:
            raced.append(key)
            contextvars.Context().run(OFFS[off], f)
        return value
    monkeypatch.setattr(f, '_read_config_flag', read)
    try:
        receipt = auto.apply_item(f, ITEM)
    except (OSError, config_cache.Changed):
        receipt = None
    undo(f, receipt)
    assert raced and paths(f) == (False, False)


def test_the_approval_is_one_write_and_its_receipt_is_recorded_before_it(fresh, project, monkeypatch):
    begin(fresh, project, 'declined')
    before, writes, recorded = saved(fresh.f), [], []
    real = fresh.f.os.replace

    def replace(source, target):
        if str(target) == str(fresh.f.CONFIG_PATH):
            writes.append(1)
        return real(source, target)
    monkeypatch.setattr(fresh.f.os, 'replace', replace)
    receipt = auto.apply_item(fresh.f, ITEM, lambda row: recorded.append((row, saved(fresh.f))))
    assert len(writes) == 1 and recorded == [(receipt, before)]


def test_a_receipt_that_cannot_be_recorded_changes_nothing(fresh, project):
    begin(fresh, project, 'declined')
    before = saved(fresh.f)

    def full(row):
        raise OSError('disk full')
    with pytest.raises(OSError, match='disk full'):
        auto.apply_item(fresh.f, ITEM, full)
    assert saved(fresh.f) == before
    fresh.f._write_config_flag('v5_quality_nudges', True)
    assert saved(fresh.f)['v5_quality_nudges'] is True  # the lock was released


def test_a_busy_lock_is_not_reported_as_applied(fresh, monkeypatch):
    from contextlib import contextmanager
    told(fresh.f)
    fresh.f._write_config_flag('keepwarm_auto', True)

    @contextmanager
    def busy():
        yield False
    monkeypatch.setattr(fresh.f, '_config_lock', busy)
    with pytest.raises(OSError):
        auto.apply_item(fresh.f, ITEM)


@pytest.mark.parametrize('name', list(CASES))
def test_a_process_ended_right_after_the_write_is_undone_exactly(fresh, project, monkeypatch, m, name):
    begin(fresh, project, name)
    f, before, was = fresh.f, saved(fresh.f), paths(fresh.f)
    settings = m[1] / 'settings-fixture.json'
    settings.write_text('{}', encoding='utf-8')
    monkeypatch.setattr(f, 'SETTINGS_PATH', settings)
    monkeypatch.setattr(f, 'SNAPSHOT_DIR', m[1] / 'receipts')
    monkeypatch.setattr(f, '_is_foreign_runtime', lambda: False)
    item = {**ITEM, 'kind': 'keepwarm_auto', 'net_usd_month': 1, 'own_cost_usd_month': 0}
    monkeypatch.setattr(apply_safe, 'build_plan', lambda _: {'items': [item]})
    real = f._write_config_flag

    class Ended(BaseException):
        pass

    def write(key, value):
        real(key, value)
        if saved(f).get('keepwarm_auto') is True and saved(f).get('v5_keepwarm') is not False:
            raise Ended
    monkeypatch.setattr(f, '_write_config_flag', write)
    with pytest.raises(Ended):
        apply_safe.apply(f, {}, [item['id']], apply_safe.plan_token([item]))
    monkeypatch.setattr(f, '_write_config_flag', real)
    apply_safe.undo(f, apply_safe._receipts(f)[0]['receipt_id'])
    assert saved(f) == before and paths(f) == was


@pytest.mark.parametrize('off', list(OFFS))
@pytest.mark.parametrize('name', list(CASES))
def test_an_off_between_the_write_and_the_receipt_stands(fresh, project, monkeypatch, name, off):
    begin(fresh, project, name)
    f, real = fresh.f, auto._set_flag

    def then_off(*args, **kw):
        result = real(*args, **kw)
        monkeypatch.setattr(auto, '_set_flag', real)
        contextvars.Context().run(OFFS[off], f)
        return result
    monkeypatch.setattr(auto, '_set_flag', then_off)
    receipt = auto.apply_item(f, ITEM)
    assert paths(f) == (False, False)
    undo(f, receipt)
    assert paths(f) == (False, False) and saved(f)['keepwarm_auto'] is False
