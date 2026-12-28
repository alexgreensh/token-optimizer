#!/usr/bin/env python3
"""Shared visibility rule for all Token Optimizer compressors.

Rule enforced across every compressor:
  a) Lines showing an error, failure, exception (including CamelCase names like
     ValueError / TimeoutException), traceback, panic, failing test, or
     non-zero exit stay visible verbatim.
  b) Ordinary hidden content is allowed ONLY when the output states exactly
     what was hidden, by count and place (e.g. "21 more matches in src/x.py
     (lines 40-212)"), followed by the exact runnable expand command.
  c) Counts must exactly match what was hidden; output stays deterministic;
     fail open on any error.
  d) If expand storage write fails or the entry was pruned, return the original
     output untouched.

Search-hit distinction:
  Grep/ripgrep/git-grep match lines in structured ``file:line:content`` form
  (where the path is non-empty, not numeric, not a tool diagnostic prefix such
  as ``rg:``/``grep:``/``git:``/``fatal:``/``error:``, and not a Python stack
  frame ``File "...", line N``) are ordinary search hits even when the matched
  source code contains the literal word "error" or an exception name. Search
  *failures* are identified by non-zero exit code, non-empty stderr, or
  non-match diagnostic/error lines on stdout, all of which stay visible verbatim
  (or pass through raw).
"""

from __future__ import annotations

import re
import sys
from functools import lru_cache


@lru_cache(maxsize=4)
def _line_pattern(expression):
    # Short Bash output uses protected() alone. Compile the large diagnostic
    # patterns only when scanning lines, once per expression.
    return re.compile(expression)

# Structured grep/rg/ag/ack/git-grep match line: file:line:content
_SEARCH_MATCH_RE = re.compile(r"^((?:[A-Za-z]:)?[^:\n]+):(\d+):(.*)$")

# Tool-diagnostic prefixes that can look superficially like `word:digits:`
# or appear on stdout when stderr is merged (2>&1).
_SEARCH_TOOL_ERROR_PREFIXES = (
    "rg:",
    "grep:",
    "egrep:",
    "fgrep:",
    "ag:",
    "ack:",
    "git:",
    "fatal:",
    "error:",
    "warning:",
    "traceback",
)

# Python stack frame line (never a grep match even though it has colons/digits).
_PY_FRAME_RE = re.compile(r'^\s*File\s+"[^"]+",\s+line\s+\d+')

# CamelCase exception/error class names: ValueError, TimeoutException,
# NullPointerException, AssertionError, SegmentationFault, etc.
_EXCEPTION_NAME_RE = re.compile(
    r"\b[A-Z][A-Za-z0-9_]*(?:Error|Exception|Fault|Panic|Failure)\b"
)

# Non-zero exit status indicators (never match HTTP status=200).
_NONZERO_EXIT = (
    r"(?i)(?:"
    r"\bexit(?:ed)?(?:\s+with)?(?:\s+(?:code|status))?\s*[:=]?\s*[1-9]\d*\b|"
    r"\breturn(?:ed)?\s+(?:exit\s+)?(?:code|status)\s*[:=]?\s*[1-9]\d*\b|"
    r"\bexit[_-]?(?:code|status)\s*[:=]\s*[1-9]\d*\b|"
    r"\bprocess\s+completed\s+with\s+exit\s+code\s+[1-9]\d*\b"
    r")"
)

# Strict error/exception/traceback/panic/non-zero-exit pattern (safe even on
# lockfiles where package names like "http-errors" appear).
_STRICT_ERROR = (
    r"(?:"
    r"Traceback \(most recent call last\):|"
    r"^\s*File \"[^\"]+\", line \d+|"
    r"^\s+at\s+\S+\s*\([^)]+:\d+|"
    r"^Caused by:|"
    r"^\s*goroutine \d+|"
    r"##\[error\]|"
    r"\bpanicked at\b|"
    r"(?i:\b(?:panic|fatal(?:\s+error)?)\s*:)|"
    r"^\s*--- FAIL:\s+|"
    r"^FAIL\t\S+|"
    r"^test .+? \.\.\. FAILED\s*$|"
    r"^\s*not ok \d+\s+-|"
    r"^\s*[X✗✖]\s+"
    r")"
)

# General error/failure/exception/traceback/panic/failing-test pattern.
_GENERAL_ERROR = (
    r"(?:"
    r"##\[(?:error|warning)\]|"
    r"(?i:\b(?:error|errors|err!|fatal|panic|panicked|fail|failed|failing|"
    r"failure|failures|exception|traceback|segfault|aborted|oomkilled|"
    r"crashloopbackoff|imagepullbackoff|evicted|unhealthy|timed\s+out|timeout|"
    r"permission\s+denied|access\s+denied|connection\s+refused)\b)|"
    r"^\s*E\s+(?:assert\b|[A-Z][A-Za-z0-9_]*(?:Error|Exception))|"
    # Localized / foreign error markers (mirrors bash_compress._ERROR_STDERR_PATTERNS
    # and _FOREIGN_ERROR_PATTERNS).
    r"(?i:\b(?:fehler|erreur|errore|ошибка|fout|fel|virhe|hiba|hata|erro|blad|l\u1ed7i)\s*[:：])|"
    r"错误\s*[:：]|錯誤\s*[:：]|エラー\s*[:：]|오류\s*[:：]|"
    r"\u0e02\u0e49\u0e2d\u0e1c\u0e34\u0e14\u0e1e\u0e25\u0e32\u0e14|"
    r"\u05e9\u05d2\u05d9\u05d0\u05d4|"
    r"\u062e\u0637\u0623|"
    r"\u062e\u0637\u0627"
    r")"
)


