#!/usr/bin/env python3
"""PostToolUse compression for Claude Code built-in tools (Grep, Glob).

Compresses oversized built-in tool results after execution via Claude Code's
``hookSpecificOutput.updatedToolOutput`` mechanism, preserving each tool's
exact Zod ``outputSchema`` (verified against Claude Code v2.1.330):

  - Grep factors repeated paths and bodies. Count and Glob share ordered
    directory grouping. Every display must decode to the exact input.
  - Unknown shapes, explicit context and limits pass through unchanged.
  - Always includes an ``expand`` pointer referencing the full raw archive
    (with ``Full result archived`` marker for ``archive_verify``).
  - Version gate + session self-disable: gates on known-good Claude Code
    versions when available, and if the host rejects a replacement once in a
    session (``archive_verify`` verdict ``full``), logs one warning and
    disables built-in replacements for the rest of the session.
  - Respects ``TOKEN_OPTIMIZER_NO_UPDATED_TOOL_OUTPUT`` and exempt tools.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
from collections import Counter
from itertools import groupby
from pathlib import Path
from typing import Any

BUILTIN_COMPRESS_TOOLS = frozenset({"Grep", "Glob"})
BUILTIN_EVENT_TYPES = {"Grep": "builtin_grep", "Glob": "builtin_glob"}

GREP_THRESHOLD = 4096
GLOB_THRESHOLD = 4096
MIN_LINES_LINE_TOOLS = 15
MIN_SAVINGS_RATIO = 0.15
MIN_GLOB_SAVINGS_RATIO = 0.25
MIN_SAVINGS_CHARS = 200

_MIN_CLAUDE_CODE_VERSION = (2, 1, 0)

_GREP_PASSTHROUGH_INPUT_KEYS = (
    "-A", "-B", "-C", "context", "head_limit", "offset",
    "A", "B", "C", "after_context", "before_context",
)

_SEMVER_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)")
_AI_AGENT_CLAUDE_RE = re.compile(r"claude-code[_-](\d+)\.(\d+)\.(\d+)")


def _updated_tool_output_disabled() -> bool:
    val = (os.environ.get("TOKEN_OPTIMIZER_NO_UPDATED_TOOL_OUTPUT") or "").strip().lower()
    return val in ("1", "true", "yes", "on")


def _passes_savings_gate(
    original_chars: int,
    replacement_chars: int,
    *,
    min_ratio: float = MIN_SAVINGS_RATIO,
) -> bool:
    if replacement_chars >= original_chars:
        return False
    saved = original_chars - replacement_chars
    if saved < MIN_SAVINGS_CHARS:
        return False
    return (saved / max(original_chars, 1)) >= min_ratio


def _has_grep_passthrough_flags(tool_input: dict[str, Any] | None) -> bool:
    """True when Grep tool_input sets any context flag, head_limit, or offset."""
    if not isinstance(tool_input, dict):
        return False
    for key in _GREP_PASSTHROUGH_INPUT_KEYS:
        val = tool_input.get(key)
        if val not in (None, False, 0, ""):
            return True
    return False


# ---------------------------------------------------------------------------
# Version gate & per-session self-disable on host schema rejection
# ---------------------------------------------------------------------------

def _detect_claude_code_version(hook_input: dict[str, Any] | None) -> tuple[int, int, int] | None:
    """Extract Claude Code semver tuple when exposed to the hook, else None."""
    for env_key in ("CLAUDE_CODE_VERSION", "CLAUDE_VERSION"):
        raw = (os.environ.get(env_key) or "").strip()
        if raw:
            m = _SEMVER_RE.search(raw)
            if m:
                return int(m.group(1)), int(m.group(2)), int(m.group(3))

    ai_agent = (os.environ.get("AI_AGENT") or "").strip()
    if ai_agent:
        m = _AI_AGENT_CLAUDE_RE.search(ai_agent)
        if m:
            return int(m.group(1)), int(m.group(2)), int(m.group(3))

    if isinstance(hook_input, dict):
        for key in ("claude_code_version", "version"):
            raw = hook_input.get(key)
            if isinstance(raw, str) and raw.strip():
                m = _SEMVER_RE.search(raw)
                if m:
                    return int(m.group(1)), int(m.group(2)), int(m.group(3))
    return None


def _is_version_supported(hook_input: dict[str, Any] | None) -> bool:
    """Gate on known-good Claude Code versions when version is available."""
    ver = _detect_claude_code_version(hook_input)
    if ver is None:
        return True
    return ver >= _MIN_CLAUDE_CODE_VERSION


def _safe_sid(session_id: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]", "_", session_id or "unknown")[:128]
    return cleaned or "unknown"


def _session_disable_marker(trends_db: Path, session_id: str) -> Path:
    return Path(trends_db).parent / "tool-archive" / _safe_sid(session_id) / ".builtin_compress_disabled"


def _check_and_update_session_rejection(trends_db: Path, session_id: str) -> bool:
    """Return True if built-in replacements are disabled for this session.

    Checks the fast marker file first; otherwise runs ``archive_verify.verify``
    and disables the rest of the session on the first ``full`` verdict for a
    built-in tool, logging one warning to stderr.
    """
    if not session_id:
        return False
    marker = _session_disable_marker(trends_db, session_id)
    try:
        if marker.is_file():
            return True
    except OSError:
        pass

    try:
        import archive_verify  # noqa: PLC0415
        archive_verify.verify(trends_db, session_id)
    except Exception:
        return False

    rejected = False
    conn = None
    try:
        if not Path(trends_db).is_file():
            return False
        conn = sqlite3.connect(str(trends_db), timeout=0)
        row = conn.execute(
            "SELECT 1 FROM archive_verifications "
            "WHERE session_id=? AND tool_name IN ('Grep', 'Glob') AND verdict='full' LIMIT 1",
            (session_id,),
        ).fetchone()
        rejected = row is not None
    except Exception:
        return False
    finally:
        if conn is not None:
            conn.close()

    if not rejected:
        return False

    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("disabled: host rejected builtin updatedToolOutput\n", encoding="utf-8")
        os.chmod(marker, 0o600)
    except OSError:
        pass
    try:
        sys.stderr.write(
            f"[Token Optimizer] Built-in tool output replacement was rejected by the host "
            f"in session {session_id}; disabling for the rest of this session.\n"
        )
        sys.stderr.flush()
    except (OSError, ValueError):
        pass
    return True


# ---------------------------------------------------------------------------
# Grep compressors (LOSSLESS on every file:line location; fail-open parser)
# ---------------------------------------------------------------------------

_HIT = re.compile(r"((?:[A-Za-z]:)?[^:\n]+):([0-9]+):(.*)")
_COUNT = re.compile(r"((?:[A-Za-z]:)?[^:\n]+):([0-9]{1,16})")
_DIAGNOSTIC = ("rg:", "grep:", "ag:", "ack:", "git:", "fatal:", "warning:", "error:")
_FOOTER = "\n\n[Full result archived ("
_MAX_CHARS = 256 * 1024


def restore_search(display: str) -> str:
    """Decode a display, including the original final newline and duplicate rows."""
    display = display.partition(_FOOTER)[0].partition("\n[Full result archived (")[0]
    eol = "\n" if display.endswith("\n") else ""
    head, _, rows = display.removesuffix("\n").partition("\n")
    rows = iter(rows.split("\n"))
    lines = []
    names = {}
    bodies = {}
    grep = head.startswith("[Grep results:")
    for row in rows:
        if ((grep and row.startswith("@")) or
                (not grep and "\t" not in row and re.match(r"^\d+=", row))):
            key, name = row.split("=", 1)
            names[key] = name
        elif grep and row.startswith("="):
            key, body = row.split(":", 1)
            bodies[key] = body
        elif grep and "): [archive " in row:
            path, count = row.rsplit("): [archive ", 1)[0].rsplit(" (", 1)
            for _ in range(int(count)):
                number, body = next(rows)[2:].split(":", 1)
                lines.append(f"{path}:{number}:{bodies.get(body, body)}")
        elif grep and re.match(r"^\d+  @", row):
            key, number, body = row.split("  ", 1)[1].split(":", 2)
            lines.append(f"{names[key]}:{number}:{bodies.get(body, body)}")
        elif not grep and "\t" in row:
            prefix, items = row.split("\t", 1)
            prefix = names.get(prefix, prefix)
            lines.extend(prefix + item for item in items.split(", "))
        else:
            lines.append(row)
    return "\n".join(lines) + eol


def _checked(raw, title, rows):
    from token_estimate import estimate_host_billed_tokens as estimate_tokens
    count = raw.count("\n") + int(not raw.endswith("\n"))
    ending = "\n" if raw.endswith("\n") else ""
    header = f"[{title}; {count} lines collapsed in order]"
    result = "\n".join([header] + rows) + ending
    if len(result) >= len(raw) or estimate_tokens(result) >= estimate_tokens(raw):
        return None
    try:
        return result if restore_search(result) == raw else None
    except (KeyError, ValueError, StopIteration):
        # Ambiguous name, body reference, delimiter or diagnostic.
        return None


def _lines(text):
    if not text or len(text) > _MAX_CHARS or any(c in text for c in ("\0", "\r", "\x1b", _FOOTER)):
        return []
    return text.removesuffix("\n").split("\n")


def render_grep(text, *, num_files=None, num_matches=None):
    from visibility_rule import is_error_or_failure_line, is_strict_critical_line
    hits = []
    files = set()
    counts = Counter()
    n = 0
    for line in _lines(text):
        if line.lower().startswith(_DIAGNOSTIC) or (
            line.startswith("Binary file ") and " matches" in line
        ):
            hits.append((None, None, line))
            continue
        match = _HIT.fullmatch(line)
        if not match:
            return None
        path, number, body = match.groups()
        if not path.strip() or path.isdigit():
            return None
        n += 1
        files.add(path)
        if is_strict_critical_line(line) or is_error_or_failure_line(body):
            hits.append((None, None, line))
        else:
            hits.append((path, number, body))
            counts[body] += 1
    if not n:
        return None
    rows = []
    refs = {}
    for body, count in counts.items():
        key = f"={len(refs) + 1}"
        if key not in counts and (len(body) - len(key)) * count > len(body) + len(key) + 2:
            refs[body] = key
            rows.append(f"{key}:{body}")

    # Consecutive matches share one header. Non-contiguous paths get
    # references so alternating directories never reorder the results.
    groups = [(path, list(group)) for path, group in groupby(hits, key=lambda hit: hit[0])]
    runs = Counter(path for path, _ in groups)
    names = {}
    for path, count in runs.items():
        if path and count > 2:
            key = f"@{len(names) + 1}"
            names[path] = key
            rows.append(f"{key}={path}")
    start = 1
    for path, group in groups:
        if path is None:
            rows.extend(line for _, _, line in group)
        elif path in names:
            rows.extend(f"{idx}  {names[path]}:{number}:{refs.get(body, body)}"
                        for idx, (_, number, body) in enumerate(group, start))
        else:
            rows.append(f"{path} ({len(group)}): [archive {start}:{start + len(group) - 1}]")
            rows.extend(f"  {number}:{refs.get(body, body)}" for _, number, body in group)
        start += len(group)
    unit = "file" if len(files) == 1 else "files"
    title = f"Grep results: {n:,} matches across {len(files):,} {unit}"
    if names:
        title += ", archive line  @file:source line:body"
    if (num_files or 0) > len(files) or (num_matches or 0) > n:
        title += " shown"
    return _checked(text, title, rows)


def render_paths(text, label, *, counts=False, total=None, truncated=False):
    """Group adjacent directory prefixes, retaining every path and count spelling."""
    from visibility_rule import is_error_or_failure_line
    entries = []
    matches = files = 0
    for line in _lines(text):
        if not line or "\t" in line:
            return None
        if line.lower().startswith(_DIAGNOSTIC) and label not in ("Glob", "Grep files"):
            entries.append((None, line))
            continue
        if counts:
            match = _COUNT.fullmatch(line)
            if not match:
                return None
            matches += int(match[2])
        files += 1
        if is_error_or_failure_line(line):
            entries.append((None, line))
            continue
        split = max(line.rfind("/"), line.rfind("\\")) + 1
        prefix, name = line[:split], line[split:]
        if not name or ", " in name:
            return None
        entries.append((prefix, name))
    if files < 15:
        return None
    groups = [(path, [v for _, v in group]) for path, group in groupby(entries, key=lambda e: e[0])]
    runs = Counter(path for path, _ in groups if path is not None)
    rows = []
    names = {}
    for path, count in runs.items():
        if path and count > 1:
            key = str(len(names) + 1)
            names[path] = key
            rows.append(f"{key}={path}")
    for path, group in groups:
        if not path:
            rows.extend(group)
        else:
            rows.append(names.get(path, path) + "\t" + ", ".join(group))
    if counts:
        title = f"Grep counts: {matches:,} matches across {files:,} files"
    elif label in ("Glob", "Grep files"):
        note = f" of {total:,}" if total and total > files else ""
        title = f"{label}: {files:,}{note} files across {len(runs):,} dirs"
        if truncated:
            title += " (truncated)"
    else:
        title = f"{label}: {files} paths total"
    return _checked(text, title, rows)


def compress_grep_content(
    text: str,
    *,
    num_files: int | None = None,
    num_matches: int | None = None,
    tool_input: dict[str, Any] | None = None,
) -> str | None:
    """Factor full file:line:body matches, including repeated single paths."""
    if _has_grep_passthrough_flags(tool_input) or not text or len(text) < GREP_THRESHOLD:
        return None
    if text.count("\n") + int(not text.endswith("\n")) < MIN_LINES_LINE_TOOLS:
        return None
    result = render_grep(text, num_files=num_files, num_matches=num_matches)
    return result if result and _passes_savings_gate(len(text), len(result)) else None


def compress_grep_count(text: str, *, tool_input: dict[str, Any] | None = None) -> str | None:
    if _has_grep_passthrough_flags(tool_input) or not text or len(text) < GREP_THRESHOLD:
        return None
    result = render_paths(text, "Grep counts", counts=True)
    if result and _passes_savings_gate(len(text), len(result), min_ratio=MIN_GLOB_SAVINGS_RATIO):
        return result
    return None


def compress_glob_paths(
    paths: list[str], *, total_matches: int | None = None,
    truncated: bool = False, label: str = "Glob",
) -> list[str] | None:
    if not paths or len(paths) < MIN_LINES_LINE_TOOLS:
        return None
    if any(not isinstance(p, str) or "\n" in p or not p for p in paths):
        return None
    raw = "\n".join(paths)
    if len(raw) + 1 < GLOB_THRESHOLD:
        return None
    result = render_paths(raw, label, total=total_matches, truncated=truncated)
    if result and _passes_savings_gate(len(raw), len(result), min_ratio=MIN_GLOB_SAVINGS_RATIO):
        return result.split("\n")
    return None


# Claude Code schema-preserving updatedToolOutput builder
# ---------------------------------------------------------------------------

def _builtin_expand_instruction(tool_use_id: str) -> str:
    """Build an expand pointer explaining how to retrieve the full archived result."""
    from refetch_fingerprint import expand_command
    return f"To view the full archived result, run in Bash:\n    {expand_command(tool_use_id)}"


def _archive_footer(char_count, tool_use_id, expand_instruction, *, lines):
    instr = expand_instruction or _builtin_expand_instruction(tool_use_id)
    hint = " Append --lines A:B for archive rows." if lines else ""
    return f"\n\n[Full result archived ({char_count:,} chars), snapshot.{hint}\n{instr}\n]"


def build_builtin_updated_output(
    tool_name: str,
    raw_response: Any,
    safe_response: str,
    tool_input: dict[str, Any] | None,
    tool_use_id: str,
    expand_instruction: str | None,
    original_char_count: int,
    char_count: int,
    truncated: bool = False,
    redact_fn=None,
) -> tuple[dict[str, Any], int, int] | None:
    """Build a schema-valid ``updatedToolOutput`` dict for Grep or Glob, or None.

    Returns ``(updated_tool_output_dict, original_field_chars, replacement_field_chars)``
    so measured savings are always computed against the exact field that was
    replaced. Returns ``None`` to fail open.
    """
    if tool_name not in BUILTIN_COMPRESS_TOOLS:
        return None
    if (not isinstance(raw_response, dict) or truncated or original_char_count > 5_242_880
            or any(raw_response.get(k) for k in ("is_error", "isError", "error", "stderr"))
            or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]*", tool_use_id)):
        return None

    t_input = tool_input if isinstance(tool_input, dict) else {}
    footer = _archive_footer(char_count, tool_use_id, expand_instruction,
                             lines=tool_name == "Grep" and bool(raw_response.get("content")))

    if tool_name == "Grep":
        if _has_grep_passthrough_flags(t_input):
            return None
        mode = raw_response.get("mode")
        filenames = raw_response.get("filenames")
        num_files = raw_response.get("numFiles")
        if not isinstance(filenames, list) or not isinstance(num_files, int):
            return None

        content = raw_response.get("content")
        if isinstance(content, str) and len(content) >= GREP_THRESHOLD:
            # A redacted archive cannot restore the original field. Keep the
            # host output intact and never put the missing bytes in a preview.
            if safe_response != content or (redact_fn and redact_fn(content) != content):
                return None
            if mode == "count":
                comp = compress_grep_count(content, tool_input=t_input)
                min_ratio = MIN_GLOB_SAVINGS_RATIO
            else:
                comp = compress_grep_content(
                    content,
                    num_files=num_files,
                    num_matches=raw_response.get("numMatches"),
                    tool_input=t_input,
                )
                min_ratio = MIN_SAVINGS_RATIO
            if not comp:
                return None
            new_content = comp + footer
            orig_field_chars = len(content)
            rep_field_chars = len(new_content)
            if not _passes_savings_gate(orig_field_chars, rep_field_chars, min_ratio=min_ratio):
                return None
            try:
                from emit_safety_gate import gate_or_none as _emit_gate
                if _emit_gate(content, new_content, feature="builtin_grep", tool_name="Grep", require_expand=True) is None:
                    return None
            except Exception:
                return None
            updated = dict(raw_response)
            updated["content"] = new_content
            return updated, orig_field_chars, rep_field_chars

        # files_with_matches mode (filenames list carries the bulk)
        if filenames and all(isinstance(f, str) for f in filenames):
            safe_names = [redact_fn(f) if redact_fn else f for f in filenames]
            if safe_names != filenames:
                return None
            summary_lines = compress_glob_paths(
                safe_names,
                total_matches=raw_response.get("totalFiles") or num_files,
                label="Grep files",
            )
            if not summary_lines:
                return None
            new_filenames = summary_lines + [footer.strip()]
            orig_field_chars = sum(len(str(f)) + 1 for f in filenames)
            rep_field_chars = sum(len(ln) + 1 for ln in new_filenames)
            if not _passes_savings_gate(orig_field_chars, rep_field_chars, min_ratio=MIN_GLOB_SAVINGS_RATIO):
                return None
            try:
                from emit_safety_gate import gate_or_none as _emit_gate
                if _emit_gate("\n".join(safe_names), "\n".join(new_filenames), feature="builtin_grep", tool_name="Grep", require_expand=True) is None:
                    return None
            except Exception:
                return None
            updated = dict(raw_response)
            updated["filenames"] = new_filenames
            return updated, orig_field_chars, rep_field_chars
        return None

    if tool_name == "Glob":
        filenames = raw_response.get("filenames")
        if (
            not isinstance(filenames, list)
            or not all(isinstance(f, str) for f in filenames)
            or not isinstance(raw_response.get("numFiles"), int)
            or not isinstance(raw_response.get("truncated"), bool)
            or not isinstance(raw_response.get("durationMs"), (int, float))
        ):
            return None
        safe_names = [redact_fn(f) if redact_fn else f for f in filenames]
        if safe_names != filenames:
            return None
        summary_lines = compress_glob_paths(
            safe_names,
            total_matches=raw_response.get("totalMatches"),
            truncated=bool(raw_response.get("truncated")),
            label="Glob",
        )
        if not summary_lines:
            return None
        new_filenames = summary_lines + [footer.strip()]
        orig_field_chars = sum(len(str(f)) + 1 for f in filenames)
        rep_field_chars = sum(len(ln) + 1 for ln in new_filenames)
        if not _passes_savings_gate(orig_field_chars, rep_field_chars, min_ratio=MIN_GLOB_SAVINGS_RATIO):
            return None
        try:
            from emit_safety_gate import gate_or_none as _emit_gate
            if _emit_gate("\n".join(safe_names), "\n".join(new_filenames), feature="builtin_glob", tool_name="Glob", require_expand=True) is None:
                return None
        except Exception:
            return None
        updated = dict(raw_response)
        updated["filenames"] = new_filenames
        return updated, orig_field_chars, rep_field_chars

    return None


def can_emit_builtin_replacement(
    *,
    tool_name: str,
    raw_response: Any,
    safe_response: str,
    hook_input: dict[str, Any],
    tool_use_id: str,
    session_id: str,
    original_char_count: int,
    char_count: int,
    truncated: bool,
    trends_db: Path,
    is_exempt_fn=None,
    redact_fn=None,
) -> bool:
    """True when this built-in result will emit an expand pointer and must reserve capacity."""
    try:
        if tool_name not in BUILTIN_COMPRESS_TOOLS:
            return False
        if _updated_tool_output_disabled():
            return False
        if not _is_version_supported(hook_input):
            return False
        if is_exempt_fn and is_exempt_fn(tool_name):
            return False
        if _check_and_update_session_rejection(trends_db, session_id):
            return False
        from refetch_fingerprint import measure_py_path
        from visibility_rule import valid_session
        if (
            not valid_session(session_id)
            or not os.path.isfile(measure_py_path())
            or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]*", tool_use_id)
        ):
            return False
        expand_instruction = _builtin_expand_instruction(tool_use_id) + " --session " + session_id
        built = build_builtin_updated_output(
            tool_name=tool_name,
            raw_response=raw_response,
            safe_response=safe_response,
            tool_input=hook_input.get("tool_input"),
            tool_use_id=tool_use_id,
            expand_instruction=expand_instruction,
            original_char_count=original_char_count,
            char_count=char_count,
            truncated=truncated,
            redact_fn=redact_fn,
        )
        if built is None:
            return False
        updated_output, _, _ = built
        from token_estimate import estimate_host_billed_tokens as estimate_tokens
        if updated_output.get("content") != raw_response.get("content"):
            before, after = raw_response["content"], updated_output["content"]
        else:
            before = "\n".join(raw_response["filenames"])
            after = "\n".join(updated_output["filenames"])
        return estimate_tokens(before) - estimate_tokens(after) > 0
    except Exception:
        return False


def maybe_emit_builtin_replacement(
    *,
    tool_name: str,
    raw_response: Any,
    safe_response: str,
    hook_input: dict[str, Any],
    tool_use_id: str,
    raw_tool_use_id: str,
    session_id: str,
    original_char_count: int,
    char_count: int,
    truncated: bool,
    expand_instruction: str | None = None,
    code_chars_per_token: float,
    trends_db: Path,
    log_savings_event_fn,
    is_exempt_fn,
    redact_fn=None,
) -> bool:
    """Compress & emit ``updatedToolOutput`` for eligible built-in tools. Fail-open."""
    try:
        if tool_name not in BUILTIN_COMPRESS_TOOLS:
            return False
        if _updated_tool_output_disabled():
            return False
        if not _is_version_supported(hook_input):
            return False
        if is_exempt_fn and is_exempt_fn(tool_name):
            return False
        if _check_and_update_session_rejection(trends_db, session_id):
            return False
        from refetch_fingerprint import measure_py_path
        from visibility_rule import delivery_entry, valid_session
        if (not valid_session(session_id) or not os.path.isfile(measure_py_path())
                or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]*", tool_use_id)):
            return False
        path = Path(trends_db).parent / "tool-archive" / session_id / (tool_use_id + ".json")
        if expand_instruction is None:
            expand_instruction = _builtin_expand_instruction(tool_use_id) + " --session " + session_id
        entry = delivery_entry(path, expand_instruction)
        if (not entry or entry.get("truncated") or entry["response"] != safe_response
                or entry.get("tool_name") != tool_name):
            return False

        built = build_builtin_updated_output(
            tool_name=tool_name,
            raw_response=raw_response,
            safe_response=safe_response,
            tool_input=hook_input.get("tool_input"),
            tool_use_id=tool_use_id,
            expand_instruction=expand_instruction,
            original_char_count=original_char_count,
            char_count=char_count,
            truncated=truncated,
            redact_fn=redact_fn,
        )
        if built is None:
            return False

        updated_output, orig_field_chars, rep_field_chars = built
        from token_estimate import estimate_host_billed_tokens as estimate_tokens
        if updated_output.get("content") != raw_response.get("content"):
            before, after = raw_response["content"], updated_output["content"]
        else:
            before = "\n".join(raw_response["filenames"])
            after = "\n".join(updated_output["filenames"])
        tokens_saved = estimate_tokens(before) - estimate_tokens(after)
        if tokens_saved <= 0:
            return False
        if entry.get("protected") is not True:
            from archive_retention import protect_existing_entry
            if not protect_existing_entry(
                path,
                session_id=session_id,
                key=tool_use_id,
                tool_name=tool_name,
                expected_response=safe_response,
                snapshot_dir=Path(trends_db).parent,
            ):
                return False
        detail = f"replaced {tool_name} ({orig_field_chars:,} chars -> {rep_field_chars:,} chars)"
        event_type = BUILTIN_EVENT_TYPES.get(tool_name, "tool_archive")
        if log_savings_event_fn is not None:
            log_savings_event_fn(event_type, tokens_saved, session_id=session_id, detail=detail)

        try:
            import archive_verify  # noqa: PLC0415
            from shown_lines import context_transcript  # noqa: PLC0415
            if tokens_saved > 0:
                archive_verify.record(
                    trends_db,
                    session_id,
                    raw_tool_use_id,
                    tool_name,
                    orig_field_chars,
                    rep_field_chars,
                    context_transcript(hook_input),
                    detail,
                )
        except Exception:
            pass

        envelope = {
            "hookSpecificOutput": {
                "hookEventName": "PostToolUse",
                "updatedToolOutput": updated_output,
            }
        }
        print(json.dumps(envelope))
        return True
    except Exception:
        return False


def compress_benchmark_fixture(fixture: dict[str, Any]) -> str:
    """Run a benchmark.py fixture through the matching built-in compressor."""
    tool = fixture.get("tool", "")
    raw = fixture.get("raw_output", "")
    tool_input = fixture.get("tool_input") if isinstance(fixture.get("tool_input"), dict) else None
    if tool == "Grep":
        mode = fixture.get("mode", "content")
        if mode == "count":
            return compress_grep_count(raw, tool_input=tool_input) or raw
        if mode == "files_with_matches":
            lines = compress_glob_paths(raw.splitlines(), label="Grep files")
            return "\n".join(lines) if lines else raw
        return compress_grep_content(raw, tool_input=tool_input) or raw
    if tool == "Glob":
        lines = compress_glob_paths(raw.splitlines(), truncated=bool(fixture.get("truncated", False)))
        return "\n".join(lines) if lines else raw
    return raw
