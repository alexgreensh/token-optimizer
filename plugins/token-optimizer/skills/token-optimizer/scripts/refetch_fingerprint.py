#!/usr/bin/env python3
"""Shared re-fetch fingerprint for Token Optimizer (self-healing).

SINGLE SOURCE OF TRUTH for the archive de-duplication fingerprint. Imported by
archive_result.py (writes the fingerprint into the archive manifest at
PostToolUse) and refetch_guard.py (recomputes it at PreToolUse to detect an
identical re-fetch). Keeping the writer and reader on one function prevents the
two from drifting apart — the class of gap that caused a regression.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path

# SINGLE SOURCE OF TRUTH for the manifest field name the writer stores and the
# guard matches on. Referencing this constant from both sides means a rename is a
# one-line change that can't silently break the match (the exact drift mode:
# a renamed field makes `entry.get("args_hash")` return None and the guard stops
# denying with zero error).
ARGS_HASH_KEY = "args_hash"


# Tools that OBSERVE live state (a browser page, a screen). Identical arguments
# do not mean an identical result: a screenshot or page read after a click is
# new data, so the re-fetch guard must never redirect these to an old archive.
# Matched with fnmatch against the full tool name; fnmatch is case-sensitive on
# POSIX, so names are lowercased first.
# Hosts spell the same server differently (mcp__claude-in-chrome__,
# mcp__Claude_in_Chrome__, mcp__plugin_claude-in-chrome_claude-in-chrome__), and
# some servers carry the keyword in the tool name instead (mcp__my-tools__
# browser_click), so match on either segment. Over-matching only means the
# guard never blocks that tool, which is the safe direction: the worst a broad
# substring match does is leave a tool un-denied, never deny a legit tool.
LIVE_STATE_TOOL_PATTERNS: tuple[str, ...] = (
    # Keyword in the SERVER segment: mcp__browser__click.
    "mcp__*chrome*__*",
    "mcp__*playwright*__*",
    "mcp__*puppeteer*__*",
    "mcp__*browser*__*",
    "mcp__*browse*__*",
    "mcp__*chromium*__*",
    "mcp__*devtools*__*",
    "mcp__*computer?use*__*",
    "mcp__*computeruse*__*",
    # Keyword in the TOOL segment (after the last __): a server that groups
    # many tools names its browser tools by prefix — mcp__my-tools__browser_click.
    "mcp__*__*chrome*",
    "mcp__*__*playwright*",
    "mcp__*__*puppeteer*",
    "mcp__*__*browser*",
    "mcp__*__*browse*",
    "mcp__*__*chromium*",
    "mcp__*__*devtools*",
    "mcp__*__*computer?use*",
    "mcp__*__*computeruse*",
    # Observer verbs that live in the tool segment on a generic server:
    # mcp__x__take_screenshot, mcp__x__page_snapshot, mcp__x__get_page_state.
    "mcp__*__*screenshot*",
    "mcp__*__*snapshot*",
    "mcp__*__*page_state*",
)

# Opt-in allowlist for servers whose live-state tools match no keyword:
# TOKEN_OPTIMIZER_LIVE_STATE_TOOLS="mcp__acme__screen*,mcp__acme__scrape_*".
# Comma-separated fnmatch patterns, matched against the full (lowercased)
# tool name. A match has THREE effects, all in the safe direction: the
# re-fetch guard never denies the tool, the archive writer stores
# args_hash=None (the result is never fingerprinted), and the archive footer
# tells the model to call the tool again for current state. A broad glob like
# mcp__* therefore disables the whole re-fetch loop — strictly stronger than
# TOKEN_OPTIMIZER_REFETCH_GUARD_WINDOW_SECONDS=0, which only lifts the deny.
_LIVE_STATE_TOOLS_ENV = "TOKEN_OPTIMIZER_LIVE_STATE_TOOLS"

# A pathological allowlist value must not multiply per-call match latency:
# at most this many comma-separated patterns are honoured.
_LIVE_STATE_TOOLS_MAX_PATTERNS = 64

# Parsed once per process: hooks spawn a fresh interpreter per call, but
# within one process (the archive writer, in-process tests) a repeated
# classification must not re-split the value or re-read settings.json.
# The sentinel marks "not yet read"; a failed read is NOT cached so a
# transient settings error does not stick.
_LIVE_STATE_PATTERNS_UNSET = object()
_LIVE_STATE_PATTERNS_CACHE: tuple[str, ...] | object = _LIVE_STATE_PATTERNS_UNSET

# The guard exists to break an immediate loop (the model re-issuing the call it
# just got a pointer for). Past this window an identical call is far more likely
# a deliberate re-check of live data (an inbox, a chat, a calendar), and serving
# the old archive would hand the model stale data as if it were current.
REFETCH_GUARD_WINDOW_SECONDS = 120


def _env_live_state_patterns() -> tuple[str, ...]:
    """Comma-separated fnmatch patterns from TOKEN_OPTIMIZER_LIVE_STATE_TOOLS.

    Read the same way the sibling TOKEN_OPTIMIZER_ARCHIVE_EXEMPT_TOOLS knob is
    read (archive_result.py): process environment first, then the env block of
    the user's global settings.json, so hosts that do not inject settings env
    into hook subprocesses still honour it.

    Parsed once per process and capped: hooks spawn a fresh interpreter per
    call, but within one process (the archive writer, an in-process test, the
    delegate seam) a repeated call must not re-split the value, and a
    pathological 20k-pattern value must not multiply match latency.

    Fail-open on bad input: a malformed value or a broken settings file yields
    no extra patterns rather than breaking classification. A failed read is
    NOT cached, so a transient settings read error does not stick.
    """
    global _LIVE_STATE_PATTERNS_CACHE
    if _LIVE_STATE_PATTERNS_CACHE is not _LIVE_STATE_PATTERNS_UNSET:
        return _LIVE_STATE_PATTERNS_CACHE
    try:
        raw = os.environ.get(_LIVE_STATE_TOOLS_ENV, "").strip()
        if not raw:
            # Lazy import: keeps this module dependency-free for readers that
            # only need tool_fingerprint, and any failure stays inside the
            # fail-open except.
            from runtime_env import settings_env_value

            raw = settings_env_value(_LIVE_STATE_TOOLS_ENV)
        parsed = tuple(
            p.strip().lower() for p in raw.split(",") if p.strip()
        )[:_LIVE_STATE_TOOLS_MAX_PATTERNS]
    except Exception:
        return ()
    _LIVE_STATE_PATTERNS_CACHE = parsed
    return parsed


def learned(root, tool):
    db = root / "mcp-live.sqlite3"
    if not db.exists():
        return False
    try:
        with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=.05)) as conn:
            return bool(conn.execute("SELECT 1 FROM live WHERE tool=?", (tool,)).fetchone())
    except (sqlite3.Error, ValueError):
        return True  # Uncertain state must never cause a denial.


def observe(root, tool, fingerprint, response):
    """Serialize competing observations. Compare even small or empty results."""
    try:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        digest = hashlib.sha256(json.dumps(response, ensure_ascii=True).encode()).digest()
        with closing(sqlite3.connect(root / "mcp-live.sqlite3", timeout=.1)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("CREATE TABLE IF NOT EXISTS live(tool TEXT PRIMARY KEY)")
            conn.execute("CREATE TABLE IF NOT EXISTS seen(tool TEXT, args TEXT, digest BLOB,"
                         " PRIMARY KEY(tool,args))")
            if conn.execute("SELECT 1 FROM live WHERE tool=?", (tool,)).fetchone():
                return True
            row = conn.execute("SELECT digest FROM seen WHERE tool=? AND args=?",
                               (tool, fingerprint)).fetchone()
            if not row:
                conn.execute("INSERT INTO seen VALUES(?,?,?)", (tool, fingerprint, digest))
            elif row[0] != digest:
                conn.execute("INSERT INTO live VALUES(?)", (tool,))
                conn.execute("DELETE FROM seen WHERE tool=?", (tool,))
                return True
    except (sqlite3.Error, OSError, ValueError, TypeError):
        return True
    return False


def is_live_state_tool(tool_name: str, *, include_learned=True) -> bool:
    """True for tools whose result depends on live external state. Never raises."""
    try:
        import fnmatch
        name = (tool_name or "").lower()
        from plugin_env import resolve_snapshot_dir
        return (include_learned and learned(resolve_snapshot_dir(), tool_name)) or any(
            fnmatch.fnmatch(name, pat)
            for pat in LIVE_STATE_TOOL_PATTERNS + _env_live_state_patterns()
        )
    except Exception:
        return True


def tool_fingerprint(tool_name: str, tool_input) -> str:
    """Stable 16-hex fingerprint of an MCP tool call (name + normalized args).

    Two calls to the same tool with identical arguments produce the same
    fingerprint, so an exact re-fetch is detectable. Dict-key-order insensitive;
    never raises (falls back to repr for exotic, non-JSON-serializable inputs).
    """
    try:
        args = json.dumps(tool_input, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:
        args = repr(tool_input)
    raw = f"{tool_name}\x00{args}".encode("utf-8", errors="replace")
    return hashlib.sha256(raw).hexdigest()[:16]


def measure_py_path() -> str:
    """Absolute path to measure.py (this module ships in the same scripts dir).

    Shared by the archive footer and the guard's deny reason so the `expand`
    command they print can never diverge. Correct at any install layout because
    it resolves from this file's own location.
    """
    return str(Path(__file__).resolve().parent / "measure.py")


def _pinned_runtime_flag() -> str:
    """`--runtime NAME ` when a printed command must name its runtime, else "".

    Every runtime but Claude Code keeps its archives under its own home, and
    the process that prints a pointer is the one that wrote the archive, so it
    always knows the right runtime. The model's shell often does not:
      - Hermes sets HERMES_HOME only when the user overrode it.
      - Codex sets TOKEN_OPTIMIZER_RUNTIME=codex on our hook commands only,
        never on the model's shell.
      - Copilot, Cursor, Grok and Antigravity pin TOKEN_OPTIMIZER_RUNTIME on
        their hook bridges only; their pointers come from bash_compress.py in
        the model's shell, where the runtime is re-detected each run from env
        or a time-boxed process-tree scan (Copilot, Antigravity, OpenCode)
        that fails open to Claude Code.
    A bare `measure.py expand <key>` that resolves a different runtime than the
    run that archived looks in the wrong archive and finds nothing. The
    leading `--runtime` flag (consume_runtime_flag) works in every shell.
    Claude Code stays unpinned: it is the default a bare command resolves.
    """
    try:
        from runtime_env import detect_runtime

        runtime = detect_runtime()
        if runtime and runtime != _UNPINNED_RUNTIME and _RUNTIME_NAME.fullmatch(runtime):
            return f"--runtime {runtime} "
    except Exception:
        pass
    return ""


_UNPINNED_RUNTIME = "claude"
# Same shape recovery_output accepts in the pinned slot.
_RUNTIME_NAME = re.compile(r"[a-z][a-z0-9-]{0,31}")


def expand_command(key: str) -> str:
    """The exact Bash command that retrieves an archived result — one source of
    truth for both the archive footer and the guard's deny reason."""
    return f"{hint_python()} {shell_path(measure_py_path())} {_pinned_runtime_flag()}expand {key}"


