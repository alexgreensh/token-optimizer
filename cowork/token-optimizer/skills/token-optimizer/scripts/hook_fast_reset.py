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
    scope: str = "reads",
    agent_id: str = "",
    durable: bool = False,
    quiet: bool = True,
) -> bool:
    """Clear a single session's read cache (or full context state when scope='context').

    For ``scope='context'`` (``/clear`` or compaction), also publishes the MCP
    ``context_reset_at`` marker (matching ``read_cache.handle_clear_compacted``)
    and resets SQLite ``cached_content``, ``command_outputs``,
    ``command_run_streaks``, ``hint_serves``, and ``shadow_fr:*``/``active_fr:*``
    so MCP repeat pointers, command streaks, and delta baselines never survive
    ``/clear``.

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
    is_context_reset = scope == "context"

    # 1. Remove legacy JSON cache and decision log files if present (reads-clear only;
    # --clear-compacted preserves decisions log and legacy cache per read_cache.py:1759).
    if not is_context_reset:
        cache_dir = snap / "read-cache"
        for candidate in (cache_dir / f"{safe}.json", cache_dir / "decisions" / f"{safe}.jsonl"):
            try:
                candidate.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                pass

    # 2. For full context resets (/clear / compact), invalidate MCP archive
    # repeat evidence (context_reset_at) when not scoped to a subagent.
    if is_context_reset and not agent_id:
        try:
            import session_store
            session_store.mark_context_reset(sid, snapshot_dir=snap, wait=False)
        except Exception:
            pass

    # 3. Publish atomic reset-generation marker (immediately visible to SessionStore).
    gen = hook_state_markers.publish_reset_generation(
        snap,
        safe,
        reason=reason,
        scope="context" if is_context_reset else "reads",
        durable=durable or is_context_reset,
    )

    # 4. If a SQLite store exists on disk:
    #    - For context resets (/clear): reset immediately (so command_run_streaks,
    #      cached_content, command_outputs, hint_serves, shadow/active meta are
    #      physically gone before the next hook reads them directly).
    #    - For reads-only resets: queue a non-blocking clear job.
    db_path = snap / "session-store" / f"{safe}.db"
    if db_path.is_file():
        if is_context_reset:
            try:
                import session_store
                store = session_store.SessionStore(safe, snapshot_dir=snap, busy_timeout_ms=50)
                try:
                    store._sync_marker_reset()
                finally:
                    store.close()
            except Exception:
                try:
                    import hook_bg_queue
                    hook_bg_queue.publish_job(
                        snap,
                        "clear_session_reads",
                        {"reason": reason, "scope": "context"},
                        session_id=safe,
                        generation=gen,
                        durable=True,
                        spawn_worker=False,
                    )
                except Exception:
                    pass
        else:
            try:
                import hook_bg_queue
                hook_bg_queue.publish_job(
                    snap,
                    "clear_session_reads",
                    {"reason": reason, "scope": "reads"},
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


def freeze_reads(session_id: str, snap: Path, transcript_path: Any = None) -> None:
    """Keep what was read before a compaction (postcompact_reread), then the clear may go on.

    ``read_cache.handle_clear`` does the same. A session without a store has nothing to keep.
    """
    safe = hook_state_markers._safe_sid(session_id)
    if not safe or not (snap / "session-store" / f"{safe}.db").is_file():
        return
    try:
        import postcompact_reread
        import session_store
        store = session_store.SessionStore(safe, snapshot_dir=snap, busy_timeout_ms=50)
        try:
            postcompact_reread.snapshot_from_store(snap, session_id, store, transcript_path=transcript_path)
        finally:
            store.close()
    except Exception:
        pass  # the clear matters more than the copy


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
    if isinstance(payload, dict) and payload.get("session_id"):
        event = str(payload.get("hook_event_name") or payload.get("hookEventName") or "")
        if event != "CwdChanged":
            freeze_reads(sid, _snapshot_dir(), payload.get("transcript_path"))
    return clear_session_fast(sid, reason="clear", quiet=quiet)
