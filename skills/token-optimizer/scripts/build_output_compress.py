#!/usr/bin/env python3
"""Token Optimizer: Build/Test/Run Output Compression (PostToolUse only).

Compresses build, test, and run command output AFTER execution. The command
already ran; this module only compresses the captured stdout so the model sees
a compact summary instead of thousands of repetitive lines.

This module is invoked by ``bash_compress_hook.py`` on the NOT-read-only
branch — when ``is_read_only_pipeline`` returns false. Build/test/run commands
(gcc, pytest, cargo, npm, make, ...) are typically not read-only (they compile,
run tests, have side effects), so they never reach the read-only compression
path. This module fills that gap.

Safety (same stack as bash_compress.py):
  - Fail-open: any exception -> returns None -> raw output stands
  - PostToolUse only: the command already ran, nothing is denied or re-executed
  - Never compress outputs under ~2 KB (byte-identical passthrough)
  - Credential-bearing lines are never dropped (re-injected via _find_preserved_lines)
  - Every distinct error line in the original appears in the compressed output
  - The full original is archived behind the existing expand pointer (by the hook)
  - _enforce_baseline_invariant is applied by the hook

Architecture:
  classify(command) -> bool                # Stage 1: command match
  classify_by_shape(output, command) -> bool  # Stage 2: output shape fallback
  compress(command, output, ...) -> str | None  # Main entry point
"""
from __future__ import annotations

import re
import shlex

# ---------------------------------------------------------------------------
# Credential patterns — imported from the shared credential_patterns module.
# F7: fail-closed. If credential_patterns cannot be imported, compress() must
# return None (pass through raw) rather than compressing with no credential
# scanning. A line carrying a secret must never be silently dropped.
# ---------------------------------------------------------------------------
try:
    from credential_patterns import PATTERNS_ONLY as _CRED_PATTERNS
    from credential_patterns import _text_may_contain_credentials as _cred_prefilter
    _CRED_PATTERNS_AVAILABLE = True
except Exception:
    _CRED_PATTERNS = ()
    _cred_prefilter = None
    _CRED_PATTERNS_AVAILABLE = False

# ---------------------------------------------------------------------------
# Minimum size gate: outputs below this are never compressed. The gate is on
# line count, not bytes: build/test tools (valgrind, integration runners)
# emit 30-40+ short boilerplate lines that add up to only ~1.5-2 KB, which a
# byte gate would skip despite being highly compressible.
# ---------------------------------------------------------------------------
_MIN_COMPRESS_LINES = 25

# ---------------------------------------------------------------------------
# Head/tail preservation window.
# ---------------------------------------------------------------------------
_HEAD_LINES = 20
_TAIL_LINES = 20

# ---------------------------------------------------------------------------
# Stage 1: command-based eligibility.
# Maps command name -> set of subcommands that indicate build/test/run.
# A None subcommand set means ANY invocation of that command is eligible.
# ---------------------------------------------------------------------------
_BUILD_TEST_COMMANDS: dict[str, frozenset[str] | None] = {
    # Compilers — any invocation
    "gcc": None, "g++": None, "cc": None, "clang": None, "clang++": None,
    "rustc": None,
    # Build systems — any invocation
    "make": None, "cmake": None, "ninja": None,
    # Cargo (Rust)
    "cargo": frozenset({"build", "test", "check", "run", "clippy", "bench",
                         "fmt", "doc", "install"}),
    # Go
    "go": frozenset({"build", "test", "vet", "bench", "doc"}),
    # Node ecosystem
    "npm": frozenset({"test", "run", "install", "ci", "build", "lint",
                       "start", "exec"}),
    "yarn": frozenset({"test", "build", "install", "lint", "start",
                        "run", "exec"}),
    "pnpm": frozenset({"test", "build", "install", "lint", "start",
                        "run", "exec"}),
    "npx": None,  # npx runs arbitrary build/test tools
    # TypeScript / JS bundlers
    "tsc": None,
    "webpack": None, "esbuild": None, "vite": None, "next": None,
    "rollup": None,
    # JVM
    "mvn": None, "gradle": None, "gradlew": None,
    # .NET
    "dotnet": frozenset({"build", "test", "publish", "restore", "run",
                          "format", "vet"}),
    # Swift
    "swift": frozenset({"build", "test", "run", "package"}),
    # Linters / type checkers (non-read-only variants)
    "eslint": None, "ruff": None, "mypy": None,
    # Python test runners (non-read-only variants, e.g. with coverage)
    "pytest": None, "py.test": None,
    "tox": None, "nox": None,
    # Ruby
    "rspec": None, "rake": None,
    # Python project/dependency managers (pip install, uv run/sync/pip)
    "pip": frozenset({"install", "wheel", "download"}),
    "pip3": frozenset({"install", "wheel", "download"}),
    "uv": frozenset({"run", "sync", "pip"}),
    # Package managers / IaC
    "brew": frozenset({"install", "upgrade", "reinstall", "update"}),
    "terraform": frozenset({"plan", "apply", "init", "validate"}),
    "tofu": frozenset({"plan", "apply", "init", "validate"}),
    # Debuggers / instrumentation
    "valgrind": None,
    "gdb": frozenset({"-batch"}),
    "ctest": None,
    # Container builds — docker build / docker compose build produce BuildKit
    # output (the progress-prefixed error lines the error-before-noise fix
    # preserves). docker-compose is the legacy hyphenated form.
    "docker": frozenset({"build", "compose"}),
    "docker-compose": frozenset({"build", "up"}),
}

