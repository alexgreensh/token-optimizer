#!/usr/bin/env python3
"""Token Optimizer — JCode adapter state (home resolution + turn ledger).

Contract source: github.com/1jehuang/jcode at commit
fad78080851796461cea6d4a497d249612e8db4f (read, never executed):

- ``crates/jcode-storage/src/lib.rs`` ``jcode_dir()``: ``$JCODE_HOME`` or
  ``~/.jcode``. Config lives at ``<home>/config.toml``; sessions at
  ``<home>/sessions/<id>.json`` plus ``<id>.journal.jsonl``.
- ``crates/jcode-app-core/src/agent/turn_execution.rs`` ``fire_turn_end_hook``:
  the ``turn_end`` observer exports ``JCODE_HOOK_PROMPT_TOKENS`` (optional),
  ``JCODE_HOOK_INPUT_TOKENS``, ``JCODE_HOOK_OUTPUT_TOKENS``,
  ``JCODE_HOOK_CACHE_READ_TOKENS`` (optional) and
  ``JCODE_HOOK_CACHE_WRITE_TOKENS`` (optional), each summed over the assistant
  messages of that turn (``agent/turn_usage.rs``), and only when at least one
  assistant message carried usage.

The ledger stores exactly those fields when they parse as non-negative
integers. A missing or malformed field is left out: it is never filled in,
estimated, or defaulted to zero.

Token Optimizer's JCode data lives in ``<jcode_home>/token-optimizer/``, never
in ``~/.claude``.
"""

from __future__ import annotations

import json
import math
import os
import re
import time
from pathlib import Path

TO_JCODE_HOME_ENV = "TOKEN_OPTIMIZER_JCODE_HOME"
JCODE_HOME_ENV = "JCODE_HOME"
LEDGER_NAME = "turns.jsonl"
EVENTS_NAME = "events.jsonl"

# turn_end env suffix -> ledger key. These are the only token fields jcode
# exports; the ledger never derives others (e.g. no "total").
TOKEN_FIELDS = (
    ("PROMPT_TOKENS", "prompt_tokens"),
    ("INPUT_TOKENS", "input_tokens"),
    ("OUTPUT_TOKENS", "output_tokens"),
    ("CACHE_READ_TOKENS", "cache_read_tokens"),
    ("CACHE_WRITE_TOKENS", "cache_write_tokens"),
)

_SESSION_ID_RE = re.compile(r"[^A-Za-z0-9_-]")
_INT_RE = re.compile(r"\d{1,19}")
_MAX_READ_BYTES = 256 * 1024 * 1024


def _fallback_home() -> Path:
    try:
        return Path.home() / ".jcode"
    except (RuntimeError, OSError):
        return Path(os.sep) / ".jcode-unavailable"


def jcode_home() -> Path:
    """Resolve JCode's home: TO override, then ``$JCODE_HOME``, then ``~/.jcode``.

    Both env values go through runtime_env's under-``$HOME`` guard when it is
    importable (the installed payload ships it). Without it, only the default
    ``~/.jcode`` is used, so an unchecked env value is never trusted.
    """
    try:
        from runtime_env import _safe_home, _safe_home_from_env
    except ImportError:
        return _fallback_home()
    fallback = _safe_home() / ".jcode"
    for env_var in (TO_JCODE_HOME_ENV, JCODE_HOME_ENV):
        if os.environ.get(env_var, "").strip():
            return _safe_home_from_env(env_var, fallback)
    return fallback


def config_path(home: Path | None = None) -> Path:
    return (home or jcode_home()) / "config.toml"


def sessions_dir(home: Path | None = None) -> Path:
    return (home or jcode_home()) / "sessions"


def data_dir(home: Path | None = None) -> Path:
    return (home or jcode_home()) / "token-optimizer"


def plugin_dir(home: Path | None = None) -> Path:
    return data_dir(home) / "plugin"


def sanitize_session_id(value) -> str:
    if not isinstance(value, str):
        return "unknown"
    cleaned = _SESSION_ID_RE.sub("", value)[:128]
    return cleaned or "unknown"


