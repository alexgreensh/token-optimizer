"""Session start on a script install must not replace a status line the person chose."""

import json
import os
import subprocess
import sys
from pathlib import Path

MEASURE = Path(__file__).resolve().parent.parent / "skills" / "token-optimizer" / "scripts" / "measure.py"


def _starts(tmp_path, *commands):
    """Run one session start per entry; a string sets the status line first. Returns the line after each."""
    config = tmp_path / ".claude"
    config.mkdir()
    settings = config / "settings.json"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("TOKEN_OPTIMIZER", "CLAUDE"))}
    env.update({"HOME": str(tmp_path), "USERPROFILE": str(tmp_path), "CLAUDE_CONFIG_DIR": str(config), "CLAUDECODE": "1",
                "TOKEN_OPTIMIZER_RUNTIME": "claude", "PYTHONDONTWRITEBYTECODE": "1", "TOKEN_OPTIMIZER_HOOK_BUDGET": "0"})
    after = []
    for n, command in enumerate(commands):
        data = json.loads(settings.read_text()) if settings.exists() else {"model": "opus"}
        if command:
            data["statusLine"] = {"type": "command", "command": command}
            settings.write_text(json.dumps(data))
        run = subprocess.run([sys.executable, str(MEASURE), "ensure-health"], env=env, text=True, capture_output=True,
                             input=json.dumps({"session_id": f"s{n}", "source": "startup"}), timeout=600)
        assert run.returncode == 0, run.stderr
        data = json.loads(settings.read_text())
        assert "quality-cache" in json.dumps(data["hooks"]["UserPromptSubmit"]), "our hook has to be there"
        after.append(data["statusLine"]["command"])
    return after


def test_own_line_survives_every_session_start(tmp_path):
    assert _starts(tmp_path, "mine.sh", None, None) == ["mine.sh"] * 3


def test_our_line_still_comes_back_after_a_clobber(tmp_path):
    ours = f"node '{MEASURE.with_name('statusline.js')}'"
    after = _starts(tmp_path, ours, "clobber.sh")
    assert "statusline.js" in after[0] and "statusline.js" in after[1]