# F5: command-name keywords that make a command eligible for the shape
# fallback. The shape fallback catches unknown build/test tools by output
# shape, but must not compress side-effecting commands (deploy, publish,
# git push, etc.) whose output the model needs verbatim. A command whose
# basename contains one of these keywords is plausibly a build/test/run
# tool and may be shape-compressed; everything else is left raw.
_SHAPE_FALLBACK_KEYWORDS = frozenset({
    "build", "test", "compile", "check", "lint", "make", "run", "bench",
    "ci", "clean", "install", "pack", "bundle", "dist", "fmt", "vet",
    "clippy", "tsc", "eslint", "ruff", "mypy", "pytest", "cargo", "go",
    "npm", "yarn", "pnpm", "mvn", "gradle", "cmake", "ninja", "gcc",
    "g++", "cc", "clang", "rustc", "dotnet", "swift", "rspec", "rake",
    "tox", "nox", "webpack", "vite", "rollup", "esbuild", "next",
    "pip", "pip3", "brew", "terraform", "tofu",
})

# ---------------------------------------------------------------------------
# Stage 2: output-shape markers for the generic fallback.
# ---------------------------------------------------------------------------
_SHAPE_MARKER_PATTERNS = [
    re.compile(r"error\[E\d{4}\]"),          # Rust error codes
    re.compile(r"^error:", re.MULTILINE),    # generic error
    re.compile(r"^warning:", re.MULTILINE),  # generic warning
    re.compile(r"\bFAILED\b"),               # test failure
    re.compile(r"\bTraceback\b"),            # Python traceback
    re.compile(r"Compiling\s"),              # Rust/cargo compiling
    re.compile(r"Building\s"),               # make/build
    re.compile(r"Finished\s"),               # cargo finished
    re.compile(r"--> .*:\d+:\d+"),           # Rust/gcc file:line:col
    re.compile(r"\w+:\d+:\d+:\s*(error|warning)"),  # gcc/clang file:line:col: error
    re.compile(r"\w+:\d+:\s*(error|warning)"),       # gcc/clang file:line: error
    re.compile(r"make:\s*\*\*\*"),           # make error
    re.compile(r"npm\s+ERR!"),               # npm error
    re.compile(r"npm\s+WARN"),               # npm warning
    re.compile(r"\d+\s+passed"),             # pytest summary
    re.compile(r"\d+\s+failed"),             # pytest summary
    re.compile(r"::\s*\w+\s+PASSED"),        # pytest per-test result
    re.compile(r"::\s*\w+\s+FAILED"),        # pytest per-test result
    re.compile(r"::\s*\w+\s+SKIPPED"),       # pytest per-test result
    re.compile(r"BUILD\s+(SUCCESSFUL|FAILED|SUCCESS|FAILURE)", re.I),  # gradle/maven
    re.compile(r"Tests:\s"),                 # jest summary
    re.compile(r"Test Suites:\s"),           # jest summary
    re.compile(r"undefined reference to"),   # linker
    re.compile(r"cannot find -l"),           # linker
    re.compile(r"ld:\s*(error|warning)"),    # linker
    re.compile(r"note:"),                    # Rust/gcc note
    re.compile(r"error: could not compile"), # Rust
    re.compile(r"Collecting\s"),             # pip install
    re.compile(r"Downloading\s"),            # pip/npm download
    re.compile(r"Using cached\s"),           # pip
    re.compile(r"Successfully installed"),   # pip
    re.compile(r"added \d+ package"),        # npm
    re.compile(r"removed \d+ package"),      # npm
    re.compile(r"^=== RUN\s+", re.MULTILINE),  # go test -v
    re.compile(r"^--- (?:PASS|FAIL|SKIP):\s+", re.MULTILINE),  # go test -v
    re.compile(r"^test result:\s+", re.MULTILINE),  # cargo test
]

# Combined shape-marker regex for the classify_by_shape fallback (single
# DFA pass per line instead of 29 separate searches).
_COMBINED_SHAPE_RE = re.compile(
    "|".join(
        f"(?i:{p.pattern})" if p.flags & re.I else f"(?:{p.pattern})"
        for p in _SHAPE_MARKER_PATTERNS
    ),
)

