#!/usr/bin/env python3
"""Automatic skill-listing policy state machine & hot-path SessionStart reader.

Delivers TO-owned `"name-only"` entries through `~/.claude/settings.json`
`skillOverrides` (via `skill_listing_apply.py` + `skill_listing_settings.py`).

Explicit state machine for `policy.json` (single authoritative state file):
  ABSENT      -> ABSENT | IDLE | APPLYING | OPTED_OUT | REVERTED | QUARANTINED
  IDLE        -> IDLE | APPLYING | OPTED_OUT | REVERTED | QUARANTINED
  APPLYING    -> APPLIED | IDLE | REVERTING | REVERTED | OPTED_OUT | QUARANTINED
  APPLIED     -> APPLYING | IDLE | REVERTING | QUARANTINED
  REVERTING   -> REVERTED | OPTED_OUT | QUARANTINED | IDLE | APPLIED
  REVERTED    -> REVERTED | APPLYING | IDLE | OPTED_OUT
  OPTED_OUT   -> OPTED_OUT | APPLYING | IDLE | REVERTED | ABSENT
  QUARANTINED -> QUARANTINED | APPLYING | IDLE | REVERTED | OPTED_OUT

Python 3.9+ stdlib only. Hot-path SessionStart reader is <= 1 ms steady-state.
"""
from __future__ import annotations

from collections.abc import Mapping
import json
import os
from pathlib import Path
import re
import stat
import time

TYPE_CHECKING = False
if TYPE_CHECKING:
    from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple


def _utc_now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())


POLICY_SCHEMA_VERSION = 2
POLICY_DIR_NAME = "skill-listing-policy"
POLICY_FILE_NAME = "policy.json"
OPT_OUT_FILE_NAME = "opt_out.json"
LOCK_FILE_NAME = ".policy.lock"
SESSIONS_DIR_NAME = "sessions"
BACKUPS_DIR_NAME = "backups"

# Off: with names only, Claude picked the right skill 23 and 20 times out of 40 instead of
# 39 and 40 (Opus 5.6, Sonnet 5.6). `measure.py skill-listing apply` still turns it on.
DEFAULT_ENABLED = False
DEFAULT_WINDOW_DAYS = 30
DAILY_APPLY_INTERVAL_SECONDS = 86400.0
MIN_DESC_TOKENS_SAVED = 8
MAX_POLICY_BYTES = 512 * 1024
ENV_OPT_OUT_VAR = "TOKEN_OPTIMIZER_SKILL_LISTING_POLICY"
_FALSEY_ENV = frozenset({"0", "false", "off", "no"})
_VALID_HOST_OVERRIDES = frozenset({"on", "name-only", "user-invocable-only", "off"})
_SAFE_SESSION_RE = re.compile(r"[^A-Za-z0-9._-]+")

STATE_ABSENT = "absent"
STATE_IDLE = "idle"
STATE_APPLYING = "applying"
STATE_APPLIED = "applied"
STATE_REVERTING = "reverting"
STATE_REVERTED = "reverted"
STATE_OPTED_OUT = "opted_out"
STATE_QUARANTINED = "quarantined"
STATE_ACTIVE = STATE_APPLIED

VALID_STATES = frozenset({
    STATE_ABSENT,
    STATE_IDLE,
    STATE_APPLYING,
    STATE_APPLIED,
    STATE_REVERTING,
    STATE_REVERTED,
    STATE_OPTED_OUT,
    STATE_QUARANTINED,
})

ALLOWED_TRANSITIONS: Dict[str, frozenset] = {
    STATE_ABSENT: frozenset({
        STATE_ABSENT, STATE_IDLE, STATE_APPLYING, STATE_OPTED_OUT, STATE_REVERTED, STATE_QUARANTINED,
    }),
    STATE_IDLE: frozenset({
        STATE_IDLE, STATE_APPLYING, STATE_OPTED_OUT, STATE_REVERTED, STATE_QUARANTINED,
    }),
    STATE_APPLYING: frozenset({
        STATE_APPLYING, STATE_APPLIED, STATE_IDLE, STATE_REVERTING, STATE_REVERTED, STATE_OPTED_OUT, STATE_QUARANTINED,
    }),
    STATE_APPLIED: frozenset({
        STATE_APPLYING, STATE_IDLE, STATE_REVERTING, STATE_QUARANTINED,
    }),
    STATE_REVERTING: frozenset({
        STATE_REVERTING, STATE_REVERTED, STATE_OPTED_OUT, STATE_QUARANTINED, STATE_IDLE, STATE_APPLIED,
    }),
    STATE_REVERTED: frozenset({
        STATE_REVERTED, STATE_APPLYING, STATE_IDLE, STATE_OPTED_OUT,
    }),
    STATE_OPTED_OUT: frozenset({
        STATE_OPTED_OUT, STATE_APPLYING, STATE_IDLE, STATE_REVERTED, STATE_ABSENT,
    }),
    STATE_QUARANTINED: frozenset({
        STATE_QUARANTINED, STATE_APPLYING, STATE_IDLE, STATE_REVERTED, STATE_OPTED_OUT,
    }),
}


