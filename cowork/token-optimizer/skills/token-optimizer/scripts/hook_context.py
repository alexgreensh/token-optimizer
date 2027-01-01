"""Canonical confined hook context, stdout envelope, consent, and atomic markers.

Single source of truth for runtime/storage confinement, config reads, consent
checks, once-per-session markers, durable atomic file writes, and host-valid
JSON stdout envelope collapsing. Stdlib-only, Python 3.9 compatible, never
imports ``measure.py``.
"""
from __future__ import annotations

import json
import math
import os
import time
from pathlib import Path

import hook_state_markers

_SAFE_SID_RE = None
_ALLOWED_EVENTS = frozenset({
    "PreToolUse", "PostToolUse", "PostToolUseFailure", "UserPromptSubmit",
    "SessionStart", "SessionEnd", "Stop", "StopFailure", "PreCompact",
    "PostCompact", "SubagentStart", "SubagentStop", "CwdChanged",
})


def _safe_sid_sub(value: str) -> str:
    global _SAFE_SID_RE
    if _SAFE_SID_RE is None:
        import re
        _SAFE_SID_RE = re.compile(r"[^a-zA-Z0-9_-]")
    return _SAFE_SID_RE.sub("", value)


def sanitize_session_id(session_id: Optional[str]) -> str:
    """Match canonical measure.sanitize_session_id (6-char floor, else 'unknown')."""
    if not session_id:
        return "unknown"
    cleaned = _safe_sid_sub(str(session_id))[:128]
    return cleaned if len(cleaned) >= 6 else "unknown"