def is_search_match_line(line: str) -> bool:
    """Return True iff ``line`` is a structured ``file:line:content`` search hit.

    Distinguishes ordinary grep/rg/git-grep matches of literal words like
    ``error`` or ``ValueError`` inside source code from actual tool failures
    (``rg: ...``, ``grep: ...``, tracebacks, exit-code lines).
    """
    if not line:
        return False
    stripped = line.lstrip()
    low = stripped.lower()
    if low.startswith(_SEARCH_TOOL_ERROR_PREFIXES):
        return False
    if _PY_FRAME_RE.match(line):
        return False
    m = _SEARCH_MATCH_RE.match(line)
    if not m:
        return False
    fname = m.group(1).strip()
    if not fname or fname.isdigit():
        return False
    # Reject lines where the "filename" contains whitespace-only or starts with
    # common diagnostic words followed by space (e.g. "Error in file:10: ...").
    if " " in fname and not ("/" in fname or "\\" in fname):
        return False
    return True


def extract_search_line_number(line: str) -> int | None:
    """Extract the 1-based line number from a ``file:line:content`` search hit."""
    m = _SEARCH_MATCH_RE.match(line)
    if not m:
        return None
    try:
        return int(m.group(2))
    except (TypeError, ValueError):
        return None


_BENIGN_ZERO_ERR_RE = re.compile(
    r"\b(?:0|no|zero|without)\s+(?:errors?|failures?|failed)\b|"
    r"\b(?:error_count|errors|failures|failed)\s*[:=]\s*0\b",
    re.I,
)

# Failure lines that carry no literal "error" word (shared with emit_safety_gate).
_NON_ERROR_FAILURE = (
    r"(?:"
    r"(?i:\b(?:errors?|error_count|failures?|failed)\s*[:=]\s*0*[1-9]\d*\b)|"
    r"(?i:\bcommand\s+not\s+found\b)|"
    r"(?i:\bno\s+such\s+file\s+or\s+directory\b)|"
    r"^CONFLICT\b|(?i:\bmerge\s+conflict\b)|"
    r"\[rejected\]|"
    r"(?i:\bkilled\b|\b(?:http(?:/\d+(?:\.\d+)?)?|status(?:_code)?)"
    r"[\s:=]+[45]\d\d\b|\b[45]\d\d\s+(?:forbidden|unauthorized|not found|"
    r"bad request|too many requests|bad gateway|service unavailable|"
    r"internal server error|gateway timeout)\b)|"
    r"(?i:\bexceeded\s+its\s+progress\s+deadline\b)|"
    r"(?i:\bno\s+space\s+left\s+on\s+device\b)|"
    r"(?i:\baddress\s+already\s+in\s+use\b)|"
    r"(?i:\bread-only\s+file\s+system\b)|"
    r"(?i:\bcannot\s+(?:access|open|create|remove)\b)|"
    r"(?i:\b(?:could|unable)\s+to\s+resolve\b)"
    r")"
)

_STRICT_PANIC_RE = re.compile(
    r"\b(?:fatal|panic|panicked|segfault|segmentation fault|core dumped|out of memory)\b",
    re.I,
)


def is_strict_critical_line(line: str) -> bool:
    """True for unambiguous hard failures (traceback, fatal/panic, non-zero exit)
    that must stay visible even when matched inside a ``file:line:content`` search hit."""
    if not line or not line.strip():
        return False
    return bool(
        _line_pattern(_STRICT_ERROR).search(line)
        or _line_pattern(_NONZERO_EXIT).search(line)
        or _STRICT_PANIC_RE.search(line)
        or _line_pattern(_NON_ERROR_FAILURE).search(line)
    )


def is_error_or_failure_line(
    line: str,
    *,
    strict_exception_only: bool = False,
    include_stack_frames: bool = True,
) -> bool:
    """Return True if ``line`` shows an error, failure, exception, traceback,
    panic, failing test, or non-zero exit that must stay visible verbatim.
    """
    if not line or not line.strip():
        return False
    if not include_stack_frames and _PY_FRAME_RE.match(line):
        return False
    if _EXCEPTION_NAME_RE.search(line):
        return True
    if _line_pattern(_NONZERO_EXIT).search(line):
        return True
    if _line_pattern(_STRICT_ERROR).search(line):
        return True
    if _line_pattern(_NON_ERROR_FAILURE).search(line):
        return True
    if strict_exception_only:
        return False
    # A zero counter only excuses itself. Other counters and errors on
    # this same line still need to survive the final render.
    if not _line_pattern(_GENERAL_ERROR).search(line):
        return False
    return not _BENIGN_ZERO_ERR_RE.search(line) or bool(_line_pattern(_GENERAL_ERROR).search(_BENIGN_ZERO_ERR_RE.sub(" ", line)))


