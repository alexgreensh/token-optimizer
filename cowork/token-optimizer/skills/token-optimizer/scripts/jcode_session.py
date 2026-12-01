#!/usr/bin/env python3
"""Token Optimizer — JCode session reader and usage summary.

Reads jcode's own session store (github.com/1jehuang/jcode @ fad78080; read,
never executed):

- ``<jcode_home>/sessions/<id>.json``: the snapshot, a serialized ``Session``
  (``crates/jcode-base/src/session.rs``) with ``id``, ``model``,
  ``provider_key``, ``created_at``, ``updated_at``, ``working_dir`` (never read here) and
  ``messages``.
- ``<jcode_home>/sessions/<id>.journal.jsonl``: append entries
  (``session/journal.rs`` ``SessionJournalEntry``) with ``meta`` and
  ``append_messages`` written between snapshots.

Each assistant ``StoredMessage`` that came from a provider request carries
``token_usage`` (``jcode-session-types`` ``StoredTokenUsage``):
``input_tokens``, ``output_tokens`` and the optional ``prompt_tokens``,
``cache_read_input_tokens``, ``cache_creation_input_tokens``. One such message
is one provider request (``agent/turn_streaming_mpsc.rs``).

Rules this module keeps:

- Only those fields are summed. Optional ones carry a coverage count.
- ``input_tokens`` is not normalised by jcode across providers (OpenAI counts
  cached input inside it, Anthropic reports it apart), so no "total" is formed
  by adding input and cache fields.
- A message is counted once by its ``id`` across snapshot and journal.
- No dollar figure: jcode records no price, and this adapter does not guess one.

CLI:
    python3 jcode_session.py summary [--days N] [--json] [--home DIR]
"""

from __future__ import annotations

import argparse
import itertools
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import jcode_state as state  # noqa: E402

_MAX_SESSION_BYTES = 512 * 1024 * 1024
_OPTIONAL = (
    ("prompt_tokens", "prompt_tokens"),
    ("cache_read_input_tokens", "cache_read_tokens"),
    ("cache_creation_input_tokens", "cache_write_tokens"),
)


