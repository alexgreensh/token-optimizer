"""Hook fast-path early-exit and monotonic time box (SPEC-hook-fastpath).

Pure stdlib (os, time, pathlib) so importing this module costs <1 ms and never
pulls in sqlite3, session_store, archive_result, or bash_compress.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any

DEFAULT_COMPRESSION_BUDGET_S = 1.5
_QUALITY_THROTTLE_S = 120.0
ARCHIVE_THRESHOLD = 4096


def below_archive_threshold(payload):
    """Conservative bound for the common flat result. MCP also tracks cap hits."""
    if "__" in str(payload.get("tool_name", "")):
        return False
    value = payload.get("tool_response", "")
    if isinstance(value, str):
        return len(value) < ARCHIVE_THRESHOLD
    if not isinstance(value, dict):
        return False
    # With any populated text field the archiver uses these fields alone,
    # plus at most three labels and six double newlines. Nested results and
    # the JSON fallback need the real normalizer.
    values = [value.get(key, "") for key in
              ("stdout", "stderr", "error", "text", "output", "result", "content")]
    return (all(isinstance(v, str) for v in values) and any(values)
            and sum(map(len, values)) + 40 < ARCHIVE_THRESHOLD)


class BudgetExceeded(Exception):
    """Raised when in-process compression or verification exceeds its time box."""


class MonotonicBudget:
    """In-process monotonic deadline checked at line-batch granularity."""

    __slots__ = ("deadline",)

    def __init__(self, seconds: float = DEFAULT_COMPRESSION_BUDGET_S) -> None:
        self.deadline = time.monotonic() + max(0.01, float(seconds))

    def check(self, index: int = 0, stride: int = 64) -> None:
        if stride <= 1 or (index % stride) == 0:
            if time.monotonic() > self.deadline:
                raise BudgetExceeded("compression time box exceeded")


def _quality_throttle_due(session_id: str, snapshot_dir: Path | None) -> bool:
    """True if quality-cache file exists and is older than _QUALITY_THROTTLE_S.

    If no cache file exists yet, throttle-only mode is a guaranteed no-op
    (see test_throttle_only_cache_miss_never_parses_transcript), so return False.
    """
    if not snapshot_dir or not session_id:
        return False
    try:
        qfile = snapshot_dir / f"quality-cache-{session_id}.json"
        if not qfile.is_file():
            return False
        age = time.time() - qfile.stat().st_mtime
        return age >= _QUALITY_THROTTLE_S
    except OSError:
        return False


def _resolve_snapshot_dir() -> Path | None:
    env_dir = os.environ.get("TOKEN_OPTIMIZER_SNAPSHOT_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    pdata = os.environ.get("CLAUDE_PLUGIN_DATA", "").strip() or os.environ.get("TOKEN_OPTIMIZER_PLUGIN_DATA", "").strip()
    if pdata:
        return Path(pdata)
    return Path.home() / ".claude" / "token-optimizer"


def can_early_exit_posttooluse(
    hook_input: dict,
    snapshot_dir: Path | None = None,
    *,
    only_throttle_matches: bool = False,
) -> bool:
    """Return True only when PostToolUse is provably a no-op.

    The runner's sole proven no-op is a tool whose only matching handler is the
    quality-cache throttle tick, with no tick due. Every tool that matches
    context_intel (Bash, Edit, Write, Read, ...) always records an activity row,
    and Edit-family tools always invalidate the read cache, so neither may skip.
    The caller states the matcher result via ``only_throttle_matches``; without
    it this returns False.
    """
    if not only_throttle_matches or not isinstance(hook_input, dict):
        return False
    if hook_input.get("hook_event_name") == "PostToolUseFailure":
        return False
    if os.environ.get("TOKEN_OPTIMIZER_COVERAGE_FUNNEL", "").strip() == "1":
        return False
    session_id = str(hook_input.get("session_id") or "")
    sdir = snapshot_dir if snapshot_dir is not None else _resolve_snapshot_dir()
    return not _quality_throttle_due(session_id, sdir)


def skip_posttooluse(pending_names: list[str], hook_input: dict) -> bool:
    """Runner entry: skip ONLY when the quality-throttle tick is the sole
    matching handler and it is provably not due. Any tool that reaches
    context_intel, archive, compression or invalidation always does real work."""
    if list(pending_names) != ["quality-cache --throttle-only"]:
        return False
    return can_early_exit_posttooluse(hook_input, only_throttle_matches=True)


def copy_saved_entry(payload: dict[str, Any], sid: str) -> bool:
    """Reuse the entry bash_compress_hook just saved as <tool_use_id>.json (no second redaction).

    Only a save of this whole output counts. A replacement that saved nothing, or
    saved a part, returns False and the caller archives the output normally.
    """
    ar_mod = sys.modules.get("archive_result")
    src_entry = getattr(ar_mod, "_LAST_ARCHIVE_ENTRY", None)
    tuid = str(payload.get("tool_use_id") or "")
    resp = payload.get("tool_response")
    stdout = resp.get("stdout") if isinstance(resp, dict) else resp
    if not (tuid and sid and src_entry is not None and isinstance(stdout, str)):
        return False
    if isinstance(resp, dict) and resp.get("stderr"):
        return False
    try:
        copy = json.loads(src_entry.read_bytes())
        if copy.get("original_chars") != len(stdout) or src_entry.parent.name != sid:
            return False
        # The copy is a convenience: only the entry the pointer names is protected.
        copy.pop("protected", None)
        copy["tool_use_id"] = safe_key = ar_mod._safe_archive_key(tuid)
        dst_entry = src_entry.parent / f"{safe_key}.json"
        if dst_entry != src_entry and not dst_entry.exists():
            ar_mod._atomic_write_json(dst_entry, copy)
        return True
    except Exception:
        return False
