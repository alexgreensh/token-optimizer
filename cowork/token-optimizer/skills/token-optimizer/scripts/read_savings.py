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

BUSY_MS = 50
_BATCH = 8


def _enqueue(directory, event):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / (uuid.uuid4().hex + ".tmp")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(event, stream)
    path.replace(path.with_suffix(".json"))


def _pending(directory):
    batch = []
    try:
        with os.scandir(directory) as tickets:
            for item in tickets:
                if not item.name.endswith(".json") or not item.is_file(follow_symlinks=False):
                    continue
                path = Path(item.path)
                try:
                    event = json.loads(path.read_text(encoding="utf-8"))
                    if (isinstance(event, dict) and
                            {"rows", "timestamp", "session", "uuid", "unjoinable", "model", "origin"} <= event.keys()
                            and isinstance(event["rows"], list)
                            and all(isinstance(row, list) and len(row) in (3, 6) for row in event["rows"])):
                        batch.append((path, event))
                except (OSError, ValueError):
                    continue
                if len(batch) >= _BATCH:
                    break
    except OSError:
        pass
    return batch


def _insert(conn, event):
    from compression_log import _COMPRESSION_SCHEMA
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


def publish(db, schema, ensure_columns, event=None, *, wait_ms=BUSY_MS):
    """Replay on the next Read, even when that Read produces no new savings."""
    db = Path(db)
    directory = db.parent / "read-savings-pending"
    batch = _pending(directory)
    if event is None and not batch:
        return False
    conn = None
    committed = False
    try:
        db.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        conn = sqlite3.connect(str(db), timeout=BUSY_MS / 1000)
        # Do not spend the hook's 60 ms envelope waiting for another writer.
        # Claim the write lock immediately or queue. All subsequent work has
        # the same 50 ms ceiling as the session store.
        conn.execute("PRAGMA busy_timeout=0")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(f"PRAGMA busy_timeout={min(BUSY_MS, max(0, wait_ms))}")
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
                claimed = conn.execute(
                    "INSERT OR IGNORE INTO read_savings_receipts VALUES (?)", (path.name,)
                )
                if claimed.rowcount:
                    _insert(conn, queued)
        conn.commit()
        committed = True
        if batch:
            conn.execute("PRAGMA busy_timeout=0")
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
