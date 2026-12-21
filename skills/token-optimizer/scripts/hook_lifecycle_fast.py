"""Lean SessionStart and UserPromptSubmit decision handlers (Speed Step 9).

Handles the common consented SessionStart and UserPromptSubmit paths for both
Claude Code and Codex WITHOUT importing ``measure.py`` or triggering the
measurement-engine cold compiler. Preserves consent bootstrapping, cold-guard
blocking, compact restore, bounded cross-session restore pointers, once-only
markers, and incremental quality warnings.

Delegates to the full consolidated runners for unconsented bootstrap,
active cold-guard blocks, compact-source body restores, or any unusual state.
Python 3.9 compatible.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path

import hook_state_markers

_CP_NAME_RE = re.compile(r"^(?P<sid>.+)-\d{8}-\d{6}(?:-u[0-9a-f]+)?(?:-(?P<trigger>[^.]+))?\.md$")
_MAX_SCAN_CHECKPOINTS = 16
_MAX_CP_AGE_S = 7 * 86400.0


def _runtime_home(runtime: str) -> str:
    return str(hook_state_markers.fast_runtime_home(runtime))


def _to_dir(runtime: str) -> str:
    return os.path.join(_runtime_home(runtime), "token-optimizer")


def _read_json_file(path: str) -> dict:
    try:
        st = os.stat(path)
        if st.st_size <= 0 or st.st_size > 262_144:
            return {}
        with open(path, "rb") as fh:
            data = json.loads(fh.read().decode("utf-8", errors="replace"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _consent_granted(to_dir: str) -> bool:
    cfg = _read_json_file(os.path.join(to_dir, "config.json"))
    if not cfg or cfg.get("opted_out") is True:
        return False
    if cfg.get("v5_welcome_shown") is False or cfg.get("enterprise_consent_shown") is False:
        return False
    return bool(cfg.get("v5_welcome_shown") is True or cfg.get("enterprise_consent_shown") is True)


def _write_once_marker(to_dir: str, name: str, session_id: str) -> bool:
    """Create once-<name>-<sid>.json if absent. Returns True if newly created."""
    sid = hook_state_markers._safe_sid(session_id)
    if not sid:
        return False
    path = os.path.join(to_dir, f"once-{name}-{sid}.json")
    if os.path.isfile(path):
        return False
    try:
        os.makedirs(to_dir, exist_ok=True, mode=0o700)
        tmp = f"{path}.{os.getpid()}.{os.urandom(4).hex()}.tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"ts": time.time(), "session_id": sid}))
            os.replace(tmp, path)
            return True
        except OSError:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    except OSError:
        pass
    return False


def _once_marker_exists(to_dir: str, name: str, session_id: str) -> bool:
    sid = hook_state_markers._safe_sid(session_id)
    if not sid:
        return False
    return os.path.isfile(os.path.join(to_dir, f"once-{name}-{sid}.json"))


def _norm_cwd(path: str) -> str:
    if not path:
        return ""
    try:
        return os.path.normcase(os.path.realpath(path))
    except OSError:
        return os.path.normcase(os.path.abspath(path))


def _project_cwd_from_markdown(md_path: str) -> str:
    """Extract '- Project: <cwd>' from checkpoint markdown when sidecar is absent."""
    try:
        with open(md_path, "rb") as fh:
            head = fh.read(4096).decode("utf-8", errors="replace")
        for line in head.splitlines():
            stripped = line.strip()
            if stripped.startswith("- Project:"):
                return stripped[len("- Project:"):].strip()
    except OSError:
        pass
    return ""


def _find_prior_checkpoint(to_dir: str, cwd: str, own_session_id: str) -> tuple[str, str] | None:
    """Bounded restore index lookup: scans at most newest 16 checkpoints by mtime.

    Fail-closed on project scoping: when ``cwd`` is given, a checkpoint MUST
    prove it belongs to the same project (via sidecar ``project_cwd``/``cwd``
    or markdown ``- Project:`` line). Checkpoints without a matching project
    are rejected to prevent cross-project selection.
    """
    cp_dir = os.path.join(to_dir, "checkpoints")
    if not os.path.isdir(cp_dir):
        return None
    now = time.time()
    candidates: list[tuple[float, str, str]] = []
    try:
        with os.scandir(cp_dir) as it:
            for entry in it:
                name = entry.name
                if not name.endswith(".md") or entry.is_symlink():
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if now - st.st_mtime > _MAX_CP_AGE_S or st.st_size <= 0 or st.st_size > 65_536:
                    continue
                candidates.append((st.st_mtime, name, entry.path))
    except OSError:
        return None

    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    target_cwd = _norm_cwd(cwd)
    own_safe = hook_state_markers._safe_sid(own_session_id)

    for _mtime, name, md_path in candidates[:_MAX_SCAN_CHECKPOINTS]:
        m = _CP_NAME_RE.match(name)
        if not m:
            continue
        cp_sid = m.group("sid")
        if own_safe and cp_sid == own_safe:
            continue
        sidecar_path = md_path[:-3] + ".json"
        side = _read_json_file(sidecar_path)
        cp_cwd = str(side.get("project_cwd") or side.get("cwd") or "").strip()
        if not cp_cwd:
            cp_cwd = _project_cwd_from_markdown(md_path)
        if target_cwd:
            if not cp_cwd or _norm_cwd(cp_cwd) != target_cwd:
                continue
        return cp_sid, md_path
    return None


def _format_cross_session_pointer(cp_sid: str, md_path: str) -> str:
    return (
        f"[Token Optimizer] Cross-session checkpoint ({cp_sid[:8]}): {md_path}. "
        f"Not your session's work. Load only when resuming it."
    )


def _delegate_runner(runner_name: str, payload: dict, hooks_dir: str) -> int:
    if hooks_dir not in sys.path:
        sys.path.insert(0, hooks_dir)
    import hook_io
    prev_hook_io = hook_io.read_stdin_hook_input
    hook_io.read_stdin_hook_input = lambda *_a, **_k: dict(payload)
    try:
        # Use lean HOOK_IMPORT facade when measure is not loaded yet.
        if "measure" not in sys.modules:
            try:
                import _measure
                _measure.HOOK_IMPORT = True
            except ImportError:
                pass
        mod = __import__(runner_name)
        prev_reader = getattr(mod, "_read_hook_input", None)
        mod._read_hook_input = lambda: dict(payload)
        try:
            return int(mod.main() or 0)
        finally:
            if prev_reader is not None:
                mod._read_hook_input = prev_reader
    finally:
        hook_io.read_stdin_hook_input = prev_hook_io


def _cold_guard_armed(to_dir: str) -> bool:
    """Match canonical _measure.cold_guard._mode(): default is 'warn'; only 'off' disarms."""
    raw = os.environ.get("TOKEN_OPTIMIZER_COLD_GUARD", "").strip().lower()
    if raw:
        return raw != "off"
    cfg = _read_json_file(os.path.join(to_dir, "config.json"))
    mode = str(cfg.get("cold_guard_mode") or "warn").strip().lower()
    if mode == "off" and not cfg.get("cold_guard_enabled"):
        return False
    return True


def handle_session_start(hooks_dir: str, runtime: str = "claude") -> int:
    """Delegate SessionStart to canonical sessionstart_runner for exact parity.

    Preserves ensure-health execution, setup-budget monitoring, canonical
    quality-cache scoring, /clear full context + MCP reset, compact-restore,
    codemap hints, routing-default, keepwarm notice, and exact JSON envelope.
    """
    payload = hook_state_markers.read_stdin_json(1_000_000)
    if not isinstance(payload, dict):
        payload = {}
    return _delegate_runner("sessionstart_runner", payload, hooks_dir)


def handle_user_prompt_submit(hooks_dir: str, runtime: str = "claude") -> int:
    """Delegate UserPromptSubmit to canonical userpromptsubmit_runner for exact parity.

    Preserves cold-guard (warn/ask), canonical quality-cache warning, prompt
    continuity hints, verbosity steering, and Codex/harness bootstrap.
    """
    if os.environ.get("TOKEN_OPTIMIZER_HOOKS_USERPROMPTSUBMIT", "").strip() == "0":
        return 0
    payload = hook_state_markers.read_stdin_json(1_000_000)
    if not isinstance(payload, dict):
        payload = {}
    return _delegate_runner("userpromptsubmit_runner", payload, hooks_dir)
