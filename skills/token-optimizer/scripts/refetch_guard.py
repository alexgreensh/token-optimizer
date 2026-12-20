#!/usr/bin/env python3
"""Token Optimizer - PreToolUse re-fetch guard (standalone entry point).

Allow fresh reads. Only the third or later request can be a loop, after
two distinct recent archives agree byte for byte.

Standalone for minimal startup overhead (mirrors archive_result.py / read_cache.py).
Fail-open by construction: any error, missing input, or unreadable manifest ->
emit a neutral PreToolUse response and let the tool call proceed untouched. The
guard can only ever ADD a deny for a proven exact duplicate; it never blocks a
first-time or novel call.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

_NEUTRAL = json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse"}})

try:
    from hook_io import read_stdin_hook_input
    from plugin_env import resolve_snapshot_dir
    from refetch_fingerprint import (
        ARGS_HASH_KEY,
        REFETCH_GUARD_WINDOW_SECONDS,
        archive_session,
        is_archive_exempt,
        is_live_state_tool,
        learned,
        matches_archive,
        pinned_key,
        recovery_command,
        unique_location,
        tool_fingerprint,
    )
    from recovery_output import is_recovery_tool
    from runtime_env import detect_runtime
    from session_store import context_reset_at
except Exception:
    # If our own modules can't load, never block a tool call.
    print(_NEUTRAL)
    sys.exit(0)

_STDIN_MAX_BYTES = 1_048_576  # 1MB: tool_input is small; cap defensively.
_MANIFEST_MAX_LINES = 5000    # keep the NEWEST N manifest entries (append-only file).
# archive_result.py's _ARCHIVE_MAX_SIZE caps a legitimate entry's response at
# 5MB; add generous headroom for the surrounding JSON/metadata so no real
# entry is ever truncated mid-parse, while still bounding this hot PreToolUse
# read against a pathological/corrupt file pulling unbounded bytes into memory.
_ENTRY_RENDER_MAX_BYTES = 8 * 1024 * 1024
_DEBUG = os.environ.get("TOKEN_OPTIMIZER_DEBUG", "").strip().lower() not in ("", "0", "false", "no")


def _debug(msg: str) -> None:
    """Opt-in stderr diagnostic (TOKEN_OPTIMIZER_DEBUG=1) so a silent fail-open path
    is observable during incident diagnosis without editing hooks.json. No-op otherwise."""
    if _DEBUG:
        print(f"[refetch_guard] {msg}", file=sys.stderr)


def _emit(permission_decision: str | None = None, reason: str | None = None) -> None:
    payload: dict = {"hookSpecificOutput": {"hookEventName": "PreToolUse"}}
    if permission_decision:
        payload["hookSpecificOutput"]["permissionDecision"] = permission_decision
    if reason:
        payload["hookSpecificOutput"]["permissionDecisionReason"] = reason
    print(json.dumps(payload))


def _read_manifest_tail(manifest: Path):
    """Parse newest first. A malformed row interrupts the chain of evidence."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(str(manifest), flags), "rb") as handle:
        length = os.fstat(handle.fileno()).st_size
        offset = max(0, length - 1024 * 1024)
        handle.seek(offset)
        rows = handle.read(length - offset).splitlines()
    if offset:
        rows = rows[1:]  # the first record may be partial
    for line in reversed(rows[-_MANIFEST_MAX_LINES:]):
        if line.strip():
            yield json.loads(line)


def _entry_is_renderable(archive_dir: Path, tool_use_id: str) -> bool:
    return bool(_response(archive_dir, tool_use_id))


def _response(archive_dir, tool_use_id, entry=None, runtime=None):
    """Bound reads even when a local archive is damaged."""
    if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_-]{0,127}", tool_use_id):
        return None
    try:
        entry_path = archive_dir / f"{tool_use_id}.json"
        if not entry_path.is_file() or entry_path.is_symlink():
            return None
        with entry_path.open("rb") as fh:
            raw = fh.read(_ENTRY_RENDER_MAX_BYTES)
        if not raw:
            return None
        payload = json.loads(raw)
        if not matches_archive(payload, tool_use_id, archive_dir.name, runtime or detect_runtime()):
            return None
        if entry and (entry.get("truncated") or any(
                k in payload and payload[k] != entry.get(k)
                for k in ("tool_name", ARGS_HASH_KEY, "runtime", "session", "host_key", "chars"))):
            return None
        return payload["response"]
    except Exception:
        return None


def _within_window(timestamp, now: float, reset_at: float = 0.0) -> bool:
    """True when an archive entry's ISO timestamp is inside the guard window.

    An unparseable or missing timestamp counts as OUTSIDE the window: the guard
    only ever denies on proof, so doubt means allow. A result archived before the
    session's last /clear or compaction is outside the window too: the model no
    longer holds it, so re-running the call is not a loop. Never raises.
    """
    try:
        from datetime import datetime
        ts = datetime.fromisoformat(str(timestamp)).timestamp()
    except Exception:
        return False
    if ts <= reset_at:
        return False
    return 0 <= now - ts <= _guard_window_seconds()


def _guard_window_seconds() -> int:
    raw = os.environ.get("TOKEN_OPTIMIZER_REFETCH_GUARD_WINDOW_SECONDS", "").strip()
    try:
        return min(REFETCH_GUARD_WINDOW_SECONDS, max(0, int(raw))) if raw else REFETCH_GUARD_WINDOW_SECONDS
    except ValueError:
        return REFETCH_GUARD_WINDOW_SECONDS


