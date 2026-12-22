#!/usr/bin/env python3
"""Token Optimizer - repeat guard for MCP results.

The PreToolUse entry point never denies. A pre-call guard cannot know the next
answer: status polling ("build running" twice, then "done") used to be denied on
the third call although its result had changed. Repeats are now handled after
the call has run (repeat_pointer, called by archive_result at PostToolUse): when
the fresh result is byte-identical to the newest archived result of the same
call inside the window, the model gets a short pointer to that archive instead
of a second copy. Nothing is withheld, and recovery is exact.

_lookup_archived (two identical archives) stays for the Hermes adapter, which
redirects only tools the user declared immutable.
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
    # Avoid importing the archive/fingerprint stack on direct PreToolUse fallback
    # invocations (refetch_guard() only drains stdin and emits _NEUTRAL).
    if __name__ != "__main__":
        from plugin_env import resolve_snapshot_dir
        from refetch_fingerprint import (
            AGENT_KEY,
            ARGS_HASH_KEY,
            agent_tag,
            REFETCH_GUARD_WINDOW_SECONDS,
            archive_session,
            is_archive_exempt,
            is_live_state_tool,
            learned,
            matches_archive,
            pinned_key,
            recovery_command,
            recovery_window,
            unique_location,
        )
        from runtime_env import detect_runtime
except Exception:
    if __name__ != "__main__":
        raise  # imported by archive_result: never exit the importer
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


def _emit() -> None:
    print(_NEUTRAL)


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


def context_reset_at(session_id):
    from session_store import context_reset_at as lookup
    return lookup(session_id)


def _guarded_archive(session_id: str, tool_name: str):
    """(runtime, sid, root, archive_dir, manifest) when a repeat of tool_name may be
    pointed at an archive: real directories, not exempt, not live-state, not demoted."""
    runtime = detect_runtime()
    sid = archive_session(session_id, runtime)
    if not sid:
        return None
    root = resolve_snapshot_dir()
    archive_dir = root / "tool-archive" / sid
    manifest = archive_dir / "manifest.jsonl"
    if (not manifest.is_file() or manifest.is_symlink() or archive_dir.is_symlink()
            or archive_dir.parent.is_symlink()):
        return None
    from _measure.mcp_archive_tripwire import demoted
    if (is_archive_exempt(tool_name) or is_live_state_tool(tool_name, include_learned=False, refresh=True)
            or demoted(root / "trends.db", tool_name)):
        return None
    return runtime, sid, root, archive_dir, manifest


def _is_rewound(entry, runtime: str, agent: str, transcript) -> bool:
    """/rewind took the earlier call out of the conversation. Claude Code only, and the main
    conversation only: a subagent's payload names its parent's transcript."""
    if runtime != "claude" or agent or not transcript:
        return False
    from read_evidence import rewound
    return rewound(transcript, entry.get("tool_use_id_raw") or entry.get("host_key") or entry.get("tool_use_id"))


def repeat_pointer(session_id: str, tool_name: str, fingerprint, response: str, current: str, agent: str = "",
                   transcript=None):
    """PostToolUse: the short pointer text when `response` is byte-identical to the
    newest archived result of the same call (tool and arguments) inside the window
    that was delivered to the same conversation (`agent`, see agent_tag). A subagent
    has not seen what the main conversation or another subagent received.

    The call has already run, so a changed answer is simply delivered. Any doubt (no
    fingerprint, outside the window, before a /clear or dropped by /rewind, an ambiguous,
    unreadable or different earlier archive) returns None and the normal preview stands. The
    command expands `current`, the archive this call just wrote and verified: the
    same bytes as the earlier one, and the newest for retention. Never raises.
    """
    try:
        found = fingerprint and _guarded_archive(session_id, tool_name)
        if not found:
            return None
        runtime, sid, _root, archive_dir, manifest = found
        now, reset_at = time.time(), context_reset_at(session_id)
        seen = set()
        for entry in _read_manifest_tail(manifest):
            tool_use_id = entry.get("tool_use_id")
            if tool_use_id == current:
                continue
            same = entry.get("tool_name") == tool_name and entry.get(ARGS_HASH_KEY) == fingerprint
            if tool_use_id in seen:
                if same:
                    return None  # one key written twice: which body is current is unknown
                continue
            seen.add(tool_use_id)
            if not same or entry.get(AGENT_KEY) != agent:
                continue
            if (not isinstance(tool_use_id, str) or not _within_window(entry.get("timestamp"), now, reset_at)
                    or _response(archive_dir, tool_use_id, entry, runtime) != response
                    or not unique_location(archive_dir, tool_use_id)
                    or _is_rewound(entry, runtime, agent, transcript)):
                return None
            command = recovery_command(current, sid, runtime, recovery_window(response)[0])
            if not command:
                return None
            return (f"[Same result as the previous identical call ({len(response):,} chars, unchanged). "
                    f"Call again for fresh data.\nSaved window (omit range for full):\n    {command}\n]")
        return None
    except Exception as exc:
        _debug(f"repeat lookup failed ({type(exc).__name__}: {exc}); delivering the preview")
        return None


def repeat_or(pointer, hook_input: dict, tool_name: str, fingerprint, response: str, current: str):
    """(text, tokens_saved) to deliver: the repeat pointer for a byte-identical repeat,
    else `pointer` (archive_result's preview replacement) unchanged.

    A repeat is credited the preview it would have shown, less the pointer, on top of
    the preview's own saving. It stays one tool_archive event, so archive_verify
    judges what this call actually delivered.
    """
    text = repeat_pointer(hook_input.get("session_id", "") or "", tool_name, fingerprint, response, current,
                          agent_tag(hook_input), hook_input.get("transcript_path"))
    if not text:
        return pointer
    from token_estimate import estimate_host_billed_tokens
    return text, pointer[1] + estimate_host_billed_tokens(pointer[0]) - estimate_host_billed_tokens(text)


def _lookup_archived(session_id: str, tool_name: str, fingerprint: str):
    """Return (tool_use_id, tokens_est) for a prior identical (tool_name, fingerprint),
    else (None, 0).

    Scans only the current session's manifest (a match is inherently recent — manifests
    are TTL-pruned at 48h), newest-first, so the most recent archive of an identical call
    wins and the scan stops early. A manifest hit is only returned when the actual archive
    entry agrees with it. A broken newest match invalidates the evidence.
    """
    try:
        found = _guarded_archive(session_id, tool_name)
        if not found:
            return None, 0
        runtime, sid, root, archive_dir, manifest = found
        from _measure.mcp_archive_tripwire import MCP_MIN_CHARS, replacement_for, single_text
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
            if (entry.get("tool_name") == tool_name and entry.get(ARGS_HASH_KEY) == fingerprint
                    and not entry.get(AGENT_KEY)):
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


def refetch_guard() -> None:
    """PreToolUse: always allow (see module doc). Drains stdin so the host never blocks on the pipe."""
    read_stdin_hook_input(_STDIN_MAX_BYTES)
    _emit()


if __name__ == "__main__":
    try:
        refetch_guard()
    except Exception:
        # Absolute fail-open backstop: a broken guard must never wedge tool use.
        try:
            print(_NEUTRAL)
        except Exception:
            pass
