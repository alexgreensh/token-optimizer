#!/usr/bin/env python3
"""Final pre-emit safety verifier shared by all Token Optimizer compressors.

Stdlib-only. Called right before emitting any compressed replacement:
  (a) Confirms every critical line in raw output (traceback, non-zero exit,
      failing test, panic/fatal, error/exception) is visible verbatim.
  (b) Confirms every omitted line is covered by an accurate declared count
      and place.
  (c) Confirms a working runnable ``measure.py expand <key>`` pointer exists
      whenever any non-empty content is hidden (unless ``require_expand=False``
      for a pre-pointer inner compressor that is re-verified with
      ``require_expand=True`` after attaching the archive pointer).

Fail-closed to original: if any check fails or the verifier raises, callers
emit NOTHING and return the original output untouched.

Definitions of critical lines and undeclared hiding mirror
``scripts/replay_v2_metrics.py`` without importing from ``scripts/`` at runtime.
"""
from __future__ import annotations

import re

VISIBLE_OK = "VISIBLE_OK"
RECOVERABLE_DECLARED = "RECOVERABLE_DECLARED"
UNDECLARED_HIDDEN = "UNDECLARED_HIDDEN"
CRITICAL_HIDDEN = "CRITICAL_HIDDEN"
QUALITY_CLASSES = (VISIBLE_OK, RECOVERABLE_DECLARED, UNDECLARED_HIDDEN, CRITICAL_HIDDEN)

