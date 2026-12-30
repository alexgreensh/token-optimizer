#!/usr/bin/env python3
"""Honest launch-env delivery and receipt state machine for cohort cache-TTL policy.

Claude Code reads `CLAUDE_CODE_PROMPT_CACHE_TTL`, `ENABLE_PROMPT_CACHING_1H`, and
`FORCE_PROMPT_CACHING_5M` at process launch, while `promptCacheTtl` in `settings.json`
is global. A per-session cohort TTL choice can therefore ONLY be applied where Token
Optimizer controls the launch environment (headless runners, delegated runs, scheduled
jobs, or subagent launchers invoked through TO's launch API / CLI), and ONLY for the
bounded cohorts supported by causal replay (`bounded_automated_job`, `tool_heavy_burst`).

This module:
  1. Never writes `promptCacheTtl` or any global main-session lifetime to `settings.json`.
  2. Never applies `5m` to `interactive` or `resumed` cohorts, `--resume`/`--continue`/
     `--fork-session` invocations, Keep-Warm pings, holdout A/B trials, non-Claude
     runtimes, or launches with an existing explicit override.
  3. Maintains a single-writer, crash-consistent launch receipt store at
     `SNAPSHOT_DIR/cache-ttl-cohorts/launches.json` with an explicit state machine:
       LAUNCHED -> LAUNCHED | BOUND | CANCELED
       BOUND    -> BOUND | CREDITED
       CREDITED -> CREDITED
       CANCELED -> CANCELED
     All writes use `LeaseLock`, monotonic `generation`, `O_EXCL` temp (0o600),
     file `fsync`, atomic `os.replace`, and directory `fsync`.
  4. Proves whether a session actually had `CLAUDE_CODE_PROMPT_CACHE_TTL=5m` applied
     by TO so savings attribution records `tier="estimated"` ONLY for applied sessions
     and zero everywhere else.

Runs strictly off blocking hook hot paths (0 ms added hook latency).
Python 3.9+ stdlib only.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import sqlite3
import subprocess
import sys
import time
from typing import Any, Mapping, Optional, Sequence

ENV_CLAUDE_TTL = "CLAUDE_CODE_PROMPT_CACHE_TTL"
ENV_APPLIED_TTL = "TOKEN_OPTIMIZER_COHORT_TTL_APPLIED"
ENV_APPLIED_COHORT = "TOKEN_OPTIMIZER_COHORT_TTL_COHORT"
ENV_LAUNCH_ID = "TOKEN_OPTIMIZER_COHORT_TTL_LAUNCH_ID"
ENV_LAUNCH_SURFACE = "TOKEN_OPTIMIZER_COHORT_TTL_SURFACE"
ENV_KEEPWARM_PING = "TOKEN_OPTIMIZER_KEEPWARM_PING"
ENV_HOLDOUT_JOB = "TOKEN_OPTIMIZER_HOLDOUT_JOB"

PROVENANCE_ENV_KEYS: tuple[str, ...] = (
    ENV_APPLIED_TTL,
    ENV_APPLIED_COHORT,
    ENV_LAUNCH_ID,
    ENV_LAUNCH_SURFACE,
)

BOUNDED_DELIVERABLE_COHORTS = frozenset({"bounded_automated_job", "tool_heavy_burst"})
SURFACE_ALIASES: dict[str, str] = {
    "headless": "headless_runner",
    "headless_runner": "headless_runner",
    "delegated": "delegated_launch",
    "delegated_launch": "delegated_launch",
    "scheduled": "scheduled_job",
    "scheduled_job": "scheduled_job",
    "subagent": "subagent_launch",
    "subagent_launch": "subagent_launch",
}
VALID_SURFACES = frozenset(SURFACE_ALIASES.values())

STATE_LAUNCHED = "LAUNCHED"
STATE_BOUND = "BOUND"
STATE_CREDITED = "CREDITED"
STATE_CANCELED = "CANCELED"
DURABLE_LAUNCH_STATES = frozenset({
    STATE_LAUNCHED, STATE_BOUND, STATE_CREDITED, STATE_CANCELED,
})
CREDITABLE_LAUNCH_STATES = frozenset({STATE_BOUND, STATE_CREDITED})
ALLOWED_LAUNCH_TRANSITIONS: dict[str, frozenset[str]] = {
    STATE_LAUNCHED: frozenset({STATE_LAUNCHED, STATE_BOUND, STATE_CANCELED}),
    STATE_BOUND: frozenset({STATE_BOUND, STATE_CREDITED}),
    STATE_CREDITED: frozenset({STATE_CREDITED}),
    STATE_CANCELED: frozenset({STATE_CANCELED}),
}

SCHEMA_VERSION = 1
MAX_LAUNCH_RECEIPTS = 1000
LAUNCH_FILE_CAP_BYTES = 2_000_000
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{4,96}$")
_LONG_RESUMED_FLAGS = frozenset({"--resume", "--continue", "--fork-session"})
_CLAUDE_SHORT_RESUMED_FLAGS = frozenset({"-r", "-c"})
_CLAUDE_BIN_NAMES = frozenset({"claude", "claude.exe"})
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_EVENT_CACHE_TTL = "cache_ttl_policy_estimated"


class InvalidLaunchStateTransition(ValueError):
    """Raised when a launch receipt transition or generation update is illegal."""


def launches_dir(snapshot_dir: Path) -> Path:
    return Path(snapshot_dir) / "cache-ttl-cohorts"


def launches_path(snapshot_dir: Path) -> Path:
    return launches_dir(snapshot_dir) / "launches.json"


def _fsync_dir(directory: Path) -> None:
    if os.name != "posix":
        return
    try:
        fd = os.open(str(directory), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _sweep_orphan_writing(directory: Path) -> None:
    try:
        from _measure.lease_candidate_cleanup import owner_is_gone
    except Exception:
        return
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if not (entry.name.startswith(".launches-") and entry.name.endswith(".writing")):
                    continue
                parts = entry.name.split(".")
                if len(parts) >= 3 and parts[-2].isdigit():
                    try:
                        if entry.is_file(follow_symlinks=False) and owner_is_gone(int(parts[-2])):
                            os.unlink(entry.path)
                    except OSError:
                        pass
    except OSError:
        pass


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    """Crash-consistent atomic write: O_EXCL temp(0600) -> flush -> fsync -> replace -> dir fsync."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.parent / f".launches-{secrets.token_hex(6)}.{os.getpid()}.writing"
    raw = (json.dumps(payload, separators=(",", ":"), sort_keys=True) + "\n").encode("utf-8")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    replaced = False
    try:
        with os.fdopen(fd, "wb") as handle:
            if hasattr(os, "fchmod"):
                os.fchmod(handle.fileno(), 0o600)
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(str(tmp), str(path))
        replaced = True
        _fsync_dir(path.parent)
    finally:
        if not replaced:
            try:
                tmp.unlink()
            except OSError:
                pass


