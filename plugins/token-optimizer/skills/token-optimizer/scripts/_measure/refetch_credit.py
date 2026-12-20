"""Denied requests are opportunities only. Charge the reason the host shows.

The guard persists the old opportunity estimate for diagnostics. Neither it
nor its projected rereads belongs in a counted view.
"""
from datetime import datetime
import json
import os
import sqlite3
from pathlib import Path


_BUSY = object()


def _charge(conn, stamp, session, key, tokens):
    conn.execute("INSERT INTO savings_events (timestamp,event_type,tokens_saved,"
                 "cost_saved_usd,session_id,detail) VALUES (?,'refetch_denial',?,0,?,?),"
                 "(?,'expand_round_trip',0,0,?,?)",
                 (stamp, -tokens, session, key + " unpriced",
                  stamp, session, key + " (refetch_denial) round_trip_unknown"))


def _defer(db, stamp, session, key, tokens):
    # The tool decision must never wait for a dashboard writer.
    directory = Path(db).with_suffix(".refetch")
    directory.mkdir(mode=0o700, exist_ok=True)
    receipt = directory / os.urandom(16).hex()
    with receipt.open("x", encoding="utf-8") as fp:
        json.dump([stamp, session, key, tokens], fp)
    receipt.rename(receipt.with_suffix(".pending"))


def drain(conn):
    """Replay committed receipts once, even if two reports refresh together."""
    if conn.in_transaction:
        return
    path = conn.execute("PRAGMA database_list").fetchone()[2]
    if not path:
        return
    directory = Path(path).with_suffix(".refetch")
    if not directory.is_dir() or directory.is_symlink():
        return
    for receipt in directory.glob("*.pending"):
        try:
            if receipt.is_symlink() or not receipt.is_file():
                continue
            stamp, session, key, tokens = json.loads(receipt.read_text(encoding="utf-8"))
            if type(tokens) is not int or not 0 < tokens < 2**63:
                continue
            key += " receipt=" + receipt.stem
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                if not conn.execute("SELECT 1 FROM savings_events WHERE event_type='refetch_denial' "
                                    "AND timestamp=? AND detail IN (?,?)", (stamp, key, key + " unpriced")).fetchone():
                    _charge(conn, stamp, session, key, int(tokens))
            receipt.unlink()
        except (OSError, TypeError, ValueError):
            continue


def _recorded(trends_db, session_id, tool_use_id, denial=0):
    import archive_verify
    from refetch_fingerprint import pinned_key

    conn = None
    stamp = datetime.now().isoformat()
    try:
        mode = "rwc" if denial else "ro"
        conn = sqlite3.connect(Path(trends_db).resolve().as_uri() + "?mode=" + mode, uri=True, timeout=0)
        if denial:
            from archive_result import _SAVINGS_SCHEMA
            conn.execute(_SAVINGS_SCHEMA)
            _charge(conn, stamp, session_id, tool_use_id, denial)
            conn.commit()
            denial = 0
        if pinned_key(tool_use_id):
            return conn.execute(f"SELECT v.pointer_chars, v.verdict FROM {archive_verify.TABLE} v "
                                "JOIN archive_verification_keys k USING(session_id,tool_use_id) "
                                "WHERE k.session_id=? AND k.archive_id=?", (session_id, tool_use_id)).fetchone()
        return conn.execute(f"SELECT pointer_chars, verdict FROM {archive_verify.TABLE} "
                            "WHERE session_id = ? AND tool_use_id = ?", (session_id, tool_use_id)).fetchone()
    except (sqlite3.Error, OSError, ValueError):
        if denial:
            try:
                _defer(trends_db, stamp, session_id, tool_use_id, denial)
            except OSError:
                pass
            return _BUSY
        return None
    finally:
        if conn is not None:
            conn.close()


def _rebuilt_chars(entry_path, tool_use_id):
    from refetch_fingerprint import expand_command

    from .mcp_archive_tripwire import structured_preview
    response = json.loads(entry_path.read_text(encoding="utf-8"))["response"]
    footer = "\n\n[Full result archived: saved to disk, not lost.\n" + expand_command(tool_use_id) + "\n]"
    return len(structured_preview(response)) + len(footer)


def credit(trends_db, session_id, tool_use_id, entry_path, full_tokens, chars_per_token, denial_chars=0):
    """Return the legacy opportunity only, independently of the signed charge."""
    row = _recorded(trends_db, session_id, tool_use_id, int(denial_chars / chars_per_token))
    if row is _BUSY:
        return 0
    if row and row[1] == "full":
        kept = full_tokens
    else:
        chars = row[0] if row and row[0] else _rebuilt_chars(entry_path, tool_use_id)
        kept = min(full_tokens, int(chars / chars_per_token))
    from .mcp_archive_tripwire import RECOVERY_TOKENS
    return max(0, kept - int(denial_chars / chars_per_token) - RECOVERY_TOKENS)