# ---------------------------------------------------------------------------
# Error line patterns — every DISTINCT line matching one of these is preserved.
# F8: generic error/warning markers are case-insensitive so Error:, ERROR:,
# FATAL: etc. are caught. Specific identifiers (FAILED, Traceback,
# AssertionError) stay case-sensitive to avoid false positives.
# ---------------------------------------------------------------------------
_ERROR_LINE_PATTERNS = [
    re.compile(r"error\[E\d{4}\]"),          # Rust
    re.compile(r"^error:", re.MULTILINE | re.I),    # generic (case-insensitive)
    re.compile(r"^fatal error:", re.MULTILINE | re.I),
    re.compile(r"\bFAILED\b"),               # test failure (case-sensitive)
    re.compile(r"\bTraceback\b"),            # Python (case-sensitive)
    re.compile(r"AssertionError"),
    re.compile(r"AssertionFailedError"),
    re.compile(r"\w+:\d+:\d+:\s*(error|fatal error)", re.I),  # gcc/clang
    re.compile(r"\w+:\d+:\s*(error|fatal error)", re.I),       # gcc/clang short
    re.compile(r"make:\s*\*\*\*.*Error", re.I),    # make error
    re.compile(r"npm\s+ERR!"),               # npm error
    re.compile(r"undefined reference to", re.I),   # linker
    re.compile(r"cannot find -l", re.I),           # linker
    re.compile(r"ld:\s*error", re.I),              # linker
    re.compile(r"Exception in thread", re.I),
    re.compile(r"BUILD\s+FAILED", re.I),     # gradle/maven
    re.compile(r"BUILD\s+FAILURE", re.I),    # maven
    re.compile(r"error: could not compile", re.I), # Rust
    re.compile(r"error: aborting", re.I),          # Rust/gcc
    re.compile(r"note: previous declaration", re.I),  # Rust/gcc note
    re.compile(r"help: ", re.I),                   # Rust help
    re.compile(r"panicked at", re.I),              # Rust panic
    re.compile(r"thread '.*' panicked", re.I),     # Rust panic
    re.compile(r"^\s*--- FAIL:\s+", re.MULTILINE),  # go test failure
    re.compile(r"^FAIL\t\S+", re.MULTILINE),        # go test package failure
    re.compile(r"^\s+\S+_test\.go:\d+:", re.MULTILINE),  # go test assertion line
    re.compile(r"^test .+? \.\.\. FAILED\s*$", re.MULTILINE),  # cargo test failure
    re.compile(r"^\s*(?:✖|not ok \d+ -)\s+", re.MULTILINE),    # node --test failure
    re.compile(r"^test at \S+:\d+", re.MULTILINE),             # node spec failure site
]

# F4: import foreign-language and localized error markers from bash_compress
# so non-English errors (Dutch fout:, French erreur:, German Fehler:, CJK
# variants, etc.) are preserved instead of silently dropped in the truncated
# middle. _ERROR_STDERR_PATTERNS covers French/German/Italian/Russian/CJK;
# _FOREIGN_ERROR_PATTERNS covers Dutch/Swedish/Finnish/Hungarian/Turkish/etc.
# F8: _ERROR_STDERR_PATTERNS also includes \bfatal\s*: (re.I) which catches
# bare "FATAL:" that the case-sensitive ^fatal error: pattern misses.
try:
    from bash_compress import _ERROR_STDERR_PATTERNS as _STDERR_ERRORS
    from bash_compress import _FOREIGN_ERROR_PATTERNS as _FOREIGN_ERRORS
except Exception:
    _STDERR_ERRORS = []
    _FOREIGN_ERRORS = []
_ERROR_LINE_PATTERNS.extend(_STDERR_ERRORS)
_ERROR_LINE_PATTERNS.extend(_FOREIGN_ERRORS)

# Combined error regex for fast scanning. Preserves per-pattern case
# sensitivity via inline (?i:...) groups, matching the approach in
# bash_compress_hook._get_combined_error_re.
_COMBINED_ERROR_RE = re.compile(
    "|".join(
        f"(?i:{p.pattern})" if p.flags & re.I else f"(?:{p.pattern})"
        for p in _ERROR_LINE_PATTERNS
    ),
    re.MULTILINE,
)

