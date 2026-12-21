#!/usr/bin/env python3
"""Measure carried tool-result cost by (tool, size_class, shape_class) and
estimate lossless removable carry units (aggregates only).

Reuses scripts/bench_replay.py, scripts/oracle_workload_parse.py,
scripts/oracle_workload_session.py, scripts/oracle_workload_billing.py, and
scripts/oracle_workload_format.py. Emits aggregates only (never transcript
text, file paths, or command arguments) and runs a strict allowlist privacy
self-check before printing.

Compatible with Python 3.9 and isolated stdlib-only invocation
(`python3 -I -S -B scripts/oracle_result_carry.py <export_dir>`).
"""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import sys
from typing import Any, Optional

_SCRIPTS_DIR = Path(__file__).resolve().parent

try:
    from scripts import bench_replay as _replay
    from scripts import oracle_workload_billing as _billing
    from scripts import oracle_workload_format as _fmt
    from scripts import oracle_workload_parse as _parse
    from scripts import oracle_workload_session as _sess
except ImportError:
    if str(_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPTS_DIR))
    import bench_replay as _replay
    import oracle_workload_billing as _billing
    import oracle_workload_format as _fmt
    import oracle_workload_parse as _parse
    import oracle_workload_session as _sess

SCHEMA_VERSION = 1

SIZE_CLASSES: tuple[tuple[str, int, Optional[int]], ...] = (
    ("0_to_1k_chars", 0, 1000),
    ("1k_to_4k_chars", 1000, 4000),
    ("4k_to_16k_chars", 4000, 16000),
    ("16k_to_64k_chars", 16000, 64000),
    ("64k_plus_chars", 64000, None),
)

SHAPE_CLASSES: tuple[str, ...] = (
    "test_log", "build_log", "file_read", "search", "json", "diff", "listing", "other",
)

REMOVABLE_MECHANISMS: tuple[str, ...] = (
    "unchanged_file_regions", "duplicate_context_blocks", "passing_test_noise",
    "progress_bars", "repeated_stack_frames", "repeated_search_prefixes",
)

CLOSED_TOOL_NAMES: frozenset[str] = frozenset({
    "Bash", "Read", "Write", "Edit", "MultiEdit", "NotebookEdit",
    "Grep", "Glob", "Agent", "Task", "TaskCreate", "TaskUpdate",
    "ToolSearch", "AskUserQuestion", "ScheduleWakeup", "Skill",
    "ListAgents", "WebFetch", "WebSearch", "PowerShell", "mcp",
    "wait", "other",
})

# Conservative pointer cost when archiving a shrunk result on disk (tokens).
POINTER_OVERHEAD_TOKENS = 45
MIN_NET_REMOVAL_RATIO = 0.10
# Contiguous block size for cross-call duplicate / unchanged region matching.
MIN_DUP_BLOCK_LINES = 4
MIN_DUP_BLOCK_CHARS = 120
# Minimum consecutive lines for in-output repeated stack frame collapse.
MIN_STACK_BLOCK_LINES = 3

# Classifiers and lossless removable detectors.
_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_DIFF_MARKER_RE = re.compile(r"(?m)^(?:diff --(?:git|cc|combined) |@@ -\d+)")
_DIFF_HDR_PAIR_RE = re.compile(r"(?m)^--- [^\n]+\n\+\+\+ [^\n]+")
_SEARCH_LINE_RE = re.compile(r"^(?:[A-Za-z]:)?[^\s:\r\n][^:\r\n]*:\d+[:\-]")
_NUMBERED_READ_RE = re.compile(r"^\s*\d+(?:\u2192|\t)(.*)$")
_NUMBERED_SPACE_RE = re.compile(r"^\s*\d+\s{2,}(.*)$")
_LS_LONG_RE = re.compile(r"^(?:total\s+\d+|[dlcbps-][rwxstST-]{9}[@+]?\s+\d+\s+)")
_PLAIN_PATH_RE = re.compile(r"^(?:\./|/)?[\w.@+-]+(?:/[\w.@+-]+)+/?$")

_TEST_LOG_RE = re.compile(
    r"(?:"
    r"={3,}\s*test session starts\s*={3,}|"
    r"::\w+\s+(?:PASSED|FAILED|SKIPPED|XFAIL|XPASS)\b|"
    r"\b\d+\s+passed\b.*\bin\s+[\d.]+s\b|"
    r"^running\s+\d+\s+tests?\b|"
    r"^test\s+\S+\s+\.\.\.\s+(?:ok|FAILED|ignored)\s*$|"
    r"^test result:\s+(?:ok|FAILED)\.|"
    r"^=== RUN\s+\S+|"
    r"^--- (?:PASS|FAIL|SKIP):\s+\S+|"
    r"^(?:ok|FAIL)\t\S+\t|"
    r"^Test Suites:\s+|"
    r"^Tests:\s+\d+|"
    r"^Ran\s+\d+\s+tests?\s+in\s+[\d.]+s|"
    r"^\s*(?:not )?ok\s+\d+\s+-\s+|"
    r"^\s*[✔✖]\s+"
    r")",
    re.MULTILINE,
)

