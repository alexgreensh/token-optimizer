#!/usr/bin/env python3
"""Token Optimizer v5.6 - Context Intelligence + Activity Tracking + Decision Extraction.

PostToolUse handler that generates heuristic summaries for large tool outputs
and logs them to the Session Knowledge Store. Shadow mode only: no
systemMessage injection, no additionalContext, zero cache impact.

The accumulated summaries feed into Dynamic Compact Instructions (measure.py)
so the model gets session-aware guidance at compaction time.

Summary generation is heuristic (<30ms), not LLM-based. Extracts:
  - File paths mentioned in output
  - Error/warning lines
  - Line counts and size
  - First/last N lines for context

Cooldown: max 3 summaries per 5 minutes to avoid write contention.

Hook registration: PostToolUse on Bash|PowerShell|Read|Grep|Glob|mcp__.*
(the consolidated runner also fires it on the edit tools).
"""

from __future__ import annotations

import json
import re
import time

import path_privacy
from hook_io import read_stdin_hook_input
from hook_state_markers import failed_text
from session_store import SessionStore

_OUTPUT_THRESHOLD = 8192  # Only summarize outputs >= 8K chars
_REDACT_MARGIN = 6000  # Chars redacted past the extraction sample
_SUMMARY_CAP = 600  # Max chars per summary
_COOLDOWN_WINDOW = 300  # 5 minutes
_COOLDOWN_MAX = 3  # Max summaries per window
_STDIN_MAX_BYTES = 524_288  # 512KB: sufficient for 50KB extraction limit

_PATH_RE = re.compile(
    r"(?:^|[\s\"':=])(/[\w./-]{3,120}(?:\.\w{1,10})?)",
    re.MULTILINE,
)
_ERROR_RE = re.compile(
    r"^.*(?:error|Error|ERROR|FAIL|FAILED|panic|exception|Exception"
    r"|TypeError|ValueError|KeyError|ImportError|ModuleNotFoundError"
    r"|SyntaxError|RuntimeError|AttributeError|NameError|OSError"
    r"|FileNotFoundError|PermissionError|ConnectionError"
    r"|traceback|Traceback).*$",
    re.MULTILINE,
)
_WARNING_RE = re.compile(
    r"^.*(?:warning|Warning|WARNING|WARN|deprecated|DEPRECATED).*$",
    re.MULTILINE,
)
_ERROR_TYPE_RE = re.compile(
    r"(TypeError|ValueError|KeyError|ImportError|ModuleNotFoundError"
    r"|SyntaxError|RuntimeError|AttributeError|NameError|OSError"
    r"|FileNotFoundError|PermissionError|ConnectionError"
    r"|Error|FAIL|FAILED|panic|exception|Exception"
    r"|warning|Warning|WARNING|WARN|deprecated)",
)
_SAFE_TOOL_NAME_RE = re.compile(r"[^A-Za-z0-9._:/-]")




def _check_cooldown(store: SessionStore) -> bool:
    """Check cooldown via SQLite (persists across subprocess invocations)."""
    try:
        cutoff = time.time() - _COOLDOWN_WINDOW
        conn = store._connect()
        row = conn.execute(
            "SELECT COUNT(*) FROM context_intel_events WHERE timestamp > ?",
            (cutoff,),
        ).fetchone()
        return (row[0] if row else 0) < _COOLDOWN_MAX
    except Exception:
        return True


# Sensitive path segments — paths containing any of these are excluded from
# SQLite logging. Mirrors the exclusion set in delta_diff.py for consistency.
_SENSITIVE_PATH_SEGMENTS = (
    "/.ssh/",
    "/.aws/",
    "/.gnupg/",
    "/etc/",
    "/run/secrets",
    "credentials",
    "secrets",
    ".env",
    "id_rsa",
    "id_ed25519",
    ".pem",
    ".key",
)


def _is_sensitive_path(path: str) -> bool:
    """Return True if the path references a credential or secret location."""
    lower = path.lower()
    return any(seg in lower for seg in _SENSITIVE_PATH_SEGMENTS)