# ---------------------------------------------------------------------------
# Summary line patterns — exit/summary lines are always preserved.
# ---------------------------------------------------------------------------
_SUMMARY_LINE_PATTERNS = [
    re.compile(r"\d+\s+passed.*", re.I),
    re.compile(r"\d+\s+failed.*", re.I),
    re.compile(r"\d+\s+skipped.*", re.I),
    re.compile(r"\d+\s+errors?.*", re.I),
    re.compile(r"\d+\s+warnings?.*", re.I),
    re.compile(r"error: could not compile", re.I),
    re.compile(r"^\s*Finished\s+", re.MULTILINE),  # cargo
    re.compile(r"Build\s+(finished|complete|successful)", re.I),
    re.compile(r"npm\s+ERR!.*", re.I),
    re.compile(r"Tests:\s+.*", re.I),
    re.compile(r"Test Suites:\s+.*", re.I),
    re.compile(r"make:\s*\*\*\*.*", re.I),
    re.compile(r"BUILD\s+(SUCCESSFUL|FAILED|SUCCESS|FAILURE)", re.I),
    re.compile(r"Found\s+\d+\s+(error|warning|problem)", re.I),
    re.compile(r"Successfully\s+(installed|built|deployed)", re.I),
    re.compile(r"added\s+\d+\s+package", re.I),
    re.compile(r"removed\s+\d+\s+package", re.I),
    re.compile(r"audited\s+\d+\s+package", re.I),
    re.compile(r"Compilation\s+(finished|succeeded|failed)", re.I),
    re.compile(r"Total\s+time:.*", re.I),
    re.compile(r"Results:.*", re.I),
    re.compile(r"Tests\s+run:.*", re.I),
    re.compile(r"FAILED\s+tests", re.I),
    re.compile(r"===\s*FAILURES\s*===", re.I),
    re.compile(r"===\s*ERRORS\s*===", re.I),
    re.compile(r"---\s*FAILED\s+---", re.I),
    re.compile(r"^ok\s+\S+\t"),                     # go test package pass
    re.compile(r"^FAIL\t\S+"),                      # go test package fail
    re.compile(r"^\?\s+\S+\t\[no test files\]"),    # go test no test files
    re.compile(r"^test result:\s+"),                # cargo test summary
    re.compile(r"^(?:#|ℹ)\s+(?:tests|pass|fail|skipped)\s+\d+"),  # node --test summary
]

_COMBINED_SUMMARY_RE = re.compile(
    "|".join(f"(?:{p.pattern})" for p in _SUMMARY_LINE_PATTERNS),
    re.IGNORECASE,
)

# ---------------------------------------------------------------------------
# Progress / spinner noise patterns — these lines are dropped.
# ---------------------------------------------------------------------------
_PROGRESS_NOISE_PATTERNS = [
    re.compile(r"^\s*Compiling\s+.*\.\.\.\s*$"),  # "Compiling foo v0.1.0..."
    re.compile(r"^\s*Building\s+.*\.\.\.\s*$"),
    re.compile(r"^\s*Generating\s+.*\.\.\.\s*$"),
    re.compile(r"^\s*Running\s+.*\.\.\.\s*$"),
    re.compile(r"^\s*Downloading\s+.*", re.I),
    re.compile(r"^\s*Collecting\s+.*", re.I),
    re.compile(r"^\s*Using cached\s+.*", re.I),
    re.compile(r"^\s*Requirement already satisfied.*", re.I),
    re.compile(r"^\s*Building wheels?\s+.*", re.I),
    re.compile(r"^\s*Created wheel\s+.*", re.I),
    re.compile(r"^\s*Stored in directory:.*", re.I),
    re.compile(r"^\s*Resolving dependencies?\s+.*", re.I),
    re.compile(r"^\s*Installing collected packages?\s+.*", re.I),
    re.compile(r"^\s*Preparing metadata?\s+.*", re.I),
    re.compile(r"^\s*Downloading.*\.whl", re.I),
    re.compile(r"^\s*\[=*>\s*\]\s*\d+%", re.I),   # progress bar
    re.compile(r"^\s*\[=\s*\]\s*\d+%", re.I),     # progress bar
    re.compile(r"^\s*\d+%\|.*\|", re.I),           # tqdm progress bar
    re.compile(r"^\s*=>\s*", re.I),                # spinner
    re.compile(r"^\s*\.+\s*$"),                     # dots spinner
    re.compile(r"^\s*collecting\s*\.\.\.\s*$", re.I),  # pytest collecting
    re.compile(r"^\s*running\s+\d+.*", re.I),       # test running
    re.compile(r"PASSED\s*$"),                       # pytest per-test PASSED
    re.compile(r"SKIPPED\s*$"),                       # pytest per-test SKIPPED
    re.compile(r"XFAIL\s*$"),                         # pytest per-test XFAIL
    re.compile(r"XPASS\s*$"),                         # pytest per-test XPASS
    # Cargo progress: "   Compiling foo v0.1.0"
    re.compile(r"^\s+Compiling\s+\S+\s+v\S+"),
    re.compile(r"^\s+Running\s+`?unittests`?"),
    re.compile(r"^\s+Running\s+`?target"),
    # npm install progress
    re.compile(r"^\s*⸨\s*⸩\s*"),  # npm spinner
    # Go test verbose pass/run/skip progress
    re.compile(r"^\s*=== (?:RUN|PAUSE|CONT)\s+"),
    re.compile(r"^\s*--- (?:PASS|SKIP):\s+"),
    # Cargo per-test pass/ignored progress
    re.compile(r"^test .+? \.\.\. (?:ok|ignored)\s*$"),
    # Node --test passing lines
    re.compile(r"^\s*(?:✔|ok \d+ -)\s+"),
]

