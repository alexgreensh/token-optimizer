"""What PRIVACY.md promises about text a person typed, checked on real runs.

Every key here is made up. Runs `measure.py` as a user does, in a private home.
"""

from __future__ import annotations

import json
import os
import sqlite3
import stat
import subprocess
import sys
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
sys.path[:0] = [str(SCRIPTS), str(REPO / "tests")]

import _hook_harness as hh  # noqa: E402
import postcompact_restore as pcr  # noqa: E402
import test_skill_listing_delivery as delivery  # noqa: E402

slp = delivery.slp
KEY = "ghp_" + "MadeUpKeyForThisTest" + "0" * 16
OLD_KEY = "ghp_" + "MadeUpKeyOfAnOldBuild" + "0" * 15
posix_only = pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")


def _measure(home: Path, *args, cwd: Path):
    env = {"HOME": str(home), "PATH": os.environ.get("PATH", ""), "CLAUDE_PROJECT_DIR": str(cwd),
           "TOKEN_OPTIMIZER_NO_PROC_SCAN": "1", "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.run([sys.executable, str(SCRIPTS / "measure.py"), *args], env=env, cwd=cwd,
                          capture_output=True, text=True, timeout=120)


@pytest.fixture
def session(tmp_path):
    """A consented home with one recent session. Returns (home, project, set_prompt)."""
    home = hh.consented_home(tmp_path)
    project = tmp_path / "proj"
    project.mkdir()
    path = hh.transcript(project, home)

    def set_prompt(text):
        rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        rows[0]["message"]["content"] = text
        # The reports look at the last 30 days; the sample session is older.
        start = datetime.now(timezone.utc) - timedelta(hours=2)
        for i, row in enumerate(rows):
            row["timestamp"] = (start + timedelta(seconds=i)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    return home, project, set_prompt


def _store(home: Path) -> Path:
    return home / ".claude" / "_backups" / "token-optimizer"


def _cached(home: Path) -> str:
    db = sqlite3.connect(_store(home) / "report-inputs.db")
    try:
        out = []
        for (value,) in db.execute("SELECT value FROM inputs"):
            try:
                value = zlib.decompress(value)
            except (TypeError, zlib.error):
                pass
            out.append(value.decode() if isinstance(value, bytes) else value)
        return "\n".join(out)
    finally:
        db.close()


@pytest.mark.parametrize("before", ["please use ", "x" * 280 + " "], ids=["inside", "across-the-cut"])
def test_a_key_typed_into_a_prompt_reaches_no_report(session, before):
    home, project, set_prompt = session
    set_prompt(f"{before}{KEY} for the importer")
    assert _measure(home, "collect", "--quiet", cwd=project).returncode == 0
    shown = _measure(home, "coach", "--json", cwd=project)
    built = _measure(home, "dashboard", "--quiet", cwd=project)
    assert shown.returncode == built.returncode == 0, shown.stderr + built.stderr
    page = (_store(home) / "dashboard.html").read_text(encoding="utf-8")
    start = KEY[:12]  # the cut at 300 leaves only a part of the key
    for name, text in {"screen": shown.stdout, "page": page, "cache": _cached(home)}.items():
        assert start not in text, name
    # Control: the prompt itself is there, so the check looked at something.
    assert before[:10] in _cached(home)


def test_prompts_an_older_build_cached_as_typed_are_wiped(session):
    home, project, set_prompt = session
    set_prompt("please tidy up the importer")
    _measure(home, "coach", "--json", cwd=project)
    path = _store(home) / "report-inputs.db"
    db = sqlite3.connect(path)
    # Stored uncompressed so the file's raw bytes can be searched below.
    db.execute("INSERT INTO inputs VALUES ('coach', x'01', 'old', ?)", (f'[{{"text":"{OLD_KEY}"}}]',))
    db.commit()
    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    db.close()
    assert OLD_KEY.encode() in path.read_bytes()
    _measure(home, "coach", "--json", cwd=project)
    left = b"".join(p.read_bytes() for p in path.parent.glob("report-inputs.db*"))
    assert OLD_KEY.encode() not in left


@posix_only
@pytest.mark.parametrize("existing", [False, True], ids=["new", "readable-by-others-before"])
def test_the_history_database_is_owner_only(session, existing):
    home, project, _ = session
    db = _store(home) / "trends.db"
    if existing:
        db.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE t(x)")
        con.close()
        db.chmod(0o644)
    assert _measure(home, "collect", "--days", "3650", cwd=project).returncode == 0
    for path in db.parent.glob("trends.db*"):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600, path.name


@posix_only
def test_example_commands_are_saved_owner_only(tmp_path):
    import deterministic_candidates as dc

    assert dc.cache_store(tmp_path, "k", {"candidates": []}, now=1.0) is True
    saved = tmp_path / dc.CACHE_NAME
    assert json.loads(saved.read_text(encoding="utf-8"))["entries"]["k"]["result"] == {"candidates": []}
    assert stat.S_IMODE(saved.stat().st_mode) == 0o600


def _expand(tmp_path, body, *window):
    entry = tmp_path / "snap" / "tool-archive" / "s1" / "k1.json"
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.write_text(json.dumps({"tool_name": "Bash", "tool_use_id": "k1", "chars": len(body), "truncated": False,
                                 "original_chars": len(body), "timestamp": "2026-11-20T10:00:00+00:00",
                                 "response": body}), encoding="utf-8")
    env = dict(os.environ, HOME=str(tmp_path), CLAUDE_CONFIG_DIR=str(tmp_path / ".claude"), CLAUDE_SESSION_ID="s1",
               TOKEN_OPTIMIZER_SNAPSHOT_DIR=str(tmp_path / "snap"), TOKEN_OPTIMIZER_RUNTIME="claude")
    return subprocess.run([sys.executable, str(SCRIPTS / "measure.py"), "expand", "k1", *window], env=env,
                          capture_output=True, text=True, timeout=60)


@pytest.mark.parametrize("window", [(), ("--lines", "1:2")], ids=["whole", "window"])
def test_expand_says_that_secrets_were_removed(tmp_path, window):
    body = "a\ntoken [CREDENTIAL REDACTED: GitHub PAT classic]\nb\n"
    out = _expand(tmp_path, body, *window)
    assert out.returncode == 0
    if not window:
        assert out.stdout == body  # stdout stays the stored text, byte for byte
    assert "Secrets are removed from saved copies: 1 place reads" in out.stderr
    # Control: nothing removed, nothing said.
    assert "Secrets are removed" not in _expand(tmp_path, "a\nb\nc\n", *window).stderr


def test_the_short_restore_names_the_file_with_the_details(tmp_path):
    class Facade:
        SNAPSHOT_DIR = tmp_path
        hook_input = None
        _read_config_flag = staticmethod(lambda *_: None)

    saved = tmp_path / "s1-20261220-100000.md"
    saved.with_suffix(".json").write_text("{}", encoding="utf-8")
    checks = "## Checks Run\n" + "\n".join(f"- pytest part {i}: passed" for i in range(4))

    def restore(body):
        return pcr.apply_in_compact_restore(Facade, body=body, pinned="", merged_body="", session_id=None,
                                            checkpoint_path=saved)[0]

    text = restore(checks)
    assert "sidecar" in text
    assert str(saved.with_suffix(".json")) in text.splitlines()[0]
    # Control: nothing left out, no path to pay for.
    assert "sidecar" not in restore("## Key Decisions\n- Use sqlite").lower()


@pytest.mark.usefixtures("aged_by_mtime")
@pytest.mark.parametrize("damage", ["{broken", "{}"])
def test_undo_with_a_damaged_record_does_not_claim_success(tmp_path, monkeypatch, capsys, damage):
    import skill_listing_apply

    env = delivery._make_env(tmp_path, monkeypatch, raw_settings='{\n  "model": "opus"\n}\n')
    facade, settings = env["measure"], env["user_settings"]
    applied = slp.apply_policy(facade, automatic=False, cwd=env["work_dir"])
    assert applied["changed"] is True
    changed = settings.read_bytes()
    record = slp.policy_path(env["snap_dir"])
    record.write_text(damage, encoding="utf-8")

    result = slp.revert_policy(facade, reason="user_revert", user_initiated=True)
    assert result["state"] == slp.STATE_QUARANTINED and result["changed"] is False
    assert "nothing undone" in result["reason"] and str(settings) in result["reason"]
    assert settings.read_bytes() == changed
    assert skill_listing_apply.cli_main(facade, ["revert"]) == 1
    assert "nothing undone" in capsys.readouterr().out

    # Uninstall keeps the folder with the settings backups, and says why.
    cleaned = slp.cleanup_preview_and_revert(facade, this_install_only=True)
    assert cleaned["errors"] and record.exists()

    # Once the entries are gone there is nothing left to undo, so "reverted" is true.
    settings.write_text('{"model": "opus"}\n', encoding="utf-8")
    assert slp.revert_policy(facade, reason="user_revert", user_initiated=True)["state"] == slp.STATE_REVERTED


def test_the_data_notice_says_when_saved_output_goes_early(monkeypatch, capsys):
    import archive_retention
    import measure
    from _measure import lifecycle

    monkeypatch.setattr(measure, "_write_config_flag", lambda *_: None)
    lifecycle._show_v5_welcome()
    line = next(row for row in capsys.readouterr().out.splitlines() if "Tool output archives" in row)
    assert archive_retention.RETENTION_MAX_FILES_DEFAULT == 1000 and "1,000 files" in line
    assert archive_retention.RETENTION_MAX_BYTES_DEFAULT == 100 << 20 and "100 MiB" in line
    assert archive_retention.RETENTION_HOURS_DEFAULT == 168 and "7 days" in line
