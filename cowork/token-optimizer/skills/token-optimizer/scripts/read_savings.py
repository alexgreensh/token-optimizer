"""Persist a Read decision and its compression evidence in one short transaction.

Contended writers leave a private ticket. A subsequent Read replays a bounded
batch, with a receipt in the same transaction as the events so a crash between
commit and unlink cannot duplicate a credit or debit.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import uuid

_BATCH = 8


def _enqueue(directory, event):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / (uuid.uuid4().hex + ".tmp")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(event, stream)
    path.replace(path.with_suffix(".json"))


def _integer(value):
    return type(value) is int and -(2**63) <= value < 2**63


def _text(value):
    if not isinstance(value, str):
        return False
    try:
        value.encode("utf-8")
        return True
    except UnicodeError:
        return False


def _valid(event):
    """Only replay values the SQLite bindings can represent."""
    if not isinstance(event, dict) or not all(_text(event.get(key)) for key in
                                             ("timestamp", "session", "model", "origin")):
        return False
    if "uuid" not in event or (event["uuid"] is not None and not _text(event["uuid"])):
        return False
    if event.get("receipt") is not None and not _text(event["receipt"]):
        return False
    if not _integer(event.get("unjoinable")) or event["unjoinable"] not in (0, 1):
        return False
    if not isinstance(event.get("rows"), list) or not event["rows"]:
        return False
    for row in event["rows"]:
        if not isinstance(row, list) or len(row) not in (3, 6):
            return False
        if not (_text(row[0]) and _integer(row[1]) and _text(row[2])):
            return False
        if len(row) == 6 and not (_integer(row[3]) and _integer(row[4]) and _text(row[5])):
            return False
    return True


def _quarantine(path):
    try:
        path.replace(path.with_suffix(".invalid"))
    except OSError:
        pass


def _pending(directory):
    batch = []
    scanned = 0
    try:
        with os.scandir(directory) as tickets:
            for item in tickets:
                if not item.name.endswith(".json") or not item.is_file(follow_symlinks=False):
                    continue
                path = Path(item.path)
                scanned += 1
                try:
                    event = json.loads(path.read_text(encoding="utf-8"))
                    if _valid(event):
                        batch.append((path, event))
                    else:
                        _quarantine(path)
                except (ValueError, RecursionError):
                    _quarantine(path)
                except OSError:
                    pass
                if scanned >= _BATCH:
                    break
    except OSError:
        pass
    return batch


def _insert(conn, event):
    from compression_log import _COMPRESSION_SCHEMA
    # Independent PostToolUse calls may confirm the same recovery, including
    # after a session-store lock. Claim once alongside all its signed rows.
    if event.get("receipt"):
        conn.execute("CREATE TABLE IF NOT EXISTS read_savings_receipts (ticket TEXT PRIMARY KEY)")
        claimed = conn.execute("INSERT OR IGNORE INTO read_savings_receipts VALUES (?)",
                               ("retry:" + event["receipt"],))
        if not claimed.rowcount:
            return
    for row in event["rows"]:
        kind, tokens, detail = row[:3]
        # Keep the existing fallback until session-model repricing can join
        # this event. Never scan transcripts or load measure on a Read.
        provisional_usd = tokens * 3.0 / 1_000_000
        cursor = conn.execute(
            "INSERT INTO savings_events "
            "(timestamp,event_type,tokens_saved,cost_saved_usd,session_id,session_uuid,"
            "detail,model,unjoinable,origin) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (event["timestamp"], kind, tokens, provisional_usd, event["session"], event["uuid"],
             detail, event["model"], event["unjoinable"], event["origin"]),
        )
        if cursor.rowcount != 1 or not conn.execute(
            "SELECT 1 FROM savings_events WHERE rowid=?", (cursor.lastrowid,)
        ).fetchone():
            raise sqlite3.IntegrityError("Read event missing")
        if len(row) == 3:
            continue
        original, compressed, command = row[3:]
        conn.execute(_COMPRESSION_SCHEMA)
        columns = {col[1] for col in conn.execute("PRAGMA table_info(compression_events)")}
        for column in ("session_uuid", "model", "tier", "origin"):
            if column not in columns:
                conn.execute(f"ALTER TABLE compression_events ADD COLUMN {column} TEXT")
        conn.execute(
            "INSERT INTO compression_events (timestamp,session_id,session_uuid,feature,"
            "command_pattern,original_tokens,compressed_tokens,compression_ratio,"
            "quality_preserved,verified,detail,model,tier,origin) "
            "VALUES (?,?,?,?,?,?,?,?,1,1,?,?,'measured',?)",
            (event["timestamp"], event["session"], event["uuid"], kind, command, original,
             compressed, round(1 - compressed / original, 4) if original else 0,
             detail, event["model"], event["origin"]),
        )


def publish(db, schema, ensure_columns, event=None, *, transaction=None):
    """Replay on the next Read, even when that Read produces no new savings."""
    if transaction is not None:
        # The code-map resolver owns the transaction and its retry evidence.
        transaction.execute(schema)
        ensure_columns(transaction)
        _insert(transaction, event)
        return True
    db = Path(db)
    directory = db.parent / "read-savings-pending"
    batch = _pending(directory)
    if event is None and not batch:
        return False
    conn = None
    committed = False
    try:
        db.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        conn = sqlite3.connect(str(db), timeout=0)
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(schema)
        ensure_columns(conn)
        if event is not None:
            _insert(conn, event)
        if batch:
            conn.execute("CREATE TABLE IF NOT EXISTS read_savings_receipts (ticket TEXT PRIMARY KEY)")
            for path, queued in batch:
                # A concurrent drainer can have finished while we waited.
                if not path.exists():
                    continue
                conn.execute("SAVEPOINT replay")
                try:
                    claimed = conn.execute(
                        "INSERT OR IGNORE INTO read_savings_receipts VALUES (?)", (path.name,)
                    )
                    if claimed.rowcount:
                        _insert(conn, queued)
                except (sqlite3.IntegrityError, sqlite3.DataError, ValueError, OverflowError):
                    conn.execute("ROLLBACK TO replay")
                    _quarantine(path)
                conn.execute("RELEASE replay")
        conn.commit()
        committed = True
        if batch:
            for path, _ in batch:
                path.unlink(missing_ok=True)
            conn.executemany("DELETE FROM read_savings_receipts WHERE ticket=?",
                             [(path.name,) for path, _ in batch])
            conn.commit()
    except Exception:
        if event is not None and not committed:
            try:
                _enqueue(directory, event)
            except OSError:
                pass
    finally:
        if conn is not None:
            conn.close()
    return committed
