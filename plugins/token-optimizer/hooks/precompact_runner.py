#!/usr/bin/env python3
"""Single-process consolidated PreCompact runner (Speed Step 6).

Replaces the TWO synchronous PreCompact hooks in ``hooks/hooks.json``:
  1. ``skills/token-optimizer/scripts/measure.py dynamic-compact-instructions --quiet``
  2. ``skills/token-optimizer/scripts/read_cache.py --clear --quiet``

Reads stdin ONCE, emits bit-for-bit identical compaction guidance BEFORE
clearing, and publishes the constant-time reset generation marker without
importing ``measure.py`` or ``read_cache.py``. The asynchronous
``compact-capture --trigger auto --quiet`` hook remains separate and async.

Run: ``hooks/precompact_runner.py`` (via run.py -> module_runner.py).
"""
from __future__ import annotations

import os
import sys
from pathlib import Path


def _resolve_scripts_dir() -> str:
    pr = os.environ.get("CLAUDE_PLUGIN_ROOT", "").strip()
    if pr:
        cand = Path(pr) / "skills" / "token-optimizer" / "scripts"
        if (cand / "hook_io.py").is_file():
            return str(cand)
    cand = Path(__file__).resolve().parent.parent / "skills" / "token-optimizer" / "scripts"
    if (cand / "hook_io.py").is_file():
        return str(cand)
    return str(Path.cwd() / "skills" / "token-optimizer" / "scripts")


_SCRIPTS_DIR = _resolve_scripts_dir()
if _SCRIPTS_DIR and _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)


def _snapshot_dir() -> Path:
    env_dir = os.environ.get("TOKEN_OPTIMIZER_SNAPSHOT_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    try:
        from plugin_env import resolve_snapshot_dir
        return resolve_snapshot_dir()
    except Exception:
        return Path.home() / ".claude" / "token-optimizer"


def _has_store_state(snap: Path, sid: str) -> bool:
    if not sid:
        return False
    sdir = snap / "session-store"
    if (sdir / f"{sid}.db").is_file():
        return True
    spool = sdir / f"{sid}.spool"
    try:
        if spool.is_dir():
            with os.scandir(spool) as it:
                for entry in it:
                    if entry.name.endswith(".pending"):
                        return True
    except OSError:
        pass
    return False


def main() -> int:
    from hook_io import COMPACT_FALLBACK, read_stdin_hook_input

    payload = read_stdin_hook_input(65536) or {}
    if not isinstance(payload, dict):
        payload = {}

    sid = str(payload.get("session_id") or os.environ.get("CLAUDE_SESSION_ID") or "").strip()
    clear_sid = str(payload.get("agent_id") or sid).strip()
    snap = _snapshot_dir()

    # Step 1: Emit compaction guidance BEFORE clearing the read cache so active
    # files, decisions, and high-value outputs are captured in the guidance.
    try:
        if not sid or not _has_store_state(snap, sid):
            print(COMPACT_FALLBACK)
        else:
            import hook_dynamic_compact
            hook_dynamic_compact.dynamic_compact_instructions(session_id=sid)
    except Exception:
        print(COMPACT_FALLBACK)

    # Step 2: Publish constant-time reset marker & unlink legacy read cache.
    if clear_sid and clear_sid != "all":
        try:
            import hook_fast_reset
            hook_fast_reset.clear_session_fast(clear_sid, snapshot_dir=snap, reason="precompact", quiet=True)
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