def _extract_paths(text: str) -> list[str]:
    matches = _PATH_RE.findall(text[:50_000])
    seen: set[str] = set()
    paths: list[str] = []
    for m in matches:
        if m not in seen and not m.startswith("/dev/") and not m.startswith("/proc/"):
            # Skip paths that reference credential stores or secret files.
            if _is_sensitive_path(m):
                continue
            seen.add(m)
            paths.append(m)
            if len(paths) >= 10:
                break
    return paths


def _sanitize_signal(raw_line: str, prefix: str) -> str:
    """Extract structural digest from an error/warning line.

    Returns e.g. "ERR: TypeError in /src/auth.py" rather than raw text,
    to prevent tool output content from flowing verbatim into compaction
    prompts.
    """
    error_type = _ERROR_TYPE_RE.search(raw_line)
    type_str = error_type.group(0) if error_type else "unknown"
    paths = _PATH_RE.findall(raw_line)
    path_str = f" in {paths[0]}" if paths else ""
    return f"{prefix}: {type_str}{path_str}"


def _extract_signals(text: str) -> list[str]:
    signals: list[str] = []
    seen: set[str] = set()

    errors = _ERROR_RE.findall(text[:50_000])
    for e in errors:
        sanitized = _sanitize_signal(e, "ERR")
        if sanitized not in seen:
            seen.add(sanitized)
            signals.append(sanitized)
            if len(signals) >= 5:
                break

    warnings = _WARNING_RE.findall(text[:50_000])
    for w in warnings:
        sanitized = _sanitize_signal(w, "WARN")
        if sanitized not in seen:
            seen.add(sanitized)
            signals.append(sanitized)
            if len(signals) >= 8:
                break

    return signals


def _sanitize_tool_name(name: str) -> str:
    sanitized = _SAFE_TOOL_NAME_RE.sub("", name)
    return sanitized[:64]


def _summarize_output(tool_name: str, output: str) -> str:
    tool_name = _sanitize_tool_name(tool_name)
    lines = output.splitlines()
    line_count = len(lines)
    char_count = len(output)

    parts: list[str] = []
    parts.append(f"{tool_name}: {line_count} lines, {char_count} chars")

    # Redact before extracting: _PATH_RE cuts long paths, and a cut key matches no
    # pattern. The window runs past the 50,000-char sample for the same reason.
    safe = path_privacy.redact_for_cut(output, 50_000 + _REDACT_MARGIN)
    if safe is None:
        return "\n".join(parts)
    safe = safe[:50_000 + _REDACT_MARGIN]
    paths = _extract_paths(safe)
    if paths:
        parts.append(f"Files: {', '.join(paths[:5])}")
        if len(paths) > 5:
            parts.append(f"  +{len(paths) - 5} more paths")

    signals = _extract_signals(safe)
    for s in signals[:4]:
        parts.append(s)

    if line_count > 20 and not signals:
        parts.append(f"Output: {line_count} lines, no errors detected")

    summary = "\n".join(parts)
    return summary[:_SUMMARY_CAP]


_DECISION_RE = re.compile(
    r'\b(chose|decided|because|instead of|went with|going with|switched to|'
    r'prefer|better to|should use|will use|picking|opting for|let\'s use|'
    r'using .+ over|settled on|sticking with)\b',
    re.IGNORECASE,
)
_MAX_DECISIONS = 10
_SENTENCE_SPLIT_RE = re.compile(r"[.!?\n]+")


# How far past the 5000-char decision sample the redactor reads (see below).
_DECISION_REDACT_WINDOW = 6000