def format_line_range(line_numbers: list[int]) -> str:
    """Format a non-empty sequence of 1-based line numbers as ``line N`` or ``lines A-B``."""
    if not line_numbers:
        return ""
    lo = min(line_numbers)
    hi = max(line_numbers)
    if lo == hi:
        return f"line {lo}"
    return f"lines {lo}-{hi}"


def format_line_ranges(line_numbers: list[int]) -> str:
    """Format sorted 1-based line numbers into exact contiguous ranges."""
    if not line_numbers:
        return ""
    nums = sorted(set(line_numbers))
    runs: list[tuple[int, int]] = []
    start = prev = nums[0]
    for n in nums[1:]:
        if n == prev + 1:
            prev = n
        else:
            runs.append((start, prev))
            start = prev = n
    runs.append((start, prev))
    return ", ".join(f"line {a}" if a == b else f"lines {a}-{b}" for a, b in runs)


@lru_cache(maxsize=2)
def _whole_text_critical_re(strict_exception_only: bool) -> re.Pattern[str]:
    """One multiline pattern that matches at least every line the per-line rules match."""
    parts = [_EXCEPTION_NAME_RE.pattern, "(?i:" + _NONZERO_EXIT.replace("(?i)", "", 1) + ")", _STRICT_ERROR,
             _NON_ERROR_FAILURE, "(?i:" + _STRICT_PANIC_RE.pattern + ")"]
    return re.compile("|".join(parts + ([] if strict_exception_only else [_GENERAL_ERROR])), re.MULTILINE)


def find_missing_critical_lines(
    raw_text: str,
    compressed_text: str,
    *,
    is_search: bool = False,
    strict_exception_only: bool = False,
) -> list[tuple[int, str]]:
    """Return ``(1-based line_no, line)`` for every critical line in ``raw_text``
    that is not visible verbatim in ``compressed_text`` (O(N+M))."""
    if not raw_text:
        return []
    # No match anywhere means no critical line. Only for text whose lines end in plain
    # newlines: splitlines() also splits at the characters below, "^" does not.
    if (raw_text.isascii() and not any(c in raw_text for c in "\r\x0b\x0c\x1c\x1d\x1e")
            and not _whole_text_critical_re(strict_exception_only).search(raw_text)):
        return []
    comp_lines = compressed_text.splitlines()
    comp_set = set(comp_lines)
    missing: list[tuple[int, str]] = []
    for idx, line in enumerate(raw_text.splitlines(), 1):
        stripped = line.strip()
        if not stripped:
            continue
        if line in comp_set:
            continue
        if is_search and is_search_match_line(line):
            if not is_strict_critical_line(line):
                continue
        elif not is_error_or_failure_line(line, strict_exception_only=strict_exception_only):
            continue
        missing.append((idx, line))
    return missing


_GENERIC_OMIT_LINE_RE = re.compile(
    r"(?m)^\.\.\.\s+(\d+)\s+lines?\s+omitted(?:\s*\([^)]*\))?\s*\.\.\.$"
)
_DIFF_MORE_LINE_RE = re.compile(
    r"(?m)^\.\.\.\s+\((\d+)\s+more\s+lines,\s+([^)]+)\)$"
)
_ANY_DECLARED_HIDE_RE = re.compile(
    r"(?i)(?:"
    r"\.\.\.\s*\(?\d+\s+(?:more\s+)?(?:lines?|matches?|files?|items?|entries|stack frames|non-file lines|preamble lines|extra lines)\b|"
    r"\b\d+\s+(?:more\s+)?(?:lines?|matches?|files?|items?|entries)\s+(?:omitted|hidden|archived|truncated)\b|"
    r"\[Folded noisy matches:\s*\d+|"
    r"\[large_output_policy:\s*\d+\s+of\s+\d+\s+lines\s+hidden|"
    r"plus\s+\d+\s+more\s+files\s+with\s+matches"
    r")"
)
_ARCHIVE_POINTER_START = "\n\n[Full result archived ("


