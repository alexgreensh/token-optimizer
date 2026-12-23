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


@pytest.fixture(autouse=True)
def _no_leftover_quality_cache():
    """The quality cache and its once-per-session marker live in the shared test home,
    not tmp_path: clear them both ways."""
    import measure  # noqa: PLC0415

    def clear():
        for path in (measure._quality_cache_path_for(f"/x/{SID}.jsonl"),
                     measure._once_per_session_marker("quality-cache-force", SID)):
            if path is not None:
                Path(path).unlink(missing_ok=True)
    clear()
    yield
    clear()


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

    ~1,300 lines at 20 ms each take 26 s or more, past the host's 20 s kill and
    twice what the bound allows, so no machine finishes the scan. (At 8 ms, one
    with exact sleeps did, in ~10.5 s, and rightly left the marker.)
    """
    transcript = _big_transcript(tmp_path / f"{SID}.jsonl")
    runner, counter, fired = _arm(monkeypatch, tmp_path, transcript, delay=0.02, scan_cap=0)
    rc, elapsed, out = _run(runner, capsys)
    assert rc == 0
    assert not fired.is_set(), "the watchdog had to fire: the scan was not bounded"
    assert elapsed < 18.0, f"runner took {elapsed:.1f}s"
    assert elapsed < runner._RUNNER_TOTAL_BUDGET
    assert 0 < counter["lines"] < 1300, "the scan should start and stop early"
    _assert_valid_payload(out)
    # A stopped scan writes no score and leaves no once-per-session marker.
    marker = runner.measure._once_per_session_marker("quality-cache-force", SID)
    assert marker is None or not marker.exists()


def _stale_cache(runner, transcript):
    """An existing, old quality cache: the next scan is a refresh, not a bootstrap."""
    cache = Path(runner.measure._quality_cache_path_for(str(transcript)))
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({"score": 50}))
    old = time.time() - 3600
    os.utime(cache, (old, old))
    return cache


def test_byte_cap_refuses_huge_refresh_window_without_reading(monkeypatch, tmp_path, capsys):
    """Default cap: an 80 MB+ unread refresh window costs one fstat, not the IO."""
    transcript = _big_transcript(tmp_path / f"{SID}.jsonl")
    runner, counter, fired = _arm(monkeypatch, tmp_path, transcript, delay=0.05,
                                  scan_cap=runner_default_cap())
    _stale_cache(runner, transcript)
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
    monkeypatch.setenv("TOKEN_OPTIMIZER_UPS_SCAN_MAX_BYTES", "-1")
    assert runner._scan_max_bytes() == runner_default_cap(), "a negative cap is a typo, not \"no cap\""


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


def test_bootstrap_is_not_byte_capped(monkeypatch, tmp_path, capsys):
    """No cache yet: the byte cap must not refuse the first score (torture HIGH).

    Nothing else creates the first score mid-session, so a refused bootstrap
    left the status line on ContextQ:-- for every session over the cap.
    """
    transcript = _big_transcript(tmp_path / f"{SID}.jsonl")
    runner, counter, fired = _arm(monkeypatch, tmp_path, transcript, delay=0.0,
                                  scan_cap=runner_default_cap())
    cache = Path(runner.measure._quality_cache_path_for(str(transcript)))
    assert not cache.exists()
    rc, elapsed, out = _run(runner, capsys)
    assert rc == 0 and not fired.is_set()
    assert counter["lines"] > 0, "the bootstrap scan was refused by the byte cap"
    assert cache.exists(), "the bootstrap wrote no score"
    _assert_valid_payload(out)


class _Deadline:
    def __init__(self, left):
        self.left = left

    def remaining(self):
        return self.left


def test_scan_bound_uses_time_left_not_the_fair_share(monkeypatch, tmp_path):
    """A scan main finished in ~6 s must not be stopped at a ~3.5 s fair share."""
    runner = _load_runner(monkeypatch, tmp_path)
    seen = {}

    def spy(**kwargs):
        seen["limit"] = transcript_scan_bound._LOCAL.limit
        return 1.0

    monkeypatch.setattr(runner.measure, "quality_cache", spy)
    monkeypatch.setattr(runner, "_RUNNER_DEADLINE", _Deadline(12.0))
    monkeypatch.setattr(runner, "_SCAN_STOPPED", False)
    assert runner._bounded_quality_cache("t", 3.0, session_jsonl=str(tmp_path / "x.jsonl")) == 1.0
    end, _cap = seen["limit"]
    left = end - time.monotonic()
    assert 12.0 - runner._SCAN_RESERVE_S - 0.5 < left <= 12.0 - runner._SCAN_RESERVE_S


def test_a_deadline_stop_skips_later_scans_this_prompt(monkeypatch, tmp_path):
    runner = _load_runner(monkeypatch, tmp_path)
    calls = []

    def stop(**kwargs):
        calls.append(1)
        raise transcript_scan_bound.ScanBudgetExceeded("deadline", 10)

    monkeypatch.setattr(runner.measure, "quality_cache", stop)
    monkeypatch.setattr(runner, "_RUNNER_DEADLINE", _Deadline(12.0))
    monkeypatch.setattr(runner, "_SCAN_STOPPED", False)
    kw = {"session_jsonl": str(tmp_path / "x.jsonl")}
    assert runner._bounded_quality_cache("warn", 3.0, **kw) is None
    assert runner._bounded_quality_cache("bootstrap", 3.0, **kw) is None
    assert calls == [1], "the second scan should not start after a deadline stop"


def test_oversized_line_drain_honours_the_bound():
    data = b"y" * 10_000 + b"\n" + b"z\n"
    with transcript_scan_bound.bounded(max_bytes=100):
        with pytest.raises(transcript_scan_bound.ScanBudgetExceeded) as exc:
            list(quality_checkpoint.lines(io.BytesIO(data), 1024))
    assert exc.value.bytes_read < 2048, "the drain loop read the whole oversized line first"


def _telemetry_lines(path: Path, n: int):
    with open(path, "w") as fh:
        for i in range(n):
            fh.write(json.dumps({"type": "assistant", "timestamp": "2026-12-17T10:00:00Z",
                                 "message": {"usage": {"input_tokens": 1, "cache_read_input_tokens": 2}}}) + "\n")


def test_status_telemetry_stops_at_the_bound_and_resumes(tmp_path):
    """The second full-file read in quality_cache honours the bound and keeps progress."""
    path = tmp_path / "t.jsonl"
    _telemetry_lines(path, 200)
    full = quality_checkpoint.status_telemetry(path)
    with transcript_scan_bound.bounded(max_bytes=1000):
        part = quality_checkpoint.status_telemetry(path)
    assert 0 < part["offset"] < full["offset"]
    assert part["total_input"] < full["total_input"]
    rest = quality_checkpoint.status_telemetry(path, part)
    assert rest["offset"] == full["offset"]
    assert (rest["total_input"], rest["cache_read"]) == (full["total_input"], full["cache_read"])


def test_status_telemetry_oversized_line_drain_honours_the_bound(tmp_path):
    """A >16 MB line is drained in 64 KB reads; a stop mid-drain resumes at
    that line, not past it, and does not read the whole line first."""
    path = tmp_path / "big.jsonl"
    with open(path, "wb") as fh:
        fh.write(b'{"pad":"' + b"x" * (20 * 1024 * 1024) + b'"}\n')
    _telemetry_lines(tmp_path / "tail.jsonl", 5)
    with open(path, "ab") as fh:
        fh.write((tmp_path / "tail.jsonl").read_bytes())
    full = quality_checkpoint.status_telemetry(path)
    with transcript_scan_bound.bounded(max_bytes=17 * 1024 * 1024):
        part = quality_checkpoint.status_telemetry(path)
    assert part["offset"] == 0, "the drain read past the bound"
    rest = quality_checkpoint.status_telemetry(path, part)
    assert (rest["offset"], rest["total_input"]) == (full["offset"], full["total_input"])