_COMBINED_PROGRESS_RE = re.compile(
    "|".join(f"(?:{p.pattern})" for p in _PROGRESS_NOISE_PATTERNS),
    re.IGNORECASE,
)

# BuildKit numbers its steps "#12 ...". So do plenty of scripts, so this counts
# as progress only in the output of a container build.
_BUILDKIT_LINE_RE = re.compile(r"^#[\d.]+\s+")
_BUILDKIT_PROOF_RE = re.compile(
    r"^#\d+ (?:\[internal\] |building with |DONE \d+\.\d+s$|sha256:[0-9a-f]{12})", re.MULTILINE)
_CONTAINER_BUILD_RE = re.compile(r"(?:^|[\s;&|/])(?:docker|docker-compose|podman|nerdctl|buildctl|buildx)\s")

# One line per compiled file, linked target or installed package. A long run of
# these says nothing row by row. Every other distinct line is output someone may
# need, and is never left out.
_BUILD_STEP_RE = re.compile(
    r"^\s*(?:\[\s*\d+(?:/\d+|%)\]\s+)?(?:"
    r"(?:Compiling|Building|Linking|Generating|Installing|Unpacking|Fetching|Scanning|Built target)\s\S"
    r"|(?:CC|CXX|LD|AR|AS|GEN|HOSTCC|HOSTLD|INSTALL|RANLIB)\s+(?:\[M\]\s+)?[\w./-]+$"
    r"|(?:\S*/)?(?:gcc|g\+\+|cc|c\+\+|clang|clang\+\+|ld|ar|ranlib|rustc|javac|nvcc)\s+-?\S"
    r"|> Task :\S)")


def _is_container_build(command: str, output: str) -> bool:
    return bool(_CONTAINER_BUILD_RE.search(command or "") or _BUILDKIT_PROOF_RE.search(output))


# Pre-compiled regexes for near-identical warning normalization (module-level
# so they compile once, not per call).
_NORMALIZE_RE = re.compile(r"\d+:\d+(?::\d+)?")
_BARE_NUM_RE = re.compile(r"(?<!\[E)\b\d+\b")
_HEX_RE = re.compile(r"\b0x[0-9a-fA-F]+\b")


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------

def classify(command: str) -> bool:
    """Stage 1: decide if this command is a build/test/run command.

    Matches the command name (and optionally subcommand) against the
    eligibility list. Returns True if the command is a known build/test/run
    command. Never raises.
    """
    try:
        tokens = shlex.split(command)
        if not tokens:
            return False

        # Strip leading env var assignments (FOO=bar) and `env` command
        cmd_start = 0
        if tokens[cmd_start] == "env":
            cmd_start += 1
        while (cmd_start < len(tokens)
               and "=" in tokens[cmd_start]
               and not tokens[cmd_start].startswith("-")):
            cmd_start += 1
        if cmd_start >= len(tokens):
            return False

        cmd = tokens[cmd_start]
        subcmd = tokens[cmd_start + 1] if cmd_start + 1 < len(tokens) else ""

        # Handle ./gradlew, ./configure, etc.
        if "/" in cmd:
            cmd = cmd.rsplit("/", 1)[-1]

        # Python: running a module (-m <anything>) or a script (first
        # non-flag argument ending in .py) is a build/test/run invocation.
        if cmd.startswith("python"):
            if subcmd == "-m":
                return cmd_start + 2 < len(tokens)
            if (subcmd and not subcmd.startswith("-")
                    and subcmd.endswith(".py")):
                return True
            return False

        # Node built-in test runner (`node --test ...`), never arbitrary `node script.js`
        if cmd == "node":
            return next(
                (t == "--test" for t in tokens[cmd_start + 1:]
                 if t in ("--test", "--") or not t.startswith("-")),
                False,
            )

        # Direct command match
        if cmd in _BUILD_TEST_COMMANDS:
            allowed_subs = _BUILD_TEST_COMMANDS[cmd]
            if allowed_subs is None:
                return True  # any subcommand
            if subcmd in allowed_subs:
                return True
            # npm run <script> — any script is build/test/run
            if cmd == "npm" and subcmd == "run":
                return True
            if cmd in ("yarn", "pnpm") and subcmd == "run":
                return True
            # npx <anything> runs a build/test tool
            if cmd == "npx":
                return True
            return False

        return False
    except Exception:
        return False