_BUILD_LOG_RE = re.compile(
    r"(?:"
    r"^\s*Compiling\s+\S+|"
    r"^\s*Finished\s+(?:dev|release|test)\b|"
    r"^\s*Building\s+\S+|"
    r"\berror\[E\d{4}\]|"
    r"^make(?:\[\d+\])?:\s|"
    r"^\s*(?:Collecting|Downloading|Using cached|Requirement already satisfied|Installing collected packages)\b|"
    r"^added\s+\d+\s+packages?\b|"
    r"^npm\s+(?:WARN|ERR!)|"
    r"BUILD\s+(?:SUCCESSFUL|FAILED|SUCCESS|FAILURE)\b|"
    r"^#\d+\s+(?:\[|DONE|CACHED|transferring|load )|"
    r"\berror\s+TS\d{3,5}:|"
    r"^[\w./-]+:\d+:\d+:\s*(?:error|warning|note):"
    r")",
    re.MULTILINE,
)

_PASSING_TEST_LINE_RE = re.compile(
    r"(?:"
    r"::\S+\s+(?:PASSED|SKIPPED|XFAIL|XPASS)(?:\s+\[\s*\d+%\])?\s*$|"
    r"^test\s+\S+\s+\.\.\.\s+(?:ok|ignored)\s*$|"
    r"^\s*=== (?:RUN|PAUSE|CONT)\s+\S+|"
    r"^\s*--- (?:PASS|SKIP):\s+\S+|"
    r"^\s*ok\s+\d+\s+-\s+|"
    r"^\s*✔\s+|"
    r"^\s*PASS\s+\S+|"
    r"^\s*collecting\s*\.\.\.\s*$|"
    r"^\s*collected\s+\d+\s+items?\s*$|"
    r"^\s*\.{5,}\s*(?:\[\s*\d+%\])?\s*$"
    r")"
)

_PROGRESS_BAR_LINE_RE = re.compile(
    r"(?:"
    r"^\s*\[[=>#\-.\s]{4,}\]\s*\d+%?|"
    r"^\s*\d{1,3}%\|[^|\n]{2,}\||"
    r"^\s*(?:Compiling|Downloading|Collecting|Using cached|Requirement already satisfied|"
    r"Building wheels?|Created wheel|Stored in directory:|Resolving dependencies?|"
    r"Installing collected packages?|Preparing metadata?)\b|"
    r"^\s*Running\s+`?(?:unittests|target)|\b\d+/\d+\s+\[\d+:\d+<|"
    r"^#\d+\s+(?:\d+\.\d+\s+|CACHED|DONE|transferring|load |resolve )|"
    r"^\s*[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏⸨⸩|/\\-]\s+\S|"
    r"^\s*=>\s+"
    r")",
    re.IGNORECASE,
)

_STACK_FRAME_LINE_RE = re.compile(
    r"(?:"
    r'^\s*File\s+"[^"]+",\s+line\s+\d+(?:,\s+in\s+\S+)?|'
    r"^\s+at\s+\S+\s*\([^)]+:\d+(?::\d+)?\)|"
    r"^\s+at\s+[^\s()]+:\d+(?::\d+)?\s*$|"
    r"^\s*\d+:\s+(?:0x[0-9a-f]+\s+-\s+)?[A-Za-z0-9_:<>]+|"
    r"^\s+in\s+\S+\s+\([^)]+:\d+\)"
    r")"
)

_CRITICAL_KEEP_RE = re.compile(
    r"(?:"
    r"\b(?:FAILED|FAIL|ERROR|FATAL|PANIC|AssertionError|Traceback)\b|"
    r"^\s*(?:E\s+|--- FAIL:|not ok\s+\d+|✖|error\[E\d+\]|error:)|"
    r"\b[1-9]\d*\s+(?:failed|errors?)\b|"
    r"\bexit(?:ed)?(?:\s+with)?\s+(?:code|status)\s+[1-9]\d*\b"
    r")"
)

_TEST_CMD_RE = re.compile(
    r"(?:^|[;&|]\s*)(?:env\s+)?(?:[A-Za-z_]\w*=\S+\s+)*"
    r"(?:pytest|py\.test|vitest|jest|rspec|ctest|mocha|"
    r"python[23]?(?:\.\d+)?\s+-m\s+(?:pytest|unittest)|"
    r"(?:cargo|go|npm|pnpm|yarn|bun|dotnet|swift)\s+test\b|"
    r"node\s+--test\b)"
)

_BUILD_CMD_RE = re.compile(
    r"(?:^|[;&|]\s*)(?:env\s+)?(?:[A-Za-z_]\w*=\S+\s+)*"
    r"(?:make|cmake|ninja|gcc|g\+\+|clang|rustc|tsc|webpack|vite|esbuild|rollup|"
    r"mvn|gradle|gradlew|mypy|ruff|eslint|"
    r"(?:cargo|go|npm|pnpm|yarn|dotnet|swift|docker)\s+(?:build|check|clippy|compile|install|ci|vet)\b|"
    r"(?:pip|pip3|uv)\s+(?:install|sync|wheel)\b)"
)

_READ_FAMILIES = frozenset({"cat", "bat", "nl", "sed", "gsed", "head", "tail", "less", "more"})
_SEARCH_FAMILIES = frozenset({"grep", "ggrep", "egrep", "fgrep", "rg", "ag", "ack", "sg"})
_LISTING_FAMILIES = frozenset({"ls", "eza", "exa", "find", "fd", "tree", "du"})

