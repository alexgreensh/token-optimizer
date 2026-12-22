"""Known-bad controls for Speed Step 10: bounded Stop, StopFailure, SessionEnd, and Cursor preCompact."""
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
import hook_checkpoint_fast  # noqa: E402

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX fast_dispatch path")


def _run(script_rel: str, args: list[str], payload: dict, home: Path, proj: Path, snap: Path,
         runtime: str = "claude", extra_env: dict | None = None) -> subprocess.CompletedProcess:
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
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["bash", str(REPO / "hooks" / "python-launcher.sh"),
         str(REPO / "hooks" / "run.py"), script_rel, *args],
        cwd=proj, env=env, input=json.dumps(payload).encode("utf-8"),
        capture_output=True, timeout=20, check=True,
    )


def _setup(tmp_path: Path, runtime: str = "claude"):
    home = tmp_path / f"h_{runtime}"
    proj = home / "proj"
    snap = home / "snap"
    to_dir = home / ("." + runtime) / "token-optimizer"
    for d in (proj, snap, to_dir):
        d.mkdir(parents=True, exist_ok=True)
    (to_dir / "config.json").write_text(
        json.dumps({"v5_welcome_shown": True, "enterprise_consent_shown": True}),
        encoding="utf-8",
    )
    (proj / bhf.FIXTURE_NAME).write_text(bhf.FIXTURE_CODE, encoding="utf-8")
    if runtime == "codex":
        log = home / ".codex/sessions/2026/12/20" / f"rollout-2026-12-20T10-00-00-{bhf.SID}.jsonl"
    else:
        # The host names this folder after the project the session was started in.
        folder = "".join(c if c.isalnum() else "-" for c in str(proj.resolve()))
        log = home / ("." + runtime) / "projects" / folder / f"{bhf.SID}.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    bhf.write_transcript(log, False, runtime=runtime)
    # A next session is only offered the work of its own project.
    log.write_text(log.read_text(encoding="utf-8").replace("/work/fixture", str(proj)), encoding="utf-8")
    return home, proj, snap, log


def test_stop_immediately_restorable_by_next_session_and_sessionend_marks_ended(tmp_path):
    home, proj, snap, log = _setup(tmp_path, "claude")

    # 1. Stop writes atomic checkpoint immediately.
    _run("hooks/stop_runner.py", [],
         {"session_id": bhf.SID, "hook_event_name": "Stop", "cwd": str(proj), "transcript_path": str(log)},
         home, proj, snap, "claude")
    cps = list((home / ".claude/token-optimizer/checkpoints").glob(f"{bhf.SID}-*-stop.md"))
    assert cps and bhf.FIXTURE_NAME in cps[-1].read_text(encoding="utf-8")

    # 2. Immediate next SessionStart restores that checkpoint!
    r_next = _run("hooks/sessionstart_runner.py", [],
                  {"session_id": "next-session-1234", "cwd": str(proj), "source": "startup"},
                  home, proj, snap, "claude")
    parsed = json.loads(r_next.stdout.decode("utf-8"))
    assert bhf.SID[:8] in parsed["systemMessage"]

    # 3. SessionEnd writes canonical keepwarm end marker immediately.
    from _measure import keepwarm_safety
    import time as _time
    armed_at = _time.time() - 1.0
    _run("hooks/stop_runner.py", [],
         {"session_id": bhf.SID, "hook_event_name": "SessionEnd", "cwd": str(proj), "transcript_path": str(log)},
         home, proj, snap, "claude")
    assert keepwarm_safety.session_ended(snap, bhf.SID, armed_at) is True


def test_stop_failure_fails_closed_and_warns_on_broken_redaction_config(tmp_path):
    home, proj, snap, log = _setup(tmp_path, "claude")
    bad_pat = home / ".claude" / "token-optimizer" / "redact-patterns.json"
    bad_pat.write_text("{not valid json", encoding="utf-8")

    r = _run(
        "skills/token-optimizer/scripts/measure.py",
        ["compact-capture", "--trigger", "stop-failure", "--quiet"],
        {"session_id": bhf.SID, "hook_event_name": "StopFailure", "cwd": str(proj), "transcript_path": str(log)},
        home, proj, snap, "claude",
    )
    # Must NOT persist unredacted checkpoint!
    cps = list((home / ".claude/token-optimizer/checkpoints").glob(f"{bhf.SID}-*.md"))
    assert not cps, "broken redaction config must fail closed without writing checkpoint"
    # Must emit systemMessage warning on StopFailure!
    out = json.loads(r.stdout.decode("utf-8"))
    assert "redaction" in out.get("systemMessage", "").lower()


def test_transcript_confinement_rejects_escape_and_symlink(tmp_path):
    home, proj, snap, log = _setup(tmp_path, "claude")
    outside = tmp_path / "outside.jsonl"
    outside.write_bytes(log.read_bytes())
    symlink = log.parent / "link.jsonl"
    symlink.symlink_to(outside)

    old_cfg = os.environ.get("CLAUDE_CONFIG_DIR")
    os.environ["CLAUDE_CONFIG_DIR"] = str(home / ".claude")
    try:
        assert hook_checkpoint_fast._confined_transcript(str(outside), "claude") is None
        assert hook_checkpoint_fast._confined_transcript(str(symlink), "claude") is None
        assert hook_checkpoint_fast._confined_transcript(str(log), "claude") is not None
    finally:
        if old_cfg is None:
            os.environ.pop("CLAUDE_CONFIG_DIR", None)
        else:
            os.environ["CLAUDE_CONFIG_DIR"] = old_cfg


def test_an_ordered_save_does_not_wait_for_the_disk(tmp_path, monkeypatch):
    """Six syncs per Stop protected only the order of saves running at the same
    time. The order itself must still hold: a save that was overtaken is dropped."""
    import types

    def capture(name):
        def compact_capture(**_kwargs):
            path = tmp_path / f"{name}.md"
            path.write_text("## Active Task\n- x\n", encoding="utf-8")
            path.with_suffix(".json").write_text("{}", encoding="utf-8")
            return str(path)
        return types.SimpleNamespace(SNAPSHOT_DIR=tmp_path / "snap", compact_capture=compact_capture)

    synced = []
    monkeypatch.setattr(os, "fsync", synced.append)
    save = hook_checkpoint_fast.run_ordered_compact_capture
    assert save(capture("first"), ["--ordering-generation"], session_id="sess-order", trigger="stop")
    late = hook_checkpoint_fast.hook_state_markers.claim_capture_generation(tmp_path / "snap", "sess-order")
    assert save(capture("second"), ["--ordering-generation"], session_id="sess-order", trigger="stop")
    assert save(capture("late"), ["--generation", str(late)], session_id="sess-order", trigger="auto") is None
    assert not synced
    assert (tmp_path / "second.md").exists() and not (tmp_path / "late.md").exists()
    assert json.loads((tmp_path / "second.json").read_text(encoding="utf-8"))["ordering_generation"] == late + 1
