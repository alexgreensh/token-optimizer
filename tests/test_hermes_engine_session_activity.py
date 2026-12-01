"""5.13.86 final review, finding 29: the top-level session_activity.py (measure.py
imports it at load) is distinct from _measure/session_activity.py, so a checkout
missing it must fail both the installer's preflight and the doctor's engine check."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import hermes_doctor  # noqa: E402
import hermes_install  # noqa: E402


@pytest.fixture()
def partial_payload(tmp_path):
    """A copied payload with _measure/session_activity.py but no top-level one."""
    scripts = tmp_path / "scripts"
    names = set(hermes_install._RUNTIME_MODULES) | set(hermes_install._ENGINE_SCRIPTS)
    names |= set(hermes_install._MEASURE_PACKAGE_FILES) | set(hermes_doctor.REQUIRED_ENGINE_SCRIPTS)
    names |= set(hermes_doctor._MEASURE_PACKAGE_FILES) | {"measure.py", "session_activity.py"}
    for name in names:
        (scripts / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(SCRIPTS / name, scripts / name)
    assert (scripts / "_measure" / "session_activity.py").is_file()
    (scripts / "session_activity.py").unlink()
    return scripts


def test_installer_preflight_names_the_missing_top_level_module(partial_payload, tmp_path, monkeypatch):
    monkeypatch.setattr(hermes_install, "_scripts_dir", lambda: partial_payload)
    monkeypatch.setattr(hermes_install, "hermes_home", lambda: tmp_path / "hermes-home")
    with pytest.raises(ValueError, match=r"session_activity\.py"):
        hermes_install.install(dry_run=True)


def test_doctor_engine_check_names_the_missing_top_level_module(partial_payload, tmp_path, monkeypatch):
    plugin = tmp_path / "plugin"
    plugin.mkdir()
    (plugin / "measure-path").write_text(str(partial_payload / "measure.py"), encoding="utf-8")
    monkeypatch.setattr(hermes_doctor, "_plugin_install_dir", lambda _: plugin)
    check = hermes_doctor._engine_checks()[0]
    assert check["status"] == "FAIL"
    assert "session_activity.py" in check["detail"] and "_measure/session_activity.py" not in check["detail"]