ALLOWED_REPORT_STRINGS: frozenset[str] = frozenset(
    {
        "schema_version", "aggregates_only", "estimator", "pointer_overhead_tokens",
        "corpus", "sessions", "sessions_by_runtime", "total_calls",
        "total_arrival_tokens", "total_carry_tokens", "total_carry_units",
        "total_arrival_units", "total_later_units", "reference_bill_units",
        "tool_results_pct_of_bill", "claude", "codex", "unknown",
        "removable_summary", "gross_removable_tokens", "net_removable_tokens",
        "gross_removable_units", "net_removable_units", "removable_pct_of_carry_units",
        "removable_pct_of_bill", "by_mechanism",
        "top_10_by_carry_units", "top_10_by_removable_units",
        "by_shape", "by_tool_shape", "by_size_class", "by_tool",
        "tool", "size_class", "shape_class", "calls", "arrival_tokens",
        "carry_tokens", "mean_later_requests", "median_later_requests",
        "max_later_requests", "arrival_units", "later_units", "carry_units",
        "pct_of_tool_carry_units", "pct_of_reference_bill",
        "removable_tokens_gross", "removable_tokens_net",
        "removable_carry_units_gross", "removable_carry_units_net",
        "removable_fraction", "removable_calls", "mechanisms",
        "tokens", "carry_units_gross", "pct_of_class_carry",
        "privacy_self_check", "passed",
        "estimate_tokens_3.3_ascii_1.0_cjk",
    }
    | set(SHAPE_CLASSES)
    | {s[0] for s in SIZE_CLASSES}
    | set(REMOVABLE_MECHANISMS)
    | set(CLOSED_TOOL_NAMES)
)


def _safe_closed_tool(safe_tool: str) -> str:
    return safe_tool if safe_tool in CLOSED_TOOL_NAMES else "other"


def _size_class(chars: int) -> str:
    for name, lo, hi in SIZE_CLASSES:
        if chars >= lo and (hi is None or chars < hi):
            return name
    return SIZE_CLASSES[-1][0]


def _pct(part: float, whole: float) -> float:
    return round((part * 100.0 / whole), 2) if whole > 0 else 0.0


def _strip_wrapper_and_reminder(raw: str) -> str:
    text, _ = _parse.strip_system_reminder(raw)
    m = _parse._CODEX_WRAPPER_RE.match(text)
    if m:
        text = text[m.end():]
    return text


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text) if "\x1b" in text else text


def _is_valid_json_body(body: str) -> bool:
    s = body.strip()
    if len(s) < 2:
        return False
    if (s[0] == "{" and s[-1] == "}") or (s[0] == "[" and s[-1] == "]"):
        try:
            json.loads(s[:500_000])
            return True
        except (ValueError, RecursionError):
            pass
    # JSONL check: >= 3 non-empty lines, >= 70% JSON objects.
    lines = [ln.strip() for ln in s.splitlines()[:60] if ln.strip()]
    if len(lines) >= 3:
        ok = 0
        for ln in lines:
            if ln.startswith("{") and ln.endswith("}"):
                try:
                    json.loads(ln)
                    ok += 1
                except ValueError:
                    pass
        if ok >= max(3, int(len(lines) * 0.7)):
            return True
    return False


def classify_output_shape(
    call: _sess.CallRecord,
    command: str = "",
) -> str:
    """Classify one tool result into the 8 closed output shape classes."""
    body = _strip_ansi(_strip_wrapper_and_reminder(call.raw))
    lines = [ln for ln in body.splitlines() if ln.strip()]
    n_lines = len(lines)
    tool = _safe_closed_tool(call.safe_tool)
    bfam = call.bash_family or ""
    cmd_low = (command or "").lower()

    # 1. Diff
    if bfam in ("diff", "colordiff", "delta"):
        return "diff"
    if bfam == "git" and re.search(r"\bgit\b[^;&|\n]*\bdiff\b", cmd_low) and "--stat" not in cmd_low:
        return "diff"
    if _DIFF_MARKER_RE.search(body[:20000]) or _DIFF_HDR_PAIR_RE.search(body[:20000]):
        return "diff"

    # 2. JSON
    if bfam == "jq" and _is_valid_json_body(body):
        return "json"
    if _is_valid_json_body(body):
        return "json"

    # 3. Listing (check before search so find/fd/Glob/git ls-files/rg --files are not swallowed as search)
    if tool == "Glob":
        return "listing"
    if bfam in _LISTING_FAMILIES:
        return "listing"
    if bfam == "git" and re.search(
        r"\bgit\b[^;&|\n]*\b(?:ls-files|ls-tree|status|branch)\b|\bdiff\b[^;&|\n]*--stat\b",
        cmd_low,
    ):
        return "listing"
    if bfam in _SEARCH_FAMILIES and re.search(
        r"(?:^|\s)(?:--files(?:-(?:with-matches|without-match))?|-[a-zA-Z]*[lL][a-zA-Z]*)(?:\s|$)",
        command or "",
    ):
        return "listing"

    # 4. Search
    if tool == "Grep" or (call.search_info is not None and call.search_info.is_search):
        return "search"
    if bfam in _SEARCH_FAMILIES or (bfam == "git" and re.search(r"\bgit\b[^;&|\n]*\bgrep\b", cmd_low)):
        if n_lines >= 1:
            return "search"
    if n_lines >= 3:
        sample = lines[:80]
        hits = sum(1 for ln in sample if _SEARCH_LINE_RE.match(ln))
        if hits >= max(3, int(len(sample) * 0.5)):
            return "search"

    # 5. Test log
    if _TEST_CMD_RE.search(command or ""):
        return "test_log"
    if len(_TEST_LOG_RE.findall(body[:30000])) >= 2:
        return "test_log"

    # 6. Build log
    if _BUILD_CMD_RE.search(command or ""):
        return "build_log"
    if len(_BUILD_LOG_RE.findall(body[:30000])) >= 3:
        return "build_log"

    # 7. File read
    if tool == "Read" or bool(call.reads):
        return "file_read"
    if bfam in _READ_FAMILIES:
        return "file_read"
    if n_lines >= 5:
        sample = lines[:80]
        num_hits = sum(1 for ln in sample if _NUMBERED_READ_RE.match(ln))
        if num_hits >= max(4, int(len(sample) * 0.6)):
            return "file_read"

    # 8. Shape-only listing fallback
    if n_lines >= 5:
        sample = lines[:80]
        ls_hits = sum(1 for ln in sample if _LS_LONG_RE.match(ln) or _PLAIN_PATH_RE.match(ln.strip()))
        if ls_hits >= max(4, int(len(sample) * 0.7)):
            return "listing"

    return "other"