def _read_json_safe(path: Path) -> Optional[dict[str, Any]]:
    try:
        if path.is_symlink():
            return None
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return None
    try:
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            if os.fstat(handle.fileno()).st_size > LAUNCH_FILE_CAP_BYTES:
                return None
            data = json.load(handle)
    except (OSError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _acquire_lock(snapshot_dir: Path, acquire_timeout: float = 0.05):
    from hook_runtime import LeaseLock
    ldir = launches_dir(snapshot_dir)
    ldir.mkdir(mode=0o700, parents=True, exist_ok=True)
    return LeaseLock(ldir / ".launches.lease", acquire_timeout=acquire_timeout, reclaim_released=True)


def _empty_store() -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "generation": 0,
        "launches": {},
        "session_index": {},
        "updated_at": 0.0,
    }


def _validate_receipt(rec: Any) -> bool:
    if not isinstance(rec, dict):
        return False
    state, cohort = rec.get("state"), rec.get("cohort")
    if not isinstance(state, str) or state not in DURABLE_LAUNCH_STATES:
        return False
    if not isinstance(cohort, str) or cohort not in BOUNDED_DELIVERABLE_COHORTS:
        return False
    if rec.get("applied_ttl") != "5m" or rec.get("env_var") != ENV_CLAUDE_TTL:
        return False
    lid = rec.get("launch_id")
    if not isinstance(lid, str) or not _SAFE_ID_RE.fullmatch(lid):
        return False
    if state in CREDITABLE_LAUNCH_STATES:
        sid = rec.get("session_id")
        if not isinstance(sid, str) or not sid.strip():
            return False
    return True


def load_launches(snapshot_dir: Path) -> tuple[Optional[dict[str, Any]], str]:
    """Read and validate durable launch receipt store fail-closed."""
    path = launches_path(snapshot_dir)
    try:
        if path.is_symlink():
            return None, "symlink_rejected"
        if not path.exists():
            return _empty_store(), "absent"
    except OSError:
        return None, "unreadable"

    raw = _read_json_safe(path)
    if raw is None:
        return None, "corrupt"
    gen = raw.get("generation")
    if not isinstance(gen, int) or isinstance(gen, bool) or gen < 0:
        return None, "invalid_generation"
    launches = raw.get("launches")
    s_idx = raw.get("session_index")
    if not isinstance(launches, dict) or not isinstance(s_idx, dict):
        return None, "invalid_structure"
    for lid, rec in launches.items():
        if not isinstance(lid, str) or not _validate_receipt(rec) or rec.get("launch_id") != lid:
            return None, "invalid_receipt"
    for sid, lid in s_idx.items():
        if not isinstance(sid, str) or not isinstance(lid, str) or lid not in launches:
            return None, "invalid_session_index"
    return raw, "ok"


def _validate_transition(cur_state: str, next_state: str, cur_gen: int, next_gen: int) -> None:
    if cur_state not in DURABLE_LAUNCH_STATES or next_state not in DURABLE_LAUNCH_STATES:
        raise InvalidLaunchStateTransition(f"unknown launch state: {cur_state!r} -> {next_state!r}")
    if next_state not in ALLOWED_LAUNCH_TRANSITIONS.get(cur_state, frozenset()):
        raise InvalidLaunchStateTransition(f"disallowed launch transition: {cur_state} -> {next_state}")
    if next_gen <= cur_gen:
        raise InvalidLaunchStateTransition(f"generation rollback: {next_gen} <= {cur_gen}")


