import json
import os
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/token-optimizer/scripts"))

import hook_lifecycle


def test_fast_health_surfaces_sticky_daemon_install_failure(tmp_path):
    snapshot = tmp_path / "snapshots"
    snapshot.mkdir()
    marker = snapshot / ".daemon-install-failed"
    marker.write_text("2026-12-30T12:00:00Z scheduler unavailable\n", encoding="utf-8")
    ctx = SimpleNamespace(SNAPSHOT_DIR=snapshot, _remote_lean_profile=lambda: True)

    with patch.object(hook_lifecycle.hook_context, "mark_ran_this_session"):
        notices = hook_lifecycle._ensure_health_fast(ctx, "test-session")
        assert len(notices) == 1
        assert "scheduler unavailable" in notices[0]
        marker.unlink()
        assert hook_lifecycle._ensure_health_fast(ctx, "test-session") == []


def _consent_command(snapshot, *args):
    from _measure import cli

    facade = SimpleNamespace(
        sys=SimpleNamespace(
            argv=["measure.py", "daemon-consent", *args], platform="darwin", exit=sys.exit
        ),
        reexec_in_utf8_mode=lambda: None,
        enforce_utf8_io=lambda: None,
        _is_foreign_runtime=lambda: False,
        _HERMES_SUBCOMMAND_HELP={},
        SNAPSHOT_DIR=snapshot,
        json=json,
        datetime=datetime,
        platform=SimpleNamespace(system=lambda: "Darwin"),
        os=os,
    )
    with patch.object(cli._compat, "facade", return_value=facade):
        try:
            cli.main()
        except SystemExit as exc:
            return exc.code
    raise AssertionError("daemon-consent did not exit")


def test_daemon_consent_get_recovers_from_invalid_utf8(tmp_path, capsys):
    (tmp_path / "daemon-consent.json").write_bytes(bytes([255]))
    assert _consent_command(tmp_path, "--get") == 0
    assert json.loads(capsys.readouterr().out) == {}


def test_overlapping_daemon_consent_writes_keep_separate_staging_files(tmp_path):
    replace = os.replace
    second_result = []

    def interleave(source, target):
        if not second_result:
            with patch.object(os, "replace", replace):
                second_result.append(_consent_command(tmp_path, "--set", "no"))
        replace(source, target)

    with patch.object(os, "replace", interleave):
        assert _consent_command(tmp_path, "--set", "yes") == 0
    assert second_result == [0]
    assert json.loads((tmp_path / "daemon-consent.json").read_text())["consent"] is True


def test_daemon_consent_unset_reports_failed_removal(tmp_path, capsys):
    marker = tmp_path / "daemon-consent.json"
    marker.write_text('{"consent":false}', encoding="utf-8")
    with patch.object(Path, "unlink", side_effect=PermissionError("denied")):
        assert _consent_command(tmp_path, "--set", "unset") == 1
    assert json.loads(marker.read_text(encoding="utf-8")) == {"consent": False}
    assert "consent cleared" not in capsys.readouterr().out
