#!/usr/bin/env python3
"""Regression tests for issue #377: first-turn quality score bootstrap on Stop.

On a fresh session, UserPromptSubmit fires before the host has written the
session transcript JSONL, so there is nothing to score yet. PostToolUse never
bootstraps a missing cache (latency invariant). Stop must therefore run one
forced quality-cache bootstrap when the cache is missing and the transcript
now exists, and do nothing new (one stat, no transcript parse) when the cache
is already present.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from helpers.measure_split import exec_source_module as _split_exec_module

REPO = Path(__file__).resolve().parent.parent
STOP_RUNNER = REPO / "hooks" / "stop_runner.py"
RUN_PY = REPO / "hooks" / "run.py"


def _load_stop_runner(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(REPO))
    claude_dir = tmp_path / "claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_dir))
    spec = importlib.util.spec_from_file_location("stop_runner_q377", STOP_RUNNER)
    mod = importlib.util.module_from_spec(spec)
    _split_exec_module(mod)
    return mod


class _FakeDeadline:
    def __init__(self, seconds, message=None):
        self.seconds = float(seconds)
        self.end = time.monotonic() + self.seconds
        self.cancelled = False

    def start(self):
        return self

    def remaining(self):
        return max(0.0, self.end - time.monotonic())

    def cancel(self):
        self.cancelled = True


def _run_hook(script_rel: str, payload: dict, env: dict, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(RUN_PY), script_rel],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        env=env,
        cwd=str(cwd),
        timeout=30,
        check=False,
    )


def test_first_turn_stop_bootstraps_quality_cache_when_ups_saw_no_transcript(tmp_path):
    """End-to-end: transcript absent at UserPromptSubmit (no cache), written
    before Stop, then Stop runner creates quality-cache-<session>.json."""
    home = tmp_path / "home"
    claude_dir = home / ".claude"
    proj_dir = claude_dir / "projects" / "-w"
    codex_dir = home / ".codex"
    data_dir = home / "data"
    work_dir = home / "w"
    for d in (proj_dir, codex_dir, data_dir, work_dir):
        d.mkdir(parents=True, exist_ok=True)

    sid = "11111111-2222-3333-4444-000000000377"
    transcript = proj_dir / f"{sid}.jsonl"

    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "TMPDIR": str(tmp_path),
        "CLAUDE_CONFIG_DIR": str(claude_dir),
        "CODEX_HOME": str(codex_dir),
        "CLAUDE_PLUGIN_ROOT": str(REPO),
        "CLAUDE_PLUGIN_DATA": str(data_dir),
        "TOKEN_OPTIMIZER_PLUGIN_DATA": str(data_dir),
    }

    # 1. UserPromptSubmit before transcript exists -> no quality cache written.
    ups_payload = {
        "session_id": sid,
        "transcript_path": str(transcript),
        "cwd": str(work_dir),
        "hook_event_name": "UserPromptSubmit",
        "prompt": "hi",
    }
    ups_res = _run_hook("hooks/userpromptsubmit_runner.py", ups_payload, env, work_dir)
    assert ups_res.returncode == 0, ups_res.stderr
    assert list(home.rglob(f"quality-cache-{sid}.json")) == []

    # 2. Host writes the first turn to the transcript, then fires Stop.
    transcript.write_text(
        json.dumps(
            {
                "type": "user",
                "sessionId": sid,
                "cwd": str(work_dir),
                "timestamp": "2026-12-02T11:00:00Z",
                "message": {"role": "user", "content": "hi"},
            }
        )
        + "\n"
        + json.dumps(
            {
                "type": "assistant",
                "sessionId": sid,
                "cwd": str(work_dir),
                "timestamp": "2026-12-02T11:00:02Z",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "hello"}]},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    stop_payload = {
        "session_id": sid,
        "transcript_path": str(transcript),
        "cwd": str(work_dir),
        "hook_event_name": "Stop",
    }
    stop_res = _run_hook("hooks/stop_runner.py", stop_payload, env, work_dir)
    assert stop_res.returncode == 0, stop_res.stderr

    caches = list(home.rglob(f"quality-cache-{sid}.json"))
    assert len(caches) == 1, f"expected quality-cache-{sid}.json after Stop, found {caches}"
    cached = json.loads(caches[0].read_text(encoding="utf-8"))
    assert isinstance(cached.get("score"), (int, float))


def test_stop_with_existing_cache_never_parses_transcript(monkeypatch, tmp_path):
    """When quality-cache-<session>.json already exists, Stop must do nothing
    new (one stat, no transcript parse)."""
    runner = _load_stop_runner(monkeypatch, tmp_path)
    monkeypatch.setattr(runner.measure, "HookDeadline", _FakeDeadline)
    monkeypatch.setattr(runner, "_RUNNER_DEADLINE", None, raising=False)
    monkeypatch.setattr(runner, "_SUBCOMMANDS_PENDING", 0, raising=False)

    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    monkeypatch.setattr(runner.measure, "QUALITY_CACHE_DIR", cache_dir)

    sid = "sess-already-cached"
    transcript = tmp_path / f"{sid}.jsonl"
    transcript.write_text('{"type":"user"}\n', encoding="utf-8")

    cache_path = runner.measure._quality_cache_path_for(transcript)
    assert runner.measure._write_quality_cache(cache_path, {"score": 95})

    monkeypatch.setattr(runner.measure, "compact_capture", lambda **_kw: None)
    monkeypatch.setattr(runner.measure, "_dispatch_session_end_flush", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        runner.measure,
        "_parse_jsonl_for_quality",
        lambda _path: pytest.fail("Stop parsed transcript when quality cache already existed"),
    )
    monkeypatch.setattr(
        runner.measure,
        "quality_cache",
        lambda **_kw: pytest.fail("Stop called quality_cache when cache already existed"),
    )
    monkeypatch.setattr(
        runner,
        "_read_hook_input",
        lambda: {
            "session_id": sid,
            "transcript_path": str(transcript),
            "hook_event_name": "Stop",
        },
    )

    assert runner.main() == 0


def test_stop_bootstrap_runs_at_most_once_per_session(monkeypatch, tmp_path):
    """The quality-cache-force once-per-session marker prevents a second forced
    compute for the same session even if the cache file is later absent."""
    runner = _load_stop_runner(monkeypatch, tmp_path)
    monkeypatch.setattr(runner.measure, "HookDeadline", _FakeDeadline)
    monkeypatch.setattr(runner, "_RUNNER_DEADLINE", None, raising=False)
    monkeypatch.setattr(runner, "_SUBCOMMANDS_PENDING", 0, raising=False)

    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    monkeypatch.setattr(runner.measure, "QUALITY_CACHE_DIR", cache_dir)
    monkeypatch.setattr(runner.measure, "SNAPSHOT_DIR", tmp_path / "snap")
    (tmp_path / "snap").mkdir()

    sid = "sess-once-only"
    transcript = tmp_path / f"{sid}.jsonl"
    transcript.write_text('{"type":"user"}\n', encoding="utf-8")

    calls = []

    def _fake_quality_cache(**kw):
        calls.append(kw)
        return 88

    monkeypatch.setattr(runner.measure, "compact_capture", lambda **_kw: None)
    monkeypatch.setattr(runner.measure, "_dispatch_session_end_flush", lambda *_a, **_kw: None)
    monkeypatch.setattr(runner.measure, "quality_cache", _fake_quality_cache)
    monkeypatch.setattr(
        runner,
        "_read_hook_input",
        lambda: {
            "session_id": sid,
            "transcript_path": str(transcript),
            "hook_event_name": "Stop",
        },
    )

    assert runner.main() == 0
    assert len(calls) == 1
    assert calls[0]["force"] is True
    assert calls[0]["quiet"] is True
    assert calls[0]["warn"] is False

    # Second Stop with cache still absent (fake didn't write it): marker blocks re-run.
    assert runner.main() == 0
    assert len(calls) == 1


def test_stop_bootstrap_respects_exhausted_budget(monkeypatch, tmp_path):
    """When the shared Stop deadline is exhausted, quality-cache bootstrap skips."""
    runner = _load_stop_runner(monkeypatch, tmp_path)

    class _ExpiredDeadline(_FakeDeadline):
        def remaining(self):
            return 0.0

    monkeypatch.setattr(runner.measure, "HookDeadline", _ExpiredDeadline)
    monkeypatch.setattr(runner, "_RUNNER_DEADLINE", None, raising=False)
    monkeypatch.setattr(runner, "_SUBCOMMANDS_PENDING", 0, raising=False)

    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    monkeypatch.setattr(runner.measure, "QUALITY_CACHE_DIR", cache_dir)

    sid = "sess-no-budget"
    transcript = tmp_path / f"{sid}.jsonl"
    transcript.write_text('{"type":"user"}\n', encoding="utf-8")

    monkeypatch.setattr(runner.measure, "compact_capture", lambda **_kw: None)
    monkeypatch.setattr(runner.measure, "_dispatch_session_end_flush", lambda *_a, **_kw: None)
    monkeypatch.setattr(
        runner.measure,
        "quality_cache",
        lambda **_kw: pytest.fail("quality_cache ran after Stop budget expired"),
    )
    monkeypatch.setattr(
        runner,
        "_read_hook_input",
        lambda: {
            "session_id": sid,
            "transcript_path": str(transcript),
            "hook_event_name": "Stop",
        },
    )

    assert runner.main() == 0

