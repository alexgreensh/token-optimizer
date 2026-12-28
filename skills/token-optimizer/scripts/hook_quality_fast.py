"""Thin compatibility adapter for canonical measure-free quality evaluation.

Delegates all production scoring and cache transitions to ``hook_quality.py``
(the single canonical implementation — the old alternate ``_compute_score``
has been removed so no diverging scorer exists). Retains ``scan_incremental``
for existing incremental-scanner unit tests. Python 3.9 compatible.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, Optional

import hook_quality
import hook_state_markers

_ANCHOR_BYTES = 4096
_MAX_LINE_BYTES = 16 * 1024 * 1024
_COMPACT_MARKERS = (b"compact_boundary", b"context_management", b'"compaction"')


def _anchor_hash(fh, offset: int) -> str:
    if offset <= 0:
        return ""
    start = max(0, offset - _ANCHOR_BYTES)
    fh.seek(start)
    return hashlib.sha256(fh.read(offset - start)).hexdigest()


def _empty_state() -> dict[str, Any]:
    return {
        "v": 1,
        "offset": 0,
        "device": 0,
        "inode": 0,
        "anchor": "",
        "total_entries": 0,
        "tool_calls": 0,
        "error_results": 0,
        "compactions": 0,
        "total_input": 0,
        "cache_read": 0,
        "assistant_turns": 0,
        "user_turns": 0,
    }


def scan_incremental(transcript_path: str, previous_state: Optional[dict] = None) -> dict:
    """Incrementally scan transcript counters with (dev, ino, offset, 4KB anchor) validation."""
    state = _empty_state()
    if not transcript_path or not os.path.isfile(transcript_path):
        return state
    try:
        with open(transcript_path, "rb") as fh:
            st = os.fstat(fh.fileno())
            size = st.st_size
            resumed = False
            if isinstance(previous_state, dict) and previous_state.get("v") == 1:
                try:
                    prev_off = int(previous_state.get("offset", -1))
                    if (
                        0 <= prev_off <= size
                        and int(previous_state.get("device", -1)) == st.st_dev
                        and int(previous_state.get("inode", -1)) == st.st_ino
                        and _anchor_hash(fh, prev_off) == str(previous_state.get("anchor", ""))
                    ):
                        state = dict(previous_state)
                        resumed = True
                except (ValueError, TypeError, OSError):
                    resumed = False

            offset = int(state["offset"]) if resumed else 0
            if offset < size:
                fh.seek(offset)
                line_memo: dict[bytes, tuple[int, int, int, int, int, int, int, int]] = {}
                while True:
                    line_start = fh.tell()
                    raw = fh.readline(_MAX_LINE_BYTES + 1)
                    if not raw:
                        break
                    if len(raw) > _MAX_LINE_BYTES:
                        while raw and not raw.endswith(b"\n"):
                            raw = fh.readline(65536)
                        if not raw.endswith(b"\n"):
                            fh.seek(line_start)
                            break
                        offset = fh.tell()
                        continue
                    if not raw.endswith(b"\n"):
                        fh.seek(line_start)
                        break
                    offset = fh.tell()
                    cached_delta = line_memo.get(raw) if len(raw) <= 65536 else None
                    if cached_delta is not None:
                        e_d, u_d, a_d, tc_d, er_d, cp_d, ti_d, cr_d = cached_delta
                    else:
                        stripped = raw.strip()
                        if not stripped:
                            continue
                        try:
                            rec = json.loads(stripped)
                        except ValueError:
                            continue
                        if not isinstance(rec, dict):
                            continue
                        e_d = 1
                        u_d = a_d = tc_d = er_d = cp_d = ti_d = cr_d = 0
                        rtype = rec.get("type")
                        if rtype == "user":
                            u_d = 1
                        elif rtype == "assistant":
                            a_d = 1
                        elif rtype == "system" and rec.get("subtype") == "compact_boundary":
                            cp_d = 1
                        elif rtype == "response_item":
                            pl = rec.get("payload")
                            if isinstance(pl, dict):
                                pt = pl.get("type")
                                if pt in ("function_call", "custom_tool_call"):
                                    tc_d += 1
                                elif pt == "message":
                                    if pl.get("role") == "user":
                                        u_d = 1
                                    elif pl.get("role") == "assistant":
                                        a_d = 1
                        msg = rec.get("message")
                        if isinstance(msg, dict):
                            usage = msg.get("usage")
                            if isinstance(usage, dict):
                                inp = usage.get("input_tokens") or 0
                                cr = usage.get("cache_read_input_tokens") or 0
                                cc = usage.get("cache_creation_input_tokens") or 0
                                if isinstance(inp, (int, float)) and inp > 0:
                                    ti_d += int(inp)
                                if isinstance(cr, (int, float)) and cr > 0:
                                    ti_d += int(cr)
                                    cr_d += int(cr)
                                if isinstance(cc, (int, float)) and cc > 0:
                                    ti_d += int(cc)
                            content = msg.get("content")
                            if isinstance(content, list):
                                for blk in content:
                                    if not isinstance(blk, dict):
                                        continue
                                    bt = blk.get("type")
                                    if bt == "tool_use":
                                        tc_d += 1
                                    elif bt == "tool_result" and blk.get("is_error"):
                                        er_d += 1
                        if any(m in stripped for m in _COMPACT_MARKERS):
                            if rec.get("subtype") != "compact_boundary" and isinstance(msg, dict) and msg.get("context_management"):
                                cp_d += 1
                        if len(raw) <= 65536:
                            if len(line_memo) >= 64:
                                line_memo.clear()
                            line_memo[raw] = (e_d, u_d, a_d, tc_d, er_d, cp_d, ti_d, cr_d)
                    state["total_entries"] += e_d
                    state["user_turns"] += u_d
                    state["assistant_turns"] += a_d
                    state["tool_calls"] += tc_d
                    state["error_results"] += er_d
                    state["compactions"] += cp_d
                    state["total_input"] += ti_d
                    state["cache_read"] += cr_d
            state["offset"] = offset
            state["device"] = st.st_dev
            state["inode"] = st.st_ino
            state["anchor"] = _anchor_hash(fh, offset)
    except OSError:
        pass
    return state


def update_quality_cache(
    session_id: str,
    transcript_path: str = "",
    *,
    force: bool = False,
    post_compact: bool = False,
    warn: bool = False,
    warn_threshold: int = 70,
    quiet: bool = True,
    runtime: str = "",
) -> dict:
    """Delegate directly to canonical ``hook_quality.update_quality_cache``."""
    return hook_quality.update_quality_cache(
        session_id,
        transcript_path,
        force=force,
        post_compact=post_compact,
        warn=warn,
        warn_threshold=warn_threshold,
        quiet=quiet,
        runtime=runtime,
    )


def handle_cli(script_args: list[str], payload: Optional[dict] = None) -> int:
    """Entry point for ``measure.py quality-cache --force --quiet`` (PostCompact)."""
    if payload is None:
        payload = hook_state_markers.read_stdin_json(65536)
    sid = str(payload.get("session_id") or os.environ.get("CLAUDE_SESSION_ID") or "").strip()
    tpath = str(payload.get("transcript_path") or "").strip()
    event = str(payload.get("hook_event_name") or "").strip()
    force = "--force" in script_args
    quiet = "--quiet" in script_args
    warn = "--warn" in script_args
    post_compact = event == "PostCompact" or (force and quiet and not warn)
    hook_quality.update_quality_cache(
        sid,
        tpath,
        force=force,
        post_compact=post_compact,
        warn=warn,
        quiet=quiet,
    )
    return 0