def _prune_store_in_place(store: dict[str, Any]) -> None:
    launches = store["launches"]
    if len(launches) <= MAX_LAUNCH_RECEIPTS:
        return
    # Evict oldest non-bound/canceled entries first, then oldest entries overall.
    order = sorted(
        launches.items(),
        key=lambda kv: (
            0 if kv[1].get("state") == STATE_CANCELED else (1 if kv[1].get("state") == STATE_LAUNCHED else 2),
            float(kv[1].get("created_at") or 0.0),
            kv[0],
        ),
    )
    drop_n = len(launches) - MAX_LAUNCH_RECEIPTS
    for lid, rec in order[:drop_n]:
        sid = rec.get("session_id")
        if isinstance(sid, str) and store["session_index"].get(sid) == lid:
            store["session_index"].pop(sid, None)
        launches.pop(lid, None)


def _normalize_surface(surface: Optional[str]) -> Optional[str]:
    if not isinstance(surface, str):
        return None
    return SURFACE_ALIASES.get(surface.strip().lower())


def _extract_session_id_from_argv(argv: Optional[Sequence[str]]) -> Optional[str]:
    if not argv:
        return None
    items = [str(a) for a in argv]
    for idx, arg in enumerate(items):
        if arg == "--session-id" and idx + 1 < len(items):
            cand = items[idx + 1].strip()
            return cand or None
        if arg.startswith("--session-id="):
            cand = arg.split("=", 1)[1].strip()
            return cand or None
    return None


def _command_exclusion_reason(argv: Optional[Sequence[str]], env: Mapping[str, str]) -> Optional[str]:
    if str(env.get(ENV_KEEPWARM_PING) or "").strip():
        return "keepwarm_ping_excluded"
    if str(env.get(ENV_HOLDOUT_JOB) or "").strip():
        return "holdout_trial_excluded"
    if argv:
        items = [str(raw).strip() for raw in argv]
        is_claude_bin = bool(items) and Path(items[0]).name.lower() in _CLAUDE_BIN_NAMES
        for tok in items[1:]:
            if tok in _LONG_RESUMED_FLAGS or tok.startswith("--resume=") or tok.startswith("--continue="):
                return "resumed_command_excluded"
            if is_claude_bin and tok in _CLAUDE_SHORT_RESUMED_FLAGS:
                return "resumed_command_excluded"
    return None


def _new_launch_id() -> str:
    return "ttl_" + secrets.token_hex(12)


def _clean_env_copy(base_env: Optional[Mapping[str, str]]) -> dict[str, str]:
    src = os.environ if base_env is None else base_env
    out = {str(k): str(v) for k, v in src.items()}
    for key in PROVENANCE_ENV_KEYS:
        out.pop(key, None)
    return out