def _normalize_code_line(line: str) -> str:
    """Strip line-number gutter so re-reads with different offsets still match."""
    m = _NUMBERED_READ_RE.match(line)
    if m:
        return m.group(1)
    m2 = _NUMBERED_SPACE_RE.match(line)
    if m2:
        return m2.group(1)
    return line


def _line_spans(text: str) -> list[tuple[str, tuple[int, int]]]:
    out: list[tuple[str, tuple[int, int]]] = []
    pos = 0
    for ln_ke in text.splitlines(keepends=True):
        end = pos + len(ln_ke)
        body, _ = _parse.split_line_eol(ln_ke)
        out.append((body, (pos, end)))
        pos = end
    return out


def _block_hash(lines: list[str]) -> str:
    return hashlib.sha1("\n".join(lines).encode("utf-8", errors="replace")).hexdigest()[:16]


def _find_contiguous_seen_spans(
    norm_lines: list[str],
    raw_spans: list[tuple[int, int]],
    seen_windows: set[str],
    seen_lines: set[str],
    *,
    min_lines: int = MIN_DUP_BLOCK_LINES,
    min_chars: int = MIN_DUP_BLOCK_CHARS,
) -> list[tuple[int, int]]:
    """Find spans of >= min_lines consecutive lines already seen in prior epoch calls."""
    n = len(norm_lines)
    if n < min_lines or not seen_windows:
        return []
    matched = [False] * n
    w = min_lines
    for i in range(0, n - w + 1):
        h = _block_hash(norm_lines[i:i + w])
        if h in seen_windows:
            for k in range(i, i + w):
                matched[k] = True
    # Extend matched runs one line at a time when adjacent substantial line was also seen.
    for i in range(1, n):
        if not matched[i] and matched[i - 1] and norm_lines[i].strip() in seen_lines:
            matched[i] = True
    for i in range(n - 2, -1, -1):
        if not matched[i] and matched[i + 1] and norm_lines[i].strip() in seen_lines:
            matched[i] = True

    spans: list[tuple[int, int]] = []
    i = 0
    while i < n:
        if not matched[i]:
            i += 1
            continue
        j = i
        chars = 0
        while j < n and matched[j]:
            chars += len(norm_lines[j])
            j += 1
        if (j - i) >= min_lines and chars >= min_chars:
            spans.append((raw_spans[i][0], raw_spans[j - 1][1]))
        i = j
    return spans


def _register_seen_lines(
    norm_lines: list[str],
    seen_windows: set[str],
    seen_lines: set[str],
    *,
    min_lines: int = MIN_DUP_BLOCK_LINES,
    max_windows: int = 20000,
) -> None:
    n = len(norm_lines)
    if n < min_lines:
        return
    if len(seen_windows) >= max_windows:
        return
    w = min_lines
    for i in range(0, n - w + 1):
        if any(ln.strip() for ln in norm_lines[i:i + w]):
            seen_windows.add(_block_hash(norm_lines[i:i + w]))
            if len(seen_windows) >= max_windows:
                break
    for ln in norm_lines:
        st = ln.strip()
        if len(st) >= 16 and len(seen_lines) < max_windows:
            seen_lines.add(st)


def _find_passing_test_spans(
    lines: list[tuple[str, tuple[int, int]]],
    shape: str,
) -> list[tuple[int, int]]:
    if shape != "test_log":
        return []
    spans: list[tuple[int, int]] = []
    for ln, sp in lines:
        clean = _strip_ansi(ln)
        if not clean.strip():
            continue
        if _CRITICAL_KEEP_RE.search(clean):
            continue
        if _PASSING_TEST_LINE_RE.search(clean):
            spans.append(sp)
    return spans


def _find_progress_bar_spans(
    lines: list[tuple[str, tuple[int, int]]],
) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    for ln, sp in lines:
        if "\r" in ln:
            # Carriage-return overwrite frames keep only the final frame.
            parts = ln.split("\r")
            if len(parts) >= 2:
                prefix_len = sum(len(p) + 1 for p in parts[:-1])
                if prefix_len > 0:
                    spans.append((sp[0], min(sp[1], sp[0] + prefix_len)))
                continue
        clean = _strip_ansi(ln)
        if not clean.strip() or _CRITICAL_KEEP_RE.search(clean):
            continue
        if _PROGRESS_BAR_LINE_RE.search(clean):
            spans.append(sp)
    return spans