def compress_generic_exact(text: str, *, head_n: int = 20, tail_n: int = 20) -> str:
    """Generic structural/log compression with exact raw-line omission counts
    and zero dropped critical lines."""
    lines = text.splitlines()
    # Collapse consecutive identical lines while tracking exact raw line spans.
    collapsed: list[tuple[str, int, int, int]] = []  # (rendered, start_lno, end_lno, raw_count)
    run_val: str | None = None
    run_start = 1
    run_count = 0

    def _flush(end_lno: int) -> None:
        if run_val is None:
            return
        if run_count > 1 and is_error_or_failure_line(run_val):
            collapsed.extend((run_val, i, i, 1) for i in range(run_start, end_lno + 1))
            return
        rendered = f"{run_val}  (x{run_count})" if run_count > 1 else run_val
        collapsed.append((rendered, run_start, end_lno, run_count))

    for idx, ln in enumerate(lines, 1):
        if ln == run_val:
            run_count += 1
        else:
            _flush(idx - 1)
            run_val = ln
            run_start = idx
            run_count = 1
    _flush(len(lines))

    if len(collapsed) <= head_n + tail_n:
        return "\n".join(item[0] for item in collapsed)

    head = collapsed[:head_n]
    tail = collapsed[len(collapsed) - tail_n:]
    middle = collapsed[head_n:len(collapsed) - tail_n]

    kept_middle: list[str] = []
    omitted_raw_lines: list[int] = []
    for rendered, s_lno, e_lno, _cnt in middle:
        if is_error_or_failure_line(rendered) or re.search(r"(?i)\bwarn(?:ing)?s?\b", rendered):
            kept_middle.append(rendered)
        else:
            omitted_raw_lines.extend(range(s_lno, e_lno + 1))

    out = [item[0] for item in head]
    if omitted_raw_lines:
        ranges = format_line_ranges(omitted_raw_lines)
        if kept_middle:
            out.append(
                f"... {len(omitted_raw_lines)} lines omitted ({ranges}; "
                f"kept {len(kept_middle)} error/warning lines) ..."
            )
            out.extend(kept_middle)
        else:
            out.append(f"... {len(omitted_raw_lines)} lines omitted ({ranges}) ...")
    elif kept_middle:
        out.extend(kept_middle)
    out.extend(item[0] for item in tail)
    return "\n".join(out)


_MORE_MATCHES = re.compile(
    r"(?m)^  \.\.\. (\d+) more matches in (.+) \((?:lines? [\d, -]+|content omitted)\) \.\.\.$"
)


def _recount_matches(raw_lines, result):
    """Count actual remaining hits per file after priority and error reinjection."""
    from bash_compress import _SEARCH_FILE_LINE_RE
    from collections import Counter
    hidden = {marker[2]: [] for marker in _MORE_MATCHES.finditer(result)}
    if not hidden:
        return result
    visible = Counter(result.splitlines())
    for line in raw_lines:
        if visible[line]:
            visible[line] -= 1
            continue
        hit = _SEARCH_FILE_LINE_RE.match(line)
        if hit and hit[1] in hidden:
            hidden[hit[1]].append(int(hit[2]))

    def update(marker):
        name = marker[2]
        numbers = hidden[name]
        if len(numbers) == int(marker[1]):
            return marker[0]
        if not numbers:
            return ""
        return f"  ... {len(numbers)} more matches in {name} ({format_line_ranges(numbers)}) ..."

    return _MORE_MATCHES.sub(update, result)


def enforce_visibility_and_exact_hidden(
    raw_text: str,
    compressed_text: str,
    *,
    is_search: bool = False,
    skip_hidden_check: bool = False,
) -> str:
    """Enforce zero hidden critical lines and accurate hidden-line declaration.

    Called on compressed Bash output before attaching the archive pointer.
    Deterministic and fail-open.
    """
    if not raw_text or not compressed_text or compressed_text == raw_text:
        return compressed_text

    result = compressed_text
    if is_search and "[Folded noisy matches:" in result:
        result = result.replace("ALL matching filenames listed; ", "Some filenames grouped; ", 1)

    # 1. Guarantee every critical line in raw_text is visible verbatim.
    missing_crit = find_missing_critical_lines(raw_text, result, is_search=is_search)
    if missing_crit:
        result = result + "\n" + "\n".join(ln for _, ln in missing_crit)

    if skip_hidden_check:
        return result

    # 2. Compute exact hidden raw lines (O(N+M) via line set).
    raw_lines = raw_text.splitlines()
    if is_search and result.startswith("[Search results:"):
        result = _recount_matches(raw_lines, result)
    res_lines = result.splitlines()
    res_set = set(res_lines) | {ln.strip() for ln in res_lines}
    hidden_nos = [
        idx for idx, ln in enumerate(raw_lines, 1)
        if ln.strip() and ln not in res_set and ln.strip() not in res_set
    ]
    if not hidden_nos:
        return result

    exact_count = len(hidden_nos)
    exact_ranges = format_line_ranges(hidden_nos)

    # Fix up known generic/diff omission markers if their count drifted (e.g. after reinject).
    m_gen = _GENERIC_OMIT_LINE_RE.search(result)
    if m_gen:
        declared = int(m_gen.group(1))
        if declared != exact_count or "line" not in m_gen.group(0).split("omitted", 1)[-1]:
            replacement = f"... {exact_count} lines omitted ({exact_ranges}) ..."
            result = result[:m_gen.start()] + replacement + result[m_gen.end():]
        return result

    m_diff = _DIFF_MORE_LINE_RE.search(result)
    if m_diff:
        declared = int(m_diff.group(1))
        stats_tail = m_diff.group(2)
        if declared != exact_count or "lines " not in stats_tail:
            replacement = f"... ({exact_count} more lines, {exact_ranges}, {stats_tail})"
            result = result[:m_diff.start()] + replacement + result[m_diff.end():]
        return result

    # If no hidden-count declaration exists at all, append an exact one.
    if not _ANY_DECLARED_HIDE_RE.search(result):
        result = result + f"\n... {exact_count} lines omitted ({exact_ranges}) ..."

    return result


