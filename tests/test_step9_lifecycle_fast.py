"""Known-bad controls for Speed Step 9: lean SessionStart & UserPromptSubmit decisions."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
BENCH = REPO / "scripts"
for _p in (SCRIPTS, BENCH):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import bench_hooks_fixtures as bhf  # noqa: E402

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX fast_dispatch path")


def _run(script_rel: str, payload: dict, home: Path, proj: Path, snap: Path, runtime: str = "claude") -> subprocess.CompletedProcess:
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "CLAUDE_PLUGIN_ROOT": str(REPO),
        "CLAUDE_CONFIG_DIR": str(home / ".claude"),
        "CLAUDE_PROJECT_DIR": str(proj),
        "CODEX_HOME": str(home / ".codex"),
        "TOKEN_OPTIMIZER_RUNTIME": runtime,
        "TOKEN_OPTIMIZER_SNAPSHOT_DIR": str(snap),
        "TMPDIR": str(home),
    }
    return subprocess.run(
        ["bash", str(REPO / "hooks" / "python-launcher.sh"),
         str(REPO / "hooks" / "run.py"), script_rel],
        cwd=proj, env=env, input=json.dumps(payload).encode("utf-8"),
        capture_output=True, timeout=20, check=True,
    )


def _setup_home(tmp_path: Path, runtime: str = "claude", consent: bool = True):
    home = tmp_path / f"h_{runtime}"
    proj = home / "proj"
    snap = home / "snap"
    to_dir = home / ("." + runtime) / "token-optimizer"
    for d in (proj, snap, to_dir):
        d.mkdir(parents=True, exist_ok=True)
    (to_dir / "config.json").write_text(
        json.dumps({"v5_welcome_shown": consent, "enterprise_consent_shown": consent}),
        encoding="utf-8",
    )
    (proj / bhf.FIXTURE_NAME).write_text(bhf.FIXTURE_CODE, encoding="utf-8")
    return home, proj, snap, to_dir


def test_session_start_restores_once_and_isolates_workspaces(tmp_path):
    home, proj_a, snap, _ = _setup_home(tmp_path, "claude", consent=True)
    proj_b = home / "proj_b"
    proj_b.mkdir()
    bhf.seed_prior_checkpoint(home, proj_a, "claude")

    # Project B must NOT receive Project A's checkpoint!
    r_b = _run("hooks/sessionstart_runner.py",
               {"session_id": "sess-b", "cwd": str(proj_b), "source": "startup"},
               home, proj_b, snap, "claude")
    assert bhf.PRIOR_SID[:8] not in r_b.stdout.decode("utf-8")

    # Project A startup call restores prior checkpoint pointer.
    r_a1 = _run("hooks/sessionstart_runner.py",
                {"session_id": "sess-a", "cwd": str(proj_a), "source": "startup"},
                home, proj_a, snap, "claude")
    parsed = json.loads(r_a1.stdout.decode("utf-8"))
    assert bhf.PRIOR_SID[:8] in parsed["systemMessage"]

    # Resume start for same session MUST NOT offer cross-session startup pointer
    # (canonical sessionstart_runner only offers it on source == "startup").
    r_a2 = _run("hooks/sessionstart_runner.py",
                {"session_id": "sess-a", "cwd": str(proj_a), "source": "resume"},
                home, proj_a, snap, "claude")
    assert bhf.PRIOR_SID[:8] not in r_a2.stdout.decode("utf-8")


def test_codex_user_prompt_submit_writes_once_marker_and_restores_once(tmp_path):
    home, proj, snap, to_dir = _setup_home(tmp_path, "codex", consent=True)
    bhf.seed_prior_checkpoint(home, proj, "codex")

    r1 = _run("hooks/userpromptsubmit_runner.py",
              {"session_id": bhf.SID, "cwd": str(proj), "prompt": "continue"},
              home, proj, snap, "codex")
    parsed = json.loads(r1.stdout.decode("utf-8"))
    assert bhf.PRIOR_SID[:8] in parsed["systemMessage"]
    assert (to_dir / f"once-ensure-health-{bhf.SID}.json").is_file()

    # Second prompt does NOT repeat one-time restore notice.
    r2 = _run("hooks/userpromptsubmit_runner.py",
              {"session_id": bhf.SID, "cwd": str(proj), "prompt": "next"},
              home, proj, snap, "codex")
    assert r2.stdout.strip() == b""


def test_consent_denied_skips_restore_on_user_prompt_submit(tmp_path):
    home, proj, snap, _ = _setup_home(tmp_path, "claude", consent=False)
    bhf.seed_prior_checkpoint(home, proj, "claude")
    r = _run("hooks/userpromptsubmit_runner.py",
             {"session_id": "sess-no", "cwd": str(proj), "prompt": "hi"},
             home, proj, snap, "claude")
    assert bhf.PRIOR_SID[:8] not in r.stdout.decode("utf-8")