def _find_repeated_stack_frame_spans(
    lines: list[tuple[str, tuple[int, int]]],
    seen_stack_blocks: set[str],
) -> list[tuple[int, int]]:
    """Collapse repeated stack-frame blocks (keep first full occurrence verbatim)."""
    n = len(lines)
    if n < MIN_STACK_BLOCK_LINES:
        return []
    spans: list[tuple[int, int]] = []
    i = 0
    while i < n:
        clean = _strip_ansi(lines[i][0])
        if not _STACK_FRAME_LINE_RE.match(clean):
            i += 1
            continue
        j = i
        block_lines: list[str] = []
        while j < n:
            cl = _strip_ansi(lines[j][0])
            if _STACK_FRAME_LINE_RE.match(cl) or (j > i and cl.startswith(("    ", "\t")) and len(cl.strip()) > 0):
                block_lines.append(cl.strip())
                j += 1
            else:
                break
        if len(block_lines) >= MIN_STACK_BLOCK_LINES:
            bh = _block_hash(block_lines)
            if bh in seen_stack_blocks:
                spans.append((lines[i][1][0], lines[j - 1][1][1]))
            else:
                seen_stack_blocks.add(bh)
        i = j
    return spans


def _find_intra_duplicate_run_spans(
    lines: list[tuple[str, tuple[int, int]]],
) -> list[tuple[int, int]]:
    """Exact identical consecutive lines repeated > 3 times (keep first copy)."""
    n = len(lines)
    spans: list[tuple[int, int]] = []
    i = 0
    while i < n:
        cur = lines[i][0]
        j = i + 1
        while j < n and lines[j][0] == cur:
            j += 1
        if (j - i) > 3 and cur.strip() and not _CRITICAL_KEEP_RE.search(_strip_ansi(cur)):
            spans.append((lines[i + 1][1][0], lines[j - 1][1][1]))
        i = j
    return spans


@dataclass
class _CommandObserver:
    commands_by_call_idx: dict[int, str]

    def on_tool_result(self, host: str, key: str, call: Any, raw: str, rec_call: _sess.CallRecord, b_id: int, row: dict) -> None:
        if call.name == "Bash":
            cmd = call.args.get("command")
            if isinstance(cmd, str):
                self.commands_by_call_idx[rec_call.index] = cmd


def _disjoint_mechanism_tokens(
    raw: str,
    call_tokens: int,
    mech_spans: dict[str, list[tuple[int, int]]],
    *,
    search_info: Optional[_parse.SearchInfo] = None,
    base_text: Optional[str] = None,
) -> tuple[dict[str, int], int]:
    """Single-owner span-union accounting across all lossless mechanisms.

    Every character in ``raw`` is owned by AT MOST ONE mechanism so mechanism
    totals never double-count and always sum strictly to total_gross.
    """
    length = len(raw)
    if length == 0 or call_tokens <= 0:
        return {m: 0 for m in REMOVABLE_MECHANISMS}, 0

    owned_spans: list[tuple[int, int]] = []
    prev_tok = _replay.estimate_billed(raw)
    owned_by_mech: dict[str, int] = {m: 0 for m in REMOVABLE_MECHANISMS}
    total_owned = 0

    for mech in REMOVABLE_MECHANISMS:
        if mech == "repeated_search_prefixes":
            if (
                search_info is not None
                and search_info.is_search
                and search_info.has_repeated_prefix
                and search_info.reconstruction_ok
                and (base_text is None or base_text == raw)
            ):
                after_grp, ok = _billing._encode_remaining_search(raw, owned_spans, search_info)
                if ok:
                    after_tok = min(prev_tok, _replay.estimate_billed(after_grp))
                    delta = min(max(0, call_tokens - total_owned), max(0, prev_tok - after_tok))
                    owned_by_mech[mech] = delta
                    total_owned += delta
                    prev_tok = after_tok
            continue
        cand = mech_spans.get(mech) or []
        if not cand:
            continue
        merged = _billing.merge_spans(owned_spans + cand, length)
        if merged == owned_spans:
            continue
        after_tok = _replay.estimate_billed(_billing.remove_spans(raw, merged))
        delta = min(max(0, call_tokens - total_owned), max(0, prev_tok - after_tok))
        owned_by_mech[mech] = delta
        total_owned += delta
        prev_tok = min(prev_tok, after_tok)
        owned_spans = merged

    return owned_by_mech, min(call_tokens, total_owned)


def _new_bucket() -> dict[str, Any]:
    return {
        "calls": 0, "arrival_tokens": 0, "carry_tokens": 0, "later_hits_list": [],
        "arrival_units": 0.0, "later_units": 0.0, "carry_units": 0.0,
        "removable_tokens_gross": 0, "removable_tokens_net": 0,
        "removable_carry_units_gross": 0.0, "removable_carry_units_net": 0.0,
        "removable_calls": 0,
        "mech_tokens": {m: 0 for m in REMOVABLE_MECHANISMS},
        "mech_units": {m: 0.0 for m in REMOVABLE_MECHANISMS},
    }


def _add_to_bucket(
    bucket: dict[str, Any],
    *,
    arrival_tokens: int, later_hits: int, arrival_units: float, later_units: float,
    gross_rem_tok: int, net_rem_tok: int, gross_rem_units: float, net_rem_units: float,
    mech_tok: dict[str, int], mech_u: dict[str, float],
) -> None:
    bucket["calls"] += 1
    bucket["arrival_tokens"] += arrival_tokens
    bucket["carry_tokens"] += arrival_tokens * later_hits
    bucket["later_hits_list"].append(later_hits)
    bucket["arrival_units"] += arrival_units
    bucket["later_units"] += later_units
    bucket["carry_units"] += arrival_units + later_units
    bucket["removable_tokens_gross"] += gross_rem_tok
    bucket["removable_tokens_net"] += net_rem_tok
    bucket["removable_carry_units_gross"] += gross_rem_units
    bucket["removable_carry_units_net"] += net_rem_units
    if net_rem_tok > 0:
        bucket["removable_calls"] += 1
    for m in REMOVABLE_MECHANISMS:
        bucket["mech_tokens"][m] += mech_tok[m]
        bucket["mech_units"][m] += mech_u[m]