_RE_SPECS: dict[str, tuple[str, int]] = {
    "_ANSI_RE": (r"\x1b\[[0-9;]*[A-Za-z]", 0),
    "_CD_PREFIX_RE": (r"^(?:cd\s+\S+\s*(?:&&|;)\s*)+", 0),
    "_SEARCH_MATCH_LINE_RE": (r"^(?:[A-Za-z]:)?[\w./@+-]+\.[A-Za-z0-9]{1,10}:\d+[:\-]", 0),
    "_SEARCH_CTX_LINE_RE": (r"^((?:[A-Za-z]:)?[\w./@+-]+\.[A-Za-z0-9]{1,10})-(\d+)-(.*)$", 0),
    "_PLAIN_PATH_LINE_RE": (r"^(?:[A-Za-z]:)?[\w./@+-]+/[\w./@+-]+\.[A-Za-z0-9]{1,10}$", 0),
    "_SEARCH_TOOL_DIAG_RE": (r"^(?:grep|rg|egrep|fgrep|git|find|ag):\s+", re.I),
    "_EXPAND_CMD_RE": (r'measure\.py["\']?\s+(?:--runtime\s+\S+\s+)?expand\s+([a-zA-Z0-9_-]{8,})', 0),
    "_CRIT_TRACEBACK_RE": (
        r'traceback \(most recent call last\)|^\s*file ".+", line \d+|'
        r"^\s*at\s+\S+\s+\([^)]+:\d+:\d+\)|^goroutine \d+ \[",
        re.I,
    ),
    "_CRIT_EXIT_RE": (
        r"\b(?:exit(?:ed with)?|return(?:ed)?)\s+(?:code|status)\s+[1-9]\d*\b|"
        r"^error:\s*exit code\s+[1-9]\d*\b",
        re.I,
    ),
    "_CRIT_FAIL_TEST_RE": (
        r"^FAILED\b|^\s*FAIL(?:\s+[\w./-]+|:)|^--- FAIL:|"
        r"\b[1-9]\d*\s+failed\b|\bAssertionError\b|[✗✕✖]\s+",
        0,
    ),
    "_CRIT_PANIC_RE": (
        r"\b(?:fatal|panic|panicked|segfault|segmentation fault|core dumped|out of memory)\b",
        re.I,
    ),
    "_CRIT_ERROR_RE": (
        r"(?:[A-Za-z_][A-Za-z0-9_]*(?:Error|Exception)\b|\b(?:error|errors|exception|failed|failure|failures)\b)",
        re.I,
    ),
    "_CRIT_NON_ERROR_FAILURE_RE": (
        r"(?:"
        r"(?i:\bcommand\s+not\s+found\b)|"
        r"(?i:\bno\s+such\s+file\s+or\s+directory\b)|"
        r"^CONFLICT\b|(?i:\bmerge\s+conflict\b)|"
        r"\[rejected\]|"
        r"^\s*Killed(?:\s|$|:)|\bKilled:\s*\d+|"
        r"(?i:\bexceeded\s+its\s+progress\s+deadline\b)|"
        r"(?i:\bno\s+space\s+left\s+on\s+device\b)|"
        r"(?i:\baddress\s+already\s+in\s+use\b)|"
        r"(?i:\bread-only\s+file\s+system\b)|"
        r"(?i:\bcannot\s+(?:access|open|create|remove)\b)|"
        r"(?i:\b(?:could|unable)\s+to\s+resolve\b)"
        r")",
        0,
    ),
    "_BENIGN_ZERO_ERR_RE": (
        r"\b(?:0|no|zero|without)\s+(?:errors?|failures?|failed)\b|"
        r"\b(?:error_count|errors|failures|failed)\s*[:=]\s*0\b",
        re.I,
    ),
    "_DECL_PLACE_RE": (
        r"\b(?:in\s+[\w./@+-]+|lines?\s+\d+(?:\s*[-–]\s*\d+)?|rows?\s+\d+(?:\s*[-–]\s*\d+)?|"
        r"records?\s+\d+(?:\s*[-–]\s*\d+)?|middle|tail|head|after\s+line|remaining|section|"
        r"more\s+files?\s+with\s+matches|omitted\s+from|non-file\s+lines?|folder\(s\)|"
        r"between\s+head|capped)\b",
        re.I,
    ),
    "_SINGLE_LINE_OMIT_RE": (
        r"\b(\d[\d,]*)\s+(?:more\s+lines?|(?:middle\s+)?lines?\s+(?:omitted|hidden|elided|collapsed|archived))\b",
        re.I,
    ),
    "_TOKEN_RE": (r"[^\s,;:'\"()\[\]{}]+", 0),
    "_LINENO_TOKEN_RE": (r"(?:^|[:\s])(\d+)[:\-]|:(\d+)\b", 0),
    "_CRIT_SEARCH_STRICT_RE": (
        r'traceback \(most recent call last\)|^\s*file ".+", line \d+|'
        r"^\s*at\s+\S+\s+\([^)]+:\d+:\d+\)|^goroutine \d+ \[|"
        r"\b(?:exit(?:ed with)?|return(?:ed)?)\s+(?:code|status)\s+[1-9]\d*\b|"
        r"^error:\s*exit code\s+[1-9]\d*\b|"
        r"\b(?:fatal|panic|panicked|segfault|segmentation fault|core dumped|out of memory)\b",
        re.I,
    ),
    "_CRIT_ANY_RE": (
        r"(?i:traceback \(most recent call last\)|^[ \t]*file \".+\", line \d+|"
        r"^[ \t]*at\s+\S+\s+\([^)]+:\d+:\d+\)|^[ \t]*goroutine \d+ \[|"
        r"\b(?:exit(?:ed with)?|return(?:ed)?)\s+(?:code|status)\s+[1-9]\d*\b|"
        r"^[ \t]*error:\s*exit code\s+[1-9]\d*\b|"
        r"\b(?:fatal|panic|panicked|segfault|segmentation fault|core dumped|out of memory)\b|"
        r"[A-Za-z_][A-Za-z0-9_]*(?:Error|Exception)\b|"
        r"\b(?:error|errors|exception|failed|failure|failures)\b|"
        r"\bcommand\s+not\s+found\b|\bno\s+such\s+file\s+or\s+directory\b|"
        r"\bmerge\s+conflict\b|\bexceeded\s+its\s+progress\s+deadline\b|"
        r"\bno\s+space\s+left\s+on\s+device\b|\baddress\s+already\s+in\s+use\b|"
        r"\bread-only\s+file\s+system\b|\bcannot\s+(?:access|open|create|remove)\b|"
        r"\b(?:could|unable)\s+to\s+resolve\b)|"
        r"^[ \t]*(?:FAILED\b|FAIL(?:\s+[\w./-]+|:)|--- FAIL:|CONFLICT\b|Killed(?:\s|$|:))|"
        r"\bAssertionError\b|\[rejected\]|\bKilled:\s*\d+",
        re.MULTILINE,
    ),
}