def prepare_launch_env(
    *,
    cohort: str,
    snapshot_dir: Path,
    base_env: Optional[Mapping[str, str]] = None,
    launch_surface: str = "headless_runner",
    session_id: Optional[str] = None,
    launch_id: Optional[str] = None,
    argv: Optional[Sequence[str]] = None,
    config_path: Optional[Path] = None,
    user_settings_path: Optional[Path] = None,
    external_settings_paths: Sequence[Path] = (),
    billing_mode: str = "subscription",
    runtime: str = "claude",
    commit_receipt: bool = True,
    now: Optional[float] = None,
) -> dict[str, Any]:
    """Compute per-launch env for a TO-controlled Claude run and persist proof receipt.

    Applies `CLAUDE_CODE_PROMPT_CACHE_TTL=5m` ONLY when:
      - `runtime == "claude"` and `launch_surface` is valid,
      - launch is not a Keep-Warm ping, holdout trial, or `--resume`/`--continue`/`--fork-session`,
      - `cohort` is in `BOUNDED_DELIVERABLE_COHORTS` (`bounded_automated_job`, `tool_heavy_burst`),
      - kill switch is ON, no explicit TTL override exists, settings are readable, and
      - `decide_prestart_ttl` returns `("5m", "ACTIVE_5M")` from matured cohort history.
    Never writes `settings.json`. Fails closed if receipt persistence fails.
    """
    import cache_ttl_cohorts as _cohorts
    import cache_ttl_policy as _policy

    src_env = os.environ if base_env is None else base_env
    out_env = _clean_env_copy(src_env)
    norm_surface = _normalize_surface(launch_surface)
    eff_sid = (str(session_id).strip() if session_id else "") or (_extract_session_id_from_argv(argv) or "")

    def _abstain(reason: str, *, ttl: str = "1h", state: str = _cohorts.STATE_OVERRIDDEN,
                 decision: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        return {
            "applied": False,
            "ttl": ttl,
            "state": state,
            "reason": reason,
            "cohort": cohort,
            "launch_surface": norm_surface or str(launch_surface),
            "launch_id": None,
            "session_id": eff_sid or None,
            "receipt_state": None,
            "env_updates": {},
            "env": out_env,
            "decision": decision,
            "settings_mutated": False,
        }

    if runtime != "claude":
        return _abstain("non_claude_runtime", ttl="automatic")
    if norm_surface is None:
        return _abstain("invalid_launch_surface")
    excl = _command_exclusion_reason(argv, src_env)
    if excl is not None:
        return _abstain(excl)
    if cohort not in BOUNDED_DELIVERABLE_COHORTS:
        return _abstain("non_bounded_cohort")

    controls = _policy.resolve_ttl_controls(
        env=src_env,
        user_settings_path=user_settings_path,
        external_settings_paths=external_settings_paths,
        billing_mode=billing_mode,
        runtime=runtime,
    )
    decision = _cohorts.decide_prestart_ttl(
        cohort=cohort,
        snapshot_dir=snapshot_dir,
        controls=controls,
        env=src_env,
        config_path=config_path,
    )
    if decision.get("recommended_ttl") != "5m" or decision.get("state") != _cohorts.STATE_ACTIVE_5M:
        return _abstain(
            str(decision.get("reason") or "abstain"),
            ttl=str(decision.get("recommended_ttl") or "1h"),
            state=str(decision.get("state") or _cohorts.STATE_OVERRIDDEN),
            decision=decision,
        )

    lid = str(launch_id).strip() if launch_id else _new_launch_id()
    if not _SAFE_ID_RE.fullmatch(lid):
        return _abstain("invalid_launch_id", decision=decision)

    receipt_state: Optional[str] = None
    now_s = time.time() if now is None else float(now)
    if commit_receipt:
        rec_res = _persist_launch_receipt(
            snapshot_dir,
            launch_id=lid,
            cohort=cohort,
            launch_surface=norm_surface,
            session_id=eff_sid or None,
            now_s=now_s,
        )
        if not rec_res.get("ok"):
            return _abstain(f"receipt_write_failed:{rec_res.get('reason')}", decision=decision)
        receipt_state = str(rec_res["state"])

    env_updates = {
        ENV_CLAUDE_TTL: "5m",
        ENV_APPLIED_TTL: "5m",
        ENV_APPLIED_COHORT: cohort,
        ENV_LAUNCH_ID: lid,
        ENV_LAUNCH_SURFACE: norm_surface,
    }
    out_env.update(env_updates)
    return {
        "applied": True,
        "ttl": "5m",
        "state": _cohorts.STATE_ACTIVE_5M,
        "reason": str(decision.get("reason") or "clears_1_5x_margin_and_bounds"),
        "cohort": cohort,
        "launch_surface": norm_surface,
        "launch_id": lid,
        "session_id": eff_sid or None,
        "receipt_state": receipt_state,
        "env_updates": env_updates,
        "env": out_env,
        "decision": decision,
        "settings_mutated": False,
    }


def _commit_store(snapshot_dir: Path, store: dict[str, Any], next_gen: int, now_s: float) -> None:
    store["generation"] = next_gen
    store["updated_at"] = now_s
    _atomic_write_json(launches_path(snapshot_dir), store)


def _persist_launch_receipt(
    snapshot_dir: Path, *, launch_id: str, cohort: str,
    launch_surface: str, session_id: Optional[str], now_s: float,
) -> dict[str, Any]:
    try:
        with _acquire_lock(snapshot_dir) as held:
            if not held:
                return {"ok": False, "reason": "lock_unavailable"}
            _sweep_orphan_writing(launches_dir(snapshot_dir))
            store, status = load_launches(snapshot_dir)
            if store is None or status not in ("ok", "absent"):
                return {"ok": False, "reason": status}
            existing = store["launches"].get(launch_id)
            if existing is not None:
                if existing.get("cohort") != cohort or existing.get("launch_surface") != launch_surface:
                    return {"ok": False, "reason": "launch_id_conflict"}
                if session_id and existing.get("state") == STATE_LAUNCHED:
                    if store["session_index"].get(session_id) not in (None, launch_id):
                        return {"ok": False, "reason": "session_already_bound"}
                    cur_gen = int(store["generation"])
                    _validate_transition(STATE_LAUNCHED, STATE_BOUND, cur_gen, cur_gen + 1)
                    existing.update(state=STATE_BOUND, session_id=session_id, bound_at=now_s)
                    store["session_index"][session_id] = launch_id
                    _commit_store(snapshot_dir, store, cur_gen + 1, now_s)
                elif session_id and existing.get("session_id") not in (None, session_id):
                    return {"ok": False, "reason": "session_mismatch"}
                return {"ok": True, "idempotent_hit": True, "state": existing["state"], "generation": int(store["generation"])}

            if session_id and store["session_index"].get(session_id) is not None:
                return {"ok": False, "reason": "session_already_bound"}
            next_gen = int(store["generation"]) + 1
            init_state = STATE_BOUND if session_id else STATE_LAUNCHED
            store["launches"][launch_id] = {
                "schema_version": SCHEMA_VERSION, "launch_id": launch_id, "state": init_state,
                "cohort": cohort, "applied_ttl": "5m", "env_var": ENV_CLAUDE_TTL,
                "launch_surface": launch_surface, "session_id": session_id,
                "created_at": now_s, "bound_at": now_s if session_id else None,
                "credited_at": None, "canceled_at": None, "cancel_reason": None,
            }
            if session_id:
                store["session_index"][session_id] = launch_id
            _prune_store_in_place(store)
            _commit_store(snapshot_dir, store, next_gen, now_s)
            return {"ok": True, "idempotent_hit": False, "state": init_state, "generation": next_gen}
    except (OSError, InvalidLaunchStateTransition) as exc:
        return {"ok": False, "reason": str(exc)}


def bind_launch_session(
    snapshot_dir: Path, *, launch_id: str, session_id: str, now: Optional[float] = None,
) -> dict[str, Any]:
    """Transition a durable LAUNCHED receipt to BOUND for a concrete session_id."""
    lid, sid = str(launch_id or "").strip(), str(session_id or "").strip()
    if not lid or not sid or not _SAFE_ID_RE.fullmatch(lid):
        return {"bound": False, "reason": "invalid_input"}
    now_s = time.time() if now is None else float(now)
    try:
        with _acquire_lock(snapshot_dir) as held:
            if not held:
                return {"bound": False, "reason": "lock_unavailable"}
            store, status = load_launches(snapshot_dir)
            if store is None or status != "ok":
                return {"bound": False, "reason": f"store_{status}"}
            rec = store["launches"].get(lid)
            if rec is None:
                return {"bound": False, "reason": "unknown_launch_id"}
            cur_state = rec["state"]
            if cur_state == STATE_CANCELED:
                return {"bound": False, "reason": "launch_canceled"}
            if cur_state in CREDITABLE_LAUNCH_STATES:
                if rec.get("session_id") == sid:
                    return {"bound": True, "idempotent_hit": True, "launch_id": lid,
                            "session_id": sid, "cohort": rec["cohort"], "state": cur_state,
                            "generation": int(store["generation"])}
                return {"bound": False, "reason": "session_mismatch"}
            if store["session_index"].get(sid) not in (None, lid):
                return {"bound": False, "reason": "session_already_bound"}
            cur_gen = int(store["generation"])
            next_gen = cur_gen + 1
            _validate_transition(cur_state, STATE_BOUND, cur_gen, next_gen)
            rec.update(state=STATE_BOUND, session_id=sid, bound_at=now_s)
            store["session_index"][sid] = lid
            _commit_store(snapshot_dir, store, next_gen, now_s)
            return {"bound": True, "idempotent_hit": False, "launch_id": lid,
                    "session_id": sid, "cohort": rec["cohort"], "state": STATE_BOUND,
                    "generation": next_gen}
    except (OSError, InvalidLaunchStateTransition) as exc:
        return {"bound": False, "reason": f"error:{exc}"}


def bind_from_env(
    snapshot_dir: Path, *, session_id: str, env: Optional[Mapping[str, str]] = None, now: Optional[float] = None,
) -> dict[str, Any]:
    """Bind a session from inherited TO launch env vars ONLY if a matching receipt exists."""
    env_map = os.environ if env is None else env
    lid = str(env_map.get(ENV_LAUNCH_ID) or "").strip()
    applied_ttl = str(env_map.get(ENV_APPLIED_TTL) or "").strip().lower()
    cohort = str(env_map.get(ENV_APPLIED_COHORT) or "").strip()
    if not lid or applied_ttl != "5m" or cohort not in BOUNDED_DELIVERABLE_COHORTS:
        return {"bound": False, "reason": "no_launch_env"}
    store, status = load_launches(snapshot_dir)
    if store is None or status != "ok":
        return {"bound": False, "reason": f"store_{status}"}
    rec = store["launches"].get(lid)
    if rec is None or rec.get("cohort") != cohort or rec.get("applied_ttl") != "5m":
        return {"bound": False, "reason": "unverified_launch_env"}
    return bind_launch_session(snapshot_dir, launch_id=lid, session_id=session_id, now=now)


def mark_launch_credited(
    snapshot_dir: Path, *, launch_id: str, session_id: str, now: Optional[float] = None,
) -> dict[str, Any]:
    """Transition BOUND -> CREDITED after savings row readback succeeds."""
    lid, sid = str(launch_id or "").strip(), str(session_id or "").strip()
    if not lid or not sid:
        return {"credited": False, "reason": "invalid_input"}
    now_s = time.time() if now is None else float(now)
    try:
        with _acquire_lock(snapshot_dir) as held:
            if not held:
                return {"credited": False, "reason": "lock_unavailable"}
            store, status = load_launches(snapshot_dir)
            if store is None or status != "ok":
                return {"credited": False, "reason": f"store_{status}"}
            rec = store["launches"].get(lid)
            if rec is None or rec.get("session_id") != sid:
                return {"credited": False, "reason": "receipt_mismatch"}
            cur_state = rec["state"]
            if cur_state == STATE_CREDITED:
                return {"credited": True, "idempotent_hit": True, "state": STATE_CREDITED, "generation": int(store["generation"])}
            cur_gen = int(store["generation"])
            next_gen = cur_gen + 1
            _validate_transition(cur_state, STATE_CREDITED, cur_gen, next_gen)
            rec.update(state=STATE_CREDITED, credited_at=now_s)
            _commit_store(snapshot_dir, store, next_gen, now_s)
            return {"credited": True, "idempotent_hit": False, "state": STATE_CREDITED, "generation": next_gen}
    except (OSError, InvalidLaunchStateTransition) as exc:
        return {"credited": False, "reason": f"error:{exc}"}


def cancel_launch(
    snapshot_dir: Path, *, launch_id: str, reason: str = "spawn_failed", now: Optional[float] = None,
) -> dict[str, Any]:
    """Transition LAUNCHED -> CANCELED when a child launch fails to start or aborts."""
    lid = str(launch_id or "").strip()
    if not lid:
        return {"canceled": False, "reason": "invalid_input"}
    now_s = time.time() if now is None else float(now)
    try:
        with _acquire_lock(snapshot_dir) as held:
            if not held:
                return {"canceled": False, "reason": "lock_unavailable"}
            store, status = load_launches(snapshot_dir)
            if store is None or status != "ok":
                return {"canceled": False, "reason": f"store_{status}"}
            rec = store["launches"].get(lid)
            if rec is None:
                return {"canceled": False, "reason": "unknown_launch_id"}
            cur_state = rec["state"]
            if cur_state == STATE_CANCELED:
                return {"canceled": True, "idempotent_hit": True, "state": STATE_CANCELED, "generation": int(store["generation"])}
            cur_gen = int(store["generation"])
            next_gen = cur_gen + 1
            _validate_transition(cur_state, STATE_CANCELED, cur_gen, next_gen)
            rec.update(state=STATE_CANCELED, canceled_at=now_s, cancel_reason=str(reason or "canceled")[:200])
            _commit_store(snapshot_dir, store, next_gen, now_s)
            return {"canceled": True, "idempotent_hit": False, "state": STATE_CANCELED, "generation": next_gen}
    except (OSError, InvalidLaunchStateTransition) as exc:
        return {"canceled": False, "reason": f"error:{exc}"}


def get_applied_launch_for_session(snapshot_dir: Path, session_id: str) -> Optional[dict[str, Any]]:
    """Fail-closed lookup of a verified TO-applied 5m launch receipt for `session_id`."""
    sid = str(session_id or "").strip()
    if not sid or snapshot_dir is None:
        return None
    store, status = load_launches(snapshot_dir)
    if store is None or status != "ok":
        return None
    lid = store["session_index"].get(sid)
    if not isinstance(lid, str):
        return None
    rec = store["launches"].get(lid)
    if not isinstance(rec, dict) or not _validate_receipt(rec):
        return None
    if rec.get("state") not in CREDITABLE_LAUNCH_STATES or rec.get("session_id") != sid:
        return None
    return dict(rec)


def verify_session_launch_applied(
    snapshot_dir: Optional[Path],
    session_id: str,
    *,
    cohort: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """Return the verified receipt iff TO set 5m env for `session_id` (and matching `cohort`)."""
    if snapshot_dir is None:
        return None
    rec = get_applied_launch_for_session(snapshot_dir, session_id)
    if rec is None:
        return None
    if cohort is not None and rec.get("cohort") != cohort:
        return None
    return rec


def is_valid_ttl_savings_detail(detail: Any) -> bool:
    """Canonical predicate: True iff a `cache_ttl_policy_estimated` row has valid applied proof."""
    if not isinstance(detail, Mapping):
        return False
    sub_lever = str(detail.get("sub_lever") or "")
    if sub_lever == "subagent_1h":
        return True
    if sub_lever == "cohort_5m":
        lid = detail.get("launch_id")
        return (
            detail.get("env_applied") is True
            and isinstance(lid, str)
            and bool(lid.strip())
            and detail.get("cohort") in BOUNDED_DELIVERABLE_COHORTS
        )
    return False


def purge_unapplied_cohort_credits(conn: sqlite3.Connection) -> dict[str, int]:
    """Remove any unapplied `cohort_5m` / `main_5m` / `main_1h` estimated TTL credit rows."""
    if not conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='savings_events'"
    ).fetchone():
        return {"deleted": 0, "remaining_unapplied": 0}
    rows = conn.execute(
        "SELECT id, detail FROM savings_events WHERE event_type = ?",
        (_EVENT_CACHE_TTL,),
    ).fetchall()
    bad_ids: list[int] = []
    for row_id, detail_raw in rows:
        parsed: Any = None
        if isinstance(detail_raw, str) and detail_raw.strip():
            try:
                parsed = json.loads(detail_raw)
            except ValueError:
                parsed = None
        if not is_valid_ttl_savings_detail(parsed):
            bad_ids.append(int(row_id))
    if not bad_ids:
        return {"deleted": 0, "remaining_unapplied": 0}
    deleted = 0
    for idx in range(0, len(bad_ids), 400):
        chunk = bad_ids[idx:idx + 400]
        marks = ",".join("?" for _ in chunk)
        cur = conn.execute(f"DELETE FROM savings_events WHERE id IN ({marks})", chunk)
        deleted += int(cur.rowcount or 0)
    conn.commit()
    rem = 0
    for _rid, detail_raw in conn.execute(
        "SELECT id, detail FROM savings_events WHERE event_type = ?",
        (_EVENT_CACHE_TTL,),
    ).fetchall():
        try:
            parsed = json.loads(detail_raw) if isinstance(detail_raw, str) else None
        except ValueError:
            parsed = None
        if not is_valid_ttl_savings_detail(parsed):
            rem += 1
    return {"deleted": deleted, "remaining_unapplied": rem}


def _extract_session_id_from_stdout(stdout: Optional[str]) -> Optional[str]:
    if not stdout or not isinstance(stdout, str):
        return None
    text = stdout.strip()
    if not text:
        return None
    for candidate in (text, text.splitlines()[-1]):
        try:
            parsed = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            sid = parsed.get("session_id")
            if isinstance(sid, str) and sid.strip():
                return sid.strip()
    return None


def run_launched_command(
    argv: Sequence[str],
    *,
    cohort: str,
    snapshot_dir: Path,
    base_env: Optional[Mapping[str, str]] = None,
    launch_surface: str = "headless_runner",
    session_id: Optional[str] = None,
    launch_id: Optional[str] = None,
    config_path: Optional[Path] = None,
    user_settings_path: Optional[Path] = None,
    external_settings_paths: Sequence[Path] = (),
    billing_mode: str = "subscription",
    runtime: str = "claude",
    cwd: Optional[Path] = None,
    capture_output: bool = False,
    timeout: Optional[float] = None,
    runner=None,
) -> dict[str, Any]:
    """Launch a TO-controlled headless/delegated/scheduled command with cohort TTL env."""
    cmd = [str(a) for a in argv]
    if not cmd:
        raise ValueError("argv must contain a command to launch")
    prep = prepare_launch_env(
        cohort=cohort,
        snapshot_dir=snapshot_dir,
        base_env=base_env,
        launch_surface=launch_surface,
        session_id=session_id,
        launch_id=launch_id,
        argv=cmd,
        config_path=config_path,
        user_settings_path=user_settings_path,
        external_settings_paths=external_settings_paths,
        billing_mode=billing_mode,
        runtime=runtime,
        commit_receipt=True,
    )
    try:
        if runner is not None:
            proc = runner(cmd, prep["env"], cwd, timeout)
        else:
            proc = subprocess.run(
                cmd,
                cwd=str(cwd) if cwd is not None else None,
                env=prep["env"],
                capture_output=capture_output,
                text=capture_output,
                encoding="utf-8" if capture_output else None,
                errors="replace" if capture_output else None,
                timeout=timeout,
                creationflags=_NO_WINDOW,
            )
    except (OSError, subprocess.TimeoutExpired) as exc:
        if prep["applied"] and prep["launch_id"] and prep["receipt_state"] == STATE_LAUNCHED:
            cancel_launch(snapshot_dir, launch_id=prep["launch_id"], reason=type(exc).__name__)
        raise

    out_sid = prep["session_id"]
    receipt_state = prep["receipt_state"]
    stdout_val = getattr(proc, "stdout", None)
    stderr_val = getattr(proc, "stderr", None)
    if prep["applied"] and prep["launch_id"] and not out_sid and isinstance(stdout_val, str):
        parsed_sid = _extract_session_id_from_stdout(stdout_val)
        if parsed_sid:
            bres = bind_launch_session(snapshot_dir, launch_id=prep["launch_id"], session_id=parsed_sid)
            if bres.get("bound"):
                out_sid = parsed_sid
                receipt_state = bres.get("state")

    return {
        "returncode": int(getattr(proc, "returncode", 1)),
        "applied": prep["applied"],
        "ttl": prep["ttl"],
        "state": prep["state"],
        "reason": prep["reason"],
        "cohort": cohort,
        "launch_surface": prep["launch_surface"],
        "launch_id": prep["launch_id"],
        "session_id": out_sid,
        "receipt_state": receipt_state,
        "env_updates": prep["env_updates"],
        "stdout": stdout_val,
        "stderr": stderr_val,
        "settings_mutated": False,
    }


def _resolve_cli_paths(facade=None) -> tuple[Path, Optional[Path], Optional[Path], str, str]:
    if facade is not None:
        snap = Path(facade.SNAPSHOT_DIR)
        cfg = snap / "config.json"
        settings = Path(facade.SETTINGS_PATH) if getattr(facade, "SETTINGS_PATH", None) else None
        try:
            runtime = str(facade.detect_runtime() or "claude")
        except Exception:
            runtime = "claude"
        try:
            billing = str(facade.keepwarm_billing_mode() or "subscription")
        except Exception:
            billing = "subscription"
        return snap, cfg, settings, billing, runtime
    from plugin_env import resolve_snapshot_dir
    snap = Path(resolve_snapshot_dir())
    cfg = snap / "config.json"
    claude_dir = Path(os.environ.get("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude"))
    settings = claude_dir / "settings.json"
    runtime = str(os.environ.get("TOKEN_OPTIMIZER_RUNTIME") or "claude").strip().lower() or "claude"
    return snap, cfg, settings, "subscription", runtime


def cli_cohort_purge_unapplied(argv: Sequence[str], facade) -> int:
    """CLI handler for `measure.py cohort-purge-unapplied`. Unknown options delete nothing."""
    parser = argparse.ArgumentParser(prog="measure.py cohort-purge-unapplied", allow_abbrev=False)
    parser.add_argument("--json", action="store_true", dest="as_json")
    parser.add_argument("--quiet", action="store_true")
    opts = parser.parse_args(list(argv))
    conn = facade._init_trends_db()
    try:
        res = purge_unapplied_cohort_credits(conn)
    finally:
        conn.close()
    if opts.as_json:
        print(json.dumps(res, indent=2, sort_keys=True))
    elif not opts.quiet:
        print(f"Purged {res['deleted']} unapplied TTL credit row(s); remaining unapplied: {res['remaining_unapplied']}.")
    return 0


def cli_cohort_env(argv: Sequence[str], facade=None) -> int:
    """CLI handler for `measure.py cohort-env` (env emission for schedulers/runners)."""
    parser = argparse.ArgumentParser(prog="measure.py cohort-env", allow_abbrev=False)
    parser.add_argument("--cohort", required=True)
    parser.add_argument("--surface", default="scheduled_job")
    parser.add_argument("--session-id", default=None)
    parser.add_argument("--launch-id", default=None)
    parser.add_argument("--commit", action="store_true")
    parser.add_argument("--json", action="store_true", dest="as_json")
    opts = parser.parse_args(list(argv))
    snap, cfg, settings, billing, runtime = _resolve_cli_paths(facade)
    res = prepare_launch_env(
        cohort=opts.cohort,
        snapshot_dir=snap,
        base_env=os.environ,
        launch_surface=opts.surface,
        session_id=opts.session_id,
        launch_id=opts.launch_id,
        config_path=cfg,
        user_settings_path=settings,
        billing_mode=billing,
        runtime=runtime,
        commit_receipt=bool(opts.commit),
    )
    if opts.as_json:
        out = {k: v for k, v in res.items() if k != "env"}
        sys.stdout.write(json.dumps(out, indent=2, sort_keys=True) + "\n")
    else:
        for k, v in sorted(res["env_updates"].items()):
            sys.stdout.write(f"export {k}={shlex.quote(v)}\n")
    return 0


def cli_cohort_launch(argv: Sequence[str], facade=None) -> int:
    """CLI handler for `measure.py cohort-launch --cohort <c> -- <cmd...>`."""
    args = list(argv)
    sep = args.index("--") if "--" in args else len(args)
    parser = argparse.ArgumentParser(prog="measure.py cohort-launch", allow_abbrev=False)
    parser.add_argument("--cohort", required=True)
    parser.add_argument("--surface", default="headless_runner")
    parser.add_argument("--session-id", default=None)
    parser.add_argument("--launch-id", default=None)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--json", action="store_true", dest="as_json")
    opts = parser.parse_args(args[:sep])
    cmd = args[sep + 1:]
    if not cmd:
        sys.stderr.write("cohort-launch error: supply the command to launch after --\n")
        return 2
    snap, cfg, settings, billing, runtime = _resolve_cli_paths(facade)
    if opts.dry_run:
        res = prepare_launch_env(
            cohort=opts.cohort,
            snapshot_dir=snap,
            base_env=os.environ,
            launch_surface=opts.surface,
            session_id=opts.session_id,
            launch_id=opts.launch_id,
            argv=cmd,
            config_path=cfg,
            user_settings_path=settings,
            billing_mode=billing,
            runtime=runtime,
            commit_receipt=False,
        )
        out = {k: v for k, v in res.items() if k != "env"}
        out["dry_run"] = True
        sys.stdout.write(json.dumps(out, indent=2, sort_keys=True) + "\n")
        return 0
    try:
        res = run_launched_command(
            cmd,
            cohort=opts.cohort,
            snapshot_dir=snap,
            base_env=os.environ,
            launch_surface=opts.surface,
            session_id=opts.session_id,
            launch_id=opts.launch_id,
            config_path=cfg,
            user_settings_path=settings,
            billing_mode=billing,
            runtime=runtime,
            capture_output=bool(opts.as_json),
        )
    except OSError as exc:
        sys.stderr.write(f"cohort-launch failed: {exc}\n")
        return 127
    if opts.as_json:
        sys.stdout.write(json.dumps(res, indent=2, sort_keys=True) + "\n")
    return int(res["returncode"])
