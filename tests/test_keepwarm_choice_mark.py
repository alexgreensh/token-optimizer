"""An approval acts on the choice it was approved against, and an undo only on a write that landed."""
import contextvars
import json
import subprocess
import sys

import pytest

from test_keepwarm_arm_dedup import m, REPO  # noqa: F401
from test_keepwarm_auto import ready_install  # noqa: F401
from test_keepwarm_choice_order import SCRIPTS, assert_pinned, other_process, pinned_env
from test_keepwarm_default_on import fresh, told, paths  # noqa: F401
from test_keepwarm_undo_stops import settings_of
from test_keepwarm_undo_race import OFFS
from _measure import apply_safe, config_cache, keepwarm_auto as auto

STARTS = {'off': {'keepwarm_auto': False}, 'declined': {'v5_keepwarm': False},
          'off and declined': {'keepwarm_auto': False, 'v5_keepwarm': False, 'keepwarm_consent': 'declined'}}


class Ended(BaseException):
    pass


def saved(f):
    return json.loads(f.CONFIG_PATH.read_text(encoding='utf-8'))


@pytest.fixture
def safe(fresh, m, monkeypatch):
    f = fresh.f
    told(f)
    (m[1] / 'settings-fixture.json').write_text('{}', encoding='utf-8')
    monkeypatch.setattr(f, 'SETTINGS_PATH', m[1] / 'settings-fixture.json')
    monkeypatch.setattr(f, 'SNAPSHOT_DIR', m[1] / 'receipts')
    monkeypatch.setattr(f, '_is_foreign_runtime', lambda: False)
    monkeypatch.setattr(auto, '_mod_active', lambda *a: True)
    monkeypatch.setattr(f, 'keepwarm_forecast', lambda **kw: {
        'positive': True, 'net_usd': 1, 'ping_cost_usd': 1, 'avoided_writes': 1, 'pings': 1})
    monkeypatch.setattr(apply_safe, 'build_plan', lambda facade: {'items': [auto.plan_item(facade)]})
    return f


def begin(f, name):
    for key, value in STARTS[name].items():
        f._write_config_flag(key, value)


def approve(f, plan=None):
    plan = plan or apply_safe.build_plan(f)
    return apply_safe.apply(f, plan, ['keepwarm_auto:on'], apply_safe.plan_token(plan['items']))


def undo(f):
    return apply_safe.undo(f, apply_safe._receipts(f)[0]['receipt_id'])


def intents(f):
    return [row['item'] for row in apply_safe._receipts(f) if row.get('status') == 'intent']


def has_settings(row):
    return 'settings' in ((row.get('item') or {}).get('lane_result') or {})


@pytest.mark.parametrize('off', list(OFFS))
@pytest.mark.parametrize('name', list(STARTS))
def test_an_off_between_the_last_plan_and_the_approval_stands(safe, monkeypatch, name, off):
    begin(safe, name)
    real, built = apply_safe.build_plan, []
    plan = real(safe)

    def build(facade):
        result = real(facade)
        built.append(1)
        # validate_token builds the first plan; apply() acts on the second.
        if len(built) == 2:
            contextvars.Context().run(OFFS[off], facade)
        return result
    monkeypatch.setattr(apply_safe, 'build_plan', build)
    assert approve(safe, plan)['ok'] is False
    assert len(built) == 2 and paths(safe) == (False, False) and saved(safe)['keepwarm_auto'] is False


@pytest.mark.parametrize('off', list(OFFS))
@pytest.mark.parametrize('name', list(STARTS))
def test_an_off_after_the_plan_was_shown_voids_the_approval(safe, name, off):
    begin(safe, name)
    plan = apply_safe.build_plan(safe)
    contextvars.Context().run(OFFS[off], safe)
    assert approve(safe, plan)['ok'] is False
    assert paths(safe) == (False, False)


def test_an_off_while_the_estimate_is_computed_is_not_approved_over(safe, monkeypatch):
    begin(safe, 'declined')
    real = safe.keepwarm_forecast

    def forecast(**kw):
        contextvars.Context().run(OFFS['set off'], safe)
        return real(**kw)
    monkeypatch.setattr(safe, 'keepwarm_forecast', forecast)
    item = auto.plan_item(safe)
    with pytest.raises((config_cache.Changed, OSError)):
        auto.apply_item(safe, item)
    assert paths(safe) == (False, False)