def enforce_baseline_safe(
    text: str,
    raw_output: str,
    archive_key: str | None,
    *,
    threshold_chars: int = 30_000,
    stub_chars: int = 2200,
    is_search: bool = False,
) -> str:
    """Line-boundary, visibility-preserving baseline-size invariant.

    - For raw outputs <= threshold_chars (30 KB), if compressed+pointer would
      exceed raw_output, return raw_output untouched rather than slicing the
      preview mid-sentence and dropping matches/critical lines/hidden counts.
    - For raw outputs > threshold_chars, if compressed+pointer exceeds stub_chars,
      trim cleanly on line boundaries while keeping every critical line and an
      exact hidden-line declaration + archive pointer; if even those exceed
      stub_chars, return raw_output untouched (fail-open).
    """
    cap = len(raw_output) if len(raw_output) <= threshold_chars else stub_chars
    if len(text) <= cap or text == raw_output:
        return text

    # Short output: compressed + pointer is larger than raw -> serve raw verbatim.
    if len(raw_output) <= threshold_chars:
        return raw_output

    raw_lines = raw_output.splitlines()
    crit_lines: list[tuple[int, str]] = []
    for idx, ln in enumerate(raw_lines, 1):
        if not ln.strip():
            continue
        if is_search and is_search_match_line(ln):
            if is_strict_critical_line(ln):
                crit_lines.append((idx, ln))
            continue
        if is_error_or_failure_line(ln):
            crit_lines.append((idx, ln))

    def _safe_head(s: str, limit: int) -> str:
        from bash_compress import _unicode_safe_head
        return _unicode_safe_head(s, limit)

    if not archive_key:
        if crit_lines:
            return raw_output
        return _safe_head(text, cap)

    try:
        from archive_result import build_archive_pointer
        pointer = build_archive_pointer("", len(raw_output), archive_key)
    except Exception:
        return raw_output

    if not pointer or len(pointer) >= cap:
        return raw_output

    # Strip existing pointer suffix before trimming body on line boundaries.
    body = text
    ptr_pos = body.find(_ARCHIVE_POINTER_START)
    if ptr_pos >= 0:
        body = body[:ptr_pos]

    budget = cap - len(pointer)
    # Single-line preview with no critical lines: cap cleanly on grapheme boundary
    # while keeping the archive pointer intact.
    if "\n" not in body and not crit_lines:
        return _safe_head(body, budget) + pointer

    # Reserve space for critical lines and an exact omission footer.
    crit_block = "\n".join(ln for _, ln in crit_lines)
    reserve_footer = 96
    head_budget = budget - (len(crit_block) + 1 if crit_block else 0) - reserve_footer
    if head_budget < 80:
        return raw_output

    kept_lines: list[str] = []
    used = 0
    for ln in body.splitlines():
        add_len = len(ln) + (1 if kept_lines else 0)
        if used + add_len > head_budget:
            break
        kept_lines.append(ln)
        used += add_len

    if not kept_lines and not crit_lines:
        return raw_output

    preview = "\n".join(kept_lines)
    if preview.startswith("[Search results:"):
        preview = preview.replace("ALL matching filenames listed; ", "Some filenames may be omitted; ", 1)
    if crit_lines:
        shown = set(kept_lines)
        missing = [ln for _, ln in crit_lines if ln not in shown]
        if missing:
            preview = (preview + "\n" if preview else "") + "\n".join(missing)

    prev_lines = preview.splitlines()
    prev_set = set(prev_lines) | {ln.strip() for ln in prev_lines}
    hidden_nos = [
        idx for idx, ln in enumerate(raw_lines, 1)
        if ln.strip() and ln not in prev_set and ln.strip() not in prev_set
    ]
    if hidden_nos:
        footer = f"... {len(hidden_nos)} lines omitted ({format_line_range(hidden_nos)}) ..."
        preview = (preview + "\n" if preview else "") + footer

    candidate = preview + pointer
    if len(candidate) > cap:
        return raw_output
    return candidate


# Archive identity and recovery checks shared with the expand command.
_ID = re.compile(r"[A-Za-z0-9_-]+")


def valid_session(sid):
    # Archive writers accept short ids. Never clean an invalid id into
    # another session's valid name.
    return (isinstance(sid, str) and sid != "unknown" and not sid.startswith("-")
            and bool(_ID.fullmatch(sid)))


def may_cross_runtimes():
    import os
    return not (os.environ.get("TOKEN_OPTIMIZER_RUNTIME", "").strip()
                or os.environ.get("TOKEN_OPTIMIZER_SNAPSHOT_DIR", "").strip())


