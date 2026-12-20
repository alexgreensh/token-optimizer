"""What a blocked re-fetch really kept out of the conversation.

The archive hook would have replaced the repeated result with a preview, so the
preview is the saving. When the transcript shows that the host ignored the
replacement, the whole result would have come back, and it all counts. The
denial itself goes back into the conversation, so its size comes off.
"""
import json
import sqlite3
from pathlib import Path


def _recorded(trends_db, session_id, tool_use_id, conn=None):
    import archive_verify
    from refetch_fingerprint import pinned_key

    own = conn is None
    try:
        if own:
            conn = sqlite3.connect(Path(trends_db).resolve().as_uri() + "?mode=ro", uri=True, timeout=0)
        if pinned_key(tool_use_id):
            row = conn.execute(f"SELECT v.pointer_chars, v.verdict, v.tool_use_id FROM {archive_verify.TABLE} v "
                               "JOIN archive_verification_keys k USING(session_id,tool_use_id) "
                               "WHERE k.session_id=? AND k.archive_id=?", (session_id, tool_use_id)).fetchone()
            if not row or row[1] is not None or own:
                return row[:2] if row else None
            # The host can append the second result after PostToolUse returns.
            # Resolve just that delivery in the denial's existing transaction.
            try:
                if not archive_verify._judge(conn, session_id, 1, inline=True, host_id=row[2]):
                    return row[:2]
            except (OSError, TypeError, ValueError):
                return row[:2]
            tool_use_id = row[2]
        return conn.execute(f"SELECT pointer_chars, verdict FROM {archive_verify.TABLE} "
                            "WHERE session_id = ? AND tool_use_id = ?", (session_id, tool_use_id)).fetchone()
    except (sqlite3.Error, OSError, ValueError):
        return None
    finally:
        if own and conn is not None:
            conn.close()


def _rebuilt_chars(entry_path, tool_use_id):
    from refetch_fingerprint import expand_command

    from .mcp_archive_tripwire import structured_preview
    response = json.loads(entry_path.read_text(encoding="utf-8"))["response"]
    footer = "\n\n[Full result archived: saved to disk, not lost.\n" + expand_command(tool_use_id) + "\n]"
    return len(structured_preview(response)) + len(footer)


def credit(trends_db, session_id, tool_use_id, entry_path, full_tokens, chars_per_token, denial_chars=0, *, conn=None):
    """Tokens to log for one blocked re-fetch: what it displaced, never above the
    archived size, less the denial the model receives instead, never below zero."""
    row = _recorded(trends_db, session_id, tool_use_id, conn)
    if row and row[1] == "full":
        kept = full_tokens
    else:
        chars = row[0] if row and row[0] else _rebuilt_chars(entry_path, tool_use_id)
        kept = min(full_tokens, int(chars / chars_per_token))
    from .mcp_archive_tripwire import RECOVERY_TOKENS
    return max(0, kept - int(denial_chars / chars_per_token) - RECOVERY_TOKENS)