@pytest.mark.parametrize('name', list(STARTS))
def test_a_crash_before_the_replace_then_the_users_own_yes_survives_undo(safe, monkeypatch, name):
    begin(safe, name)
    before, real = saved(safe), safe.os.replace

    def replace(source, target):
        if str(target) == str(safe.CONFIG_PATH):
            raise Ended
        return real(source, target)
    with monkeypatch.context() as patch:
        patch.setattr(safe.os, 'replace', replace)
        with pytest.raises(Ended):
            approve(safe)
    assert saved(safe) == before and intents(safe)
    auto.main(safe, ['set', 'on'])
    held = saved(safe)
    assert undo(safe)['ok'] is False
    assert saved(safe) == held and paths(safe) == (True, True)


@pytest.mark.parametrize('name', list(STARTS))
def test_a_yes_saved_after_the_approval_survives_undo_even_with_the_same_values(safe, name):
    begin(safe, name)
    assert approve(safe)['ok'] is True
    auto.main(safe, ['set', 'on'])
    held = saved(safe)
    assert undo(safe)['ok'] is False and saved(safe) == held


@pytest.mark.parametrize('name', list(STARTS))
def test_a_landed_approval_is_undone_exactly(safe, name):
    begin(safe, name)
    before = saved(safe)
    assert approve(safe)['ok'] is True and paths(safe) == (True, True)
    assert undo(safe)['ok'] is True and settings_of(saved(safe)) == settings_of(before)


def test_the_approval_records_one_intent_with_its_receipt(safe):
    begin(safe, 'declined')
    assert approve(safe)['ok'] is True
    assert [bool(item['lane_result'].get('settings')) for item in intents(safe)] == [True]


def test_a_crash_before_the_receipt_leaves_nothing_to_undo(safe, monkeypatch):
    begin(safe, 'declined')
    append = apply_safe._append_receipt

    def stop(facade, row):
        if has_settings(row):
            raise Ended
        append(facade, row)
    with monkeypatch.context() as patch:
        patch.setattr(apply_safe, '_append_receipt', stop)
        with pytest.raises(Ended):
            approve(safe)
    auto.main(safe, ['set', 'on'])
    held = saved(safe)
    undo(safe)
    assert saved(safe) == held and not intents(safe)


@pytest.mark.parametrize('args', [('keepwarm-decide', 'set', 'off'), ('keepwarm-disable',)])
def test_an_off_from_another_process_while_the_receipt_is_written_is_saved(safe, m, monkeypatch, args):
    begin(safe, 'declined')
    append, ran = apply_safe._append_receipt, []
    assert_pinned(safe, m[1], pinned_env(safe, m[1]))

    def slow(facade, row):
        append(facade, row)
        if row.get('status') == 'intent' and has_settings(row):
            other_process(safe, m[1], *args)
            ran.append(1)
    monkeypatch.setattr(apply_safe, '_append_receipt', slow)
    approve(safe)
    assert ran and saved(safe)['keepwarm_auto'] is False and paths(safe) == (False, False)


def test_disable_is_one_write(safe, monkeypatch):
    real, swaps = safe.os.replace, []

    def replace(source, target):
        if str(target) == str(safe.CONFIG_PATH):
            swaps.append(1)
        return real(source, target)
    monkeypatch.setattr(safe.os, 'replace', replace)
    ok, _ = safe.keepwarm_disable()
    assert ok is True and len(swaps) == 1
    assert saved(safe)['keepwarm_auto'] is False and safe.keepwarm_consent() == 'declined'


def test_a_yes_saved_while_the_undo_runs_survives_it(safe, monkeypatch):
    begin(safe, 'declined')
    assert approve(safe)['ok'] is True
    real, seen = safe._write_config_flag, []

    def write(key, value):
        seen.append(key)
        if len(seen) == 1:
            monkeypatch.setattr(safe, '_write_config_flag', real)
            contextvars.Context().run(auto.main, safe, ['set', 'on'])
        real(key, value)
    monkeypatch.setattr(safe, '_write_config_flag', write)
    assert undo(safe)['ok'] is False
    assert len(seen) == 1 and paths(safe) == (True, True)