def cross_runtime_archive_roots(exclude, runtimes=None):
    """Keep bare expand and delivery in agreement across runtime homes."""
    roots = []
    seen = set(exclude)
    try:
        from runtime_env import ARCHIVE_FALLBACK_RUNTIMES, runtime_home_for
        from plugin_env import snapshot_roots_for_home
    except Exception:
        return roots
    for runtime in ARCHIVE_FALLBACK_RUNTIMES if runtimes is None else runtimes:
        try:
            for snapshot in snapshot_roots_for_home(runtime_home_for(runtime)):
                root = snapshot / "tool-archive"
                if root not in seen:
                    seen.add(root)
                    roots.append(root)
        except Exception:
            continue
    return roots


# Windows counts a thread's work in steps of 1/64 s. One step can fall into any lookup, two are real work.
LOOKUP_CPU_S, LOOKUP_WALL_S = 0.020 if sys.platform == "win32" else 0.010, 0.100


def _is_spent(deadline, cpu_deadline):
    import time
    return ((cpu_deadline is not None and time.thread_time() >= cpu_deadline)
            or (deadline is not None and time.monotonic() >= deadline))


def delivery_entry(expected, rendered):
    """Only trust an unambiguous lookup of the file we actually wrote."""
    from plugin_env import snapshot_dir_candidates
    from refetch_fingerprint import expand_command
    import time

    key = expected.stem
    command = expand_command(key)
    before, match, after = rendered.rpartition(command)
    if not match or before.rpartition("\n")[2].strip():
        return None
    suffix = after.partition("\n")[0].strip()
    if suffix and suffix != "--session " + expected.parent.name:
        return None
    # A bare pointer searches every session. Never narrow it to the writer's
    # session just for verification, or a duplicate elsewhere goes unnoticed.
    session = expected.parent.name if suffix else None
    roots = [p / "tool-archive" for p in snapshot_dir_candidates()]
    if " --runtime " not in command and may_cross_runtimes():
        roots.extend(cross_runtime_archive_roots(roots))
    # The lookup's own work is what a huge archive makes long. Time spent waiting for a
    # busy machine to run us says nothing about the archive, so it only meets the ceiling.
    path = find_entry(roots, key, session, deadline=time.monotonic() + LOOKUP_WALL_S,
                      cpu_deadline=time.thread_time() + LOOKUP_CPU_S)
    if not path or not path.samefile(expected):
        return None
    return read_entry(path)


def _session_folders(root, session, deadline, cpu_deadline):
    import os
    if session:
        folder = root / session
        if folder.is_dir() and not folder.is_symlink():
            yield folder
        return
    # Stream large session directories. An incomplete hook lookup must
    # abandon the preview, even if it has already found one good match.
    with os.scandir(root) as folders:
        for folder in folders:
            if _is_spent(deadline, cpu_deadline):
                raise TimeoutError("archive lookup budget exhausted")
            if _ID.fullmatch(folder.name) and folder.is_dir(follow_symlinks=False):
                yield root / folder.name


def find_entry(roots, key, session=None, *, deadline=None, cpu_deadline=None):
    """Reject collisions, including a damaged copy alongside a readable one."""
    if not isinstance(key, str) or key.startswith("-") or not _ID.fullmatch(key):
        return None
    if session is not None and not valid_session(session):
        return None
    found = None
    try:
        for root in dict.fromkeys(roots):
            if _is_spent(deadline, cpu_deadline):
                return None
            if not root.is_dir() or root.is_symlink():
                continue
            for folder in _session_folders(root, session, deadline, cpu_deadline):
                path = folder / (key + ".json")
                if path.is_symlink():
                    return None
                if not path.exists():
                    continue
                if not path.is_file() or (found and not found.samefile(path)):
                    return None
                found = path
    except OSError:
        return None
    return found


def read_entry(path):
    if (path.is_symlink() or path.parent.is_symlink() or path.parent.parent.is_symlink()
            or not path.is_file()):
        raise ValueError("unsafe archive path")
    import hashlib
    # Validate the MCP identity and the snapshot against the same bytes.
    from refetch_fingerprint import read_archive
    data = read_archive(path, path.stem)
    if not isinstance(data, dict) or not isinstance(data.get("response"), str):
        raise ValueError("invalid archive response")
    response = data["response"]
    if data.get("tool_use_id", path.stem) != path.stem:
        raise ValueError("archive key mismatch")
    if data.get("session_id", path.parent.name) != path.parent.name:
        raise ValueError("archive session mismatch")
    digest = data.get("response_sha256") or data.get("content_sha256")
    if digest and digest != hashlib.sha256(response.encode("utf-8")).hexdigest():
        raise ValueError("archive content mismatch")
    # Older PostToolUse entries counted characters before redaction.
    if (data.get("chars", len(response)) != len(response) and not data.get("truncated")
            and not (data.get("archived_from") == "PostToolUse"
                     and ("[REDACTED" in response or " REDACTED:" in response))):
        raise ValueError("archive length mismatch")
    return data


