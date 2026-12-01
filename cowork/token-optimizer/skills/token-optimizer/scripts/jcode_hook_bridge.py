#!/usr/bin/env python3
"""Token Optimizer — JCode lifecycle hook bridge.

JCode runs this as an *observer* hook (``~/.jcode/config.toml`` ``[hooks]``):

    jcode_hook_bridge.py turn_end
    jcode_hook_bridge.py session_start
    jcode_hook_bridge.py session_end

Contract (github.com/1jehuang/jcode @ fad78080, ``crates/jcode-base/src/hooks.rs``
and ``docs/HOOKS.md``; read, never executed):

- The command is parsed shell-style and executed directly, without a shell.
- Observers are spawned detached with stdin/stdout/stderr set to null. jcode
  never reads their output or waits for them, so this bridge cannot change
  what the model sees or delay a turn.
- Every event carries ``JCODE_HOOK_EVENT``, ``JCODE_HOOK_SESSION_ID``,
  ``JCODE_HOOK_CWD`` and ``JCODE_HOOK_PAYLOAD`` (a JSON object of the same
  fields, lower-case keys, string values, capped at 16 KB).
- ``JCODE_HOOKS_DISABLED=1`` is always set in the hook's environment, so a
  nested ``jcode`` call from here could not re-fire hooks.

What it records, all under ``<jcode_home>/token-optimizer/``:

- ``turns.jsonl``: one row per ``turn_end`` with jcode's own token fields
  (see jcode_state.turn_record). No estimate is ever written.
- ``events.jsonl``: session_start / session_end markers (event, source,
  session id, time) so the doctor can prove the hooks fire.

The bridge never spawns processes, never touches the network and always
exits 0.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

_EVENTS = ("turn_end", "session_start", "session_end")
_MAX_PAYLOAD_CHARS = 64 * 1024


def _payload(env) -> dict:
    raw = env.get("JCODE_HOOK_PAYLOAD", "")
    if not raw or len(raw) > _MAX_PAYLOAD_CHARS:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        # jcode truncates the payload at 16 KB, which can cut the JSON. The
        # env vars carry the same fields, so nothing is lost.
        return {}
    return data if isinstance(data, dict) else {}


def handle(event: str, env=None, now=None) -> bool:
    """Record one event. Returns True when a row was written."""
    import jcode_state as state

    env = os.environ if env is None else env
    payload = _payload(env)
    home = state.jcode_home()
    target = state.data_dir(home)
    if event == "turn_end":
        row = state.turn_record(env, payload, now=now)
        return state.append_jsonl(target / state.LEDGER_NAME, row, home=home)
    source = env.get("JCODE_HOOK_SOURCE") or payload.get("source") or ""
    row = {
        "ts": time.time() if now is None else now,
        "event": event,
        "session_id": state.sanitize_session_id(
            env.get("JCODE_HOOK_SESSION_ID") or payload.get("session_id")),
    }
    if source in ("create", "attach", "resume", "close"):
        row["source"] = source
    return state.append_jsonl(target / state.EVENTS_NAME, row, home=home)


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] not in _EVENTS:
        return 0
    event = args[0]
    # jcode sets JCODE_HOOK_EVENT itself; a mismatch means a mis-wired config
    # line, and recording it under the wrong event would corrupt the ledger.
    declared = os.environ.get("JCODE_HOOK_EVENT")
    if declared and declared != event:
        return 0
    try:
        handle(event)
    except Exception:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
