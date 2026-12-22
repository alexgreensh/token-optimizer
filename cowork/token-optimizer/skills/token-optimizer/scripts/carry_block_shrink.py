#!/usr/bin/env python3
"""Lossless carry shrink for general duplicate context blocks, log noise
(passing tests, progress bars, repeated stack frames), and cross-tool Read seeding.

Companion to ``carry_result_shrink.py`` (keeps every module <= 1,000 lines).
All persistence stores ONLY SHA-1/SHA-256 digests in the compaction-epoch-aware,
agent-scoped ``carry-index`` (never raw content or raw paths).
"""

from __future__ import annotations

import hashlib
import os
import posixpath
import re
from typing import Any, Optional

from shown_lines import context_transcript

FEATURE_DUP_BLOCK = "carry_dup_block_shrink"
FEATURE_LOG_NOISE = "carry_log_noise_shrink"

MIN_DUP_CHARS = 1600
MIN_DUP_LINES = 20
MIN_NOISE_CHARS = 1200
MIN_NOISE_LINES = 18

WINDOW_LINES = 6
MIN_ELIDE_LINES = 8
MIN_ELIDE_CHARS = 240
MIN_NOISE_RUN = 6
MIN_STACK_BLOCK_LINES = 3
CONTEXT_RADIUS = 2
HEAD_ANCHOR = 3
TAIL_ANCHOR = 5

MIN_SAVINGS_RATIO = 0.15
MIN_SAVINGS_TOKENS = 320

_MAX_CTX_HASHES = 4096

_SYS_REMINDER_TAIL_RE = re.compile(
    r"(?:\r?\n)*(?:<system-reminder>[\s\S]*?</system-reminder>\s*)+$"
)
_READ_GUTTER_RE = re.compile(r"^\s*(\d+)\u2192(.*)$")
_ECHO_MARKER_RE = re.compile(
    r"(?:^|[;&\n]|&&|\|\|)\s*(?:echo|printf)\s+(?:-e\s+|-n\s+)?"
    r"(?:'([^'\n]{2,120})'|\"([^\"\n]{2,120})\"|([A-Za-z0-9_=.:/#-]{2,120}))"
)
_SECTION_HEADER_RE = re.compile(
    r"^(?:={3,}|-{3,}(?:\s|$|-)|##\[(?:group|endgroup)\]|"
    r"(?:Step|Stage|Phase)\s+\d+|\[(?:Step|Stage|Phase)\s+\d+|#{2,3}\s+\S)"
)

_TEST_HEADER_RE = re.compile(
    r"(?:"
    r"={3,}\s*test session starts\s*={3,}|"
    r"\b\d+\s+passed\b.*\bin\s+[\d.]+s\b|"
    r"^collected\s+\d+\s+items?\b|"
    r"^running\s+\d+\s+tests?\b|"
    r"^test result:\s+(?:ok|FAILED)\.|"
    r"^=== RUN\s+\S+|"
    r"^Test Suites:\s+|"
    r"^Ran\s+\d+\s+tests?\s+in\s+[\d.]+s"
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
    r"^\s*\.{5,}\s*(?:\[\s*\d+%\])?\s*$"
    r")"
)