def fsync_dir(directory: Path) -> None:
    if os.name != "posix":
        return
    try:
        fd = os.open(str(directory), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def replace_file(tmp: Path, path: Path) -> None:
    """os.replace, tried again for a moment: on Windows it fails while another
    program, such as a virus scanner, has the file open."""
    for wait in (0.01, 0.03, None):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if wait is None or os.name != "nt":
                raise
            time.sleep(wait)


def atomic_write_bytes(path: Path, data: bytes, *, durable: bool = True, mode: int = 0o600) -> bool:
    """Crash-consistent atomic write: private exclusive temp -> write -> flush -> fsync -> rename -> fsync dir."""
    parent = path.parent
    try:
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = parent / f".{path.name}.{os.getpid()}.{os.urandom(6).hex()}.tmp"
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                if durable:
                    os.fsync(fh.fileno())
            replace_file(tmp, path)
            if durable:
                fsync_dir(parent)
            return True
        except BaseException:
            try:
                tmp.unlink()
            except OSError:
                pass
            return False
    except OSError:
        return False


def atomic_write_json(path: Path, payload: Any, *, durable: bool = True, indent: Optional[int] = None) -> bool:
    if indent is None:
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    else:
        raw = json.dumps(payload, ensure_ascii=False, indent=indent).encode("utf-8")
    return atomic_write_bytes(path, raw, durable=durable)


def read_json_dict(path: Path, max_bytes: int = 1_048_576) -> dict[str, Any]:
    try:
        if path.is_symlink():
            return {}
        st = path.stat()
        if st.st_size <= 0 or st.st_size > max_bytes:
            return {}
        data = json.loads(path.read_bytes().decode("utf-8", errors="replace"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def is_cowork() -> bool:
    env = os.environ
    if str(env.get("CLAUDE_CODE_ENTRYPOINT", "")).strip().lower() == "cowork":
        return True
    for k in ("CLAUDE_PLUGIN_ROOT", "CLAUDE_PLUGIN_DATA"):
        if "/cowork/" in env.get(k, "").replace("\\", "/").lower():
            return True
    return False


def remote_lean_profile() -> bool:
    env = os.environ
    if str(env.get("TOKEN_OPTIMIZER_REMOTE_LEAN", "")).strip().lower() in ("1", "true", "yes", "on"):
        return True
    if str(env.get("CLAUDE_CODE_REMOTE", "")).strip().lower() in ("1", "true", "yes", "on"):
        return True
    if env.get("CLAUDE_CODE_CONTAINER_ID", "").strip():
        return True
    return False


def harness_only_context(runtime: str) -> bool:
    """Match hooks/userpromptsubmit_runner.py:_harness_only_context()."""
    env = os.environ
    if env.get("CLAUDE_CODE_CONTAINER_ID", "").strip():
        return True
    if env.get("CLAUDE_CODE_REMOTE", "").strip().lower() in {"1", "true", "yes", "on"}:
        return True
    for name in ("CLAUDE_PLUGIN_ROOT", "CLAUDE_PLUGIN_DATA"):
        if "/plugins/synced/" in env.get(name, "").replace("\\", "/"):
            return True
    return runtime == "codex"


class HookContext:
    """Lightweight facade exposing canonical paths and helpers without importing measure."""

    def __init__(self, runtime: Optional[str] = None):
        rt = (runtime or os.environ.get("TOKEN_OPTIMIZER_RUNTIME") or "claude").strip().lower()
        if rt not in ("claude", "codex", "cursor", "antigravity", "hermes", "copilot", "grok"):
            rt = "claude"
        self.runtime = rt
        self.RUNTIME_DIR = hook_state_markers.fast_runtime_home(rt)
        self.CLAUDE_DIR = hook_state_markers.fast_runtime_home("claude")
        self.SNAPSHOT_DIR = hook_state_markers.fast_snapshot_dir(rt)
        self.QUALITY_CACHE_DIR = self.RUNTIME_DIR / "token-optimizer"
        self.QUALITY_CACHE_PATH = self.QUALITY_CACHE_DIR / "quality-cache.json"
        self.CHECKPOINT_DIR = self.QUALITY_CACHE_DIR / "checkpoints"
        self.CONFIG_PATH = self.QUALITY_CACHE_DIR / "config.json"
        self.SETTINGS_PATH = self.RUNTIME_DIR / "settings.json"
        self.TRENDS_DB = self.SNAPSHOT_DIR / "trends.db"
        self._config_cache: Optional[dict[str, Any]] = None
        # Stdlib references for compatibility with _measure helpers accepting a facade.
        self.os = os
        self.Path = Path
        self.json = json
        self.time = time
        self.math = math

    def detect_runtime(self) -> str:
        return self.runtime

    def is_cowork(self) -> bool:
        return is_cowork()

    def _remote_lean_profile(self) -> bool:
        return remote_lean_profile()

    def sanitize_session_id(self, sid: Optional[str]) -> str:
        return sanitize_session_id(sid)

    def read_config(self) -> dict[str, Any]:
        if self._config_cache is None:
            self._config_cache = read_json_dict(self.CONFIG_PATH)
        return self._config_cache

    def _read_config_flag(self, key: str, default: Any = None) -> Any:
        cfg = self.read_config()
        return cfg.get(key, default)

    def _write_config_flag(self, key: str, value: Any) -> bool:
        cfg = dict(self.read_config())
        cfg[key] = value
        ok = atomic_write_json(self.CONFIG_PATH, cfg, durable=True, indent=2)
        if ok:
            self._config_cache = cfg
        return ok

    def consent_granted(self) -> bool:
        cfg = self.read_config()
        if not cfg:
            return False
        if cfg.get("opted_out") is True:
            return False
        if cfg.get("v5_welcome_shown") is False or cfg.get("enterprise_consent_shown") is False:
            return False
        return bool(cfg.get("v5_welcome_shown") is True or cfg.get("enterprise_consent_shown") is True)

    def holdout_paused(self) -> bool:
        for candidate in (
            self.SNAPSHOT_DIR / "holdout.paused",
            self.QUALITY_CACHE_DIR / "holdout.paused",
            self.RUNTIME_DIR / "_backups" / "token-optimizer" / "holdout.paused",
        ):
            if candidate.exists():
                return True
        return False


def build_context(runtime: Optional[str] = None) -> HookContext:
    return HookContext(runtime=runtime)


# ---------------------------------------------------------------------------
# Once-per-session markers (exact canonical naming and semantics)
# ---------------------------------------------------------------------------

def once_marker_path(ctx: HookContext, tag: str, session_id: Optional[str]) -> Optional[Path]:
    if not session_id:
        return None
    safe_sid = sanitize_session_id(str(session_id))
    if safe_sid == "unknown":
        return None
    safe_tag = _safe_sid_sub(str(tag)) or "run"
    return ctx.QUALITY_CACHE_DIR / f"once-{safe_tag}-{safe_sid}.json"


def mark_ran_this_session(ctx: HookContext, tag: str, session_id: Optional[str]) -> None:
    p = once_marker_path(ctx, tag, session_id)
    if p is None:
        return
    atomic_write_json(p, {"ts": int(time.time() * 1000)}, durable=False)


def ran_once_this_session(ctx: HookContext, tag: str, session_id: Optional[str]) -> bool:
    p = once_marker_path(ctx, tag, session_id)
    if p is None:
        return False
    try:
        p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(str(p), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return True
    except OSError:
        return False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": int(time.time() * 1000)}))
    except OSError:
        pass
    return False


def clear_resume_dedup_markers(ctx: HookContext, session_id: Optional[str]) -> None:
    safe_sid = sanitize_session_id(session_id)
    if safe_sid == "unknown":
        return
    for name in (
        f"resume-dedup-{safe_sid}.json",
        f"continuity-hints-{safe_sid}.json",
        f"resumable-{safe_sid}.json",
    ):
        try:
            (ctx.QUALITY_CACHE_DIR / name).unlink()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Canonical host-valid JSON stdout envelope
# ---------------------------------------------------------------------------

def _safe_event(event: Optional[str]) -> str:
    ev = str(event or "").strip()
    return ev if ev in _ALLOWED_EVENTS else "SessionStart"


def _sanitize_hook_output_payload(obj: dict[str, Any], event: Optional[str]) -> Optional[dict[str, Any]]:
    payload: dict[str, Any] = {}
    for key in ("continue", "stopReason", "suppressOutput", "decision", "reason"):
        if key not in obj:
            continue
        val = obj[key]
        if key in ("continue", "suppressOutput") and type(val) is bool:
            payload[key] = val
        elif key in ("stopReason", "decision", "reason") and isinstance(val, str):
            payload[key] = val
    msg = obj.get("systemMessage")
    if isinstance(msg, str) and msg.strip():
        payload["systemMessage"] = msg.strip()
    hso = obj.get("hookSpecificOutput")
    if isinstance(hso, dict):
        clean_hso = dict(hso)
        clean_hso["hookEventName"] = _safe_event(clean_hso.get("hookEventName") or event)
        payload["hookSpecificOutput"] = clean_hso
    if not payload:
        return None
    if "decision" not in payload:
        payload.setdefault("continue", True)
    return payload


def collapse_hook_stdout(text: str, event: Optional[str] = None) -> Optional[dict[str, Any]]:
    """Collapse arbitrary hook stdout into ONE host-valid JSON payload dict, or None."""
    if isinstance(text, (bytes, bytearray)):
        text = bytes(text).decode("utf-8", errors="replace")
    text = (text or "").strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
    except (ValueError, TypeError):
        parsed = None
    if isinstance(parsed, dict):
        return _sanitize_hook_output_payload(parsed, event)

    plain_lines: list[str] = []
    system_messages: list[str] = []
    contexts: list[str] = []
    carried: dict[str, Any] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        obj = None
        if stripped[0] in "{[":
            try:
                cand = json.loads(stripped)
            except (ValueError, TypeError):
                cand = None
            if isinstance(cand, dict):
                obj = cand
        if obj is None:
            plain_lines.append(line)
            continue
        plain_text = "\n".join(plain_lines).strip()
        if plain_text:
            contexts.append(plain_text)
            plain_lines = []
        msg = obj.get("systemMessage")
        if isinstance(msg, str) and msg.strip():
            system_messages.append(msg.strip())
        hso = obj.get("hookSpecificOutput")
        if isinstance(hso, dict):
            ctx_val = hso.get("additionalContext")
            if isinstance(ctx_val, str) and ctx_val.strip():
                contexts.append(ctx_val.strip())
        for key in ("continue", "stopReason", "suppressOutput"):
            if key not in obj or key in carried:
                continue
            val = obj[key]
            if key in ("continue", "suppressOutput") and type(val) is bool:
                carried[key] = val
            elif key == "stopReason" and isinstance(val, str):
                carried[key] = val

    plain_text = "\n".join(plain_lines).strip()
    if plain_text:
        contexts.append(plain_text)

    payload = dict(carried)
    if system_messages:
        payload["systemMessage"] = "\n\n".join(system_messages)
    if contexts:
        payload["hookSpecificOutput"] = {
            "hookEventName": _safe_event(event),
            "additionalContext": "\n\n".join(contexts),
        }
    if not payload:
        return None
    payload.setdefault("continue", True)
    return payload


def emit_hook_stdout_envelope(text: str, event: Optional[str] = None) -> None:
    payload = collapse_hook_stdout(text, event)
    if payload is None:
        return
    try:
        print(json.dumps(payload))
    except (TypeError, ValueError, OSError):
        pass