def _parse_time(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _is_link(path: Path) -> bool:
    """A symlink, or (Windows) a junction / WSL link that is_symlink misses."""
    try:
        return state.is_link_stat(os.lstat(path))
    except OSError:
        return True


def _load_json(path: Path, home: Path | None = None):
    """The snapshot object. With ``home`` it is read through one handle that
    was verified as a regular file below the home (never reopened by name)."""
    if home is not None:
        try:
            fd = state.open_regular(home, path, max_bytes=_MAX_SESSION_BYTES)
            if fd is None:
                return None
            with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as fh:
                data = json.load(fh)
        except (OSError, ValueError, state.ContainmentError):
            return None
        return data if isinstance(data, dict) else None
    try:
        if _is_link(path) or not path.is_file():
            return None
        if path.stat().st_size > _MAX_SESSION_BYTES:
            return None
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _usage(message):
    if not isinstance(message, dict) or message.get("role") != "assistant":
        return None
    usage = message.get("token_usage")
    if not isinstance(usage, dict):
        return None
    inp = state.parse_count(usage.get("input_tokens"))
    out = state.parse_count(usage.get("output_tokens"))
    if inp is None or out is None:
        return None
    return usage, inp, out


def read_session(snapshot: Path, home: Path | None = None, since_ts=None) -> dict | None:
    """Summarise one session from its snapshot plus journal. None if unreadable,
    or (with ``since_ts``) when the session was last active before it.

    With ``since_ts`` a request whose message carries a ``timestamp`` counts
    only when that time is inside the window. A request without one cannot be
    placed, so it is counted and reported in ``undated_requests``: those are
    lifetime figures of a session that was active in the window.

    With ``home``, the journal is read only when every level from the jcode
    home down to it is real (a linked journal is skipped, quietly)."""
    data = _load_json(snapshot, home)
    if data is None:
        return None
    base = data.get("messages") if isinstance(data.get("messages"), list) else []
    appends = []
    # working_dir is never read: a checkout path can embed a credential, and
    # the summary (and its --json export) needs no path.
    meta = {k: data.get(k) for k in ("model", "provider_key", "updated_at")}
    journal = snapshot.with_name(snapshot.stem + ".journal.jsonl")
    journal_entries = 0
    try:
        entries = state.read_jsonl(journal, home=home) if home is not None else (
            [] if _is_link(journal) and os.path.lexists(journal) else state.read_jsonl(journal))
    except state.ContainmentError:
        entries = []
    for entry in entries:
        journal_entries += 1
        appended = entry.get("append_messages")
        if isinstance(appended, list):
            appends.append(appended)  # chained below, never re-copied per entry
        entry_meta = entry.get("meta")
        if isinstance(entry_meta, dict):
            for key in meta:
                if entry_meta.get(key) is not None:
                    meta[key] = entry_meta[key]

    created_ts, updated_ts = _parse_time(data.get("created_at")), _parse_time(meta["updated_at"])
    when = updated_ts or created_ts
    if since_ts is not None and (when is None or when < since_ts):
        return None  # outside the window: its messages are never walked
    messages = itertools.chain(base, *appends)

    summary = {
        "session_id": state.sanitize_session_id(data.get("id") or snapshot.stem),
        "model": meta["model"] if isinstance(meta["model"], str) else None,
        "provider_key": meta["provider_key"] if isinstance(meta["provider_key"], str) else None,
        "created_ts": created_ts,
        "updated_ts": updated_ts,
        "journal_entries": journal_entries,
        "messages": 0,
        "requests": 0,
        "undated_requests": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "last_prompt_tokens": None,
        "source": "jcode_session_store",
    }
    for _src, key in _OPTIONAL:
        summary[key] = 0
        summary[key + "_requests"] = 0

    seen = set()
    for message in messages:
        if not isinstance(message, dict):
            continue
        mid = message.get("id")
        if isinstance(mid, str) and mid:
            if mid in seen:
                continue
            seen.add(mid)
        summary["messages"] += 1
        parsed = _usage(message)
        if parsed is None:
            continue
        usage, inp, out = parsed
        sent = _parse_time(message.get("timestamp"))
        if since_ts is not None and sent is not None and sent < since_ts:
            continue
        if sent is None:
            summary["undated_requests"] += 1
        summary["requests"] += 1
        summary["input_tokens"] += inp
        summary["output_tokens"] += out
        for src, key in _OPTIONAL:
            value = state.parse_count(usage.get(src))
            if value is not None:
                summary[key] += value
                summary[key + "_requests"] += 1
        # prompt_tokens is the full prompt of that request, so the latest one
        # is the context size the session last sent.
        prompt = state.parse_count(usage.get("prompt_tokens"))
        if prompt is not None:
            summary["last_prompt_tokens"] = prompt
    return summary


def iter_snapshots(home: Path | None = None):
    """Session snapshots under ``<home>/sessions``. Read-only and quiet: a
    linked (symlink or junction) sessions folder yields nothing, and a linked
    snapshot file is skipped."""
    try:
        home = state.pin_home(home if home is not None else state.jcode_home())
        root = state.sessions_dir(home)
        state.check_contained(home, root, final="dir")
        if not root.is_dir():
            return []
        out = []
        for p in sorted(root.glob("*.json")):
            if p.name.endswith(".journal.jsonl"):
                continue
            try:
                state.check_contained(home, p, final="file")
            except state.ContainmentError:
                continue
            out.append(p)
        return out
    except (OSError, state.ContainmentError):
        return []


def collect(home: Path | None = None, days: int | None = None, now=None) -> list:
    now = time.time() if now is None else now
    cutoff = None if days is None else now - days * 86400
    out = []
    try:
        home = state.pin_home(home if home is not None else state.jcode_home())
    except state.ContainmentError:
        return out
    for snapshot in iter_snapshots(home):
        summary = read_session(snapshot, home=home, since_ts=cutoff)
        if summary is not None:
            out.append(summary)
    return out


def totals(sessions) -> dict:
    keys = ("requests", "undated_requests", "input_tokens", "output_tokens", "prompt_tokens", "prompt_tokens_requests",
            "cache_read_tokens", "cache_read_tokens_requests",
            "cache_write_tokens", "cache_write_tokens_requests")
    out = {k: 0 for k in keys}
    out["sessions"] = len(sessions)
    out["sessions_with_usage"] = 0
    for s in sessions:
        if s["requests"]:
            out["sessions_with_usage"] += 1
        for k in keys:
            out[k] += s.get(k, 0)
    return out


def _fmt(n) -> str:
    return f"{n:,}"


def render(sessions, ledger, days, home: Path | None = None) -> str:
    t = totals(sessions)
    lines = [f"JCode usage (last {days} days) — jcode's own token fields, no estimates, no prices", ""]
    lines.append(f"Session store ({state.sessions_dir(home)}), sessions active in the window:")
    lines.append(f"  sessions: {t['sessions']} ({t['sessions_with_usage']} with provider usage)")
    lines.append(f"  provider requests in the window: {_fmt(t['requests'])}")
    if t["undated_requests"]:
        lines.append(f"  of which {_fmt(t['undated_requests'])} carry no timestamp: those are counted over "
                     "the session's whole life, not only this window")
    lines.append(f"  input tokens (as each provider reports them): {_fmt(t['input_tokens'])}")
    lines.append(f"  output tokens: {_fmt(t['output_tokens'])}")
    for key, label in (("cache_read_tokens", "cache read"), ("cache_write_tokens", "cache write")):
        lines.append(f"  {label} tokens: {_fmt(t[key])} "
                     f"(reported on {_fmt(t[key + '_requests'])} of {_fmt(t['requests'])} requests)")
    lines.append("")
    lines.append(f"turn_end hook ledger ({state.data_dir(home) / state.LEDGER_NAME}):")
    if ledger.get("unreadable"):
        lines.append(f"  could not be read: {ledger['unreadable']} (this is not zero usage)")
    elif not ledger["turns"]:
        lines.append("  no turns recorded yet (install hooks: python3 jcode_install.py install)")
    else:
        lines.append(f"  turns: {ledger['turns']} ({ledger['turns_with_usage']} with usage, "
                     f"{ledger['turns_error']} ended in error) across {ledger['sessions']} sessions")
        lines.append(f"  input tokens: {_fmt(ledger['input_tokens'])}; output tokens: {_fmt(ledger['output_tokens'])}")
    lines.append("")
    lines.append("The two sources are shown apart and never added: the ledger counts turns in the")
    lines.append("window since install; the session store counts requests still on disk.")
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="JCode usage from jcode's own token fields.")
    parser.add_argument("action", choices=("summary",))
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--home", type=Path, default=None, help="jcode home (default: $JCODE_HOME or ~/.jcode)")
    args = parser.parse_args(argv)
    days = max(1, args.days)
    try:
        home = state.pin_home(args.home if args.home is not None else state.jcode_home())
        sessions = collect(home, days=days)
        rc = 0
        try:
            ledger = state.summarize_ledger(state.ledger_iter(home), since_ts=time.time() - days * 86400)
        except state.UnreadableError as exc:
            # A history that exists but cannot be read is never shown as zero.
            print(f"[Token Optimizer] turn ledger: {exc}", file=sys.stderr)
            ledger, rc = {"turns": None, "unreadable": str(exc)}, 1
    except state.ContainmentError as exc:
        print(f"[Token Optimizer] {exc}", file=sys.stderr)
        return 1
    if args.json:
        store = totals(sessions)
        store["scope"] = ("requests timestamped inside the window, plus undated requests "
                          "(lifetime) of sessions active in the window")
        ledger["scope"] = "turns recorded inside the window"
        print(json.dumps({"days": days, "session_store": store, "sessions": sessions,
                          "turn_ledger": ledger}, indent=2, sort_keys=True))
    else:
        print(render(sessions, ledger, days, home))
    return rc


if __name__ == "__main__":
    sys.exit(main())
