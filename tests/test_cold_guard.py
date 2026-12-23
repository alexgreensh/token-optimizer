"""Prompt-time decisions and the evidence behind cold-session estimates."""
import hashlib
import json
import os
import sqlite3
import subprocess
import threading
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from test_userpromptsubmit_runner import _load_runner


OLD_SESSION = "32fd4317-a139-4d04-8bd2-8ac19a725600"
FRESH_SESSION = "7bd3b738-c8e0-40df-90c9-eac843d76581"
MODEL = "claude-opus-4-6"


def _stamp(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="milliseconds")


def _usage(ts, session_id=OLD_SESSION, context=412_000, write=2000, model=MODEL, ttl="1h"):
    return {
        "type": "assistant", "sessionId": session_id, "uuid": str(uuid4()),
        "timestamp": _stamp(ts), "isSidechain": False,
        "message": {
            "id": f"msg_{uuid4().hex}", "role": "assistant", "model": model,
            "content": [{"type": "text", "text": "Fixture response"}],
            "usage": {
                "input_tokens": 100, "output_tokens": 120,
                "cache_read_input_tokens": context - write - 100,
                "cache_creation_input_tokens": write,
                "cache_creation": {f"ephemeral_{ttl}_input_tokens": write},
            },
        },
    }


def _append(path, *records):
    with path.open("a", encoding="utf-8") as stream:
        for row in records:
            stream.write(json.dumps(row) + "\n")


def _user(ts, text="Start the fixture", **metadata):
    return {
        "type": "user", "timestamp": _stamp(ts),
        "message": {"role": "user", "content": text},
        **metadata,
    }


