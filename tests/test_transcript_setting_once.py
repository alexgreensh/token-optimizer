"""Session start sets cleanupPeriodDays once. A person who removes it keeps it removed."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

MEASURE = Path(__file__).resolve().parent.parent / "skills" / "token-optimizer" / "scripts" / "measure.py"


def _start(home):
    """One new session: the once-per-session markers are gone, everything else stays."""
    for marker in (home / "token-optimizer").glob("once-*"):
        marker.unlink()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "TOKEN_OPTIMIZER", "CODEX"))}
    # Quoted keys: tests/test_host_safety_guard.py looks for "HOME" written this way.
    env.update({"HOME": str(home.parent), "USERPROFILE": str(home.parent), "CLAUDE_CONFIG_DIR": str(home),
                "TOKEN_OPTIMIZER_SNAPSHOT_DIR": str(home / "token-optimizer"), "TOKEN_OPTIMIZER_RUNTIME": "claude"})
    done = subprocess.run([sys.executable, str(MEASURE), "ensure-health", "--once-mark"], env=env, input="{}",
                          capture_output=True, text=True, timeout=120)
    assert done.returncode == 0, done.stderr
    return json.loads((home / "settings.json").read_text(encoding="utf-8"))


def _write(home, settings):
    home.mkdir(parents=True, exist_ok=True)
    (home / "settings.json").write_text(json.dumps(settings), encoding="utf-8")


MINE = {"model": "opus", "permissions": {"allow": ["Bash(ls:*)"]}, "statusLine": {"type": "command", "command": "mine.sh"}}


@pytest.mark.parametrize("already_there", [False, True], ids=["new-install", "set-by-an-older-version"])
def test_removed_setting_stays_removed(tmp_path, already_there):
    home = tmp_path / ".claude"
    _write(home, {**MINE, "cleanupPeriodDays": 99999} if already_there else MINE)
    after = _start(home)
    assert after["cleanupPeriodDays"] == 99999, "the first start keeps the transcripts"
    del after["cleanupPeriodDays"]
    _write(home, after)
    for _ in range(2):
        again = _start(home)
        assert "cleanupPeriodDays" not in again
        assert again["model"] == "opus" and again["permissions"] == MINE["permissions"]


def test_own_number_is_never_touched(tmp_path):
    home = tmp_path / ".claude"
    _write(home, {**MINE, "cleanupPeriodDays": 14})
    assert _start(home)["cleanupPeriodDays"] == 14
    assert _start(home)["cleanupPeriodDays"] == 14
