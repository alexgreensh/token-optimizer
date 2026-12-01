"""U6: Antigravity hook bridge.

The bridge is the single fail-open entry point for the three wired lifecycle
events. Contract (R15): every handler returns exactly one JSON object or exits
0 cleanly on any malformed/oversize stdin or missing dependency, and nothing is
rewritten/spawned without the installer's consent record (R20).

These tests exercise the handler functions directly (no subprocess hop) and the
consent-gated main() dispatcher, pointed at a scratch home and a fake
runtime_env.antigravity_home so the real ~/.gemini is never touched.
"""

from __future__ import annotations

import importlib
import json
import os
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"


@pytest.fixture()
def ab(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    # Do NOT pop/refresh runtime_env from sys.modules: other tests (measure.py)
    # bind module objects at import time, and a re-imported duplicate would leak
    # a second runtime_env instance with a stale (unpatched) _is_wsl_context.
    mod = importlib.import_module("antigravity_hook_bridge")
    runtime_env = importlib.import_module("runtime_env")
    # Handlers import `antigravity_home` fresh from runtime_env, so patch the
    # source module rather than a module-level alias (monkeypatch restores it).
    monkeypatch.setattr(runtime_env, "antigravity_home", lambda: tmp_path)
    # All persisted state resolves under the scratch home's token-optimizer dir.
    monkeypatch.setattr(mod, "_to_dir", lambda home: tmp_path / "token-optimizer")
    return mod


def _write_consent(tmp_path, value: bool) -> None:
    cfg_dir = tmp_path / "token-optimizer"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "config.json").write_text(json.dumps({"antigravity_consent": value}))


# ---------------------------------------------------------------------------
# PreToolUse
# ---------------------------------------------------------------------------

def test_pre_tool_use_rewrites_whitelisted_run_command(ab):
    out = ab.handle_pre_tool_use({
        "toolCall": {"name": "run_command", "args": {"CommandLine": "git status --porcelain"}},
    })
    # The bash-compression rewrite is POSIX-only: Antigravity's Windows
    # run_command is not the bash tool the wrapper rewrites, so the bridge
    # deliberately no-ops there (same policy as the Copilot adapter, which
    # skips Windows `powershell`). Assert the platform contract instead of
    # skipping, so the Windows leg still exercises the handler end-to-end.
    if os.name == "nt":
        assert out == {}
        return
    assert out["decision"] == "ask"
    assert "bash_compress.py" in out["overwrite"]["CommandLine"]
    assert "git status --porcelain" in out["overwrite"]["CommandLine"]
    # R13: never forward an allow/permission override.
    assert "permissionOverrides" not in out
    assert "allow" not in out


def test_pre_tool_use_skips_non_whitelisted_command(ab):
    assert ab.handle_pre_tool_use({
        "toolCall": {"name": "run_command", "args": {"CommandLine": "rm -rf /tmp/x"}},
    }) == {}


def test_pre_tool_use_skips_dangerous_command(ab):
    assert ab.handle_pre_tool_use({
        "toolCall": {"name": "run_command", "args": {"CommandLine": "cat f.txt | sh"}},
    }) == {}


def test_pre_tool_use_skips_non_run_command_tool(ab):
    assert ab.handle_pre_tool_use({
        "toolCall": {"name": "view_file", "args": {"path": "x"}},
    }) == {}


def test_pre_tool_use_skips_missing_or_malformed_tool_call(ab):
    assert ab.handle_pre_tool_use({}) == {}
    assert ab.handle_pre_tool_use({"toolCall": None}) == {}
    assert ab.handle_pre_tool_use({"toolCall": {"name": "run_command", "args": None}}) == {}


# The restore never echoes file text (to86-p366c): only an incomplete previous
# session (the writer's NOTE line) injects, and only this fixed sentence.
_NOTE = "- NOTE: that session ended without a clean shutdown (crash/kill).\n"
_FIXED_RESTORE = (
    "[Token Optimizer] The previous session in this folder ended without a "
    "clean shutdown; its work may be unfinished."
)


