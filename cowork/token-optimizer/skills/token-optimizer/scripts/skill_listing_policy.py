#!/usr/bin/env python3
"""Automatic per-session skill-listing policy using host name-only overrides.

Keeps every skill NAME and invocation (/name and Skill tool) visible while
dropping long descriptions only for skills proven rarely selected by the
canonical usage tracker (`_measure/usage_evidence.py` + `_measure/usage_coverage.py`).

Applied strictly session-scoped via ephemeral overlay settings JSON (for
`claude --settings <path>`). NEVER permanently edits user files
(`~/.claude/settings.json`, `.claude/settings*.json`, or any `SKILL.md`).

Explicit state machine for policy.json:
  ABSENT      -> BUILDING | OPTED_OUT
  BUILDING    -> VALIDATED | QUARANTINED | ABSENT
  VALIDATED   -> ACTIVE | QUARANTINED
  ACTIVE      -> BUILDING | SUPERSEDED | OPTED_OUT | QUARANTINED
  SUPERSEDED  -> BUILDING | ACTIVE | OPTED_OUT | QUARANTINED
  OPTED_OUT   -> OPTED_OUT | ACTIVE | BUILDING | ABSENT
  QUARANTINED -> QUARANTINED | BUILDING | ABSENT | OPTED_OUT

Python 3.9+ stdlib only. Hot-path SessionStart reader is pure stdlib (<=2 ms).
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import time
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple


def _utc_now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())

POLICY_SCHEMA_VERSION = 1
POLICY_DIR_NAME = "skill-listing-policy"
POLICY_FILE_NAME = "policy.json"
OPT_OUT_FILE_NAME = "opt_out.json"
LOCK_FILE_NAME = ".policy.lock"
SESSIONS_DIR_NAME = "sessions"

# Default ON for Claude Code (backed by verification matrix + fail-closed 30d gate).
DEFAULT_ENABLED = True
DEFAULT_WINDOW_DAYS = 30
MIN_DESC_TOKENS_SAVED = 8
MAX_POLICY_BYTES = 512 * 1024
ENV_OPT_OUT_VAR = "TOKEN_OPTIMIZER_SKILL_LISTING_POLICY"
_FALSEY_ENV = frozenset({"0", "false", "off", "no"})
_VALID_HOST_OVERRIDES = frozenset({"on", "name-only", "user-invocable-only", "off"})
_SAFE_SESSION_RE = re.compile(r"[^A-Za-z0-9._-]+")

STATE_ABSENT = "absent"
STATE_BUILDING = "building"
STATE_VALIDATED = "validated"
STATE_ACTIVE = "active"
STATE_SUPERSEDED = "superseded"
STATE_OPTED_OUT = "opted_out"
STATE_QUARANTINED = "quarantined"

VALID_STATES = frozenset({
    STATE_ABSENT,
    STATE_BUILDING,
    STATE_VALIDATED,
    STATE_ACTIVE,
    STATE_SUPERSEDED,
    STATE_OPTED_OUT,
    STATE_QUARANTINED,
})

ALLOWED_TRANSITIONS: Dict[str, frozenset] = {
    STATE_ABSENT: frozenset({STATE_ABSENT, STATE_BUILDING, STATE_OPTED_OUT}),
    STATE_BUILDING: frozenset({STATE_VALIDATED, STATE_QUARANTINED, STATE_ABSENT}),
    STATE_VALIDATED: frozenset({STATE_ACTIVE, STATE_QUARANTINED}),
    STATE_ACTIVE: frozenset({STATE_BUILDING, STATE_SUPERSEDED, STATE_OPTED_OUT, STATE_QUARANTINED}),
    STATE_SUPERSEDED: frozenset({STATE_BUILDING, STATE_ACTIVE, STATE_OPTED_OUT, STATE_QUARANTINED}),
    STATE_OPTED_OUT: frozenset({STATE_OPTED_OUT, STATE_ACTIVE, STATE_BUILDING, STATE_ABSENT}),
    STATE_QUARANTINED: frozenset({STATE_QUARANTINED, STATE_BUILDING, STATE_ABSENT, STATE_OPTED_OUT}),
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


def sessions_dir(snapshot_dir: Path) -> Path:
    return policy_dir(snapshot_dir) / SESSIONS_DIR_NAME


def _safe_session_key(session_id: str) -> str:
    cleaned = _SAFE_SESSION_RE.sub("_", str(session_id or "").strip()).strip("._-")
    if not cleaned:
        return "session"
    if len(cleaned) <= 64:
        return cleaned
    return cleaned[:48] + "_" + hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:12]


def session_settings_path(snapshot_dir: Path, session_id: str) -> Path:
    return sessions_dir(snapshot_dir) / f"{_safe_session_key(session_id)}.settings.json"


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
    """Single-writer O_EXCL lock for policy.json mutations (background/CLI only)."""

    def __init__(self, directory: Path, timeout_s: float = 2.0) -> None:
        self.directory = directory
        self.lock_path = directory / LOCK_FILE_NAME
        self.timeout_s = max(0.05, float(timeout_s))
        self._acquired = False

    def __enter__(self) -> "_PolicyWriterLock":
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.directory.is_symlink():
            raise PolicyInvariantError("symlinked policy directory")
        deadline = time.monotonic() + self.timeout_s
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


def estimate_tokens_fast(text: str) -> int:
    """Calibrated lightweight token estimate (~3.3 ASCII / ~1.0 CJK, stdlib only)."""
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff" or "\u3040" <= ch <= "\u30ff")
    other = len(text) - cjk
    return max(1, int(round(cjk + other / 3.3)))


def is_opted_out(
    snapshot_dir: Path,
    *,
    env: Optional[Mapping[str, str]] = None,
    config_path: Optional[Path] = None,
) -> Tuple[bool, Optional[str]]:
    """Fast-path opt-out check (<0.05 ms). Fail-closed on symlinked opt-out files."""
    env_map = os.environ if env is None else env
    if str(env_map.get(ENV_OPT_OUT_VAR, "")).strip().lower() in _FALSEY_ENV:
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
    return False, None


def opt_out(snapshot_dir: Path, *, reason: str = "user_opt_out") -> Path:
    """Instant opt-out: immediately disables session policy without deleting history."""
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
    """Re-enable after opt-out by clearing opt_out.json atomically."""
    dest = opt_out_path(snapshot_dir)
    try:
        if dest.is_symlink():
            return False
        if dest.exists():
            dest.unlink()
            _fsync_dir(dest.parent)
        return True
    except OSError:
        return False


def _read_user_skill_overrides(
    settings_paths: Sequence[Optional[Path]],
    extra_settings_data: Optional[Mapping[str, Any]] = None,
) -> Dict[str, str]:
    """Read-only merge of user/project skillOverrides (never mutates any file)."""
    merged: Dict[str, str] = {}
    if isinstance(extra_settings_data, Mapping):
        raw = extra_settings_data.get("skillOverrides")
        if isinstance(raw, Mapping):
            for k, v in raw.items():
                if isinstance(k, str) and isinstance(v, str) and v in _VALID_HOST_OVERRIDES:
                    merged[k] = v
    for sp in settings_paths:
        if sp is None:
            continue
        data, status = _read_regular_json(Path(sp), max_bytes=1_000_000)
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
    """Enforce all state-machine and safety invariants before activating a policy."""
    if not isinstance(payload, Mapping):
        raise PolicyInvariantError("policy payload must be a mapping")
    if payload.get("schema_version") != POLICY_SCHEMA_VERSION:
        raise PolicyInvariantError(f"unsupported schema_version: {payload.get('schema_version')!r}")
    if payload.get("state") not in VALID_STATES:
        raise PolicyInvariantError(f"unknown policy state: {payload.get('state')!r}")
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

    if overrides:
        if payload.get("runtime") != "claude":
            raise PolicyInvariantError("non-empty overrides only allowed on claude runtime")
        if not payload.get("coverage_complete") or int(payload.get("window_days") or 0) < DEFAULT_WINDOW_DAYS:
            raise PolicyInvariantError("non-empty overrides require >=30d complete coverage")

    override_keys = set(overrides.keys())
    for guard_key in ("protected_skills", "used_skills", "ambiguous_skills"):
        overlap = override_keys & set(payload.get(guard_key) or ())
        if overlap:
            raise PolicyInvariantError(f"override overlaps {guard_key}: {sorted(overlap)}")

    tb = int(payload.get("tokens_before") or 0)
    ta = int(payload.get("tokens_after") or 0)
    ts = int(payload.get("tokens_saved_per_request") or 0)
    if tb < 0 or ta < 0 or ta > tb or ts != (tb - ta):
        raise PolicyInvariantError(f"inconsistent token accounting: before={tb}, after={ta}, saved={ts}")


def publish_policy(
    snapshot_dir: Path,
    classification: Mapping[str, Any],
    *,
    expected_min_generation: Optional[int] = None,
    inventory_digest: str = "",
) -> Dict[str, Any]:
    """Validate and atomically publish policy.json with monotonic generation."""
    pdir = policy_dir(snapshot_dir)
    pfile = policy_path(snapshot_dir)

    with _PolicyWriterLock(pdir):
        existing, status = _read_regular_json(pfile)
        prev_state = STATE_ABSENT
        prev_gen = 0
        if status == "ok" and isinstance(existing, dict):
            prev_state = str(existing.get("state") or STATE_ABSENT)
            if prev_state not in VALID_STATES:
                prev_state = STATE_QUARANTINED
            prev_gen = int(existing.get("generation") or 0)
        elif status != "absent":
            prev_state = STATE_QUARANTINED

        validate_transition(prev_state, STATE_BUILDING)
        next_gen = prev_gen + 1
        if expected_min_generation is not None and next_gen < int(expected_min_generation):
            raise PolicyInvariantError(
                f"stale generation rejected: next={next_gen} < expected={expected_min_generation}"
            )

        now_iso = _utc_now_iso()
        candidate: Dict[str, Any] = {
            "schema_version": POLICY_SCHEMA_VERSION,
            "state": STATE_VALIDATED,
            "generation": next_gen,
            "prev_generation": prev_gen,
            "built_at": now_iso,
            "runtime": str(classification.get("runtime") or "claude"),
            "coverage_state": str(classification.get("coverage_state") or "unknown"),
            "coverage_complete": bool(classification.get("coverage_complete")),
            "window_days": int(classification.get("window_days") or DEFAULT_WINDOW_DAYS),
            "inventory_digest": str(inventory_digest or ""),
            "overrides": dict(classification.get("overrides") or {}),
            "shortened_skills": list(classification.get("shortened_skills") or ()),
            "protected_skills": list(classification.get("protected_skills") or ()),
            "used_skills": list(classification.get("used_skills") or ()),
            "ambiguous_skills": list(classification.get("ambiguous_skills") or ()),
            "tokens_before": int(classification.get("tokens_before") or 0),
            "tokens_after": int(classification.get("tokens_after") or 0),
            "tokens_saved_per_request": int(classification.get("tokens_saved_per_request") or 0),
            "chars_before": int(classification.get("chars_before") or 0),
            "chars_after": int(classification.get("chars_after") or 0),
            "skills_total": int(classification.get("skills_total") or 0),
            "skills_shortened": int(classification.get("skills_shortened") or 0),
            "skills_kept_complete": int(classification.get("skills_kept_complete") or 0),
        }

        try:
            validate_transition(STATE_BUILDING, STATE_VALIDATED)
            validate_policy_payload(candidate)
            validate_transition(STATE_VALIDATED, STATE_ACTIVE)
        except PolicyInvariantError as exc:
            _atomic_write_json(pfile, {
                "schema_version": POLICY_SCHEMA_VERSION,
                "state": STATE_QUARANTINED,
                "generation": next_gen,
                "prev_generation": prev_gen,
                "built_at": now_iso,
                "quarantine_reason": str(exc),
                "runtime": candidate["runtime"],
                "coverage_state": candidate["coverage_state"],
                "coverage_complete": False,
                "window_days": candidate["window_days"],
                "overrides": {},
                "shortened_skills": [],
                "protected_skills": candidate["protected_skills"],
                "used_skills": candidate["used_skills"],
                "ambiguous_skills": candidate["ambiguous_skills"],
                "tokens_before": candidate["tokens_before"],
                "tokens_after": candidate["tokens_before"],
                "tokens_saved_per_request": 0,
            })
            raise

        candidate["state"] = STATE_ACTIVE
        _atomic_write_json(pfile, candidate)
        return candidate


def quarantine_policy(snapshot_dir: Path, *, reason: str) -> Dict[str, Any]:
    """Transition existing policy to QUARANTINED (fail-closed, empty overrides)."""
    pdir = policy_dir(snapshot_dir)
    pfile = policy_path(snapshot_dir)
    with _PolicyWriterLock(pdir):
        existing, status = _read_regular_json(pfile)
        prev_gen = int((existing or {}).get("generation") or 0) if status == "ok" else 0
        payload = {
            "schema_version": POLICY_SCHEMA_VERSION,
            "state": STATE_QUARANTINED,
            "generation": prev_gen + 1,
            "prev_generation": prev_gen,
            "built_at": _utc_now_iso(),
            "quarantine_reason": str(reason or "invariant_tripwire"),
            "runtime": str((existing or {}).get("runtime") or "claude"),
            "coverage_state": str((existing or {}).get("coverage_state") or "unknown"),
            "coverage_complete": False,
            "window_days": DEFAULT_WINDOW_DAYS,
            "overrides": {},
            "shortened_skills": [],
            "protected_skills": list((existing or {}).get("protected_skills") or ()),
            "used_skills": list((existing or {}).get("used_skills") or ()),
            "ambiguous_skills": list((existing or {}).get("ambiguous_skills") or ()),
            "tokens_before": int((existing or {}).get("tokens_before") or 0),
            "tokens_after": int((existing or {}).get("tokens_before") or 0),
            "tokens_saved_per_request": 0,
        }
        _atomic_write_json(pfile, payload)
        return payload


def load_active_policy(
    snapshot_dir: Path,
    *,
    env: Optional[Mapping[str, str]] = None,
    config_path: Optional[Path] = None,
    runtime: str = "claude",
) -> Dict[str, Any]:
    """Canonical fail-closed policy reader (also the fast path; <0.5 ms)."""
    if not DEFAULT_ENABLED:
        return {"state": STATE_OPTED_OUT, "reason": "default_off", "generation": 0, "overrides": {}}
    if runtime != "claude":
        return {"state": STATE_ABSENT, "reason": f"runtime_unsupported:{runtime}", "generation": 0, "overrides": {}}

    opted, oo_reason = is_opted_out(snapshot_dir, env=env, config_path=config_path)
    if opted:
        return {"state": STATE_OPTED_OUT, "reason": oo_reason, "generation": 0, "overrides": {}}

    data, status = _read_regular_json(policy_path(snapshot_dir))
    if status == "absent":
        return {"state": STATE_ABSENT, "reason": "no_policy_snapshot", "generation": 0, "overrides": {}}
    if status != "ok" or data is None:
        return {"state": STATE_QUARANTINED, "reason": f"unreadable:{status}", "generation": 0, "overrides": {}}

    state = str(data.get("state") or STATE_QUARANTINED)
    if state != STATE_ACTIVE:
        return {
            "state": state if state in VALID_STATES else STATE_QUARANTINED,
            "reason": str(data.get("quarantine_reason") or f"state_{state}"),
            "generation": int(data.get("generation") or 0),
            "overrides": {},
        }
    try:
        validate_policy_payload(data)
    except PolicyInvariantError as exc:
        return {
            "state": STATE_QUARANTINED,
            "reason": f"validation_failed:{exc}",
            "generation": int(data.get("generation") or 0),
            "overrides": {},
        }
    return data


load_active_policy_fast = load_active_policy


def build_session_settings_payload(
    snapshot_dir: Path,
    *,
    env: Optional[Mapping[str, str]] = None,
    config_path: Optional[Path] = None,
    user_settings_paths: Sequence[Optional[Path]] = (),
    runtime: str = "claude",
    include_budget: bool = False,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Construct the session-scoped settings JSON overlay (never edits user files)."""
    policy = load_active_policy(snapshot_dir, env=env, config_path=config_path, runtime=runtime)
    if policy.get("state") != STATE_ACTIVE or not policy.get("overrides"):
        return {}, {
            "state": policy.get("state", STATE_ABSENT),
            "reason": policy.get("reason", "inactive"),
            "generation": int(policy.get("generation") or 0),
            "shortened_count": 0,
            "tokens_saved_per_request": 0,
        }

    user_overrides = _read_user_skill_overrides(user_settings_paths)
    effective_overrides: Dict[str, str] = dict(user_overrides)
    added_shortened: List[str] = []
    for skill_name, mode in sorted(policy["overrides"].items()):
        if skill_name not in user_overrides and mode == "name-only":
            effective_overrides[skill_name] = "name-only"
            added_shortened.append(skill_name)

    if not added_shortened:
        return {}, {
            "state": STATE_ACTIVE,
            "reason": "all_overridden_by_user",
            "generation": int(policy.get("generation") or 0),
            "shortened_count": 0,
            "tokens_saved_per_request": 0,
        }

    overlay: Dict[str, Any] = {"skillOverrides": effective_overrides}
    if include_budget:
        chars_after = int(policy.get("chars_after") or 0)
        chars_before = int(policy.get("chars_before") or 0)
        if 0 < chars_after < chars_before:
            overlay["env"] = {"SLASH_COMMAND_TOOL_CHAR_BUDGET": str(max(4096, int(chars_after * 1.15) + 512))}

    meta = {
        "schema_version": POLICY_SCHEMA_VERSION,
        "state": STATE_ACTIVE,
        "policy_generation": int(policy.get("generation") or 0),
        "shortened_skills": added_shortened,
        "shortened_count": len(added_shortened),
        "tokens_before": int(policy.get("tokens_before") or 0),
        "tokens_after": int(policy.get("tokens_after") or 0),
        "tokens_saved_per_request": int(policy.get("tokens_saved_per_request") or 0),
        "emitted_at": _utc_now_iso(),
    }
    return overlay, meta


