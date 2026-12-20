"""The part of SessionEnd that must finish before the host exits.

Claude Code allows SessionEnd about 1.5 s on exit, /clear and /resume, and a
timeout declared by a plugin does not raise that. So module_runner calls this
before any measure import or compile wait: write the marker that stops
keep-warm, start the detached flush worker, return. The worker does the rest.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

PAYLOAD_SHAPE_ENV = "TOKEN_OPTIMIZER_END_PAYLOAD_SHAPE"
FLUSH_ARGS = ("--trigger", "end", "--defer")
_payload = None  # what this process read from stdin, for the runner that follows


def is_session_end(hook_input) -> bool:
    return str(hook_input.get("hook_event_name") or "").strip().lower() == "sessionend"


def payload_shape(hook_input) -> str:
    """Which identity fields the host sent, never their values (issue #278)."""
    def has(key):
        return "yes" if isinstance(hook_input.get(key), str) and hook_input.get(key) else "no"
    return (f"stdin fields: {len(hook_input)}; session_id={has('session_id')}; "
            f"transcript_path={has('transcript_path')}; "
            f"CODEX_THREAD_ID env={'yes' if os.environ.get('CODEX_THREAD_ID') else 'no'}")


def take_payload():
    """The payload already read from stdin, or None. Each payload is taken once."""
    global _payload
    payload, _payload = _payload, None
    return payload


def detached_python() -> str:
    """measure's _detached_python_exe rule without measure: pythonw.exe on Windows."""
    if os.name == "nt" and sys.executable and "\\windowsapps\\" not in sys.executable.replace("/", "\\").lower():
        twin = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
        if os.path.isfile(twin):
            return twin
    return sys.executable or "python3"


def _mark(hook_input) -> None:
    from _measure import keepwarm_safety
    from plugin_env import resolve_snapshot_dir
    keepwarm_safety.mark_ended(resolve_snapshot_dir(), hook_input.get("session_id"))


def _spawn(hook_input):
    from _measure import keepwarm_safety
    from runtime_env import detect_runtime
    from spawn_utils import spawn_detached
    env = {**os.environ, "TOKEN_OPTIMIZER_RUNTIME": detect_runtime(),
           PAYLOAD_SHAPE_ENV: payload_shape(hook_input)}
    env.pop("TOKEN_OPTIMIZER_HOOK", None)
    measure = Path(__file__).resolve().with_name("measure.py")
    args = keepwarm_safety.capture_args(FLUSH_ARGS, hook_input)
    return spawn_detached(
        [detached_python(), str(measure), "session-end-flush-worker", *args],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        cwd=os.getcwd(), env=env, close_fds=True)


def handled() -> bool:
    """Read the hook payload. True when it was a SessionEnd and nothing is left to do here.

    Otherwise the payload is kept for the runner. Claude Code cloud gets False
    after the marker: its flush runs in this process, because the VM can go away
    under a detached worker. So does a worker that could not be started.
    """
    global _payload
    from hook_io import read_stdin_hook_input
    _payload = read_stdin_hook_input(1_000_000) or {}
    if not is_session_end(_payload):
        return False
    try:
        _mark(_payload)
    except Exception:
        pass  # a hostile id must not cost the flush
    try:
        from runtime_env import is_claude_code_cloud
        return not is_claude_code_cloud() and _spawn(_payload) is not None
    except Exception:
        return False
