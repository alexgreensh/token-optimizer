"""Lean, stdlib-only hook decision dependencies (Speed Step 4).

Extracted so critical hook decisions never have to import the 7,900-line
``measure.py`` facade or wait for report/CLI/dashboard bytecode compilation:

  - File-identity + nanosecond mtime + size JSON settings cache (with project
    override merging and immediate invalidation on replace/edit)
  - Minimal host envelope formatting
  - Minimal runtime and deadline helpers
  - Minimal consent check

Python 3.9+, standard library only, zero ``measure`` imports.
"""
from __future__ import annotations

import copy
import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Optional

_CACHE_LOCK = threading.Lock()
_JSON_CACHE: dict[str, tuple[tuple[int, int, int, int], dict[str, Any]]] = {}


def clear_cache() -> None:
    """Clear the per-process file-identity JSON cache."""
    with _CACHE_LOCK:
        _JSON_CACHE.clear()


def _file_identity_key(path: Path) -> Optional[tuple[int, int, int, int]]:
    try:
        st = os.stat(path)
        return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def read_json_cached(path: Path) -> dict[str, Any]:
    """Read a JSON object once per (dev, ino, mtime_ns, size). Fail-open -> {}."""
    key_path = str(path)
    ident = _file_identity_key(path)
    if ident is None:
        with _CACHE_LOCK:
            _JSON_CACHE.pop(key_path, None)
        return {}
    with _CACHE_LOCK:
        cached = _JSON_CACHE.get(key_path)
        if cached is not None and cached[0] == ident:
            return copy.deepcopy(cached[1])
    try:
        if path.is_symlink() or not path.is_file():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        obj = data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        with _CACHE_LOCK:
            _JSON_CACHE.pop(key_path, None)
        return {}
    with _CACHE_LOCK:
        _JSON_CACHE[key_path] = (ident, obj)
    return copy.deepcopy(obj)


def _project_config_candidates(project_dir: Path) -> tuple[Path, ...]:
    return (
        project_dir / ".claude" / "token-optimizer.json",
        project_dir / ".token-optimizer.json",
    )


def read_settings_with_project_override(
    user_config_path: Path,
    project_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """Load user config merged with optional project-level overrides.

    Both user and project files are cached by (st_dev, st_ino, st_mtime_ns,
    st_size), so editing or atomically replacing either file invalidates
    immediately on the next read while unchanged reads hit the cache.
    """
    merged = read_json_cached(user_config_path)
    if project_dir is None:
        return merged
    for candidate in _project_config_candidates(project_dir):
        override = read_json_cached(candidate)
        if override:
            merged.update(override)
            break
    return merged


def detect_runtime_fast() -> str:
    """Fast runtime lookup using explicit env first, falling back to runtime_env."""
    explicit = os.environ.get("TOKEN_OPTIMIZER_RUNTIME", "").strip().lower()
    if explicit in ("claude", "codex", "cursor", "antigravity", "copilot", "hermes", "opencode"):
        return explicit
    try:
        import runtime_env
        return runtime_env.detect_runtime()
    except Exception:
        return "claude"


def check_consent_fast(config_path: Path) -> bool:
    """Minimal consent check honoring explicit opt-out and fail-open defaults."""
    if not config_path.exists() or config_path.is_symlink():
        return True
    cfg = read_json_cached(config_path)
    if not cfg:
        return True
    if cfg.get("enterprise_consent_shown"):
        return True
    if cfg.get("v5_welcome_shown") and "enterprise_consent_shown" not in cfg:
        return True
    if "enterprise_consent_shown" not in cfg and "v5_welcome_shown" not in cfg:
        return True
    return False


def format_hook_envelope(
    event_name: str,
    *,
    additional_context: str = "",
    system_message: str = "",
) -> str:
    """Build a compact host-valid JSON hook envelope (or '' if empty)."""
    payload: dict[str, Any] = {}
    if system_message:
        payload["systemMessage"] = system_message
    if additional_context:
        payload["hookSpecificOutput"] = {
            "hookEventName": event_name,
            "additionalContext": additional_context,
        }
    return json.dumps(payload) if payload else ""


def deadline_remaining(default_seconds: float = 8.0) -> float:
    """Remaining seconds on the active HookDeadline, or default_seconds."""
    try:
        from hook_runtime import current_deadline
        dl = current_deadline()
        if dl is not None:
            return max(0.0, float(dl.remaining()))
    except Exception:
        pass
    return max(0.0, float(default_seconds))


def started_wall_elapsed() -> float:
    """Seconds elapsed since hooks/run.py started, or 0.0 if unset."""
    raw = os.environ.get("TOKEN_OPTIMIZER_HOOK_STARTED_WALL", "").strip()
    if not raw:
        return 0.0
    try:
        return max(0.0, time.time() - float(raw))
    except ValueError:
        return 0.0