_PROGRESS_LINE_RE = re.compile(
    r"(?:"
    r"^\s*\[[=>#\-.\s]{4,}\]\s*\d+%?|"
    r"^\s*\d{1,3}%\|[^|\n]{2,}\||"
    r"^\s*(?:Compiling|Downloading|Collecting|Using cached|Requirement already satisfied|"
    r"Building wheels?|Created wheel|Stored in directory:|Resolving dependencies?|"
    r"Installing collected packages?|Preparing metadata?|Extracting|Transferring)\b|"
    r"^#\d+\s+(?:\d+\.\d+\s+|CACHED|DONE|transferring|load |resolve )|"
    r"^\s*[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏]\s+\S"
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

_KEEP_SUMMARY_RE = re.compile(
    r"(?:"
    r"\b\d+\s+(?:passed|failed|errors?|skipped|warnings?)\b|"
    r"\b(?:Finished|Built|Installed|Successfully|FAILED|Summary:|Total:)\b"
    r")",
    re.IGNORECASE,
)


def _extract_echo_markers(command: str) -> frozenset[str]:
    markers: set[str] = set()
    for m in _ECHO_MARKER_RE.finditer(command or ""):
        val = (m.group(1) or m.group(2) or m.group(3) or "").replace("\\n", "").strip()
        if len(val) >= 2:
            markers.add(val)
    return frozenset(markers)


def _is_header(line: str, echo_markers: frozenset[str]) -> bool:
    s = (line or "").strip()
    if not s:
        return False
    if echo_markers and s in echo_markers:
        return True
    return bool(_SECTION_HEADER_RE.match(s))


def _scoped_store_id(session_id: str, agent_id: str) -> str:
    stripped = (agent_id or "").strip()
    if not stripped or agent_id == "__main_agent__":
        return session_id
    digest = hashlib.sha256(agent_id.encode("utf-8", errors="replace")).hexdigest()[:16]
    return f"{session_id}-agent-{digest}"


def _extract_tool_text(response: Any) -> str:
    if isinstance(response, str):
        return response
    if isinstance(response, dict):
        if "file" in response and isinstance(response["file"], dict):
            return _extract_tool_text(response["file"])
        for key in ("content", "text", "stdout", "output"):
            val = response.get(key)
            if isinstance(val, str):
                return val
            if isinstance(val, list):
                return _extract_tool_text(val)
    if isinstance(response, list):
        parts = []
        for item in response:
            if isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(parts)
    return ""


def _strip_read_wrappers(text: str) -> list[str]:
    clean = _SYS_REMINDER_TAIL_RE.sub("", text or "")
    lines = clean.splitlines()
    if not lines:
        return []
    out: list[str] = []
    for ln in lines:
        m = _READ_GUTTER_RE.match(ln)
        out.append(m.group(2) if m else ln)
    return out


def record_read_tool_output(hook_input: dict[str, Any]) -> None:
    """Seed ``carry-index`` digests from a completed ``Read`` tool call.

    Stores ONLY SHA-256 of normalized path and SHA-1 sliding-window hashes so
    subsequent Bash file reads (``sed -n``, ``nl``, ``cat``, ``head``, ``tail``)
    or duplicate-block outputs recognize content already shown by ``Read``.
    Fail-open: never raises, never stores raw content or paths.
    """
    try:
        if os.environ.get("TOKEN_OPTIMIZER_CARRY_SHRINK", "1").strip().lower() in ("0", "off", "false", "no"):
            return
        if not isinstance(hook_input, dict) or hook_input.get("tool_name") != "Read":
            return
        if hook_input.get("is_error") or hook_input.get("isError"):
            return
        sid = str(hook_input.get("session_id") or "").strip()
        if not sid or sid == "unknown":
            return
        tool_input = hook_input.get("tool_input")
        if not isinstance(tool_input, dict):
            return
        raw_path = str(tool_input.get("file_path") or "").strip()
        if not raw_path:
            return
        raw_text = _extract_tool_text(hook_input.get("tool_response"))
        if not raw_text or len(raw_text) < 200 or "\x00" in raw_text:
            return

        import carry_result_shrink as crs

        norm_lines = _strip_read_wrappers(crs._strip_ansi(raw_text))
        n = len(norm_lines)
        if n < crs.WINDOW_LINES:
            return

        cwd = str(hook_input.get("cwd") or "")
        t_norm = raw_path.replace("\\", "/")
        if not t_norm.startswith("/") and cwd:
            t_norm = posixpath.join(cwd.replace("\\", "/"), t_norm)
        t_norm = posixpath.normpath(t_norm)
        file_id = crs._sha256_16(t_norm)

        store_id = _scoped_store_id(sid, str(hook_input.get("agent_id") or ""))
        tpath = context_transcript(hook_input)
        state = crs._load_index(store_id, transcript_path=tpath, call_id=str(hook_input.get("tool_use_id") or ""))

        windows = [
            crs._window_hash(norm_lines[i:i + crs.WINDOW_LINES])
            for i in range(0, n - crs.WINDOW_LINES + 1)
        ]
        prev_f = state["files"].get(file_id) or []
        state["files"][file_id] = list(dict.fromkeys(prev_f + windows))[-crs._MAX_WINDOWS_PER_FILE:]
        prev_ctx = state.get("ctx") or []
        state["ctx"] = list(dict.fromkeys(prev_ctx + windows))[-_MAX_CTX_HASHES:]
        crs._save_index(store_id, state)
    except Exception:
        pass


_DUP_ALLOWED_PRODUCERS = frozenset({
    "cat", "bat", "nl", "sed", "gsed", "head", "tail", "grep", "ggrep", "egrep", "fgrep",
    "rg", "ag", "ack", "jq", "yq", "python", "python3", "node", "ruby", "perl",
    "git", "pytest", "py.test", "cargo", "go", "npm", "yarn", "pnpm", "make", "cmake",
    "awk", "cut", "sort", "uniq", "wc", "find", "fd", "ls", "tree", "sqlite3", "gh",
    "mypy", "ruff", "eslint", "tsc", "jest", "vitest", "rspec",
})
_DUP_FORBIDDEN_WORDS = frozenset({
    "rm", "mv", "cp", "touch", "mkdir", "rmdir", "chmod", "chown", "dd", "kill",
    "pkill", "killall", "ln", "truncate", "install", "deploy", "publish",
})
_DUP_FORBIDDEN_GIT_SUBS = frozenset({
    "push", "commit", "reset", "checkout", "restore", "clean", "rebase", "merge", "cherry-pick",
})


def is_eligible_dup_block_command(command: str) -> bool:
    """True only for read/inspection/query/test/build Bash commands, never side-effecting mutators."""
    if not command or not isinstance(command, str):
        return False
    import carry_result_shrink as crs

    stages = crs._split_stages(command)
    if not stages:
        return False
    has_allowed = False
    for _sep, stage in stages:
        cleaned = crs._strip_stage_wrappers(stage)
        if cleaned is None:
            return False  # File redirect (`>` / `>>`) -> mutating
        if not cleaned:
            continue
        cmd = cleaned[0].rsplit("/", 1)[-1].lower()
        if cmd in ("cd", "export", "set", "echo", "printf", "true", ":"):
            continue
        if cmd in _DUP_FORBIDDEN_WORDS:
            return False
        if cmd in ("sed", "gsed") and any(
            a == "--in-place" or a.startswith(("--in-place=", "-i")) for a in cleaned[1:]
        ):
            return False
        if cmd == "git":
            sub = next((t for t in cleaned[1:] if not t.startswith("-")), "")
            if sub in _DUP_FORBIDDEN_GIT_SUBS:
                return False
        if cmd not in _DUP_ALLOWED_PRODUCERS:
            return False
        has_allowed = True
    return has_allowed


def shrink_duplicate_blocks(
    command: str,
    stdout: str,
    *,
    store_id: str,
    cwd: str = "",
    transcript_path: str = "",
    call_id: str = "",
) -> Optional[str]:
    """Losslessly elide contiguous blocks already shown earlier in the same
    ``(session_id, agent_id, compaction_epoch)`` across eligible inspection/query Bash outputs."""
    import carry_result_shrink as crs

    if not stdout or len(stdout) < MIN_DUP_CHARS or crs._is_binary_like(stdout):
        return None
    if not is_eligible_dup_block_command(command):
        return None
    # Single-file reads are exclusively owned by carry_file_read_shrink (which
    # keeps first reads verbatim and never cross-matches distinct file paths).
    if crs.extract_file_read_target(command, cwd=cwd) is not None:
        return None
    cleaned = crs._strip_ansi(stdout)
    lines = cleaned.splitlines()
    n = len(lines)
    if n < MIN_DUP_LINES:
        return None

    from shown_lines import numbers_lines
    numbered = numbers_lines([st for st in (crs._strip_stage_wrappers(t) for _sep, t in crs._split_stages(command) or []) if st])
    norm_lines = [crs._parse_gutter_line(ln)[1] for ln in lines] if numbered else lines
    cur_windows = [
        crs._window_hash(norm_lines[i:i + WINDOW_LINES])
        for i in range(0, n - WINDOW_LINES + 1)
    ]

    state = crs._load_index(store_id, transcript_path=transcript_path, call_id=call_id)
    prev_ctx_list = state.get("ctx") if isinstance(state.get("ctx"), list) else []
    prev_ctx: set[str] = set(prev_ctx_list)

    if not prev_ctx:
        crs._remember(store_id, state, stdout, windows=cur_windows)
        return None

    matched = [False] * n
    for i, wh in enumerate(cur_windows):
        if wh in prev_ctx:
            for k in range(i, i + WINDOW_LINES):
                matched[k] = True

    from visibility_rule import is_error_or_failure_line

    echo_markers = _extract_echo_markers(command)
    keep = [False] * n
    for i in range(min(HEAD_ANCHOR, n)):
        keep[i] = True
    for i in range(max(0, n - HEAD_ANCHOR), n):
        keep[i] = True
    for i, ln in enumerate(lines):
        if not matched[i] or is_error_or_failure_line(ln) or _is_header(ln, echo_markers):
            lo = max(0, i - CONTEXT_RADIUS)
            hi = min(n, i + CONTEXT_RADIUS + 1)
            for k in range(lo, hi):
                keep[k] = True

    out_lines: list[str] = []
    hidden_total = 0
    i = 0
    while i < n:
        if keep[i]:
            out_lines.append(lines[i])
            i += 1
            continue
        j = i
        run_chars = 0
        while j < n and not keep[j]:
            run_chars += len(lines[j])
            j += 1
        run_len = j - i
        if run_len >= MIN_ELIDE_LINES and run_chars >= MIN_ELIDE_CHARS:
            out_lines.append(
                f"... {run_len} lines omitted (lines {i + 1}-{j}, duplicate of earlier output in this session) ..."
            )
            hidden_total += run_len
        else:
            out_lines.extend(lines[i:j])
        i = j

    # Always merge current windows AFTER scoring so future calls benefit.
    crs._remember(store_id, state, stdout, windows=cur_windows)

    if hidden_total <= 0:
        return None
    preview = "\n".join(out_lines)
    orig_tok = crs._est_tokens(cleaned)
    prev_tok = crs._est_tokens(preview)
    saved = orig_tok - prev_tok
    if orig_tok <= 0 or saved < MIN_SAVINGS_TOKENS or (saved / orig_tok) < MIN_SAVINGS_RATIO:
        return None
    return preview


def _collapse_repeated_stack_frames(
    lines: list[str],
    echo_markers: frozenset[str],
) -> tuple[list[str], int]:
    """Keep first full occurrence of every stack frame block verbatim; elide exact duplicates."""
    n = len(lines)
    seen_blocks: dict[str, tuple[int, int]] = {}  # hash -> (first_start_1b, first_end_1b)
    out: list[str] = []
    hidden = 0
    i = 0
    while i < n:
        if not _STACK_FRAME_LINE_RE.match(lines[i]):
            out.append(lines[i])
            i += 1
            continue
        j = i
        norm_block: list[str] = []
        while j < n:
            ln = lines[j]
            if _is_header(ln, echo_markers):
                break
            if _STACK_FRAME_LINE_RE.match(ln):
                norm_block.append(ln.strip())
                j += 1
            elif j > i and ln.startswith(("    ", "\t")) and ln.strip() and not ln.lstrip().startswith(("Traceback", "E ")):
                norm_block.append(ln.strip())
                j += 1
            else:
                break
        block_len = j - i
        if block_len >= MIN_STACK_BLOCK_LINES:
            bh = hashlib.sha1("\n".join(norm_block).encode("utf-8", errors="replace")).hexdigest()[:16]
            first = seen_blocks.get(bh)
            if first is not None:
                out.append(
                    f"... {block_len} repeated stack frame lines omitted "
                    f"(lines {i + 1}-{j}, identical to lines {first[0]}-{first[1]}) ..."
                )
                hidden += block_len
            else:
                seen_blocks[bh] = (i + 1, j)
                out.extend(lines[i:j])
        else:
            out.extend(lines[i:j])
        i = j
    return out, hidden


def shrink_log_noise(command: str, stdout: str) -> Optional[str]:
    """Lossless noise shrink for compound/wrapped test logs, progress bars, and repeated stack frames."""
    import carry_result_shrink as crs

    if not stdout or len(stdout) < MIN_NOISE_CHARS or crs._is_binary_like(stdout):
        return None
    if not crs.is_single_producer_command(command):
        return None
    cleaned = crs._strip_ansi(stdout)
    # Normalize CR progress overwrites to final frame per line.
    if "\r" in cleaned:
        cr_lines = [ln.rsplit("\r", 1)[-1] if "\r" in ln else ln for ln in cleaned.split("\n")]
        cleaned_norm = "\n".join(cr_lines)
    else:
        cleaned_norm = cleaned

    lines = cleaned_norm.splitlines()
    n = len(lines)
    if n < MIN_NOISE_LINES:
        return None

    from visibility_rule import is_error_or_failure_line

    echo_markers = _extract_echo_markers(command)
    is_test_log = bool(_TEST_HEADER_RE.search(cleaned_norm[:30_000]))

    # Classify each line for passing-test noise or progress chatter.
    pass_flags = [False] * n
    prog_flags = [False] * n
    for i, ln in enumerate(lines):
        if i < HEAD_ANCHOR or i >= n - TAIL_ANCHOR:
            continue
        if not ln.strip():
            continue
        if is_error_or_failure_line(ln) or _is_header(ln, echo_markers) or _KEEP_SUMMARY_RE.search(ln):
            continue
        if is_test_log and _PASSING_TEST_LINE_RE.search(ln):
            pass_flags[i] = True
        elif _PROGRESS_LINE_RE.search(ln):
            prog_flags[i] = True

    pass_count = sum(pass_flags)
    prog_count = sum(prog_flags)
    use_pass = pass_count >= 15
    use_prog = prog_count >= 15

    # Stage 1: collapse passing-test and progress-bar runs.
    stage1: list[str] = []
    hidden_noise = 0
    if use_pass or use_prog:
        i = 0
        while i < n:
            kind = "passing test" if (use_pass and pass_flags[i]) else ("progress" if (use_prog and prog_flags[i]) else "")
            if not kind:
                stage1.append(lines[i])
                i += 1
                continue
            j = i
            while j < n:
                k2 = "passing test" if (use_pass and pass_flags[j]) else ("progress" if (use_prog and prog_flags[j]) else "")
                if k2 != kind:
                    break
                j += 1
            run_len = j - i
            if run_len >= MIN_NOISE_RUN:
                stage1.append(f"... {run_len} {kind} lines omitted (lines {i + 1}-{j}) ...")
                hidden_noise += run_len
            else:
                stage1.extend(lines[i:j])
            i = j
    else:
        stage1 = lines

    # Stage 2: collapse repeated identical stack frame blocks (keep first full block verbatim).
    stage2, hidden_stack = _collapse_repeated_stack_frames(stage1, echo_markers)

    if hidden_noise == 0 and hidden_stack == 0 and cleaned_norm == cleaned:
        return None

    preview = "\n".join(stage2)
    orig_tok = crs._est_tokens(cleaned)
    prev_tok = crs._est_tokens(preview)
    saved = orig_tok - prev_tok
    if orig_tok <= 0 or saved < MIN_SAVINGS_TOKENS or (saved / orig_tok) < MIN_SAVINGS_RATIO:
        return None
    return preview


def try_carry_dup_block_shrink(
    command: str,
    stdout: str,
    payload: dict[str, Any],
    *,
    store_id: str,
    exit_code: Optional[int] = 0,
    nudge: Optional[str] = None,
) -> Optional[tuple[str, str]]:
    """Try general duplicate-block carry shrink. Returns ``(delivered, clean_orig)`` or ``None``."""
    try:
        if exit_code not in (None, 0):
            return None
        if not stdout or len(stdout) < MIN_DUP_CHARS:
            return None
        import carry_result_shrink as crs

        cwd = str(payload.get("cwd", "") or "") if isinstance(payload, dict) else ""
        tpath = context_transcript(payload)
        preview = shrink_duplicate_blocks(command, stdout, store_id=store_id, cwd=cwd, transcript_path=tpath,
                                          call_id=str(payload.get("tool_use_id") or ""))
        if not preview:
            return None
        delivered = crs._deliver_shrunk(
            command, stdout, preview, feature=FEATURE_DUP_BLOCK, exit_code=exit_code, nudge=nudge,
        )
        if delivered is None:
            return None
        return delivered, crs._strip_ansi(stdout)
    except Exception:
        return None


def try_carry_log_noise_shrink(
    command: str,
    stdout: str,
    payload: dict[str, Any],
    *,
    exit_code: Optional[int] = 0,
    nudge: Optional[str] = None,
) -> Optional[tuple[str, str]]:
    """Try lossless log-noise shrink (passing tests / progress / repeated stack frames)."""
    try:
        if exit_code not in (None, 0):
            return None
        if not stdout or len(stdout) < MIN_NOISE_CHARS:
            return None
        import carry_result_shrink as crs

        preview = shrink_log_noise(command, stdout)
        if not preview:
            return None
        delivered = crs._deliver_shrunk(
            command, stdout, preview, feature=FEATURE_LOG_NOISE, exit_code=exit_code, nudge=nudge,
        )
        if delivered is None:
            return None
        return delivered, crs._strip_ansi(stdout)
    except Exception:
        return None