def _lookup_archived(session_id: str, tool_name: str, fingerprint: str):
    """Return (tool_use_id, tokens_est) for a prior identical (tool_name, fingerprint),
    else (None, 0).

    Scans only the current session's manifest (a match is inherently recent — manifests
    are TTL-pruned at 48h), newest-first, so the most recent archive of an identical call
    wins and the scan stops early. A manifest hit is only returned when the actual archive
    entry agrees with it. A broken newest match invalidates the evidence.
    """
    try:
        runtime = detect_runtime()
        sid = archive_session(session_id, runtime)
        if not sid:
            return None, 0
        root = resolve_snapshot_dir()
        archive_dir = root / "tool-archive" / sid
        manifest = archive_dir / "manifest.jsonl"
        if (not manifest.is_file() or manifest.is_symlink() or archive_dir.is_symlink()
                or archive_dir.parent.is_symlink()):
            return None, 0
        from _measure.mcp_archive_tripwire import MCP_MIN_CHARS, demoted, replacement_for, single_text
        if (is_archive_exempt(tool_name) or is_live_state_tool(tool_name, include_learned=False, refresh=True)
                or demoted(root / "trends.db", tool_name)):
            return None, 0
        now = time.time()
        reset_at = context_reset_at(session_id)
        newest = None
        seen = set()
        for entry in _read_manifest_tail(manifest):
            tool_use_id = entry.get("tool_use_id")
            if tool_use_id in seen:
                if entry.get("tool_name") == tool_name and entry.get(ARGS_HASH_KEY) == fingerprint:
                    return None, 0
                continue
            seen.add(tool_use_id)
            if entry.get("tool_name") == tool_name and entry.get(ARGS_HASH_KEY) == fingerprint:
                # Newest match is too old: every older one is too, and an old
                # identical call is a deliberate re-check of live data, not a loop.
                if not _within_window(entry.get("timestamp"), now, reset_at):
                    return None, 0
                response = tool_use_id and _response(archive_dir, tool_use_id, entry, runtime)
                if not response or len(response) < MCP_MIN_CHARS:
                    return None, 0
                if newest is None:
                    newest = (tool_use_id, int(entry.get("tokens_est") or 0), response)
                elif tool_use_id != newest[0]:
                    key = newest[0]
                    if response != newest[2] or not unique_location(archive_dir, key):
                        return None, 0
                    legacy = None if pinned_key(key) else (fingerprint, response)
                    if learned(root, tool_name, legacy_pair=legacy):
                        return None, 0
                    if legacy:
                        # Older writers did not price the preview and recovery.
                        from archive_result import _breaks_cluster
                        if (single_text({"tool_response": response}) is None
                                or not replacement_for(response, key, sid, runtime, False, _breaks_cluster)):
                            return None, 0
                    return newest[:2]
        return None, 0
    except Exception as exc:
        _debug(f"manifest lookup failed ({type(exc).__name__}: {exc}); allowing call")
        return None, 0


def _log_refetch_block(session_id: str, tool_name: str, archived_id: str, saved_tokens: int,
                       denial: str = "") -> None:
    """Record a blocked re-fetch as a savings event — a denied duplicate is real tokens
    saved (the model would have re-pulled the preview, or the full result on a host
    that ignored the replacement; see _measure/refetch_credit.py).

    Lazy import + fail-open: the common allow path never pays for the SQLite dependency,
    and a logging failure can never turn into a wedged tool call. (Headline-savings
    categorization is deliberately left as a separate change to the compression-category
    registry; this row is the persistent metric/audit trail of guard denies.)
    """
    if saved_tokens <= 0:
        return
    try:
        from archive_result import _log_savings_event
        session_id = archive_session(session_id, detect_runtime())
        entry = resolve_snapshot_dir() / "tool-archive" / session_id / f"{archived_id}.json"
        _log_savings_event(
            "tool_archive_refetch_block",
            saved_tokens,
            session_id=session_id or None,
            detail=f"blocked re-fetch of {tool_name} (archived {archived_id})",
            refetch=(archived_id, entry, len(denial)),
        )
    except Exception as exc:
        _debug(f"deny logging failed ({type(exc).__name__}: {exc})")


def refetch_guard() -> None:
    hook_input = read_stdin_hook_input(_STDIN_MAX_BYTES)
    if not hook_input or not isinstance(hook_input.get("tool_input"), dict):
        _emit()
        return

    tool_name = hook_input.get("tool_name", "") or ""
    # Only MCP tools loop this way; native tools (Read/Bash/…) are out of scope.
    # Live-state tools (browser, screen) return new data for the same arguments,
    # so a repeat is never a re-fetch. Checked here too, not only at archive
    # time, so manifests written by older versions cannot block them either.
    if "__" not in tool_name or is_recovery_tool(tool_name):
        _emit()
        return

    fingerprint = tool_fingerprint(tool_name, hook_input["tool_input"])
    session_id = hook_input.get("session_id", "") or ""
    archived_id, saved_tokens = _lookup_archived(session_id, tool_name, fingerprint)

    if not archived_id or not re.match(r"^[a-zA-Z0-9_-]+$", str(archived_id)):
        _emit()  # no prior identical call — allow.
        return

    runtime = detect_runtime()
    window = "--start 1536 --chars 1200" if pinned_key(archived_id) else "--chars 1200"
    command = recovery_command(archived_id, archive_session(session_id, runtime), runtime, window)
    if not command:
        _emit()
        return
    reason = f"Identical results twice. Saved window (omit range for full):\n    {command}"
    # The denial goes back into the conversation, so the credit is net of it.
    _log_refetch_block(session_id, tool_name, archived_id, saved_tokens, reason)
    _debug(f"denied re-fetch of {tool_name}; redirecting to expand {archived_id}")
    _emit(permission_decision="deny", reason=reason)


if __name__ == "__main__":
    try:
        refetch_guard()
    except Exception:
        # Absolute fail-open backstop: a broken guard must never wedge tool use.
        try:
            print(_NEUTRAL)
        except Exception:
            pass
