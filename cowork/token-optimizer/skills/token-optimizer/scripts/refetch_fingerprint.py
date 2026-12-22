#!/usr/bin/env python3
"""Shared re-fetch fingerprint for Token Optimizer (self-healing).

SINGLE SOURCE OF TRUTH for the archive de-duplication fingerprint. Imported by
archive_result.py (writes the fingerprint into the archive manifest at
PostToolUse) and refetch_guard.py (recomputes it at PreToolUse to detect an
identical re-fetch). Keeping the writer and reader on one function prevents the
two from drifting apart — the class of gap that caused a regression.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
from contextlib import closing
from itertools import islice
from pathlib import Path

# SINGLE SOURCE OF TRUTH for the manifest field name the writer stores and the
# guard matches on. Referencing this constant from both sides means a rename is a
# one-line change that can't silently break the match (the exact drift mode:
# a renamed field makes `entry.get("args_hash")` return None and the guard stops
# denying with zero error).
ARGS_HASH_KEY = "args_hash"
# Which conversation a result was delivered to: "" for the main one, a digest for a
# subagent. They share a session id but not what they have seen.
AGENT_KEY = "agent"


def agent_tag(hook_input):
    """Storage form of the hook payload's agent_id, an opaque string."""
    agent = str(hook_input.get("agent_id") or "")
    return hashlib.sha256(agent.encode("utf-8", errors="replace")).hexdigest()[:16] if agent.strip() else ""


_DEFAULT_EXEMPT_PATTERNS = (
    "mcp__context7__query-docs",
    "mcp__octocode__githubGetFileContent",
    "mcp__octocode__localGetFileContent",
    "mcp__github__get_file_contents",
    "mcp__deepwiki__read_wiki_contents",
)


def is_archive_exempt(tool_name):
    """Use current policy on both sides of the manifest, even in a persistent bridge."""
    from runtime_env import settings_env_value

    def setting(name):
        return os.environ.get(name, "").strip() or settings_env_value(name)

    user = setting("TOKEN_OPTIMIZER_ARCHIVE_EXEMPT_TOOLS")
    if any(fnmatch.fnmatch(tool_name, p.strip()) for p in user.split(",") if p.strip()):
        return True
    return (tool_name in _DEFAULT_EXEMPT_PATTERNS
            and setting("TOKEN_OPTIMIZER_ARCHIVE_EXEMPT_DEFAULTS").lower() not in ("off", "false", "0", "none"))


def archive_session(sid, runtime):
    """Pin exactly the directory expand --session will select, including short IDs."""
    if not isinstance(sid, str) or not sid.strip():
        return None
    if (not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_-]{5,127}", sid) or sid == "unknown"
            or (runtime == "codex" and sid.startswith("rollout-"))):
        return "mcp_" + hashlib.sha256(sid.encode("utf-8", "surrogatepass")).hexdigest()[:24]
    return sid


def archive_key(runtime, session, tool, host_key, args_hash, digest):
    """Content and call identity travel with the key, even in a bare expand."""
    identity = json.dumps([runtime, session, tool, host_key, args_hash, digest]).encode()
    prefix = host_key[:72] if not host_key.startswith("-") else "mcp"
    return prefix + "_mcp_" + hashlib.sha256(identity).hexdigest()[:24]


def pinned_key(key):
    return bool(re.fullmatch(r"[A-Za-z0-9_][-A-Za-z0-9_]{0,71}_mcp_[0-9a-f]{24}", key))


def unique_location(directory, key):
    """Refuse a pinned lookup that could hit a different plugin identity."""
    from plugin_env import snapshot_dir_candidates
    for candidate in snapshot_dir_candidates():
        other = candidate / "tool-archive" / directory.name
        if other != directory and (other / (key + ".json")).exists():
            return False
    return True


