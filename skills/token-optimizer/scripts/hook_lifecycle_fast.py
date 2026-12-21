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
    home = os.environ.get("HOME") or os.path.expanduser("~")
    if runtime == "codex":
        raw = os.environ.get("CODEX_HOME", "").strip()
        return raw if (raw and os.path.isabs(raw)) else os.path.join(home, ".codex")
    raw = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    return raw if (raw and os.path.isabs(raw)) else os.path.join(home, ".claude")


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


def _find_prior_checkpoint(to_dir: str, cwd: str, own_session_id: str) -> tuple[str, str] | None:
    """Bounded restore index lookup: scans at most newest 16 checkpoints by mtime.

    Returns ``(prior_sid, checkpoint_path)`` for the newest matching cross-session
    checkpoint in this workspace, or None.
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
        cp_cwd = str(side.get("project_cwd") or side.get("cwd") or "")
        if target_cwd and cp_cwd and _norm_cwd(cp_cwd) != target_cwd:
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
    hook_io.read_stdin_hook_input = lambda *_a, **_k: dict(payload)
    mod = __import__(runner_name)
    mod._read_hook_input = lambda: dict(payload)
    return int(mod.main() or 0)


def _quality_needs_refresh(to_dir: str, snap_dir: str, sid: str, tpath: str) -> bool:
    if not sid or not tpath or not os.path.isfile(tpath):
        return False
    qfile = os.path.join(snap_dir or to_dir, f"quality-cache-{hook_state_markers._safe_sid(sid)}.json")
    try:
        st = os.stat(qfile)
        if time.time() - st.st_mtime < 120.0:
            return False
    except OSError:
        return True
    return True


def handle_session_start(hooks_dir: str, runtime: str = "claude") -> int:
    payload = hook_state_markers.read_stdin_json(1_000_000)
    if not isinstance(payload, dict):
        payload = {}

    to_dir = _to_dir(runtime)
    if not _consent_granted(to_dir):
        return _delegate_runner("sessionstart_runner", payload, hooks_dir)

    source = str(payload.get("source") or "").strip().lower()
    # Compact start restores full neutralized checkpoint body to model: delegate to full runner.
    if source == "compact":
        return _delegate_runner("sessionstart_runner", payload, hooks_dir)

    sid = str(payload.get("session_id") or os.environ.get("CLAUDE_SESSION_ID") or "").strip()
    cwd = str(payload.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd())
    tpath = str(payload.get("transcript_path") or "").strip()
    snap_dir = os.environ.get("TOKEN_OPTIMIZER_SNAPSHOT_DIR", "").strip() or to_dir

    # Latch once-markers (matching SessionStart --once-mark semantics).
    if sid:
        _write_once_marker(to_dir, "ensure-health", sid)
        _write_once_marker(to_dir, "quality-cache-force", sid)

    # Clear context state on /clear in O(1) without SQLite.
    if source == "clear" and sid:
        try:
            import hook_fast_reset
            hook_fast_reset.clear_session_fast(sid, snapshot_dir=Path(snap_dir), reason="clear", quiet=True)
        except Exception:
            pass

    # Refresh quality cache incrementally if missing or stale.
    if _quality_needs_refresh(to_dir, snap_dir, sid, tpath):
        try:
            import hook_quality_fast
            hook_quality_fast.update_quality_cache(sid, tpath, force=True, quiet=True, runtime=runtime)
        except Exception:
            pass

    messages: list[str] = []
    # Cross-session checkpoint restore pointer (once per new session).
    if not sid or _write_once_marker(to_dir, "compact-restore-new-session", sid):
        found = _find_prior_checkpoint(to_dir, cwd, sid)
        if found is not None:
            messages.append(_format_cross_session_pointer(found[0], found[1]))

    if messages:
        print(json.dumps({"systemMessage": "\n\n".join(messages)}))
    return 0


def _cold_guard_armed(to_dir: str) -> bool:
    if os.environ.get("TOKEN_OPTIMIZER_COLD_GUARD", "").strip().lower() in ("1", "true", "on", "block"):
        return True
    if os.path.isfile(os.path.join(to_dir, "cold-guard.json")):
        return True
    cfg = _read_json_file(os.path.join(to_dir, "config.json"))
    return bool(cfg.get("cold_guard_enabled") or cfg.get("cold_guard_mode"))


def handle_user_prompt_submit(hooks_dir: str, runtime: str = "claude") -> int:
    if os.environ.get("TOKEN_OPTIMIZER_HOOKS_USERPROMPTSUBMIT", "").strip() == "0":
        return 0
    payload = hook_state_markers.read_stdin_json(1_000_000)
    if not isinstance(payload, dict):
        payload = {}

    to_dir = _to_dir(runtime)
    if not _consent_granted(to_dir):
        return _delegate_runner("userpromptsubmit_runner", payload, hooks_dir)

    # Preserve exact cold-guard block envelope when armed.
    if _cold_guard_armed(to_dir):
        return _delegate_runner("userpromptsubmit_runner", payload, hooks_dir)

    sid = str(payload.get("session_id") or os.environ.get("CLAUDE_SESSION_ID") or "").strip()
    cwd = str(payload.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd())
    tpath = str(payload.get("transcript_path") or "").strip()
    snap_dir = os.environ.get("TOKEN_OPTIMIZER_SNAPSHOT_DIR", "").strip() or to_dir

    messages: list[str] = []

    # Incremental quality check + warning when stale or missing.
    if _quality_needs_refresh(to_dir, snap_dir, sid, tpath):
        try:
            import hook_quality_fast
            res = hook_quality_fast.update_quality_cache(
                sid, tpath, force=False, warn=False, quiet=True, runtime=runtime
            )
            score = int(res.get("score", 100))
            if score < 70:
                messages.append(
                    f"Context quality: {score}/100 ({res.get('grade', 'D')}) — "
                    "consider /compact or starting a fresh session."
                )
        except Exception:
            pass

    # Harness-only bootstrap on Codex (mirrors _harness_only_context() in userpromptsubmit_runner).
    if runtime == "codex":
        if sid:
            _write_once_marker(to_dir, "ensure-health", sid)
            _write_once_marker(to_dir, "quality-cache-force", sid)
            if _write_once_marker(to_dir, "compact-restore-new-session", sid):
                found = _find_prior_checkpoint(to_dir, cwd, sid)
                if found is not None:
                    messages.append(_format_cross_session_pointer(found[0], found[1]))

    if messages:
        print(json.dumps({"systemMessage": "\n\n".join(messages)}))
    return 0
