"""Re-inject lines a compressor must not lose (used by bash_compress.compress).

Error and warning lines come first and are never capped or evicted. The other
preserved lines (credential-bearing, distinctive tokens) follow in input order
and are capped, so a needle-dense output still compresses. Deterministic: the
order depends only on line positions, never on set iteration.
"""
from __future__ import annotations

import re

# Warning lines are signal the model must see, like error lines
# ("warning:", "DeprecationWarning", "1 warning in 2s").
WARNING_LINE_RE = re.compile(r"(?i)\bwarn(?:ing)?s?\b|\b[A-Za-z]+Warning\b")


# Tables the user asked pytest for (--durations, --cov-report). Their rows look
# like ordinary output, so no other rule keeps them.
_REPORT_START_RE = re.compile(
    r"^=+ slowest (?:\d+ )?(?:test )?durations.*=+$|^[=_-]+ (?:tests )?coverage(?::.*)? [=_-]+$")
_SECTION_RE = re.compile(r"^={5,}")


def _requested_report_lines(lines):
    out = set()
    inside = False
    for i, line in enumerate(lines):
        if _REPORT_START_RE.match(line):
            inside = True
        elif _SECTION_RE.match(line):
            inside = False
        if inside and line.strip():
            out.add(i)
    return out


def find_priority_lines(text, error_patterns, *, is_search=False):
    """Indices of error and warning lines, and of a report the user asked for.

    When ``is_search`` is True, structured ``file:line:content`` grep/rg matches
    of literal words like ``error`` or ``ValueError`` are ordinary search hits
    and are not treated as runtime failures; non-match tool/diagnostic errors
    still stay visible verbatim.
    """
    try:
        from visibility_rule import is_error_or_failure_line, is_search_match_line
    except Exception:
        is_error_or_failure_line = None
        is_search_match_line = None
    lines = text.splitlines()
    out = set() if is_search else _requested_report_lines(lines)
    for i, line in enumerate(lines):
        if is_search and is_search_match_line is not None and is_search_match_line(line):
            continue
        if (
            WARNING_LINE_RE.search(line)
            or any(p.search(line) for p in error_patterns)
            or (is_error_or_failure_line is not None and is_error_or_failure_line(line))
        ):
            out.add(i)
    return out


def reinject(compressed, cleaned, preserved_lines, priority_lines, summarizer_pattern):
    """Return ``compressed`` with missing preserved lines appended."""
    cap = max(1, min(20, len(compressed.splitlines()) // 5))
    original_lines = cleaned.splitlines()
    present = set(compressed.splitlines())
    appended = []
    injected = 0
    skipped_other = 0
    for idx in sorted(priority_lines) + sorted(set(preserved_lines) - set(priority_lines)):
        if idx >= len(original_lines):
            continue
        line = original_lines[idx]
        if line in present:
            continue
        if idx not in priority_lines:
            if summarizer_pattern and line.strip() in compressed:
                continue  # already carried by a summary line
            if injected >= cap:
                skipped_other += 1
                continue
            injected += 1
        appended.append(line)
        present.add(line)
    if not appended:
        return compressed
    if skipped_other:
        appended.append(f"... {skipped_other} more distinctive lines "
                        f"archived in full original (retrieve via expand key) ...")
    return compressed + "\n" + "\n".join(appended)
