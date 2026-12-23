"""Match an allowed Read to its actual result before marking any bytes seen."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import stat
import time

from delta_diff import MAX_CONTENT_CACHE_BYTES, content_hash, is_delta_eligible
from reset_epoch import _reset_replacement_state, snapshot_reset_epoch
from token_estimate import estimate_file_tokens, estimate_tokens, estimate_tokens_from_bytes

# Cost of identity checks is bounded even on generated files and special paths.
MAX_SNAPSHOT = 1024 * 1024


def version(info):
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def snapshot(path, info, max_bytes=MAX_SNAPSHOT):
    if not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
        return None
    with open(path, "rb") as source:
        data = source.read(info.st_size + 1)
        # Without ctime: on Windows an open file has another one than its path (Python 3.12+).
        # The path's own ctime is compared below, after the read.
        if len(data) != info.st_size or version(os.fstat(source.fileno()))[:4] != version(info)[:4]:
            return None
    if version(os.stat(path)) != version(info) or b"\0" in data:
        return None
    return data.decode("utf-8")


def pending(tool_id, offset, limit, info):
    return json.dumps([tool_id, offset, limit, version(info)], separators=(",", ":"))


def _attempts(entry):
    """Read both single tickets and overlapping attempts at one recovery."""
    raw = entry.get("pending_read")
    if raw and raw.startswith("{"):
        return json.loads(raw)["tickets"]
    return [raw] if raw and raw != "legacy" else []


def track_attempt(entry, ticket):
    if not (entry.get("recovery") or entry.get("delta_debit_tokens")):
        return ticket
    # A slice cannot discharge a full retry or replace its evidence.
    current = json.loads(ticket)[3]
    keep = []
    for other in _attempts(entry):
        tool_id, offset, limit, issued = json.loads(other)
        if tool_id and not offset and not limit and issued == current and other != ticket:
            keep.append(other)
    return json.dumps({"tickets": keep + [ticket]}, separators=(",", ":")) if keep else ticket


def _failed(response):
    return response.get("success") is False or any(response.get(k) for k in (
        "error", "is_error", "isError", "truncated", "isTruncated", "interrupted"
    ))


def _result_text(response):
    if isinstance(response, str):
        return response
    if not isinstance(response, dict) or _failed(response):
        return None
    if "file" in response:
        return _result_text(response["file"])
    text = response.get("content", response.get("text"))
    if isinstance(text, list) and len(text) == 1:
        return _result_text(text[0])
    return text if isinstance(text, str) else None


def _delivered(text, output, offset, limit):
    start = max(0, offset - 1)
    if offset or limit:
        lines = text.splitlines(keepends=True)
        text = "".join(lines[start:start + limit] if limit else lines[start:])
    if not text or not output:
        return False
    # The host can omit the final newline or render Read's line-number gutter.
    if output == text or (text.endswith("\n") and output == text[:-1]):
        return True
    if "\r\n" in text:
        normalized = text.replace("\r\n", "\n")
        if output == normalized or (normalized.endswith("\n") and output == normalized[:-1]):
            return True
    rendered = output.splitlines()
    lines = text.splitlines()
    if len(rendered) != len(lines):
        return False
    for number, (line, actual) in enumerate(zip(lines, rendered), start + 1):
        prefix, arrow, value = actual.partition("→")
        if not arrow or prefix.strip() != str(number) or value != line:
            return False
    return True


def confirm_read(payload, store=None):
    """Consume the matching attempt once. Missing/partial/error results fail open."""
    event = payload.get("hook_event_name") or payload.get("hookEventName") or "PostToolUse"
    if payload.get("tool_name") != "Read" or event != "PostToolUse":
        return
    # A post hook cannot infer the issuing epoch from today's session state.
    # Without a host call ID a delayed result could match a post-reset retry.
    if _failed(payload) or not str(payload.get("tool_use_id") or "").strip():
        return
    output = _result_text(payload.get("tool_response"))
    args = payload.get("tool_input") or {}
    sid = str(payload.get("agent_id") or payload.get("session_id") or "")
    if not output or not sid or sid == "unknown" or not isinstance(args, dict) or not args.get("file_path"):
        return
    if store is None or sid != payload.get("session_id"):
        from session_store import SessionStore
        from contextlib import closing
        with closing(SessionStore(sid, busy_timeout_ms=0)) as owned:
            return _confirm(owned, payload, sid, output, args)
    return _confirm(store, payload, sid, output, args)


def _confirm(store, payload, sid, output, args):
    path = str(Path(args["file_path"]).resolve())
    epoch = snapshot_reset_epoch(store)
    entry = store.get_file_entry(path)
    if not entry or not entry.get("pending_read"):
        return
    offset, limit = int(args.get("offset") or 0), int(args.get("limit") or 0)
    tool_id = str(payload.get("tool_use_id") or "")
    info = os.stat(path)
    ticket = pending(tool_id, offset, limit, info)
    attempts = _attempts(entry)
    if ticket not in attempts:
        return
    full = not offset and not limit
    recovery = entry.get("recovery") if full else None
    cap = MAX_SNAPSHOT
    if info.st_size > cap and recovery:
        from big_noncode_read import FEATURE_NAME, MAX_BYTES
        if json.loads(recovery)[0] == FEATURE_NAME:
            cap = MAX_BYTES
    text = snapshot(path, info, cap)
    if text is None or not _delivered(text, output, offset, limit):
        return

    digest = content_hash(text)
    ranges = entry["ranges_seen"] if digest == entry.get("content_hash") else []
    if not isinstance(ranges, list):
        ranges = []
    if full:
        ranges = [[0, 0]]
    elif [0, 0] not in ranges and [offset, limit] not in ranges:
        ranges = (ranges + [[offset, limit]])[-20:]
    if full and not recovery and entry.get("delta_debit_tokens"):
        # Old ledgers only recorded the avoided amount, not message cost.
        recovery = json.dumps(["delta_read", entry["delta_debit_tokens"], 0])
    if recovery:
        # Delivery is proven now. The session DB can be busy or reset before
        # coverage commits. Publish (or queue) the debit independently, using
        # the same receipt for concurrent confirmations and later retries.
        import delta_serve
        from functools import partial
        from read_cache import _log_savings_event
        receipt = entry.get("recovery_id") or entry["revision"]
        delta_serve.reconcile(recovery, path, sid, partial(_log_savings_event, receipt=receipt))
    remaining = ""
    if full:
        _reset_replacement_state(entry)
        entry.update(delta_debit_tokens=0, recovery="")
    elif len(attempts) > 1:
        attempts.remove(ticket)
        remaining = json.dumps({"tickets": attempts}, separators=(",", ":"))
    entry.update(
        _expected_pending=entry["pending_read"], pending_read=remaining, ranges_seen=ranges,
        content_hash=digest, size_bytes=info.st_size, mtime_ns=info.st_mtime_ns,
        tokens_est=estimate_file_tokens(
            path, size_bytes=info.st_size,
            content=None if info.st_size > MAX_SNAPSHOT else (text if [0, 0] in ranges else output),
        ),
        last_access=time.time(),
    )
    try:
        if not store.upsert_file_entry(path, entry, expected_reset_epoch=epoch):
            return
    except sqlite3.OperationalError:
        return  # No new coverage. A later full Read can safely confirm again.
    # The file row's digest binds a cached snapshot to the delivered version.
    # A crash or competing write between the two can only cause a cache miss.
    cached = store.get_cached_content(path)
    if cached and cached["content_hash"] != digest:
        store.delete_cached_content(path)
        cached = None
    if full and info.st_size <= MAX_CONTENT_CACHE_BYTES and is_delta_eligible(path):
        try:
            from hook_state_markers import fast_v5_flag as _v5_flag
        except ImportError:
            from plugin_env import is_v5_flag_enabled as _v5_flag
        if not cached and _v5_flag("v5_delta_mode", "TOKEN_OPTIMIZER_READ_CACHE_DELTA", default=True):
            from credential_patterns import redact_credentials
            safe = redact_credentials(text)
            if safe is not None:
                store.upsert_cached_content(path, safe, content_hash(safe))
    if store.claim_hint_follow(path):
        from read_cache import _log_savings_event, _HINT_FOLLOW_AVOIDED_TOKENS, safe_path
        _log_savings_event("hint_followed", _HINT_FOLLOW_AVOIDED_TOKENS, sid,
                           "hint->read: " + safe_path(os.path.basename(path)))