def _extract_decisions(text: str, store: SessionStore) -> None:
    """Extract decision statements from tool output and store incrementally.

    Uses split-then-filter to avoid catastrophic regex backtracking on
    large outputs without sentence-ending punctuation (build logs, JSON).
    SessionStore merges redacted decisions atomically through its durable queue.
    """
    if len(text) < 50:
        return
    sample = text[:5000]
    if not _DECISION_RE.search(sample):
        return

    # No persistence without the shared redactor: these sentences are raw
    # tool output and may carry credentials (a decision quoting a token, a
    # connection string, a PEM line). If the redactor is missing or refuses
    # (broken custom pattern config), store nothing rather than persist text
    # the org rules were meant to cover. Redact BEFORE the width cuts below:
    # a secret straddling a cut is a prefix no pattern recognises. The window
    # is read a little past the 5000-char sample so a secret that straddles
    # the sample edge is whole when the redactor sees it.
    try:
        from credential_patterns import redact_credentials as _redact_decision
        sample = path_privacy.redact_for_cut(text, _DECISION_REDACT_WINDOW, redact=_redact_decision, strict=True)[:5000]
    except Exception:
        return

    sentences = [
        s.strip() for s in _SENTENCE_SPLIT_RE.split(sample)
        if 20 <= len(s.strip()) <= 200
    ]
    new_decisions = []
    for sentence in sentences:
        if _DECISION_RE.search(sentence):
            new_decisions.append(sentence.strip()[:150])
        if len(new_decisions) >= 3:
            break

    if not new_decisions:
        return

    try:
        if isinstance(store, SessionStore):
            from _measure import session_store_spool
            session_store_spool.enqueue(store, {"kind": "decisions", "decisions": new_decisions})
            return
        existing_raw = store.get_meta("session_decisions")
        existing = json.loads(existing_raw) if existing_raw else []

        if len(existing) >= _MAX_DECISIONS:
            return

        for d in new_decisions:
            if d not in existing:
                existing.append(d)
                if len(existing) >= _MAX_DECISIONS:
                    break

        store.set_meta("session_decisions", json.dumps(existing, ensure_ascii=False))
    except Exception:
        pass


def _has_error_signals(text: str) -> bool:
    """Quick check for error indicators in tool output."""
    return failed_text(text)


def handle_post_tool_use(hook_input: dict | None = None, store=None) -> None:
    if hook_input is None:
        hook_input = read_stdin_hook_input(_STDIN_MAX_BYTES, allow_preview=True)
    if not hook_input:
        return

    tool_name = hook_input.get("tool_name", "")
    tool_use_id = hook_input.get("tool_use_id", "")
    tool_response = hook_input.get("tool_response", "")
    session_id = hook_input.get("session_id", "")
    tool_input = hook_input.get("tool_input", {})

    if not session_id:
        return

    owns_store = store is None
    try:
        if owns_store:
            store = SessionStore(session_id, busy_timeout_ms=0) if tool_name == "Read" else SessionStore(session_id)
        try:
            # Already on the successful PostToolUse path in both host runners.
            if tool_name == "Read":
                try:
                    from read_delivery import confirm_read
                    confirm_read(hook_input, store)
                except Exception:
                    pass  # No confirmation means the next Read passes through.
                try:
                    from carry_block_shrink import record_read_tool_output
                    record_read_tool_output(hook_input)
                except Exception:
                    pass  # Fail-open: Read digests are best-effort for Bash carry shrink.
            # Activity tracking runs on every tool call, regardless of output size
            try:
                from activity_tracker import log_tool_use
                command = ""
                # PowerShell tool input carries the same `command` field as
                # Bash (it is the Windows shell tool); the text is only logged,
                # never interpreted as Bash syntax.
                if tool_name in ("Bash", "PowerShell") and isinstance(tool_input, dict):
                    command = tool_input.get("command", "")
                has_error = _has_error_signals(tool_response) if isinstance(tool_response, str) else False
                has_error = has_error or hook_input.get("script_call_failed") is True
                log_tool_use(store, tool_name, command=command, has_error=has_error)
            except Exception:
                pass

            # Decision extraction on outputs likely to contain decisions (>500 chars)
            if isinstance(tool_response, str) and len(tool_response) > 500:
                try:
                    _extract_decisions(tool_response, store)
                except Exception:
                    pass

            # Context intel summary only for large outputs
            if not tool_use_id or not isinstance(tool_response, str) or len(tool_response) < _OUTPUT_THRESHOLD:
                return

            if not _check_cooldown(store):
                return
            summary = _summarize_output(tool_name, tool_response)
            store.insert_intel_event(
                tool_name=tool_name,
                tool_use_id=tool_use_id,
                summary=summary,
                output_chars=len(tool_response),
            )
        finally:
            if owns_store and store is not None:
                store.close()
    except Exception:
        pass


if __name__ == "__main__":
    handle_post_tool_use()
