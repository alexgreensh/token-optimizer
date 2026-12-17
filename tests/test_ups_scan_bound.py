#!/usr/bin/env python3
"""#378: the UserPromptSubmit runner returns under budget on a huge transcript.

The shared deadline ends the process from a watchdog thread, but it cannot stop
a quality-score scan that is already running. On an 81 MB transcript under disk
pressure that scan alone took ~8.7 s, leaving almost nothing before the host's
20 s kill. These tests feed the REAL ``measure.quality_cache`` an 80 MB+
synthetic transcript through a slowed file handle and assert the runner returns
a valid hook payload well under 18 s, without the watchdog having to fire.

Run: python3 -m pytest tests/test_ups_scan_bound.py -q
"""
from __future__ import annotations

import io
import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_userpromptsubmit_runner import _load_runner  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "skills/token-optimizer/scripts"))
import transcript_scan_bound  # noqa: E402
from _measure import quality_checkpoint  # noqa: E402

SID = "sess-scan-bound-378"
LINE_PAD = 64 * 1024


def _big_transcript(path: Path, min_bytes: int = 82 * 1024 * 1024) -> Path:
    """Alternating user / assistant turns, ~64 KB a line, no compactions."""
    pad = "lorem ipsum dolor sit amet " * (LINE_PAD // 27)
    user = json.dumps({"type": "user", "sessionId": SID, "timestamp": "2026-12-17T10:00:00Z",
                       "message": {"role": "user", "content": "please refactor the parser " + pad}})
    assistant = json.dumps({"type": "assistant", "sessionId": SID, "timestamp": "2026-12-17T10:00:01Z",
                            "message": {"role": "assistant", "model": "claude-opus-5-5",
                                        "stop_reason": "end_turn",
                                        "usage": {"input_tokens": 10, "cache_read_input_tokens": 90_000,
                                                  "cache_creation_input_tokens": 100, "output_tokens": 50},
                                        "content": [{"type": "text", "text": "done " + pad}]}})
    pair = (user + "\n" + assistant + "\n").encode()
    with open(path, "wb") as fh:
        for _ in range(min_bytes // len(pair) + 1):
            fh.write(pair)
    assert path.stat().st_size >= 80 * 1024 * 1024
    return path


class _SlowHandle:
    """A file handle whose every line read pays ``delay`` seconds (disk pressure)."""

    def __init__(self, raw, delay, counter):
        self._raw, self._delay, self._counter = raw, delay, counter

    def readline(self, *args):
        time.sleep(self._delay)
        self._counter["lines"] += 1
        return self._raw.readline(*args)

    def __getattr__(self, name):
        return getattr(self._raw, name)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._raw.close()


def _slow_open(delay, counter, transcript):
    real_open = open

    def _open(file, mode="r", *args, **kwargs):
        handle = real_open(file, mode, *args, **kwargs)
        if Path(str(file)) == transcript and "b" in mode:
            return _SlowHandle(handle, delay, counter)
        return handle
    return _open


def _arm(monkeypatch, tmp_path, transcript, *, delay, scan_cap):
    """Load the runner with real quality_cache; stub everything else."""
    runner = _load_runner(monkeypatch, tmp_path)
    monkeypatch.delenv("TOKEN_OPTIMIZER_HOOK_STARTED_WALL", raising=False)
    monkeypatch.setenv("TOKEN_OPTIMIZER_UPS_SCAN_MAX_BYTES", str(scan_cap))
    monkeypatch.setattr(runner, "_check_consent", lambda: True)
    monkeypatch.setattr(runner, "_harness_only_context", lambda: True)
    monkeypatch.setattr(runner, "_read_hook_input", lambda: {
        "session_id": SID, "transcript_path": str(transcript), "cwd": str(tmp_path),
        "prompt": "x", "hook_event_name": "UserPromptSubmit"})
    m = runner.measure
    steer = {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "steer-ok"}}
    monkeypatch.setattr(m, "_continuity_prompt_hint", lambda **kw: "")
    monkeypatch.setattr(m, "run_verbosity_steer", lambda **kw: print(json.dumps(steer)))
    monkeypatch.setattr(m, "run_ensure_health", lambda: None)
    monkeypatch.setattr(m, "compact_restore", lambda **kw: None)
    monkeypatch.setattr(m, "_daemon_midsession_pulse", lambda: None)
    monkeypatch.setattr(m, "_is_running_from_plugin_cache", lambda: False)
    monkeypatch.setattr(m, "_ran_once_this_session", lambda tag, sid: False)
    monkeypatch.setattr(m, "is_cowork", lambda: False)
    monkeypatch.setattr(m, "detect_runtime", lambda: "claude")
    monkeypatch.setattr(m, "_cold_session_guard", lambda *a, **k: None, raising=False)
    counter = {"lines": 0}
    archive = m._measure_providers["quality_archive"]
    monkeypatch.setattr(archive, "open", _slow_open(delay, counter, transcript), raising=False)
    # The watchdog's os._exit would end pytest; record it instead. The runner
    # must finish on its own, so a fired watchdog is a failure.
    fired = threading.Event()
    monkeypatch.setattr(os, "_exit", lambda code=0: fired.set())
    return runner, counter, fired


def _run(runner, capsys):
    started = time.monotonic()
    rc = runner.main()
    elapsed = time.monotonic() - started
    out = capsys.readouterr().out.strip()
    return rc, elapsed, out


def _assert_valid_payload(out):
    payload = json.loads(out)  # exactly one JSON document
    assert payload["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    assert "steer-ok" in payload["hookSpecificOutput"]["additionalContext"]


def test_slow_io_80mb_transcript_runner_returns_under_budget(monkeypatch, tmp_path, capsys):
    """Byte cap off, so only the in-scan deadline can stop the scan.

    Unbounded, two full scans at 8 ms a line (~1,300 lines each) take ~21 s,
    past the host's 20 s kill. Bounded, each scan stops at its fair share.
    """
    transcript = _big_transcript(tmp_path / f"{SID}.jsonl")
    runner, counter, fired = _arm(monkeypatch, tmp_path, transcript, delay=0.008, scan_cap=0)
    rc, elapsed, out = _run(runner, capsys)
    assert rc == 0
    assert not fired.is_set(), "the watchdog had to fire: the scan was not bounded"
    assert elapsed < 18.0, f"runner took {elapsed:.1f}s"
    assert elapsed < runner._RUNNER_TOTAL_BUDGET
    assert 0 < counter["lines"] < 2 * 1300, "both scans should start and both should stop early"
    _assert_valid_payload(out)
    # A stopped scan writes no score and leaves no once-per-session marker.
    marker = runner.measure._once_per_session_marker("quality-cache-force", SID)
    assert marker is None or not marker.exists()


def test_byte_cap_refuses_huge_window_without_reading(monkeypatch, tmp_path, capsys):
    """Default cap: an 80 MB+ unread window costs one fstat, not the IO."""
    transcript = _big_transcript(tmp_path / f"{SID}.jsonl")
    runner, counter, fired = _arm(monkeypatch, tmp_path, transcript, delay=0.05,
                                  scan_cap=runner_default_cap())
    rc, elapsed, out = _run(runner, capsys)
    assert rc == 0 and not fired.is_set()
    assert counter["lines"] == 0
    assert elapsed < 5.0, f"runner took {elapsed:.1f}s"
    _assert_valid_payload(out)


def runner_default_cap():
    return 48 * 1024 * 1024


def test_runner_budget_leaves_margin_for_one_overrunning_phase(monkeypatch, tmp_path):
    runner = _load_runner(monkeypatch, tmp_path)
    assert runner._SCAN_MAX_BYTES_DEFAULT == runner_default_cap()
    # Watchdog exit path: up to 1 s of timeout callbacks plus teardown, all
    # after the budget, must still land well before the 20 s host kill.
    assert runner._RUNNER_TOTAL_BUDGET + 1.0 + runner._SCAN_RESERVE_S <= 18.0
    monkeypatch.setenv("TOKEN_OPTIMIZER_UPS_SCAN_MAX_BYTES", "junk")
    assert runner._scan_max_bytes() == runner_default_cap()
    monkeypatch.setenv("TOKEN_OPTIMIZER_UPS_SCAN_MAX_BYTES", "0")
    assert runner._scan_max_bytes() == 0


def _lines_of(data: bytes):
    return list(quality_checkpoint.lines(io.BytesIO(data), 1024))


def test_lines_unarmed_reads_everything():
    data = b"a\nb\nc\n"
    assert [ln for _, ln in _lines_of(data)] == ["a\n", "b\n", "c\n"]
    assert not transcript_scan_bound.armed()


def test_lines_stop_at_deadline():
    data = b"x" * 10 + b"\n"
    with transcript_scan_bound.bounded(seconds=0.0):
        with pytest.raises(transcript_scan_bound.ScanBudgetExceeded) as exc:
            _lines_of(data * 5)
    assert exc.value.reason == "deadline"
    assert not transcript_scan_bound.armed(), "the bound must disarm on exit"


def test_lines_stop_at_byte_cap_mid_scan():
    # BytesIO has no fileno, so the up-front check passes and the per-line one stops it.
    with transcript_scan_bound.bounded(max_bytes=25):
        with pytest.raises(transcript_scan_bound.ScanBudgetExceeded) as exc:
            _lines_of(b"0123456789\n" * 10)
    assert exc.value.reason == "byte cap" and exc.value.bytes_read > 25


def test_scan_budget_exceeded_is_not_an_oserror():
    """The parser maps OSError to a cached 'unreadable' score; a stop must not."""
    assert not issubclass(transcript_scan_bound.ScanBudgetExceeded, OSError)