def _windows_hints() -> bool:
    """True when printed commands must run in cmd.exe, PowerShell and Git Bash.

    The one predicate every hint helper reads, so the Windows forms can be
    exercised on any OS by patching it.
    """
    return os.name == "nt"


def hint_python() -> str:
    """The interpreter name a printed command should use on this OS.

    ``python.exe`` ships with python.org AND Microsoft Store installs; ``python3``
    exists on Windows only as a Store alias. macOS and Linux keep ``python3``
    (``python`` is Python 2 or absent on many of them).
    """
    return "python" if _windows_hints() else "python3"


_SHELL_SAFE_PATH = re.compile(r"[A-Za-z0-9_./:@%+=,-]+\Z")
# Inside double quotes these still expand: `$`/backtick in Bash and PowerShell,
# `%` in cmd.exe. A Windows path holding one cannot be double-quoted safely.
_WINDOWS_DOUBLE_QUOTE_UNSAFE = re.compile(r"[$`%]")


def shell_path(path: str) -> str:
    """A path the model or a user can paste unchanged into Bash, Git Bash,
    PowerShell or cmd.exe.

    On Windows backslashes become forward slashes (Python opens C:/x, and an
    unquoted backslash is an escape in Bash) and a path that needs quoting is
    DOUBLE-quoted: cmd.exe does not treat a single quote as a quote at all, so
    `'C:/Users/First Last/x.py'` splits at the space and reaches Python with the
    quote characters in it, while double quotes are read as one argument by
    cmd.exe, PowerShell and Bash alike. A Windows path with `$`, a backtick or
    `%` (expanded even inside double quotes) falls back to single quotes, which
    Bash and PowerShell read literally.

    On macOS and Linux anything beyond plain path characters, a space above all,
    is single-quoted. A path that needs no quoting is returned as is.
    """
    text = str(path)
    if _windows_hints():
        text = text.replace("\\", "/")
        if _SHELL_SAFE_PATH.match(text) and "%" not in text:
            return text
        if not _WINDOWS_DOUBLE_QUOTE_UNSAFE.search(text):
            return f'"{text}"'
        if "'" not in text:
            return f"'{text}'"
    if _SHELL_SAFE_PATH.match(text):
        return text
    if "'" not in text:
        return f"'{text}'"
    # A single quote in the path: double quotes, with Bash's four specials escaped.
    for ch in ("\\", '"', "$", "`"):
        text = text.replace(ch, "\\" + ch)
    return f'"{text}"'