def _finalize_bucket(
    bucket: dict[str, Any], total_carry_units: float, ref_bill_units: float,
    extra: Optional[dict[str, str]] = None,
) -> dict[str, Any]:
    hits = sorted(bucket["later_hits_list"])
    n = len(hits)
    med = hits[n // 2] if n % 2 == 1 else (round((hits[n // 2 - 1] + hits[n // 2]) / 2.0, 2) if n else 0)
    cu = bucket["carry_units"]
    mechs = {
        m: {
            "tokens": int(bucket["mech_tokens"][m]),
            "carry_units_gross": round(bucket["mech_units"][m], 2),
            "pct_of_class_carry": _pct(bucket["mech_units"][m], cu),
        }
        for m in REMOVABLE_MECHANISMS
    }
    out: dict[str, Any] = dict(extra) if extra else {}
    out.update({
        "calls": int(bucket["calls"]), "arrival_tokens": int(bucket["arrival_tokens"]),
        "carry_tokens": int(bucket["carry_tokens"]),
        "mean_later_requests": round(sum(hits) / n, 2) if n else 0.0,
        "median_later_requests": med, "max_later_requests": int(hits[-1]) if n else 0,
        "arrival_units": round(bucket["arrival_units"], 2), "later_units": round(bucket["later_units"], 2),
        "carry_units": round(cu, 2),
        "pct_of_tool_carry_units": _pct(cu, total_carry_units),
        "pct_of_reference_bill": _pct(cu, ref_bill_units),
        "removable_tokens_gross": int(bucket["removable_tokens_gross"]),
        "removable_tokens_net": int(bucket["removable_tokens_net"]),
        "removable_carry_units_gross": round(bucket["removable_carry_units_gross"], 2),
        "removable_carry_units_net": round(bucket["removable_carry_units_net"], 2),
        "removable_fraction": round(bucket["removable_carry_units_net"] / cu, 4) if cu > 0 else 0.0,
        "removable_calls": int(bucket["removable_calls"]), "mechanisms": mechs,
    })
    return out


def analyze_result_carry(folder: Path, *, top_n: int = 10) -> tuple[dict[str, Any], list[Path]]:
    """Analyze every tool result across all exported JSONL transcripts under folder."""
    paths = list(_replay.exports(folder))
    if not paths:
        raise ValueError("no transcripts")

    sessions_count = 0
    runtime_counts: Counter = Counter()
    all_sessions_reqs: list[list[_billing.RequestRecord]] = []

    by_cell: dict[tuple[str, str, str], dict[str, Any]] = {}
    by_shape: dict[str, dict[str, Any]] = {s: _new_bucket() for s in SHAPE_CLASSES}
    by_size: dict[str, dict[str, Any]] = {s[0]: _new_bucket() for s in SIZE_CLASSES}
    by_tool: dict[str, dict[str, Any]] = {}
    by_tool_shape: dict[tuple[str, str], dict[str, Any]] = {}

    total_calls = 0
    total_arr_tok = 0
    total_carry_tok = 0
    total_arr_u = 0.0
    total_lat_u = 0.0
    total_gross_rem_tok = 0
    total_net_rem_tok = 0
    total_gross_rem_u = 0.0
    total_net_rem_u = 0.0
    total_mech_tok: dict[str, int] = {m: 0 for m in REMOVABLE_MECHANISMS}
    total_mech_u: dict[str, float] = {m: 0.0 for m in REMOVABLE_MECHANISMS}

    for path in paths:
        obs = _CommandObserver(commands_by_call_idx={})
        sess = _sess.parse_session(path, observer=obs)
        if not sess.calls and sess.counts["api_requests"] == 0:
            continue
        sessions_count += 1
        rt = sess.runtime if sess.runtime in ("claude", "codex") else "unknown"
        runtime_counts[rt] += 1
        all_sessions_reqs.append(sess.requests)

        # Per-epoch state: reset strictly on every compaction/eviction boundary!
        cur_epoch = -1
        seen_file_windows: set[str] = set()
        seen_file_lines: set[str] = set()
        seen_ctx_windows: set[str] = set()
        seen_ctx_lines: set[str] = set()
        seen_stack_blocks: set[str] = set()

        for c in sess.calls:
            if c.epoch_any != cur_epoch:
                cur_epoch = c.epoch_any
                seen_file_windows.clear()
                seen_file_lines.clear()
                seen_ctx_windows.clear()
                seen_ctx_lines.clear()
                seen_stack_blocks.clear()

            tool = _safe_closed_tool(c.safe_tool)
            sz = _size_class(c.chars)
            cmd = obs.commands_by_call_idx.get(c.index, "")
            shape = classify_output_shape(c, command=cmd)

            arr_u, lat_u, later_hits, _ = _billing.score_call_persistence(
                c.tokens, c.arrival_req_idx, c.epoch_any, sess.requests,
            )

            # Build per-mechanism removable spans in c.raw coordinates.
            raw = c.raw
            lines_with_spans = _line_spans(raw)
            norm_lines = [_normalize_code_line(_strip_ansi(ln)) for ln, _ in lines_with_spans]
            raw_spans = [sp for _, sp in lines_with_spans]

            unchanged_spans: list[tuple[int, int]] = []
            if c.l3_spans and c.base_text == raw:
                unchanged_spans.extend(c.l3_spans)
            if shape in ("file_read", "search"):
                unchanged_spans.extend(
                    _find_contiguous_seen_spans(norm_lines, raw_spans, seen_file_windows, seen_file_lines)
                )

            dup_ctx_spans = _find_contiguous_seen_spans(norm_lines, raw_spans, seen_ctx_windows, seen_ctx_lines)
            dup_ctx_spans.extend(_find_intra_duplicate_run_spans(lines_with_spans))
            pass_spans = _find_passing_test_spans(lines_with_spans, shape)
            prog_spans = _find_progress_bar_spans(lines_with_spans)
            stack_spans = _find_repeated_stack_frame_spans(lines_with_spans, seen_stack_blocks)

            mech_spans = {
                "unchanged_file_regions": unchanged_spans,
                "duplicate_context_blocks": dup_ctx_spans,
                "passing_test_noise": pass_spans,
                "progress_bars": prog_spans,
                "repeated_stack_frames": stack_spans,
            }
            mech_tok, gross_rem_tok = _disjoint_mechanism_tokens(
                raw, c.tokens, mech_spans, search_info=c.search_info, base_text=c.base_text,
            )

            # Net-of-pointer accounting: only shrink when net savings >= 10% after pointer.
            cand_net = max(0, gross_rem_tok - POINTER_OVERHEAD_TOKENS)
            if c.tokens > 0 and cand_net > 0 and (cand_net / c.tokens) >= MIN_NET_REMOVAL_RATIO:
                net_rem_tok = cand_net
            else:
                net_rem_tok = 0

            # Scale carry units linearly with call's exact persistence pricing.
            unit_per_tok = ((arr_u + lat_u) / c.tokens) if c.tokens > 0 else 0.0
            gross_rem_u = gross_rem_tok * unit_per_tok
            net_rem_u = net_rem_tok * unit_per_tok
            mech_u = {m: mech_tok[m] * unit_per_tok for m in REMOVABLE_MECHANISMS}

            # Register this result's lines AFTER scoring it (same call never matches itself).
            if shape in ("file_read", "search"):
                _register_seen_lines(norm_lines, seen_file_windows, seen_file_lines)
            _register_seen_lines(norm_lines, seen_ctx_windows, seen_ctx_lines)

            total_calls += 1
            total_arr_tok += c.tokens
            total_carry_tok += c.tokens * later_hits
            total_arr_u += arr_u
            total_lat_u += lat_u
            total_gross_rem_tok += gross_rem_tok
            total_net_rem_tok += net_rem_tok
            total_gross_rem_u += gross_rem_u
            total_net_rem_u += net_rem_u
            for m in REMOVABLE_MECHANISMS:
                total_mech_tok[m] += mech_tok[m]
                total_mech_u[m] += mech_u[m]

            for target in (
                by_cell.setdefault((tool, sz, shape), _new_bucket()),
                by_shape[shape], by_size[sz],
                by_tool.setdefault(tool, _new_bucket()),
                by_tool_shape.setdefault((tool, shape), _new_bucket()),
            ):
                _add_to_bucket(
                    target, arrival_tokens=c.tokens, later_hits=later_hits,
                    arrival_units=arr_u, later_units=lat_u,
                    gross_rem_tok=gross_rem_tok, net_rem_tok=net_rem_tok,
                    gross_rem_units=gross_rem_u, net_rem_units=net_rem_u,
                    mech_tok=mech_tok, mech_u=mech_u,
                )

    if sessions_count == 0 or total_calls == 0:
        raise ValueError("no tool results")

    billing_report = _billing.aggregate_billing(all_sessions_reqs)
    ref_bill_units = float(billing_report["reference_units"]["total"])
    total_carry_u = total_arr_u + total_lat_u

    cell_rows = [
        _finalize_bucket(b, total_carry_u, ref_bill_units, extra={"tool": k[0], "size_class": k[1], "shape_class": k[2]})
        for k, b in by_cell.items()
    ]
    top_by_carry = sorted(
        cell_rows,
        key=lambda r: (-r["carry_units"], -r["arrival_tokens"], r["tool"], r["shape_class"], r["size_class"]),
    )[:top_n]
    top_by_removable = sorted(
        cell_rows,
        key=lambda r: (-r["removable_carry_units_net"], -r["carry_units"], r["tool"], r["shape_class"], r["size_class"]),
    )[:top_n]

    tool_shape_rows = sorted(
        (
            _finalize_bucket(b, total_carry_u, ref_bill_units, extra={"tool": k[0], "shape_class": k[1]})
            for k, b in by_tool_shape.items()
        ),
        key=lambda r: (-r["carry_units"], r["tool"], r["shape_class"]),
    )

    report: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "aggregates_only": True,
        "estimator": "estimate_tokens_3.3_ascii_1.0_cjk",
        "pointer_overhead_tokens": POINTER_OVERHEAD_TOKENS,
        "corpus": {
            "sessions": sessions_count,
            "sessions_by_runtime": dict(sorted(runtime_counts.items())),
            "total_calls": total_calls,
            "total_arrival_tokens": total_arr_tok,
            "total_carry_tokens": total_carry_tok,
            "total_arrival_units": round(total_arr_u, 2),
            "total_later_units": round(total_lat_u, 2),
            "total_carry_units": round(total_carry_u, 2),
            "reference_bill_units": round(ref_bill_units, 2),
            "tool_results_pct_of_bill": _pct(total_carry_u, ref_bill_units),
        },
        "removable_summary": {
            "gross_removable_tokens": int(total_gross_rem_tok),
            "net_removable_tokens": int(total_net_rem_tok),
            "gross_removable_units": round(total_gross_rem_u, 2),
            "net_removable_units": round(total_net_rem_u, 2),
            "removable_pct_of_carry_units": _pct(total_net_rem_u, total_carry_u),
            "removable_pct_of_bill": _pct(total_net_rem_u, ref_bill_units),
            "by_mechanism": {
                m: {
                    "tokens": int(total_mech_tok[m]),
                    "carry_units_gross": round(total_mech_u[m], 2),
                    "pct_of_class_carry": _pct(total_mech_u[m], total_carry_u),
                }
                for m in REMOVABLE_MECHANISMS
            },
        },
        "top_10_by_carry_units": top_by_carry,
        "top_10_by_removable_units": top_by_removable,
        "by_shape": {
            s: _finalize_bucket(by_shape[s], total_carry_u, ref_bill_units)
            for s in SHAPE_CLASSES
        },
        "by_tool_shape": tool_shape_rows,
        "by_size_class": {
            s[0]: _finalize_bucket(by_size[s[0]], total_carry_u, ref_bill_units)
            for s in SIZE_CLASSES
        },
        "by_tool": {
            t: _finalize_bucket(b, total_carry_u, ref_bill_units)
            for t, b in sorted(by_tool.items(), key=lambda kv: (-kv[1]["carry_units"], kv[0]))
        },
        "privacy_self_check": "passed",
    }
    return report, paths