_DECL_COUNT_SPEC_LIST: tuple[str, ...] = (
    r"\b(\d[\d,]*)\s+(?:more\s+)?(?:[\w/-]+\s+){0,3}"
    r"(?:matches?|lines?|files?|rows?|records?|items?|entries|results?|notes?|chars?)\s+"
    r"(?:omitted|hidden|skipped|elided|truncated|collapsed|archived)\b",
    r"\b(\d[\d,]*)\s+more\s+(?:[\w/-]+\s+){0,2}"
    r"(?:matches?|lines?|files?|rows?|records?|items?|entries|results?|notes?|chars?)\b",
    r"\b(?:omitted|hidden|skipped|elided|collapsed|archived)\s+(\d[\d,]*)\s+"
    r"(?:[\w/-]+\s+){0,2}"
    r"(?:matches?|lines?|files?|rows?|records?|items?|entries|results?|notes?|chars?)\b",
    r"\bshowing\s+(\d[\d,]*)\s+of\s+(\d[\d,]*)\b",
    r"\+(\d[\d,]*)\s+more\b",
    r"\b(\d[\d,]*)\s+of\s+(\d[\d,]*)\s+(?:lines?|matches?|rows?|records?|files?)\b",
    r"\[lines\s+\d+-\d+\s+hidden:\s*(\d[\d,]*)\s+lines\s+matching\b",
)

_RE_CACHE: dict[str, object] = {}


def _re(name: str):
    pat = _RE_CACHE.get(name)
    if pat is not None:
        return pat
    if name == "_DECL_COUNT_PATTERNS":
        pat = tuple(re.compile(s, re.I) for s in _DECL_COUNT_SPEC_LIST)
    else:
        src, flags = _RE_SPECS[name]
        pat = re.compile(src, flags)
    _RE_CACHE[name] = pat
    return pat


