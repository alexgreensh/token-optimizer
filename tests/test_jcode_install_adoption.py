"""H19: the JCode installer owns only what it created."""
import json

import pytest

from test_jcode_install_conflicts import inst, state, posix_only, tmp_home, _profile  # noqa: F401

pytestmark = posix_only
NAME = 'runtime_env.py'


def payload(name):
    return (inst._SCRIPT_DIR / name).read_bytes()


def manifest(home):
    return inst._manifest_path(home)


def identical(home, names=(NAME,)):
    plugin = state.plugin_dir(home)
    plugin.mkdir(parents=True)
    for name in names:
        (plugin / name).write_bytes(payload(name))
    return plugin


@pytest.mark.parametrize('installs', [1, 2])
@pytest.mark.parametrize('names', [(NAME,), inst.PAYLOAD_MODULES])
def test_a_file_that_was_already_there_is_never_owned_or_removed(tmp_home, names, installs):
    home = _profile(tmp_home)
    plugin = identical(home, names)
    before = {n: (plugin / n).stat().st_ino for n in names}
    for _ in range(installs):
        inst.install(home=home)
    owned = json.loads(manifest(home).read_text())
    assert sorted(owned) == sorted(set(inst.PAYLOAD_MODULES) - set(names))
    assert {n: (plugin / n).stat().st_ino for n in names} == before
    removal = inst.uninstall(home=home)['plugin_removal']
    assert {n: (plugin / n).read_bytes() for n in names} == {n: payload(n) for n in names}
    assert sorted(removal['removed']) == sorted(owned)


def test_our_own_older_file_is_upgraded_and_stays_ours(tmp_home):
    home = _profile(tmp_home)
    inst.install(home=home)
    old = b'# an earlier release\n'
    (state.plugin_dir(home) / NAME).write_bytes(old)
    record = json.loads(manifest(home).read_text())
    manifest(home).write_text(json.dumps(dict(record, **{NAME: inst._digest(old)})))
    inst.install(home=home)
    assert (state.plugin_dir(home) / NAME).read_bytes() == payload(NAME)
    assert sorted(inst.uninstall(home=home)['plugin_removal']['removed']) == sorted(inst.PAYLOAD_MODULES)


FOREIGN = [b'{"name": "mine", "version": 3}', b'not json', b'[]', b'\xff\xfe', b'',
           json.dumps({NAME: 'x'}).encode(), json.dumps({NAME: 'a' * 64, 'mine': 1}).encode()]


@pytest.mark.parametrize('data', FOREIGN)
def test_an_unrecognized_manifest_is_kept_and_install_says_so(tmp_home, capsys, data):
    home = _profile(tmp_home)
    manifest(home).parent.mkdir(parents=True)
    manifest(home).write_bytes(data)
    assert inst.main(['install', '--home', str(home)]) == 0
    assert manifest(home).read_bytes() == data
    lines = [line for line in capsys.readouterr().out.splitlines() if inst.MANIFEST_NAME in line]
    assert len(lines) == 1 and 'kept' in lines[0].lower()
    assert 'turn_end' in inst._toml_loads((home / 'config.toml').read_text())['hooks']
    # Nothing was recorded, so nothing is removed.
    assert inst.main(['uninstall', '--home', str(home)]) == 0
    assert manifest(home).read_bytes() == data
    assert all((state.plugin_dir(home) / n).is_file() for n in inst.PAYLOAD_MODULES)


def test_a_dry_run_says_so_and_writes_nothing(tmp_home, capsys):
    home = _profile(tmp_home)
    manifest(home).parent.mkdir(parents=True)
    manifest(home).write_bytes(b'mine')
    assert inst.main(['install', '--dry-run', '--home', str(home)]) == 0
    assert inst.MANIFEST_NAME in capsys.readouterr().out
    assert manifest(home).read_bytes() == b'mine' and not state.plugin_dir(home).exists()


@pytest.mark.parametrize('cycle', [1, 2])
def test_a_plain_install_says_nothing_about_the_manifest(tmp_home, capsys, cycle):
    home = _profile(tmp_home)
    for _ in range(cycle):
        assert inst.main(['install', '--home', str(home)]) == 0
        assert inst.MANIFEST_NAME not in capsys.readouterr().out
        # Uninstall leaves an empty record, which the next install recognizes.
        assert inst.main(['uninstall', '--home', str(home)]) == 0
        capsys.readouterr()


def test_a_stop_after_the_first_file_leaves_that_file_owned(tmp_home, monkeypatch):
    home = _profile(tmp_home)
    real = state.write_file

    def stop(h, target, data, mode):
        if target.name == inst.PAYLOAD_MODULES[1]:
            raise RuntimeError('stopped')
        return real(h, target, data, mode)
    with monkeypatch.context() as patch:
        patch.setattr(state, 'write_file', stop)
        with pytest.raises(RuntimeError, match='stopped'):
            inst.install(home=home)
    inst.install(home=home)
    assert sorted(inst.uninstall(home=home)['plugin_removal']['removed']) == sorted(inst.PAYLOAD_MODULES)