class PolicyInvariantError(ValueError):
    """Raised when a policy payload violates a state-machine or safety invariant."""


def validate_transition(prev_state: str, next_state: str) -> None:
    if prev_state not in VALID_STATES or next_state not in VALID_STATES:
        raise PolicyInvariantError(f"invalid state transition: {prev_state!r} -> {next_state!r}")
    if next_state not in ALLOWED_TRANSITIONS[prev_state]:
        raise PolicyInvariantError(f"disallowed transition: {prev_state} -> {next_state}")


def policy_dir(snapshot_dir: Path) -> Path:
    return Path(snapshot_dir) / POLICY_DIR_NAME


def policy_path(snapshot_dir: Path) -> Path:
    return policy_dir(snapshot_dir) / POLICY_FILE_NAME


def opt_out_path(snapshot_dir: Path) -> Path:
    return policy_dir(snapshot_dir) / OPT_OUT_FILE_NAME


def opt_in_path(snapshot_dir: Path) -> Path:
    return policy_dir(snapshot_dir) / "opt_in.json"


def sessions_dir(snapshot_dir: Path) -> Path:
    return policy_dir(snapshot_dir) / SESSIONS_DIR_NAME


def backups_dir(snapshot_dir: Path) -> Path:
    return policy_dir(snapshot_dir) / BACKUPS_DIR_NAME


def _safe_session_key(session_id: str) -> str:
    cleaned = _SAFE_SESSION_RE.sub("_", str(session_id or "").strip()).strip("._-")
    if not cleaned:
        return "session"
    if len(cleaned) <= 64:
        return cleaned
    import hashlib  # noqa: PLC0415
    return cleaned[:48] + "_" + hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:12]


def session_meta_path(snapshot_dir: Path, session_id: str) -> Path:
    return sessions_dir(snapshot_dir) / f"{_safe_session_key(session_id)}.meta.json"