def format_result_carry_report(report: dict[str, Any]) -> str:
    """Render human-readable summary with zero path separators."""
    c = report["corpus"]
    rs = report["removable_summary"]
    lines = [
        "Tool Result Carry Oracle (aggregates only)",
        f"Corpus: sessions={c['sessions']} ({c['sessions_by_runtime']}), calls={c['total_calls']}, "
        f"arrival_tokens={c['total_arrival_tokens']}, carry_tokens={c['total_carry_tokens']}",
        f"Priced Carry: total_units={c['total_carry_units']:.2f} "
        f"(arrival={c['total_arrival_units']:.2f}, later={c['total_later_units']:.2f}, "
        f"bill={c['reference_bill_units']:.2f}, share={c['tool_results_pct_of_bill']:.2f}%)",
        f"Lossless Removable Ceiling (net of {report['pointer_overhead_tokens']}-tok pointer): "
        f"net_tokens={rs['net_removable_tokens']} (gross={rs['gross_removable_tokens']}), "
        f"net_units={rs['net_removable_units']:.2f} ({rs['removable_pct_of_carry_units']:.2f}% of tool carry, "
        f"{rs['removable_pct_of_bill']:.2f}% of bill)",
        "",
        "Removable By Mechanism (single-owner span union, gross):",
    ]
    for m, info in rs["by_mechanism"].items():
        lines.append(
            f"  {m:26} tokens={info['tokens']:9} units={info['carry_units_gross']:11.2f} "
            f"({info['pct_of_class_carry']:5.2f}% of tool carry)"
        )
    lines.extend(["", "Top 10 Classes by Carry Units (tool | shape | size):"])
    for idx, row in enumerate(report["top_10_by_carry_units"], 1):
        lines.append(
            f"  {idx:2}. {row['tool']:8} {row['shape_class']:10} {row['size_class']:16} "
            f"calls={row['calls']:4} arr={row['arrival_tokens']:7} mean_ride={row['mean_later_requests']:6.1f} "
            f"carry_u={row['carry_units']:11.2f} ({row['pct_of_tool_carry_units']:5.2f}%) "
            f"rem_net_u={row['removable_carry_units_net']:10.2f} ({row['removable_fraction']*100:5.1f}%)"
        )
    lines.extend(["", "Top 10 Classes by Net Removable Carry Units:"])
    for idx, row in enumerate(report["top_10_by_removable_units"], 1):
        lines.append(
            f"  {idx:2}. {row['tool']:8} {row['shape_class']:10} {row['size_class']:16} "
            f"calls={row['calls']:4} rem_calls={row['removable_calls']:4} "
            f"rem_net_u={row['removable_carry_units_net']:10.2f} "
            f"carry_u={row['carry_units']:11.2f} ({row['removable_fraction']*100:5.1f}%)"
        )
    lines.extend(["", "By Output Shape:"])
    for s in SHAPE_CLASSES:
        row = report["by_shape"][s]
        lines.append(
            f"  {s:10} calls={row['calls']:5} arr={row['arrival_tokens']:8} "
            f"mean_ride={row['mean_later_requests']:6.1f} carry_u={row['carry_units']:11.2f} "
            f"({row['pct_of_tool_carry_units']:5.2f}%) rem_net_u={row['removable_carry_units_net']:10.2f} "
            f"({row['removable_fraction']*100:5.1f}%)"
        )
    lines.append(f"Privacy self-check: {report['privacy_self_check']}")
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("folder", type=Path, help="Directory of exported Claude/Codex JSONL transcripts")
    ap.add_argument("--json", action="store_true", help="Emit strict aggregate JSON instead of text summary")
    ap.add_argument("--top", type=int, default=10, help="Number of top classes to report (default: 10)")
    args = ap.parse_args(argv)

    report, paths = analyze_result_carry(args.folder, top_n=max(1, args.top))
    rendered = json.dumps(report, indent=2, sort_keys=False) if args.json else format_result_carry_report(report)
    _fmt.privacy_self_check(
        rendered,
        report,
        paths,
        allowed_strings=ALLOWED_REPORT_STRINGS,
        check_short=True,
    )
    print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