CHILD = """
import sys
sys.path.insert(0, sys.argv[1])
import measure
real = measure._write_config_flag
def pause(*args):
    real(*args)
    print('WRITTEN', flush=True)
    sys.stdin.readline()
measure._write_config_flag = pause
measure.keepwarm_disable()
"""


def test_two_processes_a_set_on_after_the_first_write_of_disable_stands(safe, m):
    env = pinned_env(safe, m[1])
    assert_pinned(safe, m[1], env)
    child = subprocess.Popen([sys.executable, '-c', CHILD, str(SCRIPTS)], env=env, cwd=m[1].resolve(), text=True,
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        assert 'WRITTEN' in child.stdout.readline()
        other_process(safe, m[1], 'keepwarm-decide', 'set', 'on')
        child.communicate('\n\n', timeout=60)
    finally:
        child.kill()
    assert saved(safe)['keepwarm_auto'] is True and paths(safe) == (True, True)


PRELUDE = """
import sys
sys.path.insert(0, sys.argv[1])
import measure as f
from _measure import apply_safe, config_cache, keepwarm_auto as auto
root = f.Path(sys.argv[2])
f.SETTINGS_PATH, f.SNAPSHOT_DIR, f._is_foreign_runtime = root / 'settings-fixture.json', root / 'receipts', lambda: False
auto._mod_active = lambda *a: True
f.keepwarm_forecast = lambda **kw: {'positive': True, 'net_usd': 1, 'ping_cost_usd': 1, 'avoided_writes': 1, 'pings': 1}
apply_safe.build_plan = lambda facade: {'items': [auto.plan_item(facade)]}
def pause():
    print('PAUSED', flush=True)
    sys.stdin.readline()
def approve():
    plan = apply_safe.build_plan(f)
    return apply_safe.apply(f, plan, ['keepwarm_auto:on'], apply_safe.plan_token(plan['items']))
"""


class Child:
    """Another process, stopped at its barrier until `go`."""

    def __init__(self, f, tmp, body):
        env = pinned_env(f, tmp)
        assert_pinned(f, tmp, env)
        self.process = subprocess.Popen([sys.executable, '-c', PRELUDE + body, str(SCRIPTS), str(tmp)], env=env,
                                        cwd=tmp.resolve(), text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE)

    def __enter__(self):
        assert 'PAUSED' in self.process.stdout.readline()
        return self

    def go(self):
        self.process.communicate('\n', timeout=60)

    def __exit__(self, *exc):
        self.process.kill()
        self.process.wait(timeout=60)


AT_PENDING = """
real = apply_safe._append_receipt
def append(facade, row):
    real(facade, row)
    if row.get('status') == 'pending':
        pause()
apply_safe._append_receipt = append
approve()
"""

AT_REPLACE = """
dump = f.json.dump
def slow(*args, **kw):
    f._CONFIG_LOCK_PATH.with_suffix('.lease').unlink()
    pause()
    f.json.dump = dump
    return dump(*args, **kw)
f.json.dump = slow
%s
"""

AFTER_WRITE = """
real = f._write_config_flag
def write(key, value):
    real(key, value)
    pause()
f._write_config_flag = write
%s
"""


def test_two_processes_undo_of_a_pending_approval_is_not_reported_as_done(safe, m):
    begin(safe, 'declined')
    before = saved(safe)
    with Child(safe, m[1], AT_PENDING) as child:
        assert undo(safe)['ok'] is False
        child.go()
    assert paths(safe) == (True, True)
    assert undo(safe)['ok'] is True
    assert paths(safe) == (False, False) and settings_of(saved(safe)) == settings_of(before)


@pytest.mark.parametrize('writer', ['approve()', "auto.main(f, ['set', 'on'])", "f._write_config_flag('last_hook_heal_check', 1)"])
def test_two_processes_a_writer_whose_lease_expired_never_replaces_an_off(safe, m, writer):
    begin(safe, 'declined' if writer == 'approve()' else 'off')
    if writer.startswith('f.'):
        auto.main(safe, ['set', 'on'])
    with Child(safe, m[1], AT_REPLACE % writer) as child:
        other_process(safe, m[1], 'keepwarm-decide', 'set', 'off')
        child.go()
    assert saved(safe)['keepwarm_auto'] is False and paths(safe) == (False, False)


def test_two_processes_an_off_after_the_approval_landed_is_kept_by_its_crash_and_undo(safe, m):
    begin(safe, 'declined')
    with Child(safe, m[1], AFTER_WRITE % 'approve()'):
        other_process(safe, m[1], 'keepwarm-decide', 'set', 'off')
    undo(safe)
    assert saved(safe)['keepwarm_auto'] is False and paths(safe) == (False, False)


def test_a_process_that_ends_right_after_the_approval_landed_is_undone(safe, m):
    begin(safe, 'declined')
    with Child(safe, m[1], AFTER_WRITE % 'approve()'):
        assert paths(safe) == (True, True)
    assert undo(safe)['ok'] is True and paths(safe) == (False, False)


@pytest.mark.parametrize('broken', [False, True])
def test_an_approval_that_could_not_be_read_back_is_still_undone(safe, monkeypatch, broken):
    begin(safe, 'declined')
    real, wrote = config_cache.read, []
    replace = safe.os.replace

    def swap(source, target):
        result = replace(source, target)
        if str(target) == str(safe.CONFIG_PATH):
            wrote.append(1)
        return result
    with monkeypatch.context() as patch:
        patch.setattr(safe.os, 'replace', swap)
        patch.setattr(config_cache, 'read', lambda *a: {} if wrote else real(*a))
        assert approve(safe)['ok'] is False and wrote
    assert paths(safe) == (True, True)
    if broken:
        text = safe.CONFIG_PATH.read_text(encoding='utf-8')
        safe.CONFIG_PATH.write_text(text + '{', encoding='utf-8')
        assert undo(safe)['ok'] is False
        safe.CONFIG_PATH.write_text(text, encoding='utf-8')
        config_cache.clear()
    assert undo(safe)['ok'] is True and paths(safe) == (False, False)


def test_an_undo_that_ends_before_its_record_is_finished_by_a_retry_without_touching_a_newer_yes(safe, m):
    begin(safe, 'declined')
    assert approve(safe)['ok'] is True
    ident = apply_safe._receipts(safe)[0]['receipt_id']
    with Child(safe, m[1], AFTER_WRITE % f"apply_safe.undo(f, '{ident}')"):
        assert paths(safe) == (False, False)
    held = saved(safe)
    assert undo(safe)['ok'] is True and saved(safe) == held
    auto.main(safe, ['set', 'on'])
    undo(safe)
    assert paths(safe) == (True, True)


def test_an_older_receipt_never_undoes_a_choice_made_since(safe):
    auto.main(safe, ['set', 'on'])
    held = saved(safe)
    assert auto.undo_item(safe, {'ok': True, 'before': False, 'after': True}) is False
    assert saved(safe) == held


def test_a_config_from_before_the_mark_is_approved_and_undone(safe):
    begin(safe, 'declined')
    assert 'keepwarm_choice' not in saved(safe)
    assert approve(safe)['ok'] is True and paths(safe) == (True, True)
    assert undo(safe)['ok'] is True and paths(safe) == (False, False)


@pytest.mark.parametrize('off', [lambda f: auto.main(f, ['set', 'off']), lambda f: f.keepwarm_disable()])
def test_an_identical_off_repeated_after_the_plan_was_shown_voids_the_approval(safe, off):
    off(safe)
    plan = apply_safe.build_plan(safe)
    off(safe)
    held = saved(safe)
    assert approve(safe, plan).get('ok') is not True
    assert saved(safe) == held and paths(safe) == (False, False)


def test_an_off_and_on_cycle_after_the_approval_retires_its_undo(safe):
    begin(safe, 'off')
    assert approve(safe)['ok'] is True
    auto.main(safe, ['set', 'off'])
    auto.main(safe, ['set', 'on'])
    assert undo(safe)['ok'] is False and paths(safe) == (True, True)
