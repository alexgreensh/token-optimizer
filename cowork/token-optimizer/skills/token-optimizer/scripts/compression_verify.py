"""Check that a shortened Bash result really reached the model.

The Bash hook logs its saving when it hands the short text to the host. Whether
the host used it shows only later, in the transcript. ``track`` notes each
logged saving with the transcript's size at that moment. ``reconcile`` reads
what the host wrote after that point: the short text confirms the saving, the
raw output (or the host's own stub of it) voids it.

Only voided rows are kept, and the counted view leaves those out. A result that
cannot be found within a day proves nothing either way and stays as logged.
Only a hash of the delivered text is stored. Never raises.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
from datetime import datetime
from pathlib import Path

TABLE = "compression_deliveries"
MAX_FILES = 8
MAX_READ_BYTES = 16 * 1024 * 1024
EXPIRE_SECONDS = 86400
HOST_STUB = "<persisted-output>"
_SCHEMA = ("CREATE TABLE IF NOT EXISTS " + TABLE + " (event_id INTEGER PRIMARY KEY, tool_use_id TEXT NOT NULL, "
           "transcript_path TEXT NOT NULL, seen_bytes INTEGER, original_chars INTEGER, delivered_chars INTEGER, "
           "delivered_hash TEXT, logged_at TEXT, checked_at TEXT, raw INTEGER DEFAULT 0)")


def _digest(text):
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:32]


def _transcript(payload):
    """The file this call's result is written to. A subagent has its own."""
    path = str(payload.get("transcript_path") or "")
    agent = str(payload.get("agent_id") or "").strip()
    if path and agent and not Path(path).name.startswith("agent-"):
        main = Path(path)
        name = agent if agent.startswith("agent-") else "agent-" + agent
        if Path(name).name != name:
            return ""
        path = str(main.with_suffix("") / "subagents" / (name + ".jsonl"))
    return path


def track(conn, event_id, payload, original, delivered):
    """Note one logged saving. Runs in the logger's own transaction."""
    key = str(payload.get("tool_use_id") or "")
    path = _transcript(payload)
    if not (event_id and key and path and delivered.strip()):
        return
    try:
        size = os.stat(path).st_size
    except OSError:
        size = 0
    text = delivered.strip()
    conn.execute(_SCHEMA)
    conn.execute("INSERT OR IGNORE INTO " + TABLE + " (event_id,tool_use_id,transcript_path,seen_bytes,"
                 "original_chars,delivered_chars,delivered_hash,logged_at) VALUES (?,?,?,?,?,?,?,?)",
                 (event_id, key, path, size, len(original.strip()), len(text), _digest(text),
                  datetime.now().isoformat()))


def _results(path, start, wanted):
    """{tool_use_id: text} for results written at or after ``start``."""
    found = {}
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            return found
        stream.seek(start if start <= info.st_size else 0)
        ids = [key.encode() for key in wanted]
        left = MAX_READ_BYTES
        while left > 0:
            line = stream.readline(left)
            if not line:
                break
            left -= len(line)
            if b'"tool_result"' not in line or not any(key in line for key in ids):
                continue
            try:
                row = json.loads(line)
            except (ValueError, RecursionError):
                continue
            message = row.get("message") if isinstance(row, dict) else None
            content = message.get("content") if isinstance(message, dict) else None
            for block in content if isinstance(content, list) else []:
                if not isinstance(block, dict) or block.get("type") != "tool_result":
                    continue
                key, value = block.get("tool_use_id"), block.get("content")
                if isinstance(value, list):
                    value = "\n".join(str(b.get("text") or "") for b in value
                                      if isinstance(b, dict) and b.get("type") == "text")
                if isinstance(key, str) and key in wanted and isinstance(value, str):
                    found[key] = value
    return found


def delivered_raw(text, original_chars, delivered_chars, delivered_hash):
    """False: the short text arrived. True: the raw output did. None: neither is certain."""
    text = text.strip()
    # The host may add stderr after the text it was given.
    if _digest(text[:delivered_chars]) == delivered_hash:
        return False
    if text.startswith(HOST_STUB):
        from bash_compress import _baseline_visible_chars
        cut = _baseline_visible_chars(original_chars) < original_chars
        return True if cut and _baseline_visible_chars(delivered_chars) >= delivered_chars else None
    return True if len(text) >= 0.9 * original_chars else None


def reconcile(conn):
    """Judge pending rows, oldest attempt first. Bounded per call."""
    if conn.in_transaction:
        return
    try:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)).fetchone():
            return
        paths = [r[0] for r in conn.execute(
            "SELECT transcript_path FROM " + TABLE + " WHERE raw=0 GROUP BY transcript_path "
            "ORDER BY min(COALESCE(checked_at, logged_at)) LIMIT ?", (MAX_FILES,))]
        now = datetime.now()
        for path in paths:
            rows = conn.execute("SELECT event_id,tool_use_id,seen_bytes,original_chars,delivered_chars,"
                                "delivered_hash,logged_at FROM " + TABLE + " WHERE raw=0 AND transcript_path=?",
                                (path,)).fetchall()
            try:
                found = _results(path, min(r[2] or 0 for r in rows), {r[1] for r in rows})
            except (OSError, ValueError):
                found = {}
            done, void, wait = [], [], []
            for event, key, _seen, original, short, digest, logged in rows:
                raw = delivered_raw(found[key], original, short, digest) if key in found else None
                if raw is None:
                    try:
                        old = (now - datetime.fromisoformat(logged)).total_seconds() >= EXPIRE_SECONDS
                    except (TypeError, ValueError):
                        old = True
                    (done if old else wait).append((event,))
                else:
                    (void if raw else done).append((event,))
            with conn:
                conn.executemany("DELETE FROM " + TABLE + " WHERE event_id=?", done)
                conn.executemany("UPDATE " + TABLE + " SET raw=1 WHERE event_id=?", void)
                conn.executemany("UPDATE " + TABLE + " SET checked_at=? WHERE event_id=?",
                                 [(now.isoformat(), event) for (event,) in wait])
    except sqlite3.Error:
        return


def view_filter(conn, alias):
    """SQL that leaves voided rows out of a counted view, or ''."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)).fetchone():
        return ""
    return f" AND {alias}.id NOT IN (SELECT event_id FROM main.{TABLE} WHERE raw=1)"