def _fsync_dir(directory: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        fd = os.open(str(directory), flags)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _atomic_write_json(dest: Path, payload: Mapping[str, Any], *, tmp_prefix: str = ".to-slp-") -> None:
    """Crash-consistent JSON publish: O_EXCL temp -> write -> flush -> fsync -> replace -> dir fsync."""
    directory = dest.parent
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    if directory.is_symlink():
        raise PolicyInvariantError("refusing symlinked policy directory")
    if dest.is_symlink():
        raise PolicyInvariantError("refusing symlinked target file")
    raw = (json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n").encode("utf-8")
    tmp = directory / f"{tmp_prefix}{dest.name}.{os.getpid()}.{os.urandom(6).hex()}.writing"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            if hasattr(os, "fchmod"):
                os.fchmod(handle.fileno(), 0o600)
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(str(tmp), str(dest))
        _fsync_dir(directory)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _read_regular_json(path: Path, max_bytes: int = MAX_POLICY_BYTES) -> Tuple[Optional[Dict[str, Any]], str]:
    """Read a JSON object without following symlinks. Returns (data_or_None, status)."""
    try:
        st = path.lstat()
    except FileNotFoundError:
        return None, "absent"
    except OSError:
        return None, "unreadable"
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return None, "symlink_or_nonregular"
    if st.st_size > max_bytes or st.st_size <= 0:
        return None, "invalid_size"
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError, RecursionError):
        return None, "corrupt"
    if not isinstance(data, dict):
        return None, "non_object"
    return data, "ok"


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


class _PolicyWriterLock:
    """One writer of policy.json at a time.

    A system lock on `.policy.writer.lock` picks one process of this version. That one then
    creates LOCK_FILE_NAME, which older versions in open sessions look for, and removes it
    when done: they read any file of that name as a live writer.
    """

    def __init__(self, directory: Path, timeout_s: float = 2.0) -> None:
        self.directory = directory
        self.lock_path = directory / LOCK_FILE_NAME
        self.timeout_s = max(0.05, float(timeout_s))
        self._acquired = False
        self._fd: Optional[int] = None

    def __enter__(self) -> "_PolicyWriterLock":
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.directory.is_symlink():
            raise PolicyInvariantError("symlinked policy directory")
        from hook_provenance import _acquire
        deadline = time.monotonic() + self.timeout_s
        fd = _acquire(self.directory / ".policy.writer.lock", self.timeout_s, busy=False, nofollow=True)
        if fd is False:
            raise TimeoutError("could not acquire skill-listing policy writer lock")
        self._fd = fd  # None on a disk without locks; the file below still keeps others out
        try:
            return self._create_lock_file(deadline)
        except BaseException:
            self._unlock()
            raise

    def _unlock(self) -> None:
        if self._fd is not None:
            from hook_provenance import _unlock
            _unlock(self._fd)
            os.close(self._fd)
            self._fd = None

    def _create_lock_file(self, deadline: float) -> "_PolicyWriterLock":
        while True:
            try:
                fd = os.open(str(self.lock_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(json.dumps({"pid": os.getpid(), "ts": time.time()}))
                    fh.flush()
                    os.fsync(fh.fileno())
                self._acquired = True
                return self
            except FileExistsError:
                try:
                    info, status = _read_regular_json(self.lock_path, max_bytes=4096)
                    if status == "ok" and isinstance(info, dict):
                        owner_pid = int(info.get("pid") or 0)
                        age = time.time() - float(info.get("ts") or 0.0)
                        if (owner_pid > 0 and not _pid_alive(owner_pid)) or age > 120.0:
                            try:
                                self.lock_path.unlink()
                            except OSError:
                                pass
                            continue
                    elif status not in ("ok", "absent") and time.time() - os.lstat(self.lock_path).st_mtime > 120.0:
                        # Its writer died between creating the lock and naming itself in it.
                        self.lock_path.unlink()
                        continue
                except (OSError, ValueError, TypeError):
                    pass
                if time.monotonic() >= deadline:
                    raise TimeoutError("could not acquire skill-listing policy writer lock")
                time.sleep(0.01)

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._acquired:
            try:
                self.lock_path.unlink()
            except OSError:
                pass
            self._acquired = False
        self._unlock()


def estimate_tokens_fast(text: str) -> int:
    """Calibrated lightweight token estimate (~3.3 ASCII / ~1.0 CJK, stdlib only)."""
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff" or "\u3040" <= ch <= "\u30ff")
    other = len(text) - cjk
    return max(1, int(round(cjk + other / 3.3)))


def _env_opted_out(env: Optional[Mapping[str, str]] = None) -> bool:
    env_map = os.environ if env is None else env
    return str(env_map.get(ENV_OPT_OUT_VAR, "")).strip().lower() in _FALSEY_ENV


def _env_opted_in(env: Optional[Mapping[str, str]] = None) -> bool:
    env_map = os.environ if env is None else env
    return str(env_map.get(ENV_OPT_OUT_VAR, "")).strip().lower() in ("1", "on", "true", "yes")


def is_opted_out(
    snapshot_dir: Path,
    *,
    env: Optional[Mapping[str, str]] = None,
    config_path: Optional[Path] = None,
) -> Tuple[bool, Optional[str]]:
    """Fast-path opt-out check (<0.05 ms). Fail-closed on symlinked opt-out files."""
    if _env_opted_out(env):
        return True, "env_opt_out"

    data, status = _read_regular_json(opt_out_path(snapshot_dir), max_bytes=16384)
    if status == "symlink_or_nonregular":
        return True, "opt_out_symlink_fail_closed"
    if status == "ok" and isinstance(data, dict) and bool(data.get("disabled")):
        return True, str(data.get("reason") or "opt_out_file")

    cfg = Path(config_path) if config_path is not None else (Path(snapshot_dir) / "config.json")
    cdata, cstatus = _read_regular_json(cfg, max_bytes=65536)
    if cstatus == "ok" and isinstance(cdata, dict) and bool(cdata.get("skill_listing_policy_disabled")):
        return True, "config_disabled"
    if not (DEFAULT_ENABLED or _env_opted_in(env)):
        chosen, chosen_status = _read_regular_json(opt_in_path(snapshot_dir), max_bytes=16384)
        if chosen_status != "ok" or not isinstance(chosen, dict) or chosen.get("enabled") is not True:
            return True, "default_off"
    return False, None


def opt_out(snapshot_dir: Path, *, reason: str = "user_opt_out") -> Path:
    dest = opt_out_path(snapshot_dir)
    _atomic_write_json(dest, {
        "schema_version": POLICY_SCHEMA_VERSION,
        "state": STATE_OPTED_OUT,
        "disabled": True,
        "reason": str(reason or "user_opt_out"),
        "updated_at": _utc_now_iso(),
    })
    return dest


def opt_in(snapshot_dir: Path) -> bool:
    dest = opt_out_path(snapshot_dir)
    try:
        if dest.is_symlink():
            return False
        if dest.exists():
            dest.unlink()
            _fsync_dir(dest.parent)
        _atomic_write_json(opt_in_path(snapshot_dir), {"enabled": True, "updated_at": _utc_now_iso()})
        return True
    except OSError:
        return False


def _read_user_skill_overrides(
    settings_paths: Sequence[Optional[Path]],
    extra_settings_data: Optional[Mapping[str, Any]] = None,
    *,
    ignore_to_owned_in_extra: Iterable[str] = (),
) -> Dict[str, str]:
    """Read-only merge of user/project skillOverrides (never mutates any file)."""
    owned_set = {str(x) for x in (ignore_to_owned_in_extra or ()) if isinstance(x, str)}
    merged: Dict[str, str] = {}
    if isinstance(extra_settings_data, Mapping):
        raw = extra_settings_data.get("skillOverrides")
        if isinstance(raw, Mapping):
            for k, v in raw.items():
                if not (isinstance(k, str) and isinstance(v, str) and v in _VALID_HOST_OVERRIDES):
                    continue
                if k in owned_set and v == "name-only":
                    continue
                merged[k] = v
    for sp in settings_paths:
        if sp is None:
            continue
        data, status = _read_regular_json(Path(sp), max_bytes=4 * 1024 * 1024)
        if status == "ok" and isinstance(data, dict):
            raw = data.get("skillOverrides")
            if isinstance(raw, dict):
                for k, v in raw.items():
                    if isinstance(k, str) and isinstance(v, str) and v in _VALID_HOST_OVERRIDES:
                        merged[k] = v
    return merged


def _render_entry_text(name: str, description: str, mode: str) -> str:
    if mode == "name-only":
        return f"- {name}"
    if mode == "on":
        return f"- {name}: {description}" if description else f"- {name}"
    return ""


def render_host_skill_listing(
    skills_catalog: Sequence[Mapping[str, Any]],
    skill_overrides: Mapping[str, str],
    *,
    framing: str = "Available skills (invoke with Skill tool or /name):",
    char_budget: Optional[int] = None,
) -> Dict[str, Any]:
    """Simulate Claude Code's skill_listing rendering under `skillOverrides`."""
    lines: List[str] = [framing] if framing else []
    listed_names: List[str] = []
    full_desc_names: List[str] = []
    name_only_names: List[str] = []
    slash_menu_names: List[str] = []

    for entry in skills_catalog:
        name = str(entry.get("name") or "").strip()
        if not name:
            continue
        desc = str(entry.get("description") or "").strip()
        mode = str(skill_overrides.get(name) or "on")
        if mode not in _VALID_HOST_OVERRIDES:
            mode = "on"
        if bool(entry.get("disable_model_invocation")) and mode in ("on", "name-only"):
            mode = "user-invocable-only"

        if mode in ("on", "name-only", "user-invocable-only"):
            slash_menu_names.append(name)
        if mode == "on":
            listed_names.append(name)
            full_desc_names.append(name)
            lines.append(_render_entry_text(name, desc, "on"))
        elif mode == "name-only":
            listed_names.append(name)
            name_only_names.append(name)
            lines.append(_render_entry_text(name, "", "name-only"))

    content = "\n".join(lines)
    truncated = False
    if char_budget is not None and char_budget > 0 and len(content) > char_budget:
        content = content[:char_budget]
        truncated = True
    return {
        "content": content,
        "chars": len(content),
        "tokens": estimate_tokens_fast(content),
        "truncated": truncated,
        "listed_names": listed_names,
        "full_desc_names": full_desc_names,
        "name_only_names": name_only_names,
        "slash_menu_names": slash_menu_names,
    }


def invoke_skill_with_restore(
    skill_name: str,
    *,
    skills_catalog: Sequence[Mapping[str, Any]],
    skill_overrides: Mapping[str, str],
    via: str = "skill_tool",
) -> Dict[str, Any]:
    """Verify host invocation + restore-on-use behavior for a skill under `skillOverrides`."""
    target = next((e for e in skills_catalog if str(e.get("name") or "") == skill_name), None)
    if target is None:
        return {"invocable": False, "reason": "skill_not_found", "restored_description": None, "body": None}
    mode = str(skill_overrides.get(skill_name) or "on")
    if bool(target.get("disable_model_invocation")) and mode in ("on", "name-only"):
        mode = "user-invocable-only"
    if mode == "off":
        return {"invocable": False, "reason": "override_off", "restored_description": None, "body": None}
    if mode == "user-invocable-only" and via == "skill_tool":
        return {"invocable": False, "reason": "user_invocable_only", "restored_description": None, "body": None}

    desc = str(target.get("description") or "")
    body = str(target.get("body") or "")
    restored_text = f"---\nname: {skill_name}\ndescription: {desc}\n---\n{body}".strip()
    return {
        "invocable": True,
        "via": via,
        "mode": mode,
        "restored_on_use": mode == "name-only",
        "restored_description": desc,
        "body": body,
        "restored_tokens": estimate_tokens_fast(restored_text),
    }


def validate_policy_payload(payload: Mapping[str, Any]) -> None:
    """Enforce all state-machine and safety invariants before persisting a policy."""
    if not isinstance(payload, Mapping):
        raise PolicyInvariantError("policy payload must be a mapping")
    if payload.get("schema_version") != POLICY_SCHEMA_VERSION:
        raise PolicyInvariantError(f"unsupported schema_version: {payload.get('schema_version')!r}")
    state = payload.get("state")
    if state not in VALID_STATES:
        raise PolicyInvariantError(f"unknown policy state: {state!r}")
    gen = payload.get("generation")
    if isinstance(gen, bool) or not isinstance(gen, int) or gen < 1:
        raise PolicyInvariantError(f"invalid generation: {gen!r}")

    overrides = payload.get("overrides")
    if not isinstance(overrides, Mapping):
        raise PolicyInvariantError("overrides must be a mapping")
    for k, v in overrides.items():
        if not isinstance(k, str) or not k.strip():
            raise PolicyInvariantError(f"invalid skill name in overrides: {k!r}")
        if v != "name-only":
            raise PolicyInvariantError(f"override for {k!r} must be 'name-only', got {v!r}")

    owned = payload.get("owned_keys")
    if not isinstance(owned, list) or any(not isinstance(k, str) or not k.strip() for k in owned):
        raise PolicyInvariantError("owned_keys must be a list of non-empty strings")

    if state in (STATE_IDLE, STATE_REVERTED, STATE_OPTED_OUT, STATE_QUARANTINED):
        if owned:
            raise PolicyInvariantError(f"state {state} must have empty owned_keys")
        if payload.get("pending_add_keys") or payload.get("pending_remove_keys"):
            raise PolicyInvariantError(f"state {state} must have empty pending keys")
        if payload.get("applied_in_settings"):
            raise PolicyInvariantError(f"state {state} cannot have applied_in_settings=True")

    if state == STATE_APPLIED:
        if not owned or not payload.get("applied_in_settings"):
            raise PolicyInvariantError("APPLIED state requires non-empty owned_keys and applied_in_settings=True")
        if payload.get("runtime") != "claude":
            raise PolicyInvariantError("APPLIED state only allowed on claude runtime")
        if not payload.get("coverage_complete") or int(payload.get("window_days") or 0) < DEFAULT_WINDOW_DAYS:
            raise PolicyInvariantError("APPLIED state requires >=30d complete coverage")
        if set(owned) != set(overrides.keys()):
            raise PolicyInvariantError("APPLIED owned_keys must match overrides keys")
        owned_set = set(owned)
        for guard_key in ("protected_skills", "used_skills", "ambiguous_skills"):
            overlap = owned_set & set(payload.get(guard_key) or ())
            if overlap:
                raise PolicyInvariantError(f"owned_keys overlaps {guard_key}: {sorted(overlap)}")

    tb = int(payload.get("tokens_before") or 0)
    ta = int(payload.get("tokens_after") or 0)
    ts = int(payload.get("tokens_saved_per_request") or 0)
    if tb < 0 or ta < 0 or ta > tb or ts != (tb - ta):
        raise PolicyInvariantError(f"inconsistent token accounting: before={tb}, after={ta}, saved={ts}")


def _is_claude_only(facade) -> bool:
    try:
        if facade.detect_runtime() != "claude":
            return False
        if hasattr(facade, "is_cowork") and facade.is_cowork():
            return False
        if hasattr(facade, "_is_foreign_runtime") and facade._is_foreign_runtime():
            return False
    except Exception:
        return False
    return True


def _undo_command(facade=None) -> str:
    mp = getattr(facade, "MEASURE_PY_PATH", None) if facade is not None else None
    if mp:
        return f"python3 '{mp}' skill-listing revert"
    return "measure.py skill-listing revert"


def _format_first_apply_notice(owned_count: int, facade=None) -> str:
    plural = "description" if owned_count == 1 else "descriptions"
    undo = _undo_command(facade)
    return (
        f"Token Optimizer shortened {owned_count} unused skill {plural} to name-only in "
        f"~/.claude/settings.json (skill names and /commands still work). "
        f"Undo: {undo} (or set {ENV_OPT_OUT_VAR}=off)."
    )


def _blank_state(state: str, generation: int = 0) -> Dict[str, Any]:
    return {
        "schema_version": POLICY_SCHEMA_VERSION,
        "state": state,
        "generation": generation,
        "owned_keys": [],
        "pending_add_keys": [],
        "pending_remove_keys": [],
        "user_declined_keys": [],
        "recently_used_since_apply": [],
        "skill_overrides_existed_before": None,
        "applied_in_settings": False,
        "notice_shown": False,
        "notice_pending": False,
        "last_apply_ts": 0.0,
        "last_apply_at": None,
        "last_backup_path": None,
        "overrides": {},
    }


def _normalize_existing_state(existing: Optional[Dict[str, Any]], status: str) -> Dict[str, Any]:
    """Normalize raw policy.json (including legacy v1 files) into a safe dict."""
    if status == "absent" or existing is None:
        return _blank_state(STATE_ABSENT)
    if status != "ok":
        return _blank_state(STATE_QUARANTINED)
    if existing.get("schema_version") != POLICY_SCHEMA_VERSION:
        return _blank_state(STATE_IDLE, max(0, int(existing.get("generation") or 0)))
    out = dict(existing)
    if out.get("state") not in VALID_STATES:
        out["state"] = STATE_QUARANTINED
    out["generation"] = max(0, int(out.get("generation") or 0))
    for list_key in ("owned_keys", "pending_add_keys", "pending_remove_keys",
                     "user_declined_keys", "recently_used_since_apply"):
        val = out.get(list_key)
        out[list_key] = [str(x) for x in val if isinstance(x, str) and x.strip()] if isinstance(val, list) else []
    out.setdefault("skill_overrides_existed_before", None)
    out["applied_in_settings"] = bool(out.get("applied_in_settings"))
    out["notice_shown"] = bool(out.get("notice_shown"))
    out["notice_pending"] = bool(out.get("notice_pending"))
    try:
        out["last_apply_ts"] = float(out.get("last_apply_ts") or 0.0)
    except (TypeError, ValueError):
        out["last_apply_ts"] = 0.0
    return out


def _reconcile_owned_against_settings(
    state_doc: Mapping[str, Any],
    cur_skill_overrides: Mapping[str, Any],
) -> Tuple[Set[str], Set[str]]:
    """Recover exact TO-owned keys and detect user-declined keys against on-disk settings."""
    st = str(state_doc.get("state") or STATE_ABSENT)
    prev_owned = set(state_doc.get("owned_keys") or ())
    pending_add = set(state_doc.get("pending_add_keys") or ())
    user_declined = set(state_doc.get("user_declined_keys") or ())

    if st == STATE_APPLYING:
        candidates = prev_owned | pending_add
        return {k for k in candidates if cur_skill_overrides.get(k) == "name-only"}, user_declined
    if st == STATE_REVERTING:
        return {k for k in prev_owned if cur_skill_overrides.get(k) == "name-only"}, user_declined
    if st == STATE_APPLIED:
        effective = set()
        for k in prev_owned:
            if cur_skill_overrides.get(k) == "name-only":
                effective.add(k)
            else:
                user_declined.add(k)
        return effective, user_declined
    return set(), user_declined


def _build_state_payload(
    *,
    state: str,
    generation: int,
    prev_generation: int,
    owned_keys: Sequence[str],
    pending_add_keys: Sequence[str] = (),
    pending_remove_keys: Sequence[str] = (),
    user_declined_keys: Sequence[str] = (),
    recently_used_since_apply: Sequence[str] = (),
    skill_overrides_existed_before: Optional[bool] = None,
    notice_shown: bool = False,
    notice_pending: bool = False,
    last_apply_ts: float = 0.0,
    last_apply_at: Optional[str] = None,
    last_backup_path: Optional[str] = None,
    settings_path: Optional[str] = None,
    classification: Optional[Mapping[str, Any]] = None,
    inventory_digest: str = "",
    reason: Optional[str] = None,
    target_state: Optional[str] = None,
) -> Dict[str, Any]:
    cls = classification or {}
    owned_sorted = sorted(set(owned_keys))
    applied = state == STATE_APPLIED and bool(owned_sorted)
    overrides_map = {k: "name-only" for k in owned_sorted} if applied else {}
    tb = int(cls.get("tokens_before") or 0)
    ta = int(cls.get("tokens_after") or tb) if applied else tb
    if ta > tb:
        ta = tb
    payload: Dict[str, Any] = {
        "schema_version": POLICY_SCHEMA_VERSION,
        "state": state,
        "generation": int(generation),
        "prev_generation": int(prev_generation),
        "built_at": _utc_now_iso(),
        "runtime": str(cls.get("runtime") or "claude"),
        "coverage_state": str(cls.get("coverage_state") or "unknown"),
        "coverage_complete": bool(cls.get("coverage_complete")) if cls else False,
        "window_days": int(cls.get("window_days") or DEFAULT_WINDOW_DAYS),
        "inventory_digest": str(inventory_digest or cls.get("inventory_digest") or ""),
        "overrides": overrides_map,
        "owned_keys": owned_sorted,
        "shortened_skills": list(owned_sorted) if applied else [],
        "pending_add_keys": sorted(set(pending_add_keys)),
        "pending_remove_keys": sorted(set(pending_remove_keys)),
        "user_declined_keys": sorted(set(user_declined_keys)),
        "recently_used_since_apply": sorted(set(recently_used_since_apply)),
        "skill_overrides_existed_before": skill_overrides_existed_before,
        "applied_in_settings": applied,
        "notice_shown": bool(notice_shown),
        "notice_pending": bool(notice_pending),
        "last_apply_ts": float(last_apply_ts),
        "last_apply_at": last_apply_at,
        "last_backup_path": last_backup_path,
        "settings_path": settings_path,
        "protected_skills": list(cls.get("protected_skills") or ()),
        "used_skills": list(cls.get("used_skills") or ()),
        "ambiguous_skills": list(cls.get("ambiguous_skills") or ()),
        "tokens_before": tb,
        "tokens_after": ta,
        "tokens_saved_per_request": max(0, tb - ta),
        "chars_before": int(cls.get("chars_before") or 0),
        "chars_after": int(cls.get("chars_after") or 0) if applied else int(cls.get("chars_before") or 0),
        "skills_total": int(cls.get("skills_total") or 0),
        "skills_shortened": len(owned_sorted) if applied else 0,
        "skills_kept_complete": max(0, int(cls.get("skills_total") or 0) - (len(owned_sorted) if applied else 0)),
    }
    if reason:
        payload["reason"] = str(reason)
    if target_state:
        payload["target_state"] = str(target_state)
    return payload


def quarantine_policy(snapshot_dir: Path, *, reason: str, facade=None) -> Dict[str, Any]:
    """Quarantine policy (fail-closed) and revert any TO-owned entries if facade provided."""
    if facade is not None:
        return revert_policy(
            facade,
            target_state=STATE_QUARANTINED,
            reason=reason or "invariant_tripwire",
            user_initiated=False,
        )
    pdir = policy_dir(snapshot_dir)
    pfile = policy_path(snapshot_dir)
    with _PolicyWriterLock(pdir):
        existing, status = _read_regular_json(pfile)
        doc = _normalize_existing_state(existing, status)
        prev_gen = doc["generation"]
        payload = _build_state_payload(
            state=STATE_QUARANTINED,
            generation=prev_gen + 1,
            prev_generation=prev_gen,
            owned_keys=[],
            user_declined_keys=list(doc.get("user_declined_keys") or ()),
            notice_shown=bool(doc["notice_shown"]),
            notice_pending=False,
            last_apply_ts=doc["last_apply_ts"],
            last_apply_at=doc.get("last_apply_at"),
            last_backup_path=doc.get("last_backup_path"),
            reason=str(reason or "invariant_tripwire"),
        )
        validate_policy_payload(payload)
        _atomic_write_json(pfile, payload)
        return payload


def record_recently_used_skills(snapshot_dir: Path, skills: Iterable[str]) -> bool:
    """Record shortened skills invoked since last apply so the next apply restores them."""
    clean = sorted({str(s).strip() for s in (skills or ()) if isinstance(s, str) and s.strip()})
    if not clean:
        return False
    pfile = policy_path(snapshot_dir)
    with _PolicyWriterLock(policy_dir(snapshot_dir)):
        existing, status = _read_regular_json(pfile)
        if status != "ok" or existing is None:
            return False
        doc = _normalize_existing_state(existing, status)
        merged = sorted(set(doc.get("recently_used_since_apply") or ()) | set(clean))
        if merged == list(doc.get("recently_used_since_apply") or ()):
            return False
        doc["recently_used_since_apply"] = merged
        doc["generation"] = int(doc["generation"]) + 1
        _atomic_write_json(pfile, doc)
        return True


def load_active_policy(
    snapshot_dir: Path,
    *,
    env: Optional[Mapping[str, str]] = None,
    config_path: Optional[Path] = None,
    runtime: str = "claude",
) -> Dict[str, Any]:
    """Canonical fail-closed policy reader (also the fast path; <0.5 ms)."""
    if runtime != "claude":
        return {"state": STATE_ABSENT, "reason": f"runtime_unsupported:{runtime}", "generation": 0,
                "owned_keys": [], "overrides": {}, "applied_in_settings": False}

    opted, oo_reason = is_opted_out(snapshot_dir, env=env, config_path=config_path)
    if opted:
        return {"state": STATE_OPTED_OUT, "reason": oo_reason, "generation": 0,
                "owned_keys": [], "overrides": {}, "applied_in_settings": False}

    data, status = _read_regular_json(policy_path(snapshot_dir))
    if status == "absent":
        return {"state": STATE_ABSENT, "reason": "no_policy_snapshot", "generation": 0,
                "owned_keys": [], "overrides": {}, "applied_in_settings": False}
    if status != "ok" or data is None:
        return {"state": STATE_QUARANTINED, "reason": f"unreadable:{status}", "generation": 0,
                "owned_keys": [], "overrides": {}, "applied_in_settings": False}

    if data.get("schema_version") != POLICY_SCHEMA_VERSION:
        return {"state": STATE_IDLE, "reason": "legacy_unapplied_schema",
                "generation": int(data.get("generation") or 0),
                "owned_keys": [], "overrides": {}, "applied_in_settings": False}

    state = str(data.get("state") or STATE_QUARANTINED)
    if state != STATE_APPLIED:
        return {
            "state": state if state in VALID_STATES else STATE_QUARANTINED,
            "reason": str(data.get("reason") or f"state_{state}"),
            "generation": int(data.get("generation") or 0),
            "owned_keys": [],
            "overrides": {},
            "applied_in_settings": False,
        }
    try:
        validate_policy_payload(data)
    except PolicyInvariantError as exc:
        return {
            "state": STATE_QUARANTINED,
            "reason": f"validation_failed:{exc}",
            "generation": int(data.get("generation") or 0),
            "owned_keys": [],
            "overrides": {},
            "applied_in_settings": False,
        }
    return data


load_active_policy_fast = load_active_policy


def session_start_observe(
    hook_input: Mapping[str, Any],
    snapshot_dir: Path,
    *,
    env: Optional[Mapping[str, str]] = None,
    config_path: Optional[Path] = None,
    runtime: str = "claude",
    facade=None,
) -> Dict[str, Any]:
    """Hot-path SessionStart step (<=1 ms steady-state; zero DB/transcript scans)."""
    if runtime != "claude":
        return {"active": False, "state": STATE_ABSENT, "generation": 0, "notice": None}

    opted, oo_reason = is_opted_out(snapshot_dir, env=env, config_path=config_path)
    if opted:
        raw, status = _read_regular_json(policy_path(snapshot_dir))
        if status == "ok" and isinstance(raw, dict):
            has_owned = bool(raw.get("owned_keys") or raw.get("pending_add_keys"))
            if has_owned and facade is not None:
                try:
                    revert_policy(
                        facade,
                        target_state=STATE_OPTED_OUT,
                        reason=str(oo_reason or "opted_out"),
                        user_initiated=False,
                    )
                except Exception:
                    pass
        return {"active": False, "state": STATE_OPTED_OUT, "generation": 0, "notice": None}

    policy = load_active_policy_fast(snapshot_dir, env=env, config_path=config_path, runtime=runtime)
    if policy.get("state") != STATE_APPLIED or not policy.get("applied_in_settings") or not policy.get("owned_keys"):
        return {
            "active": False,
            "state": str(policy.get("state") or STATE_ABSENT),
            "generation": int(policy.get("generation") or 0),
            "notice": None,
        }

    notice: Optional[str] = None
    if policy.get("notice_pending") and not policy.get("notice_shown"):
        notice = _format_first_apply_notice(len(policy["owned_keys"]), facade)
        try:
            with _PolicyWriterLock(policy_dir(snapshot_dir), timeout_s=0.15):
                cur, st = _read_regular_json(policy_path(snapshot_dir))
                if st == "ok" and isinstance(cur, dict) and not cur.get("notice_shown"):
                    cur["notice_shown"] = True
                    cur["notice_pending"] = False
                    _atomic_write_json(policy_path(snapshot_dir), cur)
        except Exception:
            pass

    sid = str((hook_input or {}).get("session_id") or "").strip()
    gen = int(policy.get("generation") or 0)
    if sid:
        mpath = session_meta_path(snapshot_dir, sid)
        existing, status = _read_regular_json(mpath, max_bytes=65536)
        if status != "ok" or not isinstance(existing, dict) or int(existing.get("policy_generation") or 0) != gen:
            try:
                _atomic_write_json(mpath, {
                    "schema_version": POLICY_SCHEMA_VERSION,
                    "state": STATE_APPLIED,
                    "applied_in_settings": True,
                    "session_id": sid,
                    "policy_generation": gen,
                    "owned_keys": list(policy.get("owned_keys") or ()),
                    "shortened_skills": list(policy.get("owned_keys") or ()),
                    "shortened_count": len(policy.get("owned_keys") or ()),
                    "last_apply_at": policy.get("last_apply_at"),
                    "observed_at": _utc_now_iso(),
                })
            except (OSError, PolicyInvariantError):
                pass
    return {
        "active": True,
        "state": STATE_APPLIED,
        "applied_in_settings": True,
        "generation": gen,
        "shortened_count": len(policy.get("owned_keys") or ()),
        "notice": notice,
    }


def load_session_meta(snapshot_dir: Path, session_id: str) -> Optional[Dict[str, Any]]:
    """Read a session's applied policy receipt fail-closed."""
    if not session_id:
        return None
    data, status = _read_regular_json(session_meta_path(snapshot_dir, session_id), max_bytes=65536)
    if (
        status != "ok"
        or not isinstance(data, dict)
        or data.get("state") != STATE_APPLIED
        or data.get("applied_in_settings") is not True
    ):
        return None
    return data


# Lazy delegates to off-hot-path modules (keeps SessionStart hot path lean).
def apply_policy(facade, **kwargs) -> Dict[str, Any]:
    import skill_listing_apply as _a  # noqa: PLC0415
    return _a.apply_policy(facade, **kwargs)


def revert_policy(facade, **kwargs) -> Dict[str, Any]:
    import skill_listing_apply as _a  # noqa: PLC0415
    return _a.revert_policy(facade, **kwargs)


def maybe_daily_apply(facade, **kwargs) -> Dict[str, Any]:
    import skill_listing_apply as _a  # noqa: PLC0415
    return _a.maybe_daily_apply(facade, **kwargs)


def status_policy(facade) -> Dict[str, Any]:
    import skill_listing_apply as _a  # noqa: PLC0415
    return _a.status_policy(facade)


def cleanup_preview_and_revert(facade, *, dry_run: bool = False, this_install_only: bool = False) -> Dict[str, Any]:
    import skill_listing_apply as _a  # noqa: PLC0415
    return _a.cleanup_preview_and_revert(facade, dry_run=dry_run, this_install_only=this_install_only)


def main(facade=None, argv: Optional[Sequence[str]] = None) -> int:
    import skill_listing_apply as _a  # noqa: PLC0415
    return _a.cli_main(facade, argv)


def _parse_frontmatter(text: str):
    import skill_listing_classify as _c  # noqa: PLC0415
    return _c.parse_frontmatter(text)


def _norm_ident(name: str) -> str:
    import skill_listing_classify as _c  # noqa: PLC0415
    return _c.norm_ident(name)


def _detect_ambiguous_names(names, dir_to_name, plugin_skill_names):
    import skill_listing_classify as _c  # noqa: PLC0415
    return _c.detect_ambiguous_names(names, dir_to_name, plugin_skill_names)


def classify_skills(**kwargs) -> Dict[str, Any]:
    import skill_listing_classify as _c  # noqa: PLC0415
    return _c.classify_skills(**kwargs)


def detect_shortened_skill_invocations(records, shortened_skills, components=None) -> Dict[str, Any]:
    import skill_listing_classify as _c  # noqa: PLC0415
    return _c.detect_shortened_skill_invocations(records, shortened_skills, components=components)


def build_and_publish_from_facade(facade, *, now=None, window_days: int = DEFAULT_WINDOW_DAYS, cwd: Optional[Path] = None) -> Dict[str, Any]:
    import skill_listing_classify as _c  # noqa: PLC0415
    return _c.build_and_publish_from_facade(facade, now=now, window_days=window_days, cwd=cwd)


if __name__ == "__main__":
    raise SystemExit(main())