def matches_archive(data, key, sid, runtime):
    """Check a qualified entry against the name the caller actually requested."""
    response = data.get("response")
    if not isinstance(response, str) or not response or data.get("truncated") or data.get("redacted"):
        return False
    if not pinned_key(key):
        return data.get("tool_use_id", key) == key and "host_key" not in data
    if (data.get("runtime") != runtime or data.get("session") != sid
            or data.get("tool_use_id") != key or data.get("chars") != len(response)
            or not isinstance(data.get("host_key"), str)):
        return False
    digest = hashlib.sha256(response.encode()).hexdigest()
    return key == archive_key(runtime, sid, data.get("tool_name"), data["host_key"],
                              data.get(ARGS_HASH_KEY), digest)


def read_archive(path, key):
    """Validate the requested identity before returning even a partial window."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("invalid archive entry")
    if pinned_key(key):
        # A bare expand may find the archive via cross-runtime fallback. An
        # explicit runtime (including --runtime) must match the stored one.
        runtime = os.environ.get("TOKEN_OPTIMIZER_RUNTIME", "").strip() or data.get("runtime")
        if not matches_archive(data, key, path.parent.name, runtime):
            raise OSError("archive integrity check failed")
    return data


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


def _pending_dir(root, tool):
    return root / ("mcp-pending-" + hashlib.sha256(tool.encode()).hexdigest())


def _pending(root, tool, limit=1):
    try:
        directory = _pending_dir(root, tool)
        with os.scandir(directory) as entries:
            if directory.is_symlink():
                raise OSError("invalid observation directory")
            batch = [Path(e.path) for e in islice(entries, limit)]
            if any(not re.fullmatch(r"[0-9a-f]{16}\.[0-9a-f]{64}", p.name) for p in batch):
                raise ValueError("invalid observation")
            return batch
    except FileNotFoundError:
        return []


def _response_digest(response):
    return hashlib.sha256(json.dumps(response, ensure_ascii=True).encode()).digest()


def learned(root, tool, *, legacy_pair=None):
    db = root / "mcp-live.sqlite3"
    try:
        if _pending(root, tool):
            return True  # A skipped write may invalidate every old pair.
        if not db.exists():
            return False
    except (OSError, ValueError):
        return True
    import sqlite3
    try:
        from hook_state_markers import sqlite_file_uri
        with closing(sqlite3.connect(sqlite_file_uri(db, "ro"), uri=True, timeout=0)) as conn:
            if conn.execute("SELECT 1 FROM live WHERE tool=?", (tool,)).fetchone():
                return True
            if legacy_pair is None:
                return False
            # The first observation after upgrade seeds seen, even when a
            # short result superseded both archives without writing a third.
            args, response = legacy_pair
            row = conn.execute("SELECT digest FROM seen WHERE tool=? AND args=?", (tool, args)).fetchone()
            return row is not None and row[0] != _response_digest(response)
    except (ImportError, sqlite3.Error, OSError, ValueError):
        return True  # Uncertain state must never cause a denial.


def _observe_digest(conn, tool, fingerprint, digest):
    row = conn.execute("SELECT digest FROM seen WHERE tool=? AND args=?",
                       (tool, fingerprint)).fetchone()
    if not row:
        conn.execute("INSERT INTO seen VALUES(?,?,?)", (tool, fingerprint, digest))
    elif row[0] != digest:
        conn.execute("INSERT INTO live VALUES(?)", (tool,))
        conn.execute("DELETE FROM seen WHERE tool=?", (tool,))
        return True
    return False


def observe(root, tool, fingerprint, response):
    """Serialize competing observations. Compare even small or empty results."""
    import sqlite3
    digest = None
    try:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        digest = _response_digest(response)
        pending = _pending(root, tool, 9)
        with closing(sqlite3.connect(root / "mcp-live.sqlite3", timeout=0)) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("CREATE TABLE IF NOT EXISTS live(tool TEXT PRIMARY KEY)")
            conn.execute("CREATE TABLE IF NOT EXISTS seen(tool TEXT, args TEXT, digest BLOB,"
                         " PRIMARY KEY(tool,args))")
            live = bool(conn.execute("SELECT 1 FROM live WHERE tool=?", (tool,)).fetchone())
            for path in pending[:8]:
                args, value = path.name.split(".")
                live = live or _observe_digest(conn, tool, args, bytes.fromhex(value))
            live = live or _observe_digest(conn, tool, fingerprint, digest)
        # Only remove replayed digests after commit. Identical concurrent
        # publications are idempotent, different ones have distinct names.
        for path in pending[:8]:
            path.unlink(missing_ok=True)
        return live or len(pending) > 8
    except (sqlite3.Error, OSError, ValueError, TypeError):
        # A contended hook has no time to retry. Publish just the two hashes
        # as an atomic empty file so even a fresh guard sees the uncertainty.
        if digest is not None and re.fullmatch("[0-9a-f]{16}", fingerprint):
            try:
                directory = _pending_dir(root, tool)
                directory.mkdir(mode=0o700, exist_ok=True)
                if not directory.is_symlink():
                    with (directory / (fingerprint + "." + digest.hex())).open("xb"):
                        pass
            except OSError:
                pass
        return True


def is_live_state_tool(tool_name: str, *, include_learned=True, refresh=False) -> bool:
    """True for tools whose result depends on live external state. Never raises."""
    try:
        global _LIVE_STATE_PATTERNS_CACHE
        if refresh:
            _LIVE_STATE_PATTERNS_CACHE = _LIVE_STATE_PATTERNS_UNSET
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
    """Cursor and Hermes copy the bridge but install a locator for the CLI."""
    sibling = Path(__file__).resolve().with_name("measure.py")
    if not sibling.is_file():
        locator = sibling.with_name("measure-path")
        try:
            if locator.is_file() and not locator.is_symlink() and locator.stat().st_size <= 4096:
                target = Path(locator.read_text(encoding="utf-8").strip())
                if (target.is_absolute() and target.name == "measure.py"
                        and target.is_file() and not target.is_symlink()
                        and not any(c in str(target) for c in "\r\n")):
                    return str(target)
        except (OSError, ValueError):
            pass
    return str(sibling)


_VALID_RUNTIMES_FAST = frozenset({
    "claude", "codex", "cursor", "copilot", "grok", "hermes",
    "antigravity", "opencode", "devin",
})


def _which_fast(name: str) -> str | None:
    """POSIX PATH executable probe without importing shutil (which eagerly loads zstd/lzma/bz2/zlib)."""
    if os.name == "nt":
        import shutil
        return shutil.which(name)
    if os.sep in name:
        return name if (os.path.isfile(name) and os.access(name, os.X_OK)) else None
    path_env = os.environ.get("PATH")
    if path_env is None:
        path_env = os.defpath
    for d in path_env.split(os.pathsep):
        if not d:
            continue
        cand = os.path.join(d, name)
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def recovery_command(key, sid, runtime, window):
    """Return only runnable, copy-safe, session-pinned archive commands."""
    if runtime not in _VALID_RUNTIMES_FAST:
        from runtime_env import _VALID_RUNTIMES
        if runtime not in _VALID_RUNTIMES:
            return None
    path = Path(measure_py_path())
    if (not _which_fast(hint_python()) or not path.is_absolute()
            or path.name != "measure.py" or path.is_symlink() or any(c in str(path) for c in "\r\n")
            or not path.is_file() or not os.access(path, os.R_OK)
            or not path.with_name("archive_window.py").is_file()
            or not (path.parent / "_measure" / "cli.py").is_file()
            or not (path.parent / "_measure" / "quality_archive.py").is_file()
            or not _RUNTIME_NAME.fullmatch(runtime)
            or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_-]{0,127}", key)
            or not sid or archive_session(sid, runtime) != sid):
        return None
    return (f"{hint_python()} {shell_path(str(path))} --runtime {runtime} expand {key}"
            f" --session {sid} {window}")


def recovery_window(response):
    """Return the flags and exact text to budget, using characters for wide rows."""
    start = 1536
    left = response.rfind("\n", 0, start) + 1
    right = response.rfind("\n", left, left + 1200)
    if left >= start - 256 and right > start:
        first = response.count("\n", 0, left) + 1
        count = response.count("\n", left, right + 1)
        return f"--lines {first}:{first + count - 1}", response[left:right + 1]
    return f"--start {start} --chars 1200", response[start:start + 1200]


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
