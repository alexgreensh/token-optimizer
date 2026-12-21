"""Constant-time session read-cache reset without opening SQLite (Speed Step 6).

Unlinks legacy JSON read-cache files and publishes an atomic reset-generation
marker (via ``hook_state_markers``) that ``SessionStore`` readers honor
immediately, eliminating SQLite opens on ``CwdChanged`` and ``PreCompact``.
Physical deletion of superseded SQLite ``file_reads`` rows happens lazily on
the next ``SessionStore`` write or in the coalesced background worker; a
delayed cleanup can never revive pre-reset rows because the marker generation
strictly dominates them.

Python 3.9 compatible, stdlib-only (plus ``hook_state_markers``).
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Optional

import hook_state_markers


def _snapshot_dir(explicit: Optional[Path] = None) -> Path:
    if explicit is not None:
        return Path(explicit)
    return hook_state_markers.fast_snapshot_dir()


def clear_session_fast(
    session_id: str,
    *,
    snapshot_dir: Optional[Path] = None,
    reason: str = "clear",
    quiet: bool = True,
) -> bool:
    """Clear a single session's read cache in O(1) without opening SQLite.

    Returns True when handled, False when caller must fall back to full
    ``read_cache.handle_clear`` (e.g. ``session_id == "all"`` or empty).
    """
    sid = str(session_id or "").strip()
    if not sid or sid == "all":
        return False
    safe = hook_state_markers._safe_sid(sid)
    if not safe:
        return False

    snap = _snapshot_dir(snapshot_dir)

    # 1. Remove legacy JSON cache and decision log files if present.
    cache_dir = snap / "read-cache"
    for candidate in (cache_dir / f"{safe}.json", cache_dir / "decisions" / f"{safe}.jsonl"):
        try:
            candidate.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass

    # 2. Publish atomic reset-generation marker (immediately visible to SessionStore).
    gen = hook_state_markers.publish_reset_generation(snap, safe, reason=reason)

    # 3. Publish a non-blocking clear job if a SQLite store exists on disk;
    # do not spawn a worker for every single reset if none is needed (next write
    # or collector/worker drains lazily while the marker enforces emptiness now).
    db_path = snap / "session-store" / f"{safe}.db"
    if db_path.is_file():
        try:
            import hook_bg_queue
            hook_bg_queue.publish_job(
                snap,
                "clear_session_reads",
                {"reason": reason},
                session_id=safe,
                generation=gen,
                spawn_worker=False,
            )
        except Exception:
            pass

    if not quiet:
        import sys
        print(f"[Read Cache] Cleared cache for session {safe}", file=sys.stderr)
    return True


def handle_cli_clear(script_args: list[str], payload: Optional[dict[str, Any]] = None) -> bool:
    """Fast path for ``read_cache.py --clear [--quiet] [--session-id ID]``.

    Returns True when handled completely, False to fall back to full ``read_cache.py``.
    """
    args = list(script_args or ())
    if "--clear" not in args:
        return False
    # Reject flags that belong to other read_cache modes.
    for arg in args:
        if arg not in ("--clear", "--quiet", "--session-id") and not (
            "--session-id" in args and args[args.index("--session-id") + 1 : args.index("--session-id") + 2] == [arg]
        ):
            return False

    quiet = "--quiet" in args
    sid: Optional[str] = None
    for idx, tok in enumerate(args):
        if tok == "--session-id" and idx + 1 < len(args):
            sid = args[idx + 1]
            break

    if not sid:
        if payload is None:
            payload = hook_state_markers.read_stdin_json(65536)
        if isinstance(payload, dict):
            sid = str(payload.get("agent_id") or payload.get("session_id") or "").strip() or None
    if not sid:
        sid = os.environ.get("CLAUDE_SESSION_ID", "").strip() or None
    if not sid or sid == "all":
        return False
    return clear_session_fast(sid, reason="clear", quiet=quiet)