def __getattr__(name: str):
    if name in _RE_SPECS or name == "_DECL_COUNT_PATTERNS":
        return _re(name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
_SEARCH_CMDS = frozenset({"grep", "rg", "egrep", "fgrep", "ag", "find", "ls", "fd"})


def has_valid_expand_command(text: str) -> bool:
    """Return True iff ``text`` contains a runnable ``measure.py expand <key>`` command."""
    return bool(text and "measure.py" in text and "expand " in text and _re("_EXPAND_CMD_RE").search(text))


def _is_search_context(feature: str, tool_name: str, command: str, comp_clean: str) -> bool:
    if tool_name in ("Grep", "Glob") or feature in (
        "builtin_grep",
        "builtin_glob",
        "bash_search_noise_fold",
        "cmd_git_ls",
    ):
        return True
    if comp_clean.startswith(("[Search results:", "[Grep ", "Grep files", "Glob files")):
        return True
    if tool_name == "Bash" and command:
        cmd_s = command.strip()
        if cmd_s.startswith("cd "):
            cmd_s = _re("_CD_PREFIX_RE").sub("", cmd_s)
        words = cmd_s.split()
        if words and (
            words[0] in _SEARCH_CMDS
            or (words[0] == "git" and len(words) > 1 and words[1] in ("grep", "ls-files"))
        ):
            return True
    return False


def _build_comp_index(comp_clean: str, feature: str) -> dict:
    """Pre-index compressed text in O(M) so per-raw-line checks are O(1)."""
    lines_set: set[str] = set()
    prefix80_set: set[str] = set()
    tokens_set: set[str] = set()
    lineno_lines: dict[str, list[str]] = {}
    tok_re = _re("_TOKEN_RE")
    lno_re = _re("_LINENO_TOKEN_RE")
    for raw_ln in comp_clean.splitlines():
        s = raw_ln.strip()
        if not s:
            continue
        lines_set.add(s)
        if len(s) > 80:
            prefix80_set.add(s[:80])
        for tok in tok_re.findall(s):
            tokens_set.add(tok)
            if "/" in tok:
                tokens_set.add(tok.rsplit("/", 1)[-1])
            if ":" in tok:
                head = tok.split(":", 1)[0]
                if head:
                    tokens_set.add(head)
                    if "/" in head:
                        tokens_set.add(head.rsplit("/", 1)[-1])
        if ":" in s or "-" in s:        # grep context lines number with a dash
            s_low = s.lower()
            for m in lno_re.finditer(s):
                lno = m.group(1) or m.group(2)
                if lno:
                    lst = lineno_lines.get(lno)
                    if lst is None:
                        lineno_lines[lno] = [s_low]
                    elif len(lst) < 8:
                        lst.append(s_low)
    return {
        "lines": lines_set,
        "prefix80": prefix80_set,
        "tokens": tokens_set,
        "lineno_lines": lineno_lines,
        "feature": feature,
    }


def _line_is_visible(
    line: str,
    comp_clean: str,
    comp_low: str,
    *,
    is_search: bool = False,
    feature: str = "",
    comp_index: dict | None = None,
) -> bool:
    if comp_index is not None:
        if line in comp_index["lines"]:
            return True
        if len(line) > 80 and line[:80] in comp_index["prefix80"]:
            return True
        tokens = comp_index["tokens"]
        if ":" in line and _re("_SEARCH_MATCH_LINE_RE").match(line):
            parts = line.split(":", 2)
            if len(parts) == 3:
                fname, lineno, body = parts[0], parts[1], parts[2].strip()
                base = fname.rsplit("/", 1)[-1]
                if (fname in tokens or base in tokens) and lineno in comp_index["lineno_lines"]:
                    if not body:
                        return True
                    body_key = body[:40].lower()
                    if any(body_key in cand for cand in comp_index["lineno_lines"][lineno]):
                        return True
        if is_search:
            mc = _re("_SEARCH_CTX_LINE_RE").match(line)
            if mc:
                fname, lineno, body = mc.group(1), mc.group(2), mc.group(3).strip()
                base = fname.rsplit("/", 1)[-1]
                if (fname in tokens or base in tokens) and lineno in comp_index["lineno_lines"]:
                    if not body:
                        return True
                    body_key = body[:40].lower()
                    if any(body_key in cand for cand in comp_index["lineno_lines"][lineno]):
                        return True
        if (
            ("/" in line and "." in line and _re("_PLAIN_PATH_LINE_RE").match(line))
            or (is_search and "/" in line and " " not in line)
            or feature == "cmd_git_ls"
        ) and line.rsplit("/", 1)[-1] in tokens:
            return True
        if feature == "cmd_git_diff_stat" and "|" in line:
            left, right = line.split("|", 1)
            fname = left.strip().rsplit("/", 1)[-1]
            nums = re.findall(r"\d+", right)
            if fname and fname in tokens and (not nums or nums[0] in tokens):
                return True
        return False

    if line in comp_clean or (len(line) > 80 and line[:80] in comp_clean):
        return True
    if ":" in line and _re("_SEARCH_MATCH_LINE_RE").match(line):
        parts = line.split(":", 2)
        if len(parts) == 3:
            fname, lineno, body = parts[0], parts[1], parts[2].strip()
            base = fname.rsplit("/", 1)[-1]
            if (fname in comp_clean or base in comp_clean) and (
                f"{lineno}:" in comp_clean or f":{lineno}" in comp_clean
            ):
                if not body or body[:40].lower() in comp_low:
                    return True
    if (
        ("/" in line and "." in line and _re("_PLAIN_PATH_LINE_RE").match(line))
        or (is_search and "/" in line and " " not in line)
    ) and line.rsplit("/", 1)[-1] in comp_clean:
        return True
    if feature == "cmd_git_diff_stat" and "|" in line:
        left, right = line.split("|", 1)
        fname = left.strip().rsplit("/", 1)[-1]
        nums = re.findall(r"\d+", right)
        if fname and fname in comp_clean and (not nums or nums[0] in comp_clean):
            return True
    return False


def _critical_reasons_for_line(
    line: str,
    is_search: bool,
    is_gh_list: bool,
    *,
    has_search_strict: bool = True,
) -> list[str]:
    if is_gh_list and "\t" in line and (
        "completed\tsuccess" in line.lower() or "\tsuccess\t" in line.lower()
    ):
        return []
    if is_search:
        if "/" in line and "." in line and _re("_PLAIN_PATH_LINE_RE").match(line):
            return []
        if ":" in line and _re("_SEARCH_MATCH_LINE_RE").match(line):
            # Search hits for ordinary source words like "error" may compress,
            # but hits containing hard failure signals (FATAL/panic, Traceback,
            # non-zero exit code) must stay visible verbatim.
            if not has_search_strict or not _re("_CRIT_SEARCH_STRICT_RE").search(line):
                return []
            strict_reasons: list[str] = []
            if _re("_CRIT_TRACEBACK_RE").search(line):
                strict_reasons.append("hidden_traceback")
            if _re("_CRIT_EXIT_RE").search(line):
                strict_reasons.append("hidden_exit_code")
            if _re("_CRIT_PANIC_RE").search(line):
                strict_reasons.append("hidden_panic_fatal")
            return strict_reasons
        if not (
            _re("_SEARCH_TOOL_DIAG_RE").match(line)
            or (has_search_strict and _re("_CRIT_SEARCH_STRICT_RE").search(line))
            or _re("_CRIT_NON_ERROR_FAILURE_RE").search(line)
        ):
            return []
    reasons: list[str] = []
    if _re("_CRIT_TRACEBACK_RE").search(line):
        reasons.append("hidden_traceback")
    if _re("_CRIT_EXIT_RE").search(line):
        reasons.append("hidden_exit_code")
    if _re("_CRIT_FAIL_TEST_RE").search(line):
        reasons.append("hidden_failing_test")
    if _re("_CRIT_PANIC_RE").search(line):
        reasons.append("hidden_panic_fatal")
    if not reasons and _re("_CRIT_NON_ERROR_FAILURE_RE").search(line):
        reasons.append("hidden_error")
    if not reasons and _re("_CRIT_ERROR_RE").search(line) and not _re("_BENIGN_ZERO_ERR_RE").search(line):
        reasons.append("hidden_error")
    return reasons


def _check_declaration(
    comp_clean: str,
    hidden_nonempty: int,
    hidden_raw_lines: int,
    *,
    require_expand: bool = True,
) -> list[str]:
    reasons: list[str] = []
    if require_expand and not has_valid_expand_command(comp_clean):
        reasons.append("missing_expand_cmd")
    declared_counts: list[int] = []
    for rx in _re("_DECL_COUNT_PATTERNS"):
        for m in rx.finditer(comp_clean):
            if m.lastindex and m.lastindex >= 2:
                declared_counts.append(
                    max(0, int(m.group(2).replace(",", "")) - int(m.group(1).replace(",", "")))
                )
            else:
                declared_counts.append(int(m.group(1).replace(",", "")))
    if not declared_counts:
        reasons.append("missing_hidden_count")
    elif all(c == 0 for c in declared_counts) and hidden_nonempty > 0:
        reasons.append("inaccurate_hidden_count")
    else:
        single = _re("_SINGLE_LINE_OMIT_RE").findall(comp_clean)
        has_breakdown = any(
            k in comp_clean.lower() for k in ("more matches", "more files", "folded noisy", "[git log:")
        )
        if len(single) == 1 and not has_breakdown and len(declared_counts) == 1:
            claimed = int(single[0].replace(",", ""))
            tol = max(3, int(0.15 * max(hidden_nonempty, hidden_raw_lines)))
            if abs(claimed - hidden_raw_lines) > tol and abs(claimed - hidden_nonempty) > tol:
                reasons.append("inaccurate_hidden_count")
    if not _re("_DECL_PLACE_RE").search(comp_clean):
        reasons.append("missing_hidden_place")
    return reasons


def classify_output(
    original: str,
    compressed: str,
    feature: str = "",
    *,
    tool_name: str = "",
    command: str = "",
    exit_code: int | None = None,
    require_expand: bool = True,
    budget=None,
) -> tuple[str, list[str]]:
    """Classify ``compressed`` against ``original`` using replay v2 rules."""
    if not original or not compressed:
        return VISIBLE_OK, []
    if feature in ("rerun_dedupe", "crossturn_dedup") and any(
        s in compressed
        for s in (
            "identical to previous run",
            "identical to your previous",
            "same as previous run",
            "same as your previous",
        )
    ):
        return VISIBLE_OK, []
    if (
        feature == "bash_reread_unchanged"
        and "is unchanged since your earlier full read in this session" in compressed
    ):
        return VISIBLE_OK, []

    comp_clean = _re("_ANSI_RE").sub("", compressed) if "\x1b" in compressed else compressed
    comp_low = comp_clean.lower()
    comp_index = _build_comp_index(comp_clean, feature)
    is_search = _is_search_context(feature, tool_name, command, comp_clean)
    is_gh_list = feature == "cmd_gh_list" or (
        tool_name == "Bash" and (command or "").strip().startswith("gh ")
    )
    has_ansi = "\x1b" in original
    has_any_crit = True
    if not has_ansi and "\r" not in original and original.isascii():
        has_any_crit = bool(_re("_CRIT_ANY_RE").search(original))
    has_search_strict = bool(_re("_CRIT_SEARCH_STRICT_RE").search(original)) if (is_search and has_any_crit) else False
    ansi_re = _re("_ANSI_RE") if has_ansi else None

    crit_reasons: set[str] = set()
    hidden_nonempty = 0
    orig_lines = original.splitlines()
    for _idx, raw_line in enumerate(orig_lines):
        if budget is not None:
            budget.check(_idx, stride=64)
        line = (ansi_re.sub("", raw_line) if ansi_re is not None else raw_line).strip()
        if not line or _line_is_visible(
            line, comp_clean, comp_low, is_search=is_search, feature=feature, comp_index=comp_index
        ):
            continue
        hidden_nonempty += 1
        if not has_any_crit:
            continue
        creasons = _critical_reasons_for_line(
            line, is_search, is_gh_list, has_search_strict=has_search_strict
        )
        if creasons:
            # Substring fallback only for the rare critical line not matching whole-line index.
            if line in comp_clean or (len(line) > 80 and line[:80] in comp_clean):
                continue
            core = line.split(": ", 1)[-1][:60].strip()
            if not (core and len(core) >= 12 and core.lower() in comp_low):
                crit_reasons.update(creasons)

    if exit_code not in (None, 0) and hidden_nonempty > 0:
        if f"exit code {exit_code}" not in comp_low and f"exit status {exit_code}" not in comp_low:
            crit_reasons.add("hidden_exit_code")
    if crit_reasons:
        return CRITICAL_HIDDEN, sorted(crit_reasons)
    if hidden_nonempty == 0:
        return VISIBLE_OK, []
    hidden_raw = max(hidden_nonempty, len(orig_lines) - len(comp_clean.splitlines()))
    decl = _check_declaration(
        comp_clean, hidden_nonempty, hidden_raw, require_expand=require_expand
    )
    return (UNDECLARED_HIDDEN, sorted(set(decl))) if decl else (RECOVERABLE_DECLARED, [])


def verify_before_emit(
    original: str,
    compressed: str,
    *,
    feature: str = "",
    tool_name: str = "",
    command: str = "",
    exit_code: int | None = None,
    require_expand: bool = True,
) -> tuple[bool, list[str]]:
    """Return ``(ok, reasons)``. Fail-closed to ``(False, ["verifier_exception"])``."""
    try:
        if not isinstance(original, str) or not isinstance(compressed, str):
            return False, ["invalid_input_type"]
        if not original or not compressed or compressed == original:
            return True, []
        status, reasons = classify_output(
            original,
            compressed,
            feature,
            tool_name=tool_name,
            command=command,
            exit_code=exit_code,
            require_expand=require_expand,
        )
        return status in (VISIBLE_OK, RECOVERABLE_DECLARED), reasons
    except Exception:
        return False, ["verifier_exception"]


def gate_or_raw(
    original: str,
    compressed: str,
    *,
    feature: str = "",
    tool_name: str = "",
    command: str = "",
    exit_code: int | None = None,
    require_expand: bool = True,
) -> str:
    """Return ``compressed`` only if ``verify_before_emit`` passes; else ``original``."""
    try:
        if not compressed or compressed == original:
            return original
        ok, _ = verify_before_emit(
            original,
            compressed,
            feature=feature,
            tool_name=tool_name,
            command=command,
            exit_code=exit_code,
            require_expand=require_expand,
        )
        return compressed if ok else original
    except Exception:
        return original


def gate_or_none(
    original: str,
    compressed: str | None,
    *,
    feature: str = "",
    tool_name: str = "",
    command: str = "",
    exit_code: int | None = None,
    require_expand: bool = True,
) -> str | None:
    """Return ``compressed`` only if ``verify_before_emit`` passes; else ``None``."""
    try:
        if not compressed or compressed == original:
            return None
        ok, _ = verify_before_emit(
            original,
            compressed,
            feature=feature,
            tool_name=tool_name,
            command=command,
            exit_code=exit_code,
            require_expand=require_expand,
        )
        return compressed if ok else None
    except Exception:
        return None