def parse_count(value):
    """A non-negative int from a jcode decimal string, else None (never 0)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, str) and _INT_RE.fullmatch(value.strip()):
        return int(value.strip())
    return None


def valid_ts(ts) -> bool:
    """A real epoch number: not a bool, not NaN or infinity."""
    return not isinstance(ts, bool) and isinstance(ts, (int, float)) and math.isfinite(ts)


def turn_record(env, payload=None, now=None) -> dict:
    """Build one ledger row from a ``turn_end`` hook environment.

    ``env`` maps ``JCODE_HOOK_*`` names to strings. ``payload`` is the parsed
    ``JCODE_HOOK_PAYLOAD`` object (lower-case keys, string values), used only
    when an env var is absent. The assistant text and error text are not
    stored: they can carry user data and no figure depends on them.
    """
    payload = payload if isinstance(payload, dict) else {}

    def get(suffix):
        value = env.get("JCODE_HOOK_" + suffix)
        if value is None:
            value = payload.get(suffix.lower())
        return value

    row = {
        "ts": time.time() if now is None else now,
        "event": "turn_end",
        "session_id": sanitize_session_id(get("SESSION_ID")),
    }
    status = get("STATUS")
    if status in ("ok", "error"):
        row["status"] = status
    model = get("MODEL")
    if isinstance(model, str) and model.strip():
        row["model"] = model.strip()[:200]
    duration = parse_count(get("DURATION_MS"))
    if duration is not None:
        row["duration_ms"] = duration
    cwd = get("CWD")
    if isinstance(cwd, str) and cwd:
        row["cwd"] = cwd[:1024]
    usage = {}
    for suffix, key in TOKEN_FIELDS:
        count = parse_count(get(suffix))
        if count is not None:
            usage[key] = count
    # turn_usage.rs reports input/output together or not at all; a row with
    # neither is a turn with no provider usage, not a zero-token turn.
    if "input_tokens" in usage and "output_tokens" in usage:
        row["usage"] = usage
    row["source"] = "jcode_turn_end_hook"
    return row


def append_jsonl(path: Path, row: dict) -> bool:
    """Append one JSON line with a single write. Never raises."""
    try:
        # O_NOFOLLOW does not exist on Windows; refuse a link explicitly so the
        # ledger never writes through one there either.
        if path.is_symlink():
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        line =(json.dumps(row, sort_keys=True, default=str) + "\n").encode("utf-8")
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(path), flags, 0o600)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
        return True
    except OSError:
        return False


def read_jsonl(path: Path) -> list:
    """Rows of a JSONL file; malformed lines are skipped, never guessed at."""
    rows = []
    try:
        if path.is_symlink() or not path.is_file():
            return rows
        if path.stat().st_size > _MAX_READ_BYTES:
            return rows
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    rows.append(obj)
    except OSError:
        return []
    return rows


def ledger_rows(home: Path | None = None) -> list:
    return read_jsonl(data_dir(home) / LEDGER_NAME)


def summarize_ledger(rows, since_ts=None) -> dict:
    """Sum the ledger's real token fields. Optional fields keep their own
    coverage counts so a partial cache sum is never read as a full one."""
    out = {
        "turns": 0,
        "turns_with_usage": 0,
        "turns_error": 0,
        "sessions": 0,
        "models": {},
        "input_tokens": 0,
        "output_tokens": 0,
        "prompt_tokens": 0,
        "prompt_tokens_turns": 0,
        "cache_read_tokens": 0,
        "cache_read_turns": 0,
        "cache_write_tokens": 0,
        "cache_write_turns": 0,
        "first_ts": None,
        "last_ts": None,
    }
    sessions = set()
    for row in rows:
        if row.get("event") != "turn_end":
            continue
        ts = row.get("ts")
        if not valid_ts(ts):
            continue
        if since_ts is not None and ts < since_ts:
            continue
        out["turns"] += 1
        out["first_ts"] = ts if out["first_ts"] is None else min(out["first_ts"], ts)
        out["last_ts"] = ts if out["last_ts"] is None else max(out["last_ts"], ts)
        sessions.add(row.get("session_id") or "unknown")
        if row.get("status") == "error":
            out["turns_error"] += 1
        usage = row.get("usage")
        if not isinstance(usage, dict):
            continue
        inp, outp = parse_count(usage.get("input_tokens")), parse_count(usage.get("output_tokens"))
        if inp is None or outp is None:
            continue
        out["turns_with_usage"] += 1
        out["input_tokens"] += inp
        out["output_tokens"] += outp
        model = row.get("model") or "unknown"
        out["models"][model] = out["models"].get(model, 0) + 1
        for key, cov in (("prompt_tokens", "prompt_tokens_turns"),
                         ("cache_read_tokens", "cache_read_turns"),
                         ("cache_write_tokens", "cache_write_turns")):
            value = parse_count(usage.get(key))
            if value is not None:
                out[key] += value
                out[cov] += 1
    out["sessions"] = len(sessions)
    return out