@pytest.fixture
def guard(monkeypatch, tmp_path):
    runner = _load_runner(monkeypatch, tmp_path)
    from _measure import cold_guard, keepwarm_safety

    facade = runner.measure
    claude = tmp_path / "claude"
    snapshot = tmp_path / "state"
    snapshot.mkdir()
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(snapshot))
    monkeypatch.setenv("TOKEN_OPTIMIZER_RUNTIME", "claude")
    # The real one is cached, so a codex test run has already answered by now.
    monkeypatch.setattr(facade, "detect_runtime", lambda: "claude")
    # The checkpoint worker is a process of its own and inherits this environment.
    claude.mkdir(exist_ok=True)
    for name, value in (("CLAUDE_CONFIG_DIR", claude), ("HOME", tmp_path), ("USERPROFILE", tmp_path)):
        monkeypatch.setenv(name, str(value))
    for attr, value in {
        "CLAUDE_DIR": claude, "SNAPSHOT_DIR": snapshot, "CONFIG_DIR": snapshot,
        "CONFIG_PATH": snapshot / "config.json", "TRENDS_DB": snapshot / "trends.db",
        "_CONFIG_LOCK_PATH": snapshot / "config.lock",
        "CHECKPOINT_DIR": snapshot / "checkpoints",
    }.items():
        monkeypatch.setattr(facade, attr, value)
    for name in ("TOKEN_OPTIMIZER_COLD_GUARD", "TOKEN_OPTIMIZER_KEEPWARM_PING"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(facade, "_load_pricing_tier", lambda: "anthropic")
    monkeypatch.setattr(keepwarm_safety, "session_owner", lambda *a: {"pid": 42, "start": "fixture"})
    project = claude / "projects" / "-work-example"
    project.mkdir(parents=True)
    transcript = project / f"{OLD_SESSION}.jsonl"
    hook_input = {
        "hook_event_name": "UserPromptSubmit", "session_id": OLD_SESSION,
        "transcript_path": str(transcript), "cwd": str(tmp_path),
        "prompt": "Resume the work verbatim",
    }
    now = time.time()
    _append(transcript, _user(now - 8042), _usage(now - 8041))
    marker = snapshot / "cold-guard" / (hashlib.sha256(OLD_SESSION.encode()).hexdigest() + ".json")
    monkeypatch.setattr(runner, "_read_hook_input", lambda: hook_input)
    monkeypatch.setattr(runner, "_check_consent", lambda: True)
    monkeypatch.setattr(runner, "_harness_only_context", lambda: True)
    calls = []
    for sub in ("prompt_continuity", "verbosity_steer", "quality_cache_warn",
                "ensure_health", "quality_cache_force", "compact_restore"):
        monkeypatch.setattr(runner, f"_sub_{sub}", lambda _, s=sub: calls.append(s))
    return runner, facade, cold_guard, hook_input, transcript, marker, calls


@pytest.mark.parametrize("case", ["warm", "small", "slash", "subagent", "off", "empty", "ping"])
def test_ineligible_prompts_pass(guard, case, monkeypatch, capsys):
    runner, _, _, hook_input, transcript, marker, calls = guard
    if case == "warm":
        _append(transcript, _usage(time.time() - 3000, ttl="5m"))
    elif case == "small":
        _append(transcript, _usage(time.time() - 5000, context=250_000))
    elif case == "slash":
        hook_input["prompt"] = "  /compact"
    elif case == "subagent":
        hook_input["agent_id"] = "agent-fixture"
    elif case == "off":
        monkeypatch.setenv("TOKEN_OPTIMIZER_COLD_GUARD", "off")
    elif case == "empty":
        hook_input["prompt"] = " "
    elif case == "ping":
        monkeypatch.setenv("TOKEN_OPTIMIZER_KEEPWARM_PING", "")
    assert runner.main() == 0
    assert capsys.readouterr().out == ""
    assert not marker.exists()
    assert len(calls) == 6


@pytest.mark.parametrize("case", ["off", "warm", "small", "repeated"])
def test_windows_skips_worker_for_ineligible_prompts(guard, case, monkeypatch):
    _, facade, cold_guard, hook_input, transcript, _, _ = guard
    now = time.time()
    if case == "off":
        monkeypatch.setenv("TOKEN_OPTIMIZER_COLD_GUARD", "off")
    elif case == "warm":
        _append(transcript, _usage(now - 3000))
    elif case == "small":
        _append(transcript, _usage(now - 5000, context=250_000))
    else:
        assert cold_guard.evaluate(facade, hook_input, now)["kind"] == "warn"

    calls = []
    def unexpected_worker(*args, **kwargs):
        calls.append(kwargs)
        return subprocess.CompletedProcess([], 0, '{"kind":"pass"}')

    monkeypatch.delattr(cold_guard.signal, "setitimer", raising=False)
    monkeypatch.setattr(subprocess, "run", unexpected_worker)
    assert cold_guard.bounded_evaluate(facade, hook_input, now, 2.0) == {"kind": "pass"}
    assert calls == []


def test_windows_checkpoint_is_saved_in_the_install_checkpoint_directory(guard, monkeypatch):
    _, facade, cold_guard, hook_input, _, marker, _ = guard
    monkeypatch.setenv("TOKEN_OPTIMIZER_COLD_GUARD", "ask")
    monkeypatch.delattr(cold_guard.signal, "setitimer", raising=False)

    # This is about where the worker saves; a busy machine needs more than the hook's 2.0s to start it.
    result = cold_guard.bounded_evaluate(facade, hook_input, time.time(), 20.0)

    assert result["kind"] == "block"
    assert json.loads(marker.read_text())["kind"] == "block"
    checkpoints = list(facade.CHECKPOINT_DIR.glob("*.md"))
    assert len(checkpoints) == 1
    assert facade._checkpoint_has_restorable_body(checkpoints[0])


def test_the_worker_process_sees_only_the_fixture_home(guard, monkeypatch, tmp_path):
    _, facade, cold_guard, _, transcript, _, _ = guard
    seen = tmp_path / "seen.json"
    monkeypatch.setattr(cold_guard, "_WIN_WORKER", (
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "json.load(sys.stdin)\n"
        f"Path({str(seen)!r}).write_text(json.dumps([str(Path.home()), os.environ['HOME'], os.environ['CLAUDE_CONFIG_DIR']]))\n"
        "print('true')\n"))
    assert cold_guard._checkpoint_in_worker(facade, transcript, OLD_SESSION, 10.0) is True
    assert json.loads(seen.read_text()) == [str(tmp_path), str(tmp_path), str(tmp_path / "claude")]


def test_windows_worker_ignores_planted_modules_and_keeps_utf8(guard, monkeypatch, tmp_path):
    """-I ignores PYTHONPATH (a planted json.py) and the PYTHONUTF8 that hooks/run.py
    sets, so UTF-8 mode has to be asked for on the command line."""
    _, facade, cold_guard, _, transcript, _, _ = guard
    planted = tmp_path / "planted"
    planted.mkdir()
    ran = tmp_path / "planted-ran"
    (planted / "json.py").write_text(f"open({str(ran)!r}, 'w').close()\n", encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", str(planted))
    monkeypatch.setenv("PYTHONUTF8", "0")
    assert cold_guard._checkpoint_in_worker(facade, transcript, OLD_SESSION, 10) is True
    assert not ran.exists()
    monkeypatch.setattr(cold_guard, "_WIN_WORKER", (
        "import json, sys\n"
        "json.load(sys.stdin)\n"
        "print(json.dumps(sys.flags.isolated == 1 and sys.flags.utf8_mode == 1))\n"))
    assert cold_guard._checkpoint_in_worker(facade, transcript, OLD_SESSION, 10) is True


def test_windows_guard_rejects_a_late_decision(guard, monkeypatch, capsys):
    runner, _, cold_guard, _, _, marker, calls = guard
    times = iter((10.0, 13.0))
    monkeypatch.setattr(cold_guard, "time", SimpleNamespace(monotonic=lambda: next(times)))
    monkeypatch.delattr(cold_guard.signal, "setitimer", raising=False)

    assert runner.main() == 0
    assert capsys.readouterr().out == ""
    assert not marker.exists()
    assert len(calls) == 6


def test_warn_once_with_bookkeeping(guard, capsys):
    runner, facade, _, hook_input, _, marker, calls = guard
    assert runner.main() == 0
    out = json.loads(capsys.readouterr().out)
    assert list(out) == ["systemMessage"]
    assert "\n" not in out["systemMessage"]
    assert "idle 2h 14m" in out["systemMessage"]
    assert "412K tokens at write price, about $4.12 at API rates" in out["systemMessage"]
    saved = json.loads(marker.read_text())
    assert saved["kind"] == "warn"
    assert saved["model"] == MODEL and saved["context"] == 412_000
    if os.name == "posix":
        assert marker.stat().st_mode & 0o777 == 0o600
    assert hook_input["prompt"] not in marker.read_text()
    assert runner.main() == 0
    assert capsys.readouterr().out == ""
    assert len(calls) == 12
    with facade._open_trends_db_readonly() as conn:
        assert conn.execute(
            "SELECT tier, detail FROM compression_events WHERE feature='cold_guard'"
        ).fetchall() == [("estimated", "warn")]


def test_block_is_published_after_marker_and_skips_other_hooks(guard, monkeypatch, capsys):
    runner, facade, _, _, _, marker, calls = guard
    monkeypatch.setenv("TOKEN_OPTIMIZER_COLD_GUARD", "ask")
    import sys

    class VerifyBeforeWrite:
        def write(self, value):
            if value.strip():
                assert json.loads(marker.read_text())["kind"] == "block"
            return original.write(value)

        def flush(self):
            original.flush()

    original = sys.stdout
    with monkeypatch.context() as scoped:
        scoped.setattr(sys, "stdout", VerifyBeforeWrite())
        assert runner.main() == 0
    result = json.loads(capsys.readouterr().out)
    assert set(result) == {"decision", "reason"}
    assert result["decision"] == "block"
    assert "A checkpoint is saved." in result["reason"]
    assert "send the same message again. It goes through." in result["reason"]
    assert list(facade.CHECKPOINT_DIR.glob("*.md"))
    assert not calls
    assert runner._RUNNER_DEADLINE is None
    for name in ("ensure-health", "quality-cache-force", "compact-restore-new-session"):
        once = facade._once_per_session_marker(name, OLD_SESSION)
        assert once is not None and not once.exists()
    assert runner.main() == 0
    assert capsys.readouterr().out == ""
    assert len(calls) == 6


def test_read_only_marker_directory_passes(guard, monkeypatch, capsys):
    runner, _, cold_guard, _, _, marker, calls = guard
    monkeypatch.setenv("TOKEN_OPTIMIZER_COLD_GUARD", "ask")
    marker.parent.mkdir(mode=0o500 if os.name == "posix" else 0o700)
    if os.name == "nt":
        # chmod cannot deny writes to a Windows directory. Inject the error
        # mkstemp would receive from an ACL denying creation in this directory.
        real_mkstemp = cold_guard.tempfile.mkstemp

        def deny_marker(*args, **kwargs):
            if kwargs.get("dir") == marker.parent:
                raise PermissionError(13, "Access is denied", str(marker.parent))
            return real_mkstemp(*args, **kwargs)

        monkeypatch.setattr(cold_guard.tempfile, "mkstemp", deny_marker)
    try:
        assert runner.main() == 0
        assert capsys.readouterr().out == ""
        assert not marker.exists()
        assert len(calls) == 6
    finally:
        if os.name == "posix":
            marker.parent.chmod(0o700)


def test_new_gap_warns_during_cooldown_then_may_block(guard, monkeypatch):
    _, facade, cold_guard, hook_input, transcript, marker, _ = guard
    monkeypatch.setenv("TOKEN_OPTIMIZER_COLD_GUARD", "ask")
    now = time.time()
    assert cold_guard.evaluate(facade, hook_input, now)["kind"] == "block"
    _append(transcript, _usage(now - 4000))
    assert cold_guard.evaluate(facade, hook_input, now + 1800)["kind"] == "warn"
    _append(transcript, _usage(now - 3800))
    assert cold_guard.evaluate(facade, hook_input, now + 3660)["kind"] == "block"
    assert json.loads(marker.read_text())["kind"] == "block"


@pytest.mark.parametrize("case", ["image", "pasted", "attachment", "no_owner", "checkpoint_failed"])
def test_ask_falls_back_to_warn(guard, case, monkeypatch, capsys):
    from _measure import keepwarm_safety

    runner, facade, _, hook_input, _, marker, calls = guard
    monkeypatch.setenv("TOKEN_OPTIMIZER_COLD_GUARD", "ask")
    if case == "image":
        hook_input["prompt"] += " [Image #1]"
    elif case == "pasted":
        hook_input["prompt"] += " [Pasted text #2]"
    elif case == "attachment":
        hook_input["attachments"] = [{"type": "image"}]
    elif case == "no_owner":
        monkeypatch.setattr(keepwarm_safety, "session_owner", lambda *a: None)
    else:
        # Both the in-process capture and the Windows child see this failure.
        facade.CHECKPOINT_DIR.touch()
    assert runner.main() == 0
    assert list(json.loads(capsys.readouterr().out)) == ["systemMessage"]
    assert json.loads(marker.read_text())["kind"] == "warn"
    assert len(calls) == 6


def test_checkpoint_timeout_warns_and_preserves_other_hooks(guard, monkeypatch, capsys):
    runner, facade, cold_guard, _, _, marker, calls = guard
    if not hasattr(cold_guard.signal, "setitimer"):
        pytest.skip("Requires an in-process interval timer")
    monkeypatch.setenv("TOKEN_OPTIMIZER_COLD_GUARD", "ask")
    monkeypatch.setattr(facade, "compact_capture", lambda **kw: time.sleep(3))
    monkeypatch.setattr(facade, "_log_compression_event", lambda *a, **kw: time.sleep(3))
    assert runner.main() == 0
    out = json.loads(capsys.readouterr().out or "{}")
    assert list(out) == ["systemMessage"]
    assert "cache went cold" in out["systemMessage"]
    assert json.loads(marker.read_text())["kind"] == "warn"
    assert len(calls) == 6
    assert runner.main() == 0
    assert capsys.readouterr().out == ""


def test_windows_checkpoint_timeout_warns(guard, monkeypatch):
    _, facade, cold_guard, hook_input, _, marker, _ = guard
    monkeypatch.setenv("TOKEN_OPTIMIZER_COLD_GUARD", "ask")
    monkeypatch.delattr(cold_guard.signal, "setitimer", raising=False)
    worker_calls = []

    class TimesOut(subprocess.Popen):
        def communicate(self, input=None, timeout=None):
            assert 0 < timeout < 2.0
            assert hook_input["prompt"] not in input
            assert all(hook_input["prompt"] not in str(arg) for arg in self.args)
            worker_calls.append(input)
            raise subprocess.TimeoutExpired(self.args, timeout)

    monkeypatch.setattr(subprocess, "Popen", TimesOut)
    result = cold_guard.bounded_evaluate(facade, hook_input, time.time(), 2.0)
    assert len(worker_calls) == 1
    assert result["kind"] == "warn"
    assert json.loads(marker.read_text())["kind"] == "warn"


def test_windows_slow_checkpoint_is_killed_and_other_hooks_continue(guard, monkeypatch, capsys):
    runner, _, cold_guard, _, _, marker, calls = guard
    monkeypatch.setenv("TOKEN_OPTIMIZER_COLD_GUARD", "ask")
    monkeypatch.delattr(cold_guard.signal, "setitimer", raising=False)
    monkeypatch.setattr(cold_guard, "_WIN_WORKER", "import time; time.sleep(30)")

    started = time.monotonic()
    assert runner.main() == 0
    assert time.monotonic() - started < 10  # killed, not waited out; a busy runner starts processes slowly
    assert list(json.loads(capsys.readouterr().out)) == ["systemMessage"]
    assert json.loads(marker.read_text())["kind"] == "warn"
    assert len(calls) == 6


def test_windows_slow_process_start_is_inside_the_deadline(guard, monkeypatch, capsys):
    """subprocess starts its own timeout only after the process exists, so a stalled
    start (a busy Windows machine) used to hold the prompt for as long as it took."""
    runner, _, cold_guard, _, _, marker, calls = guard
    monkeypatch.setenv("TOKEN_OPTIMIZER_COLD_GUARD", "ask")
    monkeypatch.delattr(cold_guard.signal, "setitimer", raising=False)
    real, go_on = subprocess.Popen, threading.Event()

    class SlowStart(real):
        def __init__(self, *args, **kwargs):
            go_on.wait(20)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", SlowStart)
    started = time.monotonic()
    try:
        assert runner.main() == 0
        # Not waited out: the guard's budget is 2.0s, a busy runner adds its own delay.
        assert time.monotonic() - started < 10
    finally:
        go_on.set()
    assert list(json.loads(capsys.readouterr().out)) == ["systemMessage"]
    assert json.loads(marker.read_text())["kind"] == "warn"
    assert len(calls) == 6


@pytest.mark.parametrize("start_delay", [1.0, 0])
def test_windows_no_write_lands_after_a_timed_out_checkpoint(guard, monkeypatch, tmp_path, start_delay):
    """The worker is its own process: giving up on it must also stop it."""
    _, facade, cold_guard, _, transcript, _, _ = guard
    wrote = tmp_path / "late-write"
    monkeypatch.setattr(cold_guard, "_WIN_WORKER", (
        "import json, sys, time\n"
        "json.load(sys.stdin)\n"
        f"time.sleep({0 if start_delay else 1.5})\n"
        f"open({str(wrote)!r}, 'w').close()\n"
        "print('true')\n"))
    real, started = subprocess.Popen, []

    class SlowStart(real):
        def __init__(self, *args, **kwargs):
            time.sleep(start_delay)
            super().__init__(*args, **kwargs)
            started.append(self)

    monkeypatch.setattr(subprocess, "Popen", SlowStart)
    began = time.monotonic()
    assert cold_guard._checkpoint_in_worker(facade, transcript, OLD_SESSION, 0.5) is False
    assert time.monotonic() - began < 0.9
    time.sleep(3)  # longer than the delayed start plus the write
    assert started and all(child.poll() is not None for child in started)
    assert not wrote.exists()


def _fake_clock(monkeypatch, cold_guard):
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(cold_guard, "time", SimpleNamespace(monotonic=lambda: clock.now, time=time.time))
    return clock


# Guard budget 2.0. Scheduling delay on top of the worker's allowance and its
# 0.10 kill grace; the 0.75 one ends after the budget whatever is reserved.
@pytest.mark.parametrize("delay", [0.0, 0.2, 0.75])
@pytest.mark.parametrize("saved", [False, True])
def test_windows_worker_that_uses_its_whole_allowance_still_warns(guard, monkeypatch, capsys, delay, saved):
    runner, _, cold_guard, _, _, marker, calls = guard
    monkeypatch.setenv("TOKEN_OPTIMIZER_COLD_GUARD", "ask")
    monkeypatch.delattr(cold_guard.signal, "setitimer", raising=False)
    clock = _fake_clock(monkeypatch, cold_guard)

    def whole_allowance(facade, path, session_id, seconds):
        clock.now += seconds + cold_guard._KILL_GRACE + delay
        return saved

    monkeypatch.setattr(cold_guard, "_checkpoint_in_worker", whole_allowance)
    assert runner.main() == 0
    late = clock.now - 100.0 >= 2.0
    assert clock.now - 100.0 < 2.8  # the ceiling of the slow-checkpoint test
    out = json.loads(capsys.readouterr().out or "{}")
    # A late decision never holds the prompt, even when the checkpoint was saved.
    if saved and not late:
        assert set(out) == {"decision", "reason"}
        return
    assert list(out) == ["systemMessage"]
    state = json.loads(marker.read_text())
    assert state["kind"] == "warn"
    assert "prompt_fingerprint" not in state
    assert len(calls) == 6


def test_windows_worker_allowance_leaves_the_whole_warning_budget(guard, monkeypatch):
    _, facade, cold_guard, hook_input, _, _, _ = guard
    monkeypatch.setenv("TOKEN_OPTIMIZER_COLD_GUARD", "ask")
    monkeypatch.delattr(cold_guard.signal, "setitimer", raising=False)
    _fake_clock(monkeypatch, cold_guard)
    given = []
    monkeypatch.setattr(cold_guard, "_checkpoint_in_worker", lambda *args: given.append(args[3]))
    assert cold_guard.bounded_evaluate(facade, hook_input, time.time(), 2.0)["kind"] == "warn"
    # 2.0 budget - 0.25 to warn in - 0.10 to kill the worker = 1.65
    assert given == [pytest.approx(1.65)]


@pytest.mark.parametrize("saved", [False, True])
def test_posix_alarm_after_a_checkpoint_attempt_still_warns(guard, monkeypatch, capsys, saved):
    """A capture the inner alarm could not interrupt in time: the outer alarm is due
    as soon as the inner one is restored."""
    runner, _, cold_guard, _, _, marker, calls = guard
    if not hasattr(cold_guard.signal, "setitimer"):
        pytest.skip("Requires an in-process interval timer")
    monkeypatch.setenv("TOKEN_OPTIMIZER_COLD_GUARD", "ask")
    clock = _fake_clock(monkeypatch, cold_guard)

    def overruns(facade, path, session_id, seconds):
        clock.now += 2.5
        if not saved:
            raise cold_guard.BudgetExceeded(seconds)
        return True

    monkeypatch.setattr(cold_guard, "_checkpoint_saved", overruns)
    assert runner.main() == 0
    assert list(json.loads(capsys.readouterr().out or "{}")) == ["systemMessage"]
    state = json.loads(marker.read_text())
    assert state["kind"] == "warn"
    assert "prompt_fingerprint" not in state
    assert len(calls) == 6


def test_posix_uninterruptible_checkpoint_still_warns(guard, monkeypatch, capsys):
    """The same loss with the real alarms, held back past both deadlines."""
    runner, facade, cold_guard, _, _, marker, calls = guard
    if not hasattr(cold_guard.signal, "setitimer"):
        pytest.skip("Requires an in-process interval timer")
    monkeypatch.setenv("TOKEN_OPTIMIZER_COLD_GUARD", "ask")
    sig = cold_guard.signal

    def blocked(**kwargs):
        sig.pthread_sigmask(sig.SIG_BLOCK, {sig.SIGALRM})
        try:
            time.sleep(2.2)
        finally:
            sig.pthread_sigmask(sig.SIG_UNBLOCK, {sig.SIGALRM})

    monkeypatch.setattr(facade, "compact_capture", blocked)
    assert runner.main() == 0
    assert list(json.loads(capsys.readouterr().out or "{}")) == ["systemMessage"]
    assert json.loads(marker.read_text())["kind"] == "warn"
    assert len(calls) == 6
    assert sig.getitimer(sig.ITIMER_REAL)[0] == 0


@pytest.mark.parametrize("mode", ["warn", "ask"])
def test_a_recorded_decision_reaches_the_host_after_the_deadline(guard, monkeypatch, capsys, mode):
    """Once the marker is written this gap is never told again."""
    runner, facade, cold_guard, _, _, marker, calls = guard
    monkeypatch.setenv("TOKEN_OPTIMIZER_COLD_GUARD", mode)
    monkeypatch.setattr(cold_guard, "_checkpoint_saved", lambda *a: False)
    monkeypatch.setattr(cold_guard, "_checkpoint_in_worker", lambda *a: False)
    clock = _fake_clock(monkeypatch, cold_guard)

    def slow_log(*args, **kwargs):
        clock.now += 5

    monkeypatch.setattr(facade, "_log_compression_event", slow_log)
    assert runner.main() == 0
    assert json.loads(marker.read_text())["kind"] == "warn"
    assert list(json.loads(capsys.readouterr().out or "{}")) == ["systemMessage"]
    assert len(calls) == 6


@pytest.mark.parametrize("case", ["exception", "overrun"])
def test_guard_failure_leaves_other_hooks_running(guard, case, monkeypatch, capsys):
    runner, _, cold_guard, _, _, marker, calls = guard

    def fail(*args):
        if case == "exception":
            raise RuntimeError("fixture")
        time.sleep(3)
        return {"kind": "block", "text": "Must never be printed"}

    if case == "overrun" and not hasattr(cold_guard.signal, "setitimer"):
        # Windows has no signal timer for in-process preflight. Exercise its
        # elapsed-budget check here and the actual child timeout above.
        times = iter((10.0, 13.0))
        monkeypatch.setattr(cold_guard, "time", SimpleNamespace(monotonic=lambda: next(times)))
    else:
        monkeypatch.setattr(cold_guard, "evaluate", fail)
    started = time.monotonic()
    assert runner.main() == 0
    assert time.monotonic() - started < 2.8
    out = capsys.readouterr()
    assert out.out == out.err == ""
    assert not marker.exists()
    assert len(calls) == 6


def test_warn_survives_with_other_subcommand_output(guard, monkeypatch, capsys):
    runner, _, _, _, _, _, _ = guard
    monkeypatch.setattr(runner, "_sub_prompt_continuity", lambda _: print("Continue here"))
    assert runner.main() == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["systemMessage"].startswith("Token Optimizer: cache went cold")
    assert payload["hookSpecificOutput"]["additionalContext"] == "Continue here"


@pytest.mark.parametrize("choice,credited,expected", [
    ("continue", False, 0.0), ("compact", False, 0.0), ("unknown", False, 0.0),
    ("fresh", False, 3.80), ("fresh", True, 0.0),
])
def test_resolve_and_value_only_fresh_outcomes(guard, monkeypatch, choice, credited, expected):
    _, facade, cold_guard, hook_input, transcript, marker, _ = guard
    now = time.time() - 670
    _append(transcript, _usage(now - 3900, context=431_579))
    monkeypatch.setenv("TOKEN_OPTIMIZER_COLD_GUARD", "ask")
    assert cold_guard.evaluate(facade, hook_input, now)["kind"] == "block"
    if choice == "compact":
        _append(transcript, {"type": "system", "subtype": "compact_boundary", "timestamp": _stamp(now + 40)})
    if choice in {"compact", "continue"}:
        _append(transcript, _usage(now + 90))
    elif choice == "fresh":
        fresh = transcript.with_name(f"{FRESH_SESSION}.jsonl")
        _append(fresh, _user(now + 30, [{"type": "text", "text": hook_input["prompt"]}]),
                _usage(now + 38, FRESH_SESSION, context=31_000, write=30_000))
        _append(transcript.with_name(f"{uuid4()}.jsonl"), _user(now + 45, "Parallel task"))
    if credited:
        with facade._init_trends_db() as conn:
            conn.execute("INSERT INTO savings_events (timestamp, event_type, tokens_saved, cost_saved_usd, session_id) "
                         "VALUES (?, 'resume_lean', 1, 1, ?)", (_stamp(now), OLD_SESSION))
    cold_guard.resolve(facade, now + 599)
    assert "choice" not in json.loads(marker.read_text())
    summary = {"period_days": 30}
    cold_guard.on_savings_refresh(facade, summary)
    assert json.loads(marker.read_text())["choice"] == choice
    pool = summary["cold_guard_estimated"]
    assert pool["cost_saved_usd"] == pytest.approx(expected)
    if choice == "fresh" and not credited:
        assert pool["gross_usd"] == pytest.approx(4.10, abs=0.0001)
        assert pool["handover_cost_usd"] == pytest.approx(0.30)


@pytest.mark.parametrize("case", ["parallel", "delegated", "legacy", "late_continuation"])
def test_fresh_requires_held_prompt_and_rechecks_source(guard, case, monkeypatch):
    _, facade, cold_guard, hook_input, transcript, marker, _ = guard
    now = time.time() - 670
    monkeypatch.setenv("TOKEN_OPTIMIZER_COLD_GUARD", "ask")
    assert cold_guard.evaluate(facade, hook_input, now)["kind"] == "block"
    fresh = transcript.with_name(f"{FRESH_SESSION}.jsonl")
    text = "Review a separate change" if case == "parallel" else hook_input["prompt"]
    metadata = {"agentId": "delegated-1"} if case == "delegated" else {}
    _append(fresh, _user(now + 30, text, **metadata),
            _usage(now + 38, FRESH_SESSION, context=31_000, write=30_000))
    if case == "legacy":
        marker.write_text(json.dumps({
            "schema": "legacy-fixture", "kind": "block", "session_id": OLD_SESSION,
            "project_id": hashlib.sha256(transcript.parent.name.encode()).hexdigest(),
            "told_at": now, "gap_key": _stamp(now - 7400), "context": 412_000,
            "model": MODEL, "ttl": "1h", "choice": "fresh", "fresh_session_id": FRESH_SESSION,
            "handover": {"model": MODEL, "context": 31_000, "write_1h": 30_000,
                         "write_5m": 0, "write_unknown": 0},
        }))
    cold_guard.resolve(facade, now + 601)
    if case == "late_continuation":
        assert json.loads(marker.read_text())["choice"] == "fresh"
        _append(transcript, _usage(now + 45))
        cold_guard.resolve(facade, now + 670)
    state = json.loads(marker.read_text())
    assert state["choice"] == ("continue" if case == "late_continuation" else "unknown")
    assert "fresh_session_id" not in state
    assert cold_guard.estimate(facade, now=now + 670)["cost_saved_usd"] == 0
    assert hook_input["prompt"] not in marker.read_text()


@pytest.mark.parametrize("overlap", ["mod", "handover"])
@pytest.mark.parametrize("same_session", [True, False])
def test_savings_refresh_excludes_only_overlapping_credit(guard, monkeypatch, overlap, same_session):
    _, facade, cold_guard, hook_input, transcript, _, _ = guard
    now = time.time() - 670
    monkeypatch.setenv("TOKEN_OPTIMIZER_COLD_GUARD", "ask")
    assert cold_guard.evaluate(facade, hook_input, now)["kind"] == "block"
    fresh = transcript.with_name(f"{FRESH_SESSION}.jsonl")
    _append(fresh, _user(now + 30, hook_input["prompt"]),
            _usage(now + 38, FRESH_SESSION, context=31_000, write=30_000))
    unrelated = "a7eb9b0b-3f7b-4879-b526-2ef258f5f320"
    summary = {"period_days": 30}
    with facade._init_trends_db() as conn:
        if overlap == "mod":
            conn.execute("CREATE TABLE mod_fresh_receipts (session_uuid TEXT, timestamp TEXT, estimated_usd REAL)")
            conn.execute("INSERT INTO mod_fresh_receipts VALUES (?, ?, 1.25)",
                         (OLD_SESSION if same_session else unrelated, datetime.fromtimestamp(now + 30).isoformat()))
            summary["mod_fresh_estimated"] = {"cost_saved_usd": 1.25}
        else:
            recipient = FRESH_SESSION if same_session else unrelated
            conn.execute("INSERT INTO savings_events (timestamp, event_type, tokens_saved, cost_saved_usd, session_id) "
                         "VALUES (?, 'checkpoint_restore', 1000, 1.25, ?)",
                         (datetime.now().isoformat(), recipient))
            conn.execute("INSERT INTO session_log (jsonl_path, date) VALUES (?, ?)",
                         (str(fresh.with_stem(recipient)), datetime.now().date().isoformat()))
            summary["handover_rerun"] = {"cost_saved_usd": 1.25}
    cold_guard.on_savings_refresh(facade, summary)
    estimate = summary["cold_guard_estimated"]
    assert estimate["events"] == (0 if same_session else 1)
    assert estimate["cost_saved_usd"] == pytest.approx(0 if same_session else 3.614)
    assert estimate["limit_units_saved"] == pytest.approx(0 if same_session else 722_800)
    if overlap == "mod":
        assert facade._get_merged_savings(days=30)["cold_guard_estimated"] == estimate


def test_unknown_model_omits_price_and_pruning_stops_at_50(guard, capsys):
    runner, _, _, _, transcript, marker, _ = guard
    _append(transcript, _usage(time.time() - 4800, model="claude-unknown-fixture"))
    marker.parent.mkdir()
    old = time.time() - 15 * 86400
    for i in range(52):
        stale = marker.parent / f"{i:064x}.json"
        stale.write_text("{}")
        os.utime(stale, (old, old))
    assert runner.main() == 0
    text = json.loads(capsys.readouterr().out)["systemMessage"]
    assert "tokens at write price." in text and "$" not in text
    assert len(list(marker.parent.glob("*.json"))) == 3


def test_config_cli_and_plan_item(guard, monkeypatch, capsys):
    _, facade, cold_guard, _, _, _, _ = guard
    monkeypatch.setattr(facade, "_estimate_cache_drop_savings", lambda days: {
        "est_drops": 4, "cost_saved_usd": 5.25,
    })
    item = cold_guard.plan_item(facade)
    assert item["id"] == "cold_guard:ask" and item["net_usd_month"] is None
    assert item["basis"] == "4 cold resumes cost $5.25 in your last 30 days; the saving depends on what you choose each time"
    assert cold_guard.apply_item(facade, item) == {'ok': True, 'before': 'warn', 'after': 'ask'}
    assert cold_guard.plan_item(facade) is None
    assert cold_guard.main(facade, ["set", "off"]) == 0
    assert facade._read_config_flag("cold_guard_mode") == "off"
    capsys.readouterr()
    monkeypatch.setenv("TOKEN_OPTIMIZER_COLD_GUARD", "warn")
    assert cold_guard.main(facade, ["status", "--json"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["mode"] == "warn"
    assert status["pool"]["events"] == 4
    assert status["counts"] == dict.fromkeys(("continue", "compact", "fresh", "unknown"), 0)
    assert cold_guard.main(facade, ["pool", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["cost_saved_usd"] == 5.25


def test_savings_json_keeps_cold_guard_in_estimated_tier(guard, monkeypatch, capsys):
    _, facade, cold_guard, _, _, _, _ = guard
    facade._init_trends_db().close()
    monkeypatch.setattr(cold_guard, "estimate", lambda *a, **kw: {
        "label": "Cold-session guard", "cost_saved_usd": 3.80, "events": 1,
    })
    facade.savings_report(days=30, as_json=True)
    payload = json.loads(capsys.readouterr().out)
    assert payload["cold_guard_estimated"]["label"] == "Cold-session guard"
    assert payload["action_savings"]["estimates_usd"]["cold_guard_estimated"] == 3.80
    assert "cold_guard_estimated" not in payload["by_category"]


def test_signed_mixed_handover_increases_no_measured_limit_savings(guard, monkeypatch):
    from _measure import limit_units

    _, facade, cold_guard, hook_input, transcript, _, _ = guard
    now = time.time() - 670
    monkeypatch.setenv("TOKEN_OPTIMIZER_COLD_GUARD", "ask")
    assert cold_guard.evaluate(facade, hook_input, now)["kind"] == "block"
    fresh = transcript.with_name(f"{FRESH_SESSION}.jsonl")
    reply = _usage(now + 60, FRESH_SESSION, context=510_000, write=500_000)
    reply["message"]["usage"]["cache_creation"] = {
        "ephemeral_1h_input_tokens": 400_000, "ephemeral_5m_input_tokens": 100_000,
    }
    _append(fresh, _user(now + 30, hook_input["prompt"]), reply)
    summary = {"period_days": 30, "total_tokens": 0}
    cold_guard.on_savings_refresh(facade, summary)
    estimate = summary["cold_guard_estimated"]
    assert estimate["cost_saved_usd"] == pytest.approx(3.914 - 4.625)
    assert estimate["limit_units_saved"] == pytest.approx(-142_200)

    with sqlite3.connect(":memory:") as conn:
        conn.execute("CREATE TABLE session_log (parent_daily_usage_json TEXT)")
        activity = {datetime.now().date().isoformat(): {MODEL: {"fresh_input": 2_000_000}}}
        conn.execute("INSERT INTO session_log VALUES (?)", (json.dumps(activity),))
        limits = limit_units.plan_limits_summary(facade, conn, 30, summary=summary)
    assert limits["saved_units"] == 0.0
    assert limits["estimated_by_feature"]["cold_guard_estimated"] == {
        "label": "Cold-session guard", "saved_units": -142_200, "share_pct": -7.11,
    }


@pytest.mark.parametrize("story_active", [False, True])
def test_dashboard_renders_estimate_label(guard, story_active):
    from test_savings_story_render import render_savings

    _, facade, _, _, _, _, _ = guard
    summary = {
        "period_days": 30, "total_cost_usd": 20, "session_effect": {"available": story_active},
        "cold_guard_estimated": {"label": "Cold-session guard", "events": 1, "cost_saved_usd": -3.80},
    }
    summary["action_savings"] = facade._action_savings_components(summary)
    html = render_savings(summary, with_story=story_active)
    assert "Cold-session guard" in html
    assert "-$" not in html
    # The story shows an estimated loss among the own costs, in words that fit any of them.
    assert ("$3.80" in html) is story_active
    assert ("Such as notes and fetching back shortened results." in html) is story_active