def index_matches(roots, session, row, *, store=None):
    """Never advertise stale indexed content as a retrievable result."""
    import hashlib
    path = find_entry(roots, row.get("tool_use_id"), session)
    if not path:
        return False
    try:
        data = read_entry(path)
        text = data["response"]
        digest = row.get("output_hash")
        if not digest:
            return True
        full = hashlib.sha256(text.encode("utf-8")).hexdigest()
        if len(digest) != 16:
            return digest == full
        if digest == full[:16]:
            return True
        # A prefix hash alone cannot authenticate matches in the tail.
        return (store is not None and "host_key" not in data and len(text) > 10000
                and digest == hashlib.sha256(text[:10000].encode("utf-8")).hexdigest()[:16]
                and store.indexed_output_matches(row["tool_use_id"], text))
    except (ValueError, OSError):
        return False


# Shell-specific delivery rules run before any lossy fallback.
_PATCH = re.compile(r"(?m)^(?:diff --(?:git|cc|combined) |@@+ -\d+|--- [^\n]+\n\+\+\+ )")
_GIT = re.compile(r"(?:^|[\s;&|(/])git(?:\s|$)")
_DIFF = re.compile(r"(?:^|[\s;&|(/])(?:diff|diff3|interdiff|range-diff)(?:\s|$)")


def streams_output(argv):
    """Pass watch/follow modes directly through, including boolean assignments."""
    for arg in argv[1:]:
        flag = arg.partition("=")[0]
        if flag in ("--follow", "--watch", "--watch-only", "--watchAll", "--watch-all"):
            return True
        if flag == "-w" and argv[0] in ("tsc", "webpack", "vitest", "mocha", "ava", "npx"):
            return True
        if argv[0] in ("tail", "journalctl", "kubectl", "docker") and re.match(r"^-[^-]*[fFw]", flag):
            return True
    return False


def protected(command, raw):
    """A deliberate pass-through must not fall through to a generic summary."""
    import shlex
    if "\0" in raw or len(raw) > 5_242_880 or _DIFF.search(command):
        return True
    if re.search(r"(?:^|\s)--(?:json|porcelain(?:=\S+)?|null|print0)(?:\s|$)", command):
        return True
    # Inspect terminal-visible headers only. The caller still holds the
    # original bytes, including color codes and line endings.
    if "\x1b" in raw:
        from bash_compress import _strip_ansi
        raw = _strip_ansi(raw)
    if ("@@" in raw or "diff --" in raw or "+++ " in raw) and _PATCH.search(raw):
        return True
    if not _GIT.search(command):
        return False
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        lexer.commenters = ""
        tokens = list(lexer)
    except ValueError:
        return True
    for index, token in enumerate(tokens):
        if token.rsplit("/", 1)[-1] != "git":
            continue
        i = index + 1
        while i < len(tokens) and tokens[i].startswith("-"):
            i += 2 if tokens[i] in ("-c", "-C", "--git-dir", "--work-tree", "--namespace") else 1
        if i >= len(tokens):
            return True
        sub = tokens[i]
        args = tokens[i + 1:]
        if sub not in ("log", "status", "branch", "grep", "ls-files"):
            return True
        if sub == "status" and any(
            a.startswith(("--porcelain", "--short")) or re.match(r"^-[^-]*[sz]", a)
            for a in args
        ):
            return True
        if sub == "branch" and any(a.startswith("--format") for a in args):
            return True
        if sub == "log" and any(a.startswith(("--format", "--pretty", "--raw"))
                                or a in ("--oneline", "-z", "-p", "--patch") for a in args):
            return True
        if sub == "ls-files" and any(
            a.startswith("-") and a not in ("--", "--cached", "-c", "--others", "-o",
                                            "--exclude-standard", "--full-name", "--modified", "-m",
                                            "--deleted", "-d", "--deduplicate")
            for a in args
        ):
            return True
    return False


def listing(command):
    """Only formats that contain a single path per row qualify."""
    import shlex
    if "ls-files" not in command and not ("grep" in command or "rg" in command):
        return None
    try:
        args = shlex.split(command)
    except ValueError:
        return None
    if "ls-files" in args and "git" in args:
        return "git ls-files"
    if "--files" in args and "rg" in args:
        return "rg --files"
    if any(cmd in args for cmd in ("grep", "rg")) and any(
        a in ("--files-with-matches", "--files-without-match") or
        re.fullmatch(r"-[riInFhEHwsv]*[lL][riInFhEHwsv]*", a) for a in args
    ):
        return "grep files"
    return None


def fold_runs(text):
    """Show one copy and the exact run length. Leave unique prose intact."""
    from itertools import groupby
    if "\r" in text or "[repeat previous line " in text:
        return None
    rows = []
    for line, group in groupby(text.split("\n")):
        count = sum(1 for _ in group)
        if count > 3 and not is_error_or_failure_line(line):
            rows.extend((line, f"[repeat previous line {count - 1} more times]"))
        else:
            rows.extend([line] * count)
    result = "\n".join(rows)
    return result if len(result) < len(text) * .90 else None