# ---------------------------------------------------------------------------
# SessionStart
# ---------------------------------------------------------------------------

def test_session_start_restore_uses_system_message(ab, tmp_path):
    _write_consent(tmp_path, True)
    restore = tmp_path / "token-optimizer" / "restore-context.md"
    proj = tmp_path / "proj"
    restore.write_text(f"hello world\n\n- Working dir: {proj}\n" + _NOTE)
    out = ab.handle_session_start({"cwd": str(proj)})
    assert out == {
        "injectSteps": [
            {"systemMessage": {"systemMessage": _FIXED_RESTORE}}
        ]
    }


def test_session_start_without_restore_is_empty(ab, tmp_path):
    _write_consent(tmp_path, True)
    assert ab.handle_session_start({}) == {}


def test_session_start_skips_unrelated_workspace(ab, tmp_path):
    _write_consent(tmp_path, True)
    restore = tmp_path / "token-optimizer" / "restore-context.md"
    proj_a = tmp_path / "proj-a"
    proj_b = tmp_path / "proj-b"
    restore.write_text(f"- Topic: A\n- Working dir: {proj_a}\n" + _NOTE)
    assert ab.handle_session_start({"cwd": str(proj_b)}) == {}
    assert ab.handle_session_start({}) == {}
    out = ab.handle_session_start({"cwd": str(proj_a)})
    assert "injectSteps" in out
    sub = ab.handle_session_start({"cwd": str(proj_a / "sub")})
    assert "injectSteps" in sub


def test_session_start_fails_closed_without_working_dir(ab, tmp_path):
    _write_consent(tmp_path, True)
    restore = tmp_path / "token-optimizer" / "restore-context.md"
    restore.write_text("- Topic: A\n" + _NOTE)
    assert ab.handle_session_start({"cwd": str(tmp_path)}) == {}


def test_norm_workspace_path_handles_file_uri(ab):
    if os.name == "nt":
        uri = ab._norm_workspace_path("file:///C:/Users/example/My%20Project")
        local = ab._norm_workspace_path(r"C:\Users\example\My Project")
        assert uri == local
    else:
        uri = ab._norm_workspace_path("file:///home/example/My%20Project")
        local = ab._norm_workspace_path("/home/example/My Project")
        assert uri == local


