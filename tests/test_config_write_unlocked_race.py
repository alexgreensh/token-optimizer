"""A plain setting saved while a writer without the lock changes the file lands, as in v5.13.85."""
import json

import pytest

from test_keepwarm_arm_dedup import m, REPO  # noqa: F401
from test_keepwarm_auto import ready_install  # noqa: F401
from test_keepwarm_default_on import fresh, told  # noqa: F401
from _measure import cli, keepwarm_auto as auto

V5 = 'quality_nudges'


def consent(f, flag):
    with pytest.MonkeyPatch.context() as patch:
        # On a non-UTF-8 Windows console main() re-runs itself in UTF-8 mode and os._exit()s,
        # which would end pytest itself (as in test_run_memo).
        patch.setattr(f, 'reexec_in_utf8_mode', lambda: None)
        patch.setattr(f, 'enforce_utf8_io', lambda: None)
        patch.setattr(f.sys, 'argv', ['measure.py', 'consent', flag])
        cli.main()


WRITERS = {
    'consent reset': (lambda f: consent(f, '--reset'), {'enterprise_consent_shown': False, 'v5_welcome_shown': False}),
    'consent grant': (lambda f: consent(f, '--grant'), {'enterprise_consent_shown': True}),
    'v5 toggle off': (lambda f: f._set_v5_feature(V5, False), None),
    'pricing tier': (lambda f: f._save_pricing_tier('vertex-regional'), {'pricing_tier': 'vertex-regional'}),
    'daemon off': (lambda f: f._set_daemon_disabled(True), {'daemon_disabled': True}),
    'quality bar off': (lambda f: f._set_quality_bar_disabled(True), {'quality_bar_disabled': True}),
    'extension off': (lambda f: f._set_vscode_ext_disabled(True), {'vscode_ext_disabled': True}),
}


def unlocked_writer(f, monkeypatch):
    """hooks/run.py and antigravity_install write the file without the lock."""
    dump, seen = f.json.dump, []

    def slow(*args, **kw):
        monkeypatch.setattr(f.json, 'dump', dump)
        seen.append(1)
        f.CONFIG_PATH.write_text(json.dumps({'from_unlocked_writer': len(seen)}), encoding='utf-8')
        dump(*args, **kw)
        monkeypatch.setattr(f.json, 'dump', slow)
    monkeypatch.setattr(f.json, 'dump', slow)
    return seen


@pytest.mark.parametrize('name', list(WRITERS))
def test_a_plain_setting_lands(fresh, monkeypatch, name):
    f = fresh.f
    told(f)
    call, wanted = WRITERS[name]
    seen = unlocked_writer(f, monkeypatch)
    call(f)
    now = json.loads(f.CONFIG_PATH.read_text(encoding='utf-8'))
    wanted = wanted or {f.V5_FEATURES[V5]['config_key']: False}
    assert len(seen) == len(wanted)
    assert {key: now.get(key) for key in wanted} == wanted


def test_a_keep_warm_choice_is_still_refused(fresh, monkeypatch):
    f = fresh.f
    told(f)
    seen = unlocked_writer(f, monkeypatch)
    with pytest.raises(OSError):
        auto.main(f, ['set', 'on'])
    assert seen and json.loads(f.CONFIG_PATH.read_text(encoding='utf-8')) == {'from_unlocked_writer': 1}


def test_a_config_that_is_not_utf8_is_not_replaced(fresh, capsys):
    f = fresh.f
    damaged = b'{"keepwarm_auto": false, "name": "\xff"}'
    f.CONFIG_PATH.write_bytes(damaged)
    with pytest.raises(UnicodeDecodeError):
        f._write_config_flag('daemon_disabled', True)
    f._set_daemon_disabled(True)
    assert 'not saved' in capsys.readouterr().err
    assert f.CONFIG_PATH.read_bytes() == damaged
