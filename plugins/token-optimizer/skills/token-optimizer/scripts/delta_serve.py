#!/usr/bin/env python3
"""Serve a changed-file diff instead of a full re-read (delta mode), for read_cache.

Called from read_cache's PreToolUse Read path once a diff smaller than the file
exists. It refreshes the cache entry, logs the decision and answers with a deny
plus the diff. A deny is not a read the host records, so the entry is marked
"delta_served": read_cache lets the next read of that file through to the host
(#361). Without that, hosts that refuse Edit until a Read succeeds loop.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Any, Callable

from path_privacy import safe_path


DELTA_SERVED = "delta_served"
DELTA_REREAD = "delta_read_reread"


def host_requires_successful_read() -> bool:
    """True where the host refuses Edit until a real Read succeeds."""
    try:
        from runtime_env import detect_runtime, is_cowork
        return detect_runtime() == "claude" or is_cowork()
    except Exception:
        return True


def delta_read_pending(entry: dict[str, Any], mtime_match: bool, size_match: bool) -> bool:
    """A host Read is still owed even after a range or another external edit."""
    return bool(entry.get("last_replacement_type") == DELTA_SERVED or entry.get("delta_debit_tokens"))


def post_delta_full_read_required(entry: dict[str, Any], mtime_match: bool, size_match: bool) -> bool:
    return bool(entry.get("recovery")) or (
        delta_read_pending(entry, mtime_match, size_match) and host_requires_successful_read()
    )


def reconcile(recovery, file_path, session_id, log_savings_fn):
    """A successful full retry cancels the avoided Read and costs the whole reply."""
    kind, credit, overhead = json.loads(recovery)
    name = safe_path(Path(file_path).name)
    detail = f"{name}: full reread after {kind}"
    if kind == "delta_read":
        # Preserve the historical positive-magnitude reversal contract. The
        # extra message is a separate signed loss, not another delta credit.
        costs = [["read_retry_cost", -overhead, detail, 0, overhead, "Read:" + name]] if overhead else []
        log_savings_fn(DELTA_REREAD, credit, session_id, detail,
                       compression=(0, credit, "Read:" + name), extra_rows=costs)
    elif kind == "codemap_outline":
        log_savings_fn("read_retry_cost", -(credit + overhead), session_id, detail,
                       compression=(0, credit + overhead, "Read:" + name))
    else:
        log_savings_fn(kind, -(credit + overhead), session_id, detail,
                       compression=(0, credit + overhead, "Read:" + name))


def emit_reread_debit(*, entry: dict[str, Any], file_path: str, session_id: str, log_savings_fn: Callable[..., Any]) -> int:
    """Reverse the prior delta credit once the host pays the full read it was meant to avoid."""
    debit = int(entry.get("delta_debit_tokens", 0) or 0)
    if debit <= 0:
        return 0
    entry["delta_debit_tokens"] = 0
    name = safe_path(Path(file_path).name)
    detail = f"{name}: full reread after delta"
    log_savings_fn(DELTA_REREAD, debit, session_id, detail)
    try:
        from compression_log import log_compression_event
        log_compression_event(
            feature=DELTA_REREAD,
            session_id=session_id,
            command_pattern=f"Read:{name}",
            quality_preserved=True,
            verified=True,
            tier="measured",
            detail="full reread after delta",
            original_tokens=0,
            compressed_tokens=debit,
        )
    except Exception:
        pass
    return debit


def serve_delta(
    *, file_path, entry, store, reset_epoch, session_id, mode, language, quiet,
    save_hook_context_enabled, current_stat, new_hash, safe_new_content,
    delta_text, delta_stats, old_tokens, emit_fn, log_decision_fn, log_savings_fn,
    reset_fn, estimate, within_cap,
) -> bool:
    """Only charge a complete, cheaper diff with a durable retry path."""
    gate = host_requires_successful_read()
    suffix = ("If the host refuses Edit because no full Read succeeded, read the file once more."
              if gate else "No extra full read is needed just to satisfy the host.")
    name = safe_path(Path(file_path).name)
    reason = f"{name} was edited. Showing diff. {suffix}"
    delta_tokens = estimate(reason) + estimate(delta_text)
    net_saved = old_tokens - delta_tokens
    if (mode in {"warn", "shadow"} or net_saved <= 0
            or len((reason + delta_text).encode()) >= current_stat.st_size
            or not within_cap(delta_text, save_hook_context_enabled)):
        return False
    entry["mtime_ns"] = current_stat.st_mtime_ns
    entry["size_bytes"] = current_stat.st_size
    entry["content_hash"] = new_hash
    entry["read_count"] = int(entry.get("read_count", 0) or 0) + 1
    entry["tokens_est"] = old_tokens
    entry["last_access"] = time.time()
    reset_fn(entry)
    entry["last_replacement_type"] = DELTA_SERVED
    entry["consecutive_denials"] = 1
    # Persist an uncovered version first. A broken pipe (or process death)
    # must leave the next Read free to fetch the changed bytes.
    entry.update(ranges_seen=[], delta_debit_tokens=0, recovery="")
    if not store.upsert_file_entry(file_path, entry, expected_reset_epoch=reset_epoch,
                                   delta_content=safe_new_content):
        return False
    emit_fn("deny", reason, delta_text)
    if gate:
        entry["delta_debit_tokens"] = net_saved
        entry["recovery"] = json.dumps(["delta_read", net_saved, delta_tokens])
    else:
        entry["ranges_seen"] = [[0, 0]]
    if not store.upsert_file_entry(file_path, entry, expected_reset_epoch=reset_epoch):
        return True  # Already emitted. A newer Read or reset owns the row.
    log_decision_fn(
        "block",
        file_path,
        f"delta_read_{entry['read_count']}",
        session_id,
        mode=mode,
        actual_substitution=True,
        eligible=True,
        language=language,
        reason_code="delta_diff",
        offset=0,
        limit=0,
        replacement_type="delta",
        file_tokens_est=old_tokens,
        replacement_tokens_est=delta_tokens,
        net_saved_tokens_est=net_saved,
        replacement_fingerprint=new_hash[:16],
        repeat_replacement_count=0,
        save_hook_additional_context_enabled=save_hook_context_enabled,
    )
    log_savings_fn("delta_read", net_saved, session_id,
                   f"{name}:+{delta_stats['added']}/-{delta_stats['removed']}",
                   compression=(old_tokens, delta_tokens, "Read:" + name))
    if not quiet:
        print(
            f"[Read Cache] Delta mode: {safe_path(file_path)} "
            f"(+{delta_stats['added']}/-{delta_stats['removed']}, saved~{net_saved:,})",
            file=sys.stderr,
        )
    return True