def emit_session_settings(
    snapshot_dir: Path,
    session_id: str,
    *,
    env: Optional[Mapping[str, str]] = None,
    config_path: Optional[Path] = None,
    user_settings_paths: Sequence[Optional[Path]] = (),
    runtime: str = "claude",
    include_budget: bool = False,
) -> Dict[str, Any]:
    """Atomically write session-scoped settings JSON and session meta receipt."""
    overlay, meta = build_session_settings_payload(
        snapshot_dir, env=env, config_path=config_path,
        user_settings_paths=user_settings_paths, runtime=runtime, include_budget=include_budget,
    )
    spath = session_settings_path(snapshot_dir, session_id)
    mpath = session_meta_path(snapshot_dir, session_id)
    if not overlay:
        for p in (spath, mpath):
            try:
                if not p.is_symlink() and p.exists():
                    p.unlink()
                    _fsync_dir(p.parent)
            except OSError:
                pass
        return {"active": False, "settings_path": None, "overlay": {}, "meta": meta}

    meta_full = dict(meta, session_id=str(session_id), settings_path=str(spath))
    _atomic_write_json(spath, overlay)
    _atomic_write_json(mpath, meta_full)
    return {"active": True, "settings_path": str(spath), "overlay": overlay, "meta": meta_full}