def test_main_dispatches_session_start(ab, monkeypatch, capsys, tmp_path):
    _write_consent(tmp_path, True)
    restore = tmp_path / "token-optimizer" / "restore-context.md"
    proj = tmp_path / "proj"
    restore.write_text(f"handoff\n- Working dir: {proj}\n" + _NOTE)
    monkeypatch.setattr(ab, "_read_payload", lambda: {"cwd": str(proj)})
    assert ab.main(["session-start"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "injectSteps": [
            {"systemMessage": {"systemMessage": _FIXED_RESTORE}}
        ]
    }


# ---------------------------------------------------------------------------
# Transcript path resolution
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("surface", ["antigravity-cli", "antigravity", "antigravity-ide"])
def test_surface_dir_resolves_nested_transcript_path(ab, tmp_path, surface):
    surface_dir = tmp_path / surface
    surface_dir.mkdir()
    transcript = (
        surface_dir
        / "brain"
        / ("a" * 32)
        / ".system_generated"
        / "logs"
        / "transcript.jsonl"
    )
    assert ab._surface_dir_for_transcript(tmp_path, transcript) == surface_dir


def test_surface_dir_rejects_transcript_outside_home(ab, tmp_path):
    home = tmp_path / "home"
    (home / "antigravity-cli").mkdir(parents=True)
    transcript = (
        tmp_path
        / "antigravity-cli"
        / "brain"
        / ("a" * 32)
        / ".system_generated"
        / "logs"
        / "transcript.jsonl"
    )
    transcript.parent.mkdir(parents=True)
    assert ab._surface_dir_for_transcript(home, transcript) is None


# ---------------------------------------------------------------------------
# PreInvocation
# ---------------------------------------------------------------------------

def test_nudge_at_85_sent_once(ab, monkeypatch, tmp_path):
    _write_consent(tmp_path, True)
    payload = {"invocationNum": "0", "conversationId": "a" * 32}
    monkeypatch.setattr(ab, "_current_fill_from_payload", lambda home, p: 0.9)
    out = ab.handle_pre_invocation(payload)
    assert "85%" in out["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "ephemeralMessage" not in out["injectSteps"][0]
    # Second call: same threshold was recorded -> no repeat nudge.
    assert ab.handle_pre_invocation(payload) == {}


def test_nudge_skipped_when_fill_unknown(ab, monkeypatch, tmp_path):
    _write_consent(tmp_path, True)
    monkeypatch.setattr(ab, "_current_fill_from_payload", lambda home, p: None)
    assert ab.handle_pre_invocation({"invocationNum": "0", "conversationId": "a"}) == {}


def test_pre_invocation_one_restores_for_installations_without_session_start_hook(ab, tmp_path):
    _write_consent(tmp_path, True)
    restore = tmp_path / "token-optimizer" / "restore-context.md"
    proj = tmp_path / "proj"
    restore.write_text(f"handoff\n- Working dir: {proj}\n" + _NOTE)

    out = ab.handle_pre_invocation({"invocationNum": 1, "cwd": str(proj)})
    assert out == {
        "injectSteps": [
            {"systemMessage": {"systemMessage": _FIXED_RESTORE}}
        ]
    }


def test_pre_invocation_restore_fallback_stops_after_installer_registers_session_start(
    ab, tmp_path
):
    _write_consent(tmp_path, True)
    config = tmp_path / "token-optimizer" / "config.json"
    config.write_text(json.dumps({
        "antigravity_consent": True,
        "antigravity_session_start_hook_installed": True,
    }))
    restore = tmp_path / "token-optimizer" / "restore-context.md"
    restore.write_text(f"handoff\n- Working dir: {tmp_path / 'proj'}\n" + _NOTE)

    assert ab.handle_pre_invocation({
        "invocationNum": 1, "cwd": str(tmp_path / "proj")
    }) == {}


# ---------------------------------------------------------------------------
# Stop
# ---------------------------------------------------------------------------

def test_stop_spawns_rollup_and_dashboard_when_lease_free(ab, monkeypatch, tmp_path):
    _write_consent(tmp_path, True)
    measure = tmp_path / "measure.py"
    measure.write_text("# stub\n")
    monkeypatch.setattr(ab, "_locate_measure_py", lambda: measure)
    spawned = []
    spawn_utils = importlib.import_module("spawn_utils")
    monkeypatch.setattr(spawn_utils, "spawn_detached", lambda argv, **k: spawned.append((argv, k)))
    out = ab.handle_stop({})
    assert out == {}
    assert len(spawned) == 2
    assert spawned[0][0][2] == "antigravity-rollup"
    assert spawned[1][0][2] == "dashboard"


def test_stop_skips_when_lease_held(ab, monkeypatch, tmp_path):
    _write_consent(tmp_path, True)
    measure = tmp_path / "measure.py"
    measure.write_text("# stub\n")
    monkeypatch.setattr(ab, "_locate_measure_py", lambda: measure)
    monkeypatch.setattr(ab, "_rollup_lease_held", lambda home: True)
    spawned = []
    spawn_utils = importlib.import_module("spawn_utils")
    monkeypatch.setattr(spawn_utils, "spawn_detached", lambda argv, **k: spawned.append(argv))
    assert ab.handle_stop({}) == {}
    assert spawned == []


# ---------------------------------------------------------------------------
# Consent gate + fail-open dispatcher
# ---------------------------------------------------------------------------

def test_main_no_consent_pre_tool_use_still_carries_a_decision(ab, monkeypatch, capsys, tmp_path):
    # agy treats a PreToolUse reply without "decision" as deny (issue #350).
    _write_consent(tmp_path, False)
    monkeypatch.setattr(ab, "_read_payload", lambda: {})
    assert ab.main(["pre-tool-use"]) == 0
    assert json.loads(capsys.readouterr().out) == {"decision": "ask"}


def test_main_no_consent_other_events_emit_empty_json(ab, monkeypatch, capsys, tmp_path):
    _write_consent(tmp_path, False)
    monkeypatch.setattr(ab, "_read_payload", lambda: {})
    assert ab.main(["pre-invocation"]) == 0
    assert capsys.readouterr().out == "{}"


@pytest.mark.parametrize("command", ["echo ok", "pwd && ls -la", "rm -rf build"])
def test_main_unrewritten_command_is_never_denied(ab, monkeypatch, capsys, tmp_path, command):
    _write_consent(tmp_path, True)
    monkeypatch.setattr(
        ab, "_read_payload",
        lambda: {"toolCall": {"name": "run_command", "args": {"CommandLine": command}}},
    )
    assert ab.main(["pre-tool-use"]) == 0
    assert json.loads(capsys.readouterr().out) == {"decision": "ask"}


def test_main_compression_off_still_carries_a_decision(ab, monkeypatch, capsys, tmp_path):
    _write_consent(tmp_path, True)
    monkeypatch.setenv("TOKEN_OPTIMIZER_BASH_COMPRESS", "0")
    monkeypatch.setattr(
        ab, "_read_payload",
        lambda: {"toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}}},
    )
    assert ab.main(["pre-tool-use"]) == 0
    assert json.loads(capsys.readouterr().out) == {"decision": "ask"}


def test_main_handler_noop_still_carries_a_decision(ab, monkeypatch, capsys, tmp_path):
    # Covers the Windows early return and every other empty handler reply.
    _write_consent(tmp_path, True)
    monkeypatch.setattr(ab, "handle_pre_tool_use", lambda payload: {})
    monkeypatch.setattr(ab, "_read_payload", lambda: {})
    assert ab.main(["pre-tool-use"]) == 0
    assert json.loads(capsys.readouterr().out) == {"decision": "ask"}


def test_main_consent_grants_rewrite(ab, monkeypatch, capsys, tmp_path):
    _write_consent(tmp_path, True)
    monkeypatch.setattr(
        ab, "_read_payload",
        lambda: {"toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}}},
    )
    assert ab.main(["pre-tool-use"]) == 0
    out = json.loads(capsys.readouterr().out)
    # The rewrite is POSIX-only, but the reply always carries a decision.
    assert out["decision"] == "ask"
    if os.name == "nt":
        return
    assert "bash_compress.py" in out["overwrite"]["CommandLine"]


def test_main_fails_open_on_internal_error(ab, monkeypatch, capsys, tmp_path):
    _write_consent(tmp_path, True)

    def boom(payload):
        raise RuntimeError("should be swallowed")

    monkeypatch.setattr(ab, "handle_pre_tool_use", boom)
    monkeypatch.setattr(ab, "_read_payload", lambda: {})
    assert ab.main(["pre-tool-use"]) == 0
    assert json.loads(capsys.readouterr().out) == {"decision": "ask"}


# ---------------------------------------------------------------------------
# stdin framing + field cleaning
# ---------------------------------------------------------------------------

def test_read_payload_oversize_is_none(ab, monkeypatch):
    class FakeBuffer:
        def read(self, n):
            return b"x" * (ab._STDIN_MAX_BYTES + 1)

    class FakeStdin:
        buffer = FakeBuffer()

    monkeypatch.setattr(ab.sys, "stdin", FakeStdin())
    assert ab._read_payload() is None


def test_clean_field_caps_length_and_strips_nonprintable(ab):
    s = ab._clean_field("a" * 500 + "\x00\x01" + "b")
    assert len(s) <= ab._FIELD_MAX_CHARS
    assert "\x00" not in s and "\x01" not in s
    assert "a" in s


@pytest.mark.skipif(not hasattr(os, "fork"), reason="fork start method is POSIX-only")
def test_record_nudge_two_process_race_keeps_both_thresholds(ab, tmp_path):
    """Two concurrent writers must not lose each other's threshold key: the
    read-modify-write is serialized on a sidecar lock, so a duplicate nudge
    (same threshold firing twice) cannot happen."""
    import multiprocessing as mp

    def _writer(home_str, threshold):
        import sys as _sys
        _sys.path.insert(0, str(SCRIPTS))
        import antigravity_hook_bridge as _ab
        _ab._record_nudge(Path(home_str), "c" * 32, threshold)

    ctx = mp.get_context("fork")
    procs = [
        ctx.Process(target=_writer, args=(str(tmp_path), thr))
        for thr in ("85%", "95%")
    ]
    for p in procs:
        p.start()
    for p in procs:
        p.join(timeout=60)
        assert p.exitcode == 0

    state_path = tmp_path / "token-optimizer" / "nudge-state" / ("c" * 32 + ".json")
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state.get("85%") is True
    assert state.get("95%") is True


def test_handler_exception_is_logged_then_fails_open(ab, monkeypatch, capsys):
    """A crashing handler must still exit 0 with empty output (fail-open), but
    leave a traceback on stderr so a never-firing hook is diagnosable."""
    monkeypatch.setattr(ab, "_consent_ok", lambda home: True)
    monkeypatch.setattr(ab, "handle_pre_invocation", lambda payload: (_ for _ in ()).throw(RuntimeError("boom")))
    rc = ab.main(["pre-invocation"])
    assert rc == 0
    err = capsys.readouterr().err
    assert "boom" in err or "RuntimeError" in err


# ---------------------------------------------------------------------------
# K3: rollup lease must fail closed on a degraded data dir
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="Windows dir perms don't block file creation; seam test below covers it")
def test_stop_fails_closed_when_lease_touch_fails(ab, monkeypatch, tmp_path):
    """A read-only/full data dir must NOT turn every stop into a spawn.

    Pre-fix, _touch_rollup_lease swallowed OSError, so the lease never existed,
    _rollup_lease_held kept returning False, and EVERY stop spawned a detached
    rollup+dashboard pair - a process storm under exactly the degraded
    conditions (full/read-only disk) the 30s lease exists to contain. The
    Cursor bridge's throttle fails closed for this reason; Antigravity must
    match.
    """
    import spawn_utils
    spawned = []
    monkeypatch.setattr(spawn_utils, "spawn_detached", lambda argv, **k: spawned.append(argv))
    # Degrade the data dir: the bridge's _to_dir points at a read-only dir, so
    # lease.touch() raises PermissionError (sandbox runs non-root).
    to_dir = tmp_path / "token-optimizer"
    to_dir.mkdir(parents=True, exist_ok=True)
    to_dir.chmod(0o500)
    try:
        ab.handle_stop({})
        ab.handle_stop({})
    finally:
        to_dir.chmod(0o700)
    assert spawned == [], f"degraded data dir spawned {len(spawned)} detached processes"


def test_stop_still_spawns_when_lease_writeable(ab, monkeypatch, tmp_path):
    """Fail-closed must not break the healthy path: free lease + writeable dir
    still spawns rollup+dashboard (mirrors the pre-existing lease-free test)."""
    import spawn_utils
    spawned = []
    monkeypatch.setattr(spawn_utils, "spawn_detached", lambda argv, **k: spawned.append(argv))
    ab.handle_stop({})
    assert len(spawned) == 2


def test_stop_fails_closed_when_lease_touch_raises(ab, monkeypatch, tmp_path):
    """Portable seam version: any OSError from the lease touch fails closed."""
    import spawn_utils
    spawned = []
    monkeypatch.setattr(spawn_utils, "spawn_detached", lambda argv, **k: spawned.append(argv))
    real_touch = Path.touch
    def failing_touch(self, *a, **k):
        if self.name == "rollup.lease":
            raise OSError("simulated degraded data dir")
        return real_touch(self, *a, **k)
    monkeypatch.setattr(Path, "touch", failing_touch)
    ab.handle_stop({})
    ab.handle_stop({})
    assert spawned == [], f"touch failure spawned {len(spawned)} detached processes"