def _command_eligible_for_shape_fallback(command: str) -> bool:
    """F5: check if the command name is plausibly a build/test/run tool.

    The shape fallback must not compress side-effecting commands (deploy,
    publish, git push, etc.) whose output the model needs verbatim. Only
    commands whose basename contains a build/test keyword are eligible.
    Never raises.
    """
    try:
        tokens = shlex.split(command)
        if not tokens:
            return False
        cmd_start = 0
        if tokens[cmd_start] == "env":
            cmd_start += 1
        while (cmd_start < len(tokens)
               and "=" in tokens[cmd_start]
               and not tokens[cmd_start].startswith("-")):
            cmd_start += 1
        if cmd_start >= len(tokens):
            return False
        cmd = tokens[cmd_start]
        if "/" in cmd:
            cmd = cmd.rsplit("/", 1)[-1]
        # Strip common extensions so ./build.sh -> "build"
        for ext in (".sh", ".py", ".bash", ".zsh"):
            if cmd.endswith(ext):
                cmd = cmd[: -len(ext)]
        # Check if the basename (or any hyphen/underscore-separated part)
        # contains a known build/test keyword.
        parts = re.split(r"[-_.\s]+", cmd.lower())
        for part in parts:
            if part in _SHAPE_FALLBACK_KEYWORDS:
                return True
        return False
    except Exception:
        return False


def classify_by_shape(output: str, command: str = "") -> bool:
    """Stage 2: generic fallback on output shape.

    Returns True when the output has >= 3 lines matching build/test markers
    and is large enough to justify compression. F5: the command must also
    be plausibly a build/test/run tool (checked via
    _command_eligible_for_shape_fallback) so side-effecting commands like
    ``./deploy.sh`` are never shape-compressed. Never raises.
    """
    try:
        if not output:
            return False
        # F5: gate on command name to avoid compressing side-effecting commands
        if command and not _command_eligible_for_shape_fallback(command):
            return False
        lines = output.splitlines()
        if len(lines) < _MIN_COMPRESS_LINES:
            return False
        match_count = 0
        for line in lines:
            if _COMBINED_SHAPE_RE.search(line):
                match_count += 1
                if match_count >= 3:
                    return True
        return match_count >= 3
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Compression helpers
# ---------------------------------------------------------------------------

def _is_error_line(line: str) -> bool:
    """True if this line is a distinct error line that must be preserved."""
    if _COMBINED_ERROR_RE.search(line):
        return True
    try:
        from visibility_rule import is_error_or_failure_line
        return is_error_or_failure_line(line, include_stack_frames=False)
    except Exception:
        return False


def _is_summary_line(line: str) -> bool:
    """True if this line is an exit/summary line that must be preserved."""
    return bool(_COMBINED_SUMMARY_RE.search(line))


def _is_progress_noise(line: str, container_build: bool = False) -> bool:
    """True if this line is progress/spinner noise that can be dropped."""
    return bool(_COMBINED_PROGRESS_RE.search(line)
                or (container_build and _BUILDKIT_LINE_RE.match(line)))


def _collapse_identical_runs(lines: list[str]) -> list[str]:
    """Collapse runs of identical consecutive lines into one + count marker.

    "Compiling foo..." x 50 -> "Compiling foo...  [x50 identical lines collapsed]"
    """
    if not lines:
        return []
    result: list[str] = []
    i = 0
    while i < len(lines):
        current = lines[i]
        run = 1
        while i + run < len(lines) and lines[i + run] == current:
            run += 1
        if run > 1:
            result.append(f"{current}  [{run} identical lines collapsed]")
        else:
            result.append(current)
        i += run
    return result


def _collapse_near_identical_warnings(lines: list[str]) -> list[str]:
    """Collapse near-identical warning blocks.

    Lines that differ only in line numbers or addresses are grouped:
      "warning: unused variable: `x` (at 10:5)"
      "warning: unused variable: `x` (at 20:8)"
    -> "warning: unused variable: `x` (at 10:5)  [+2 near-identical warnings]"

    Single O(n) walk with lazy normalization: only warning lines get
    normalized, and only as the run grows.
    """
    if len(lines) < 3:
        return list(lines)

    def _normalize(ln: str) -> str:
        s = _NORMALIZE_RE.sub("N:N", ln)
        s = _BARE_NUM_RE.sub("N", s)
        s = _HEX_RE.sub("0xADDR", s)
        return s.strip()

    result: list[str] = []
    i = 0
    while i < len(lines):
        current = lines[i]
        # Only collapse lines that look like warnings; skip normalization
        # for non-warning lines (the common case in build output).
        if "warning" not in current.lower():
            result.append(current)
            i += 1
            continue
        norm_current = _normalize(current)
        run = 1
        while (i + run < len(lines)
               and "warning" in lines[i + run].lower()
               and _normalize(lines[i + run]) == norm_current):
            run += 1
        if run > 1:
            result.append(
                f"{current}  [+{run - 1} near-identical warnings "
                f"({run - 1} lines collapsed in lines {i + 2}-{i + run})]"
            )
        else:
            result.append(current)
        i += run
    return result


_TRACEBACK_FILE_RE = re.compile(r"^\s+File ")