def delivery_preflight_ok(raw, rendered, nudge=None):
    """Pure savings, redaction, and visibility checks before archiving to disk."""
    try:
        import os
        import archive_result
        from bash_compress import _baseline_visible_chars
        from refetch_fingerprint import measure_py_path
        from token_estimate import estimate_tokens

        if not rendered or rendered == raw or not os.path.isfile(measure_py_path()):
            return False
        baseline = raw[:_baseline_visible_chars(len(raw))]
        if estimate_tokens(rendered) + estimate_tokens(nudge or "") >= estimate_tokens(baseline):
            return False
        safe = archive_result._redact_credentials(raw)
        if safe != raw:
            if safe.count("\n") != raw.count("\n"):
                return False
            visible = set(rendered.split("\n"))
            if any(a != b and a not in visible for a, b in zip(raw.split("\n"), safe.split("\n"))):
                return False
        return enforce_visibility_and_exact_hidden(
            raw, rendered, is_search=rendered.startswith("[Search results:"), skip_hidden_check=True
        ) == rendered
    except Exception:
        return False


def archived_preview(command, raw, preview, *, feature, exit_code, nudge=None):
    """Only deliver a net saving with a readable, exact snapshot and working pointer."""
    try:
        import hashlib
        import os
        import archive_result
        from bash_compress import _enforce_baseline_invariant
        from emit_safety_gate import gate_or_none
        from refetch_fingerprint import measure_py_path
        from runtime_env import detect_runtime

        if not preview or raw == preview or not os.path.isfile(measure_py_path()):
            return None
        session = os.environ.get("CLAUDE_SESSION_ID", "")
        if session and session != "unknown" and not valid_session(session):
            return None
        # Qualify the generated key without exposing a session id in shell output.
        identity = "\0".join((detect_runtime(), session, command, raw))
        key = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]
        if not key or not _ID.fullmatch(key) or key.startswith("-"):
            return None
        pointer = archive_result.build_archive_pointer(preview, len(raw), key)
        rendered = _enforce_baseline_invariant(pointer, raw, key)
        if rendered != pointer and (listing(command) or preview.startswith("[Grep ") or "[repeat previous line " in preview):
            return None
        if not delivery_preflight_ok(raw, rendered, nudge):
            return None
        gated = gate_or_none(raw, rendered, feature=feature, tool_name="Bash", command=command,
                             exit_code=exit_code, require_expand=True)
        if not gated:
            return None
        try:
            archived_key = archive_result.archive_original(
                raw, session, key, "Bash",
                verify_fn=lambda _p: verified_delivery(raw, gated, nudge, key=key, session_id=session),
            )
        except TypeError:
            archived_key = archive_result.archive_original(raw, session, key, "Bash")
            if not archived_key or not verified_delivery(raw, gated, nudge, key=key, session_id=session):
                return None
        if not archived_key or not archive_result.archive_entry_exists(session, archived_key):
            return None
        return gated
    except Exception:
        return None


def verified_delivery(raw, rendered, nudge=None, *, key=None, session_id=None):
    """Apply the same final check to wrapped pipeline, read and build output."""
    try:
        import os
        import archive_result
        from bash_compress import _baseline_visible_chars
        from refetch_fingerprint import measure_py_path
        from token_estimate import estimate_tokens

        if not rendered or rendered == raw or not os.path.isfile(measure_py_path()):
            return False
        if key is None:
            matches = re.findall(r"\bexpand ([A-Za-z0-9_][A-Za-z0-9_-]*)", rendered)
            if not matches:
                return False
            key = matches[-1]
        baseline = raw[:_baseline_visible_chars(len(raw))]
        if estimate_tokens(rendered) + estimate_tokens(nudge or "") >= estimate_tokens(baseline):
            return False
        session = (session_id if session_id is not None else os.environ.get("CLAUDE_SESSION_ID")) or "unknown"
        path = archive_result._archive_dir_for_session(session) / (key + ".json")
        data = delivery_entry(path, rendered)
        if not data or data.get("truncated") or data.get("tool_name") != "Bash":
            return False
        if data["response"] != raw:
            # A redacted snapshot is sufficient only when the changed
            # lines themselves survive verbatim in the visible result.
            safe = archive_result._redact_credentials(raw)
            if safe != data["response"] or safe.count("\n") != raw.count("\n"):
                return False
            visible = set(rendered.split("\n"))
            if any(a != b and a not in visible for a, b in zip(raw.split("\n"), safe.split("\n"))):
                return False
        # The shared visibility rule must leave the final display intact.
        # Appending a missing line here would change the already priced result.
        return enforce_visibility_and_exact_hidden(
            raw, rendered, is_search=rendered.startswith("[Search results:"), skip_hidden_check=True
        ) == rendered
    except Exception:
        return False


def group_listing(text, label):
    from builtin_tool_compress import render_paths
    return render_paths(text, label)