def session_start_observe(
    hook_input: Mapping[str, Any],
    snapshot_dir: Path,
    *,
    env: Optional[Mapping[str, str]] = None,
    config_path: Optional[Path] = None,
    runtime: str = "claude",
) -> Dict[str, Any]:
    """Hot-path SessionStart hook step (<=2 ms budget; zero DB/transcript scans)."""
    if runtime != "claude":
        return {"active": False, "state": STATE_ABSENT, "generation": 0}
    policy = load_active_policy_fast(snapshot_dir, env=env, config_path=config_path, runtime=runtime)
    if policy.get("state") != STATE_ACTIVE or not policy.get("overrides"):
        return {
            "active": False,
            "state": str(policy.get("state") or STATE_ABSENT),
            "generation": int(policy.get("generation") or 0),
        }

    sid = str((hook_input or {}).get("session_id") or "").strip()
    gen = int(policy.get("generation") or 0)
    if sid:
        mpath = session_meta_path(snapshot_dir, sid)
        existing, status = _read_regular_json(mpath, max_bytes=65536)
        if status != "ok" or not isinstance(existing, dict) or int(existing.get("policy_generation") or 0) != gen:
            try:
                _atomic_write_json(mpath, {
                    "schema_version": POLICY_SCHEMA_VERSION,
                    "state": STATE_ACTIVE,
                    "session_id": sid,
                    "policy_generation": gen,
                    "shortened_skills": list(policy.get("shortened_skills") or ()),
                    "shortened_count": len(policy.get("overrides") or ()),
                    "tokens_before": int(policy.get("tokens_before") or 0),
                    "tokens_after": int(policy.get("tokens_after") or 0),
                    "tokens_saved_per_request": int(policy.get("tokens_saved_per_request") or 0),
                    "observed_at": _utc_now_iso(),
                })
            except (OSError, PolicyInvariantError):
                pass
    return {
        "active": True,
        "state": STATE_ACTIVE,
        "generation": gen,
        "shortened_count": len(policy.get("overrides") or ()),
        "tokens_saved_per_request": int(policy.get("tokens_saved_per_request") or 0),
    }