def _collapse_traceback_frames(lines: list[str]) -> list[str]:
    """Collapse the middle frames of each Python traceback block.

    A traceback block is the ``Traceback (most recent call last):`` header
    plus the consecutive ``  File ...`` frames (each frame includes its
    source and caret lines). The header, the first frame, the last two
    frames, and every non-frame line (the exception text) are kept; frames
    in between are replaced by a count marker. Exception lines match the
    error-line patterns and are preserved by the caller regardless.
    """
    if not lines:
        return list(lines)
    result: list[str] = []
    i = 0
    n = len(lines)
    while i < n:
        if "Traceback (most recent call last)" not in lines[i]:
            result.append(lines[i])
            i += 1
            continue
        header = lines[i]
        i += 1
        frames: list[list[str]] = []
        while i < n and _TRACEBACK_FILE_RE.match(lines[i]):
            frame = [lines[i]]
            i += 1
            while (i < n
                   and lines[i][:1] in (" ", "\t")
                   and not _TRACEBACK_FILE_RE.match(lines[i])):
                frame.append(lines[i])
                i += 1
            frames.append(frame)
        result.append(header)
        if len(frames) > 3:
            for frame in frames[:1]:
                result.extend(frame)
            for frame in frames[-2:]:
                result.extend(frame)
            result.append(
                f"  ... [{len(frames) - 3} traceback frames dropped] ...")
        else:
            for frame in frames:
                result.extend(frame)
    return result


def _find_distinct_error_lines(lines: list[str]) -> list[str]:
    """Find every DISTINCT error line (deduplicated by exact text).

    F3: no cap — every distinct error line must survive. Duplicates are
    collapsed by the caller's _collapse_identical_runs, not dropped here.
    """
    seen: set[str] = set()
    errors: list[str] = []
    for line in lines:
        if _is_error_line(line):
            if line not in seen:
                seen.add(line)
                errors.append(line)
    return errors


def _find_summary_lines(lines: list[str]) -> list[str]:
    """Find all summary/exit lines (deduplicated, order preserved)."""
    seen: set[str] = set()
    summaries: list[str] = []
    for line in lines:
        if _is_summary_line(line):
            if line not in seen:
                seen.add(line)
                summaries.append(line)
    return summaries




# ---------------------------------------------------------------------------
# Main compression entry point
# ---------------------------------------------------------------------------

