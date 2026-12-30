"""Token Optimizer - .contextignore patterns for the Read hook.

Split out of read_cache.py, which is a legacy file over the 1,000-line budget and may only shrink
(scripts/check_file_size.py). Each of the two files has its own allowance, so a long project list
cannot push out the person's global rules.
"""
from __future__ import annotations

from fnmatch import fnmatch
from pathlib import Path

from runtime_env import runtime_home

MAX_CONTEXTIGNORE_PATTERNS = 200

_contextignore_cache: dict[str, list[str]] = {}


def _load_contextignore_patterns() -> list[str]:
    """Load .contextignore patterns from project root and global config."""

    cache_key = "patterns"
    if cache_key in _contextignore_cache:
        return _contextignore_cache[cache_key]

    patterns: list[str] = []
    for source in (Path(".contextignore"), runtime_home() / ".contextignore"):
        try:
            lines = [line.strip() for line in source.read_text(encoding="utf-8").splitlines()]
        except (OSError, UnicodeError):
            continue
        patterns += [line for line in lines if line and not line.startswith("#")][:MAX_CONTEXTIGNORE_PATTERNS]
    _contextignore_cache[cache_key] = patterns
    return patterns


def _is_contextignored(file_path: str) -> bool:
    """Check if file matches any .contextignore pattern."""

    patterns = _load_contextignore_patterns()
    if not patterns:
        return False
    for pattern in patterns:
        if fnmatch(file_path, pattern) or fnmatch(Path(file_path).name, pattern):
            return True
    return False
