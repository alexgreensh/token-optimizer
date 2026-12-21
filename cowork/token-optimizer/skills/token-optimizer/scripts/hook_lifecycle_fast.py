"""Thin compatibility adapter for SessionStart and UserPromptSubmit hooks.

All canonical lifecycle logic lives in ``hook_lifecycle.py`` and
``hook_continuity.py`` (one canonical implementation per event, zero
``measure.py`` import on the hot path). Python 3.9 compatible.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

import hook_context
import hook_continuity
import hook_lifecycle
import hook_state_markers


def _find_prior_checkpoint(to_dir: str, cwd: str, own_session_id: str) -> Optional[tuple[str, str]]:
    """Compatibility helper delegating to canonical hook_continuity project-scoped lookup."""
    ctx = hook_context.build_context()
    ctx.QUALITY_CACHE_DIR = Path(to_dir)
    ctx.CHECKPOINT_DIR = Path(to_dir) / "checkpoints"
    checkpoints = hook_continuity.list_checkpoints(ctx)
    if not checkpoints:
        return None
    own_safe = hook_context.sanitize_session_id(own_session_id) if own_session_id else ""
    for cp in checkpoints:
        cp_sid = cp["session_id"]
        if own_safe and own_safe != "unknown" and hook_context.sanitize_session_id(cp_sid) == own_safe:
            continue
        sc = hook_continuity._read_sidecar(cp["path"])
        if cwd and not hook_continuity._checkpoint_in_project(cp["path"], sc, cwd):
            continue
        return cp_sid, str(cp["path"])
    return None


def _cold_guard_armed(to_dir: str) -> bool:
    """Compatibility helper delegating to canonical hook_lifecycle._cold_guard_mode."""
    ctx = hook_context.build_context()
    ctx.QUALITY_CACHE_DIR = Path(to_dir)
    ctx.CONFIG_PATH = Path(to_dir) / "config.json"
    return hook_lifecycle._cold_guard_mode(ctx) != "off"


def handle_session_start(hooks_dir: str, runtime: str = "claude") -> int:
    payload = hook_state_markers.read_stdin_json(1_000_000)
    if not isinstance(payload, dict):
        payload = {}
    return int(hook_lifecycle.handle_session_start(payload, runtime=runtime) or 0)


def handle_user_prompt_submit(hooks_dir: str, runtime: str = "claude") -> int:
    if os.environ.get("TOKEN_OPTIMIZER_HOOKS_USERPROMPTSUBMIT", "").strip() == "0":
        return 0
    payload = hook_state_markers.read_stdin_json(1_000_000)
    if not isinstance(payload, dict):
        payload = {}
    return int(hook_lifecycle.handle_user_prompt_submit(payload, runtime=runtime) or 0)