def compress(command: str, output: str) -> str | None:
    """Compress build/test/run output.

    Returns the compressed string, or None to signal "pass through raw".
    Never raises (fail-open: any exception -> None).

    The caller (bash_compress_hook.py) handles:
      - ANSI stripping (done before calling this)
      - Archiving the full original behind the expand pointer
      - _enforce_baseline_invariant
      - Logging to trends.db with feature=build_output_compress
      - Appending the thrash nudge
    """
    try:
        if not output:
            return None

        # F7: fail-closed. If credential_patterns could not be imported at
        # module load time, do not compress — pass through raw so a secret
        # is never silently dropped.
        if not _CRED_PATTERNS_AVAILABLE:
            return None

        lines = output.splitlines()
        if len(lines) < _MIN_COMPRESS_LINES:
            return None

        # Structured fast-path for verbose package installers / terraform plan.
        # Runs credential preservation so a secret-bearing line is never dropped.
        try:
            from command_compress_extra import compress_build_command
            structured = compress_build_command(command, output)
            if structured is not None and len(structured) < len(output):
                if _CRED_PATTERNS:
                    s_lines = set(structured.splitlines())
                    missing_creds = [
                        ln for ln in lines
                        if _cred_prefilter(ln)
                        and any(p.search(ln) for p in _CRED_PATTERNS)
                        and ln not in s_lines
                    ]
                    if missing_creds:
                        structured = structured + "\n" + "\n".join(missing_creds)
                if len(structured) < len(output):
                    return structured
        except Exception:
            pass

        # --- single O(n) pass: credential scan + noise drop + error/summary ---
        # F1: credential scan runs FIRST, before the progress-noise drop. A
        # line matching a credential pattern is always preserved and never
        # dropped as noise. F2: the pre-filter uses the shared
        # credential_patterns._text_may_contain_credentials (covering ~30
        # prefixes) instead of a hand-maintained 13-token list.
        kept_lines: list[str] = []
        noise_dropped = 0
        noise_first = 0
        noise_last = 0
        distinct_errors: list[str] = []
        _error_seen: set[str] = set()
        summary_lines: list[str] = []
        _summary_seen: set[str] = set()
        preserved_lines: list[str] = []

        container_build = _is_container_build(command, output)
        for idx, line in enumerate(lines, 1):
            # F1: credential check FIRST — a credential-bearing line is
            # never dropped, even if it also matches progress noise.
            is_credential = False
            if _CRED_PATTERNS and _cred_prefilter(line):
                for pat in _CRED_PATTERNS:
                    if pat.search(line):
                        preserved_lines.append(line)
                        is_credential = True
                        break

            # Error line: collect BEFORE the progress-noise drop so that a
            # progress-prefixed error line (e.g. Docker BuildKit
            # "#10 0.317 ERROR: failed to solve") survives in
            # distinct_errors even when the progress filter would drop it
            # from kept_lines. It is re-injected later either way.
            if _is_error_line(line):
                if line not in _error_seen:
                    _error_seen.add(line)
                    distinct_errors.append(line)

            # Progress noise: drop immediately (cheapest check, most common).
            # But never drop a credential-bearing line (F1).
            if not is_credential and _is_progress_noise(line, container_build):
                if noise_dropped == 0:
                    noise_first = idx
                noise_last = idx
                noise_dropped += 1
                continue
            kept_lines.append(line)

            # Summary line: keep distinct
            if _COMBINED_SUMMARY_RE.search(line):
                if line not in _summary_seen:
                    _summary_seen.add(line)
                    summary_lines.append(line)

        # --- collapse repetition (each pass is O(n) over kept_lines) ---
        collapsed = _collapse_identical_runs(kept_lines)
        collapsed = _collapse_near_identical_warnings(collapsed)
        collapsed = _collapse_traceback_frames(collapsed)

        # If we didn't actually reduce the line count meaningfully, bail out
        if len(collapsed) >= len(lines) * 0.85 and noise_dropped < len(lines) * 0.10:
            # Not enough repetition to justify compression.
            # Still re-inject preserved, error, and summary lines in case a
            # collapse pass dropped them (traceback-frame collapse removes
            # middle frames, which can carry error-matching source lines).
            # Dedup: a line already in collapsed is not re-injected, and a
            # line already appended is not appended again.
            result = "\n".join(collapsed)
            collapsed_set = set(collapsed)
            appended: list[str] = []
            for line in preserved_lines + distinct_errors + summary_lines:
                if line not in collapsed_set and line not in appended:
                    appended.append(line)
            if appended:
                result = result + "\n" + "\n".join(appended)
            # Never return output larger than (or equal to) the original:
            # re-injection can add lines that make the result longer than
            # the input, which defeats the purpose of compression. Prefer
            # the original (return None) in that case.
            if result != output and len(result) < len(output):
                if "identical lines collapsed]" in result and "(lines " not in result:
                    result = f"[build output: identical lines collapsed (lines 1-{len(lines)})]\n" + result
                from emit_safety_gate import gate_or_none as _emit_gate
                return _emit_gate(output, result, feature="build_output_compress", tool_name="Bash", command=command, require_expand=False)
            return None

        # --- assemble the compressed output ---
        _omit_marker_idx: int | None = None
        if len(collapsed) <= _HEAD_LINES + _TAIL_LINES:
            parts = list(collapsed)
        else:
            head = collapsed[:_HEAD_LINES]
            tail = collapsed[-_TAIL_LINES:]
            middle = collapsed[_HEAD_LINES:-_TAIL_LINES]
            parts = list(head)
            steps = {ln.strip() for ln in middle if _BUILD_STEP_RE.match(ln)}
            if len(steps) > 50:
                _omit_marker_idx = len(parts)
                parts.append("")  # placeholder filled with exact omitted raw line count below
                parts.extend(ln for ln in middle if ln.strip() not in steps)
            else:
                parts.extend(middle)
            parts.extend(tail)

        # Re-inject distinct error lines not already in the output
        current_set = set(parts)
        for e in distinct_errors:
            if e not in current_set:
                parts.append(e)
                current_set.add(e)

        # Re-inject summary lines not already in the output
        for s in summary_lines:
            if s not in current_set:
                parts.append(s)
                current_set.add(s)

        # Re-inject credential-bearing lines not already in the output
        for p in preserved_lines:
            if p not in current_set:
                parts.append(p)
                current_set.add(p)

        if _omit_marker_idx is not None:
            visible_set = {ln.strip() for ln in parts if ln}
            hidden_nos = [
                idx for idx, raw_ln in enumerate(lines, 1)
                if raw_ln.strip() in steps and raw_ln.strip() not in visible_set
            ]
            if hidden_nos:
                parts[_omit_marker_idx] = (
                    f"... [{len(hidden_nos)} more lines (lines {hidden_nos[0]}-{hidden_nos[-1]}), "
                    "build steps left out] ..."
                )
            else:
                del parts[_omit_marker_idx]

        if noise_dropped > 0:
            parts.insert(0, f"[build output: {noise_dropped} progress lines collapsed (lines {noise_first}-{noise_last})]")

        compressed = "\n".join(parts)
        if "identical lines collapsed]" in compressed and "(lines " not in compressed:
            compressed = f"[build output: identical lines collapsed (lines 1-{len(lines)})]\n" + compressed

        # Only return if we actually shrank the output
        if len(compressed) >= len(output):
            return None

        from emit_safety_gate import gate_or_none as _emit_gate
        return _emit_gate(output, compressed, feature="build_output_compress", tool_name="Bash", command=command, require_expand=False)
    except Exception:
        return None