def load_session_meta(snapshot_dir: Path, session_id: str) -> Optional[Dict[str, Any]]:
    """Read a session's active policy meta receipt fail-closed."""
    if not session_id:
        return None
    data, status = _read_regular_json(session_meta_path(snapshot_dir, session_id), max_bytes=65536)
    if status != "ok" or not isinstance(data, dict) or data.get("state") != STATE_ACTIVE:
        return None
    return data


# Lazy delegates to offline classifier (keeps SessionStart hot path lean).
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


def main(argv: Optional[Sequence[str]] = None) -> int:
    import argparse  # noqa: PLC0415
    parser = argparse.ArgumentParser(description="Per-session skill-listing policy manager.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("status", "build", "disable", "enable", "quarantine"):
        p = sub.add_parser(name)
        p.add_argument("--snapshot-dir", type=Path, default=None)
        if name in ("disable", "quarantine"):
            p.add_argument("--reason", default="user_request")
    p_emit = sub.add_parser("emit-settings")
    p_emit.add_argument("--session-id", required=True)
    p_emit.add_argument("--snapshot-dir", type=Path, default=None)
    p_emit.add_argument("--include-budget", action="store_true")

    args = parser.parse_args(argv)
    scripts_dir = str(Path(__file__).resolve().parent)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)

    snap = args.snapshot_dir
    if snap is None:
        env_snap = os.environ.get("TOKEN_OPTIMIZER_SNAPSHOT_DIR", "").strip()
        snap = Path(env_snap) if env_snap else (Path.home() / ".claude" / "token-optimizer")

    if args.cmd == "status":
        print(json.dumps(load_active_policy(snap), indent=2, sort_keys=True))
        return 0
    if args.cmd == "disable":
        path = opt_out(snap, reason=args.reason)
        print(json.dumps({"ok": True, "state": STATE_OPTED_OUT, "path": str(path)}))
        return 0
    if args.cmd == "enable":
        ok = opt_in(snap)
        print(json.dumps({"ok": ok, "policy": load_active_policy(snap)}, indent=2, sort_keys=True))
        return 0
    if args.cmd == "quarantine":
        print(json.dumps(quarantine_policy(snap, reason=args.reason), indent=2, sort_keys=True))
        return 0
    if args.cmd == "emit-settings":
        print(json.dumps(emit_session_settings(snap, args.session_id, include_budget=bool(args.include_budget)), indent=2, sort_keys=True))
        return 0
    if args.cmd == "build":
        import measure  # noqa: PLC0415
        print(json.dumps(build_and_publish_from_facade(measure), indent=2, sort_keys=True))
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
