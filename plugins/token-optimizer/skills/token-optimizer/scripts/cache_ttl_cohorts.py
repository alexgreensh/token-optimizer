#!/usr/bin/env python3
"""Causal pre-start cohort cache-lifetime policy with explicit state machine.

Decides 5-minute vs 1-hour cache lifetime BEFORE each session or segment starts,
using ONLY matured historical observations (`end_ts + 3600 <= now`) stratified by
4 disjoint cohorts:
  - `bounded_automated_job`
  - `tool_heavy_burst`
  - `resumed`
  - `interactive`

Economic rule (same as `scripts/oracle_cache_ttl_causal.py`, which still assumes 0.1x reads):
  saved write premium > 1.5 * cost of lost reads, both at the card of the model that ran
  + one-sided 95% LCB on per-segment margin-adjusted surplus > 0
  + Wilson 95% UCB pause-risk bound clears 1.5x margin
  + default 1h on doubt, explicit overrides always win, kill switch default OFF.

Explicit state machine (SNAPSHOT_DIR/cache-ttl-cohorts/state.json):
  Named durable states per cohort:
    COLD_START -> COLD_START | PROBING_1H | ACTIVE_5M | SHUTOFF
    PROBING_1H -> PROBING_1H | ACTIVE_5M | SHUTOFF
    ACTIVE_5M  -> ACTIVE_5M | PROBING_1H | SHUTOFF
    SHUTOFF    -> SHUTOFF | COLD_START (explicit manual reset only)
  Runtime view state when kill switch is off or explicit override is active:
    OVERRIDDEN (never mutates durable history).

Invariants:
  - Single writer via `LeaseLock`; crash-consistent temp(0600) + fsync + replace + dir fsync.
  - Monotonically increasing `generation`; stale generations rejected.
  - Idempotent observation ingestion via deterministic `segment_id`.
  - Pending observations never enter mature stats before `end_ts + 3600`.
  - Fail-closed on corrupt/missing/symlink state -> defaults to `1h`.
  - Pre-start decision reads only the tiny state file (<= 1 ms, zero SQLite/network).

Python 3.9+ stdlib only. Lives outside `_measure/` mandatory hook bytecode sources.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import tempfile
import time
from typing import Any, Mapping, Optional, Sequence

from price_ratios import prices

TTL_5M_SECONDS = 300.0
TTL_1H_SECONDS = 3600.0
COHORT_EV_MARGIN = 1.5
WILSON_Z_95 = 1.6448536269514722

COHORT_BOUNDED_AUTOMATED = "bounded_automated_job"
COHORT_INTERACTIVE = "interactive"
COHORT_RESUMED = "resumed"
COHORT_TOOL_HEAVY_BURST = "tool_heavy_burst"
COHORT_NAMES: tuple[str, ...] = (
    COHORT_BOUNDED_AUTOMATED,
    COHORT_INTERACTIVE,
    COHORT_RESUMED,
    COHORT_TOOL_HEAVY_BURST,
)

STATE_COLD_START = "COLD_START"
STATE_PROBING_1H = "PROBING_1H"
STATE_ACTIVE_5M = "ACTIVE_5M"
STATE_SHUTOFF = "SHUTOFF"
STATE_OVERRIDDEN = "OVERRIDDEN"

DURABLE_STATES = frozenset({STATE_COLD_START, STATE_PROBING_1H, STATE_ACTIVE_5M, STATE_SHUTOFF})
VALID_STATES = DURABLE_STATES | {STATE_OVERRIDDEN}
ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    # A 5m session can end after its cohort left ACTIVE_5M (dropped back, or was reset): its loss still shuts off.
    STATE_COLD_START: frozenset({STATE_COLD_START, STATE_PROBING_1H, STATE_ACTIVE_5M, STATE_SHUTOFF}),
    STATE_PROBING_1H: frozenset({STATE_PROBING_1H, STATE_ACTIVE_5M, STATE_SHUTOFF}),
    STATE_ACTIVE_5M: frozenset({STATE_ACTIVE_5M, STATE_PROBING_1H, STATE_SHUTOFF}),
    STATE_SHUTOFF: frozenset({STATE_SHUTOFF, STATE_COLD_START}),
}

ENV_KILL_SWITCH = "TOKEN_OPTIMIZER_CACHE_TTL_COHORT"
CONFIG_KILL_SWITCH_KEY = "cache_ttl_cohort_mode"
COHORT_MIN_MATURE_SEGMENTS = 5
MAX_MATURE_HISTORY_PER_COHORT = 200
MAX_SEEN_SEGMENT_IDS = 512
STATE_FILE_CAP_BYTES = 2_000_000
EVENT_CACHE_TTL = "cache_ttl_policy_estimated"
ORIGIN = "lever_savings"

_TRUTHY_ENV = frozenset({"1", "true", "on", "yes"})
_FALSEY_ENV = frozenset({"0", "false", "off", "no"})


class InvalidStateTransition(ValueError):
    """Raised when a cohort cache-TTL state transition violates the explicit state machine."""


def _nonneg_int(val: Any) -> int:
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val) or val < 0:
        return 0
    return int(val)


def _finite_float(val: Any) -> Optional[float]:
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
        return None
    return float(val)


def _wilson_upper_bound(successes: int, trials: int, z: float = WILSON_Z_95) -> float:
    if trials <= 0 or successes < 0 or successes > trials:
        return 1.0
    p = successes / float(trials)
    z2 = z * z
    n = float(trials)
    denom = 1.0 + z2 / n
    center = p + z2 / (2.0 * n)
    radius = z * math.sqrt((p * (1.0 - p) / n) + (z2 / (4.0 * n * n)))
    return min(1.0, (center + radius) / denom)


def _validate_transition(
    current_state: str,
    next_state: str,
    current_gen: int,
    next_gen: int,
    *,
    explicit_reset: bool = False,
) -> None:
    if current_state not in DURABLE_STATES or next_state not in DURABLE_STATES:
        raise InvalidStateTransition(f"unknown cohort state: {current_state!r} -> {next_state!r}")
    if current_state == STATE_SHUTOFF and next_state == STATE_COLD_START and not explicit_reset:
        raise InvalidStateTransition("SHUTOFF -> COLD_START requires explicit manual reset")
    if next_state not in ALLOWED_TRANSITIONS.get(current_state, frozenset()):
        raise InvalidStateTransition(f"disallowed cohort transition: {current_state} -> {next_state}")
    if next_gen <= current_gen:
        raise InvalidStateTransition(f"generation rollback: {next_gen} <= {current_gen}")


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


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    """Crash-consistent atomic write: mkstemp(0o600) -> flush -> fsync -> replace -> dir fsync."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".cohort-ttl-", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    replaced = False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            if hasattr(os, "fchmod"):
                os.fchmod(handle.fileno(), 0o600)
            json.dump(payload, handle, separators=(",", ":"), sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, str(path))
        replaced = True
        _fsync_dir(path.parent)
    finally:
        if not replaced:
            tmp_path.unlink(missing_ok=True)


def _read_json_safe(path: Path) -> Optional[dict[str, Any]]:
    try:
        if path.is_symlink():
            return None
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return None
    try:
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            if os.fstat(handle.fileno()).st_size > STATE_FILE_CAP_BYTES:
                return None
            data = json.load(handle)
    except (OSError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _state_dir(snapshot_dir: Path) -> Path:
    return Path(snapshot_dir) / "cache-ttl-cohorts"


def state_path(snapshot_dir: Path) -> Path:
    return _state_dir(snapshot_dir) / "state.json"


def _acquire_lock(snapshot_dir: Path, acquire_timeout: float = 0.05):
    from hook_runtime import LeaseLock
    sdir = _state_dir(snapshot_dir)
    sdir.mkdir(mode=0o700, parents=True, exist_ok=True)
    return LeaseLock(sdir / ".cohort.lease", acquire_timeout=acquire_timeout, reclaim_released=True)


def _empty_cohort_entry() -> dict[str, Any]:
    return {
        "state": STATE_COLD_START,
        "shutoff": False,
        "shutoff_at": None,
        "mature_5m_segments": 0,
        "mature_5m_net_units": 0.0,
        "mature_obs": [],
    }


def _empty_state() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "generation": 0,
        "cohorts": {c: _empty_cohort_entry() for c in COHORT_NAMES},
        "pending": [],
        "seen_segment_ids": [],
        "updated_at": 0.0,
    }


def load_state(snapshot_dir: Path) -> tuple[Optional[dict[str, Any]], str]:
    """Read and validate durable cohort state fail-closed. Returns `(state_or_None, status)`."""
    path = state_path(snapshot_dir)
    try:
        if path.is_symlink():
            return None, "symlink_rejected"
        if not path.exists():
            return _empty_state(), "absent"
    except OSError:
        return None, "unreadable"

    raw = _read_json_safe(path)
    if raw is None:
        return None, "corrupt"
    gen = raw.get("generation")
    if not isinstance(gen, int) or isinstance(gen, bool) or gen < 0:
        return None, "invalid_generation"
    cohorts = raw.get("cohorts")
    if not isinstance(cohorts, dict):
        return None, "invalid_cohorts"
    for c in COHORT_NAMES:
        entry = cohorts.get(c)
        name = entry.get("state") if isinstance(entry, dict) else None
        if not isinstance(name, str) or name not in DURABLE_STATES:
            return None, f"invalid_cohort_state:{c}"
        if not isinstance(entry.get("mature_obs"), list):
            return None, f"invalid_mature_obs:{c}"
    if not isinstance(raw.get("pending"), list) or not isinstance(raw.get("seen_segment_ids"), list):
        return None, "invalid_queues"
    return raw, "ok"


def is_kill_switch_enabled(
    *,
    env: Optional[Mapping[str, str]] = None,
    config_path: Optional[Path] = None,
) -> bool:
    """Return True iff the cohort TTL policy kill switch is explicitly enabled (default False)."""
    env_map = os.environ if env is None else env
    raw_env = str(env_map.get(ENV_KILL_SWITCH) or "").strip().lower()
    if raw_env in _TRUTHY_ENV:
        return True
    if raw_env in _FALSEY_ENV:
        return False
    if config_path is not None:
        cfg = _read_json_safe(Path(config_path)) or {}
        val = str(cfg.get(CONFIG_KILL_SWITCH_KEY) or "").strip().lower()
        if val in _TRUTHY_ENV:
            return True
    return False


def classify_prestart_cohort(
    *,
    is_subagent: bool = False,
    is_automated_job: bool = False,
    is_resumed_segment: bool = False,
    is_tool_burst_hint: bool = False,
    post_compact_immediate: bool = False,
    prev_epoch_turns: int = 0,
    prev_epoch_tool_share: float = 0.0,
    prev_epoch_5_60_pauses: int = 0,
) -> str:
    """Classify a session/segment into 1 of 4 disjoint cohorts strictly BEFORE start."""
    if is_subagent or is_automated_job:
        return COHORT_BOUNDED_AUTOMATED
    if (
        post_compact_immediate
        and prev_epoch_turns >= 4
        and prev_epoch_tool_share >= 0.65
        and prev_epoch_5_60_pauses == 0
    ):
        return COHORT_TOOL_HEAVY_BURST
    if is_resumed_segment:
        return COHORT_RESUMED
    if is_tool_burst_hint:
        return COHORT_TOOL_HEAVY_BURST
    return COHORT_INTERACTIVE


def _prices(obs: Mapping[str, Any]) -> tuple[float, float]:
    """(what a written token saves at 5m, what a lost read costs) in millionths of a dollar.

    In dollars, because one cohort adds up segments of cheap and dear models."""
    price = prices(obs.get("model"), _nonneg_int(obs.get("at_risk_context")))
    return price.write_1h - price.write_5m, price.write_5m - price.read


def _eval_cohort_decision(
    entry: Mapping[str, Any],
    *,
    min_mature_segments: int = COHORT_MIN_MATURE_SEGMENTS,
    margin: float = COHORT_EV_MARGIN,
) -> tuple[str, str, str]:
    """Exact parity with `scripts/oracle_cache_ttl_causal.py::decide_cohort_ttl`."""
    m5_segs = _nonneg_int(entry.get("mature_5m_segments"))
    m5_net = float(_finite_float(entry.get("mature_5m_net_units")) or 0.0)
    if bool(entry.get("shutoff")) or entry.get("state") == STATE_SHUTOFF or (m5_segs >= 1 and m5_net < 0.0):
        return "1h", "cohort_shutoff_negative_net", STATE_SHUTOFF

    obs = [o for o in (entry.get("mature_obs") or []) if isinstance(o, Mapping)]
    n = len(obs)
    if n < max(1, int(min_mature_segments)):
        return "1h", "cold_start_default_1h", STATE_COLD_START

    total_w = sum(_nonneg_int(o.get("discounted_writes")) for o in obs)
    if total_w <= 0:
        return "1h", "zero_writes_default_1h", STATE_PROBING_1H

    gross_u = sum(_nonneg_int(o.get("discounted_writes")) * _prices(o)[0] for o in obs)
    loss_u = sum(_nonneg_int(o.get("extra_lost_reads")) * _prices(o)[1] for o in obs)
    if not (gross_u > margin * loss_u):
        return "1h", "below_margin_or_uncertain_default_1h", STATE_PROBING_1H

    surpluses = [
        _nonneg_int(o.get("discounted_writes")) * _prices(o)[0]
        - margin * _nonneg_int(o.get("extra_lost_reads")) * _prices(o)[1]
        for o in obs
    ]
    mean_s = sum(surpluses) / float(n)
    var_s = sum((x - mean_s) ** 2 for x in surpluses) / float(max(1, n - 1))
    lcb_s = mean_s - WILSON_Z_95 * math.sqrt(var_s / float(n))
    if lcb_s <= 0.0:
        return "1h", "below_margin_or_uncertain_default_1h", STATE_PROBING_1H

    paused_cnt = sum(1 for o in obs if bool(o.get("paused_5_60")))
    p_ucb = _wilson_upper_bound(paused_cnt, n)
    at_risk_u = sum(_nonneg_int(o.get("at_risk_context")) * _prices(o)[1] for o in obs)
    if not (gross_u / float(n) > margin * p_ucb * at_risk_u / float(n)):
        return "1h", "below_margin_or_uncertain_default_1h", STATE_PROBING_1H

    return "5m", "clears_1_5x_margin_and_bounds", STATE_ACTIVE_5M


def decide_prestart_ttl(
    *,
    cohort: str,
    snapshot_dir: Path,
    controls: Mapping[str, Any],
    env: Optional[Mapping[str, str]] = None,
    config_path: Optional[Path] = None,
    min_mature_segments: int = COHORT_MIN_MATURE_SEGMENTS,
    margin: float = COHORT_EV_MARGIN,
) -> dict[str, Any]:
    """Fast read-only pre-start TTL decision (<= 1 ms; zero SQLite, zero transcript scan).

    Precedence:
      1. Non-Claude runtime or unreadable settings -> abstain (`1h` / host default).
      2. Explicit override (`FORCE_PROMPT_CACHING_5M`, env var, external/user setting) -> wins!
      3. Global kill switch off (default) -> `1h` (`OVERRIDDEN`, `kill_switch_off`).
      4. Corrupt/symlink state -> fail-closed `1h` (`COLD_START`).
      5. Cohort shutoff / cold-start / economic 1.5x margin + bounds -> `5m` or `1h`.
    """
    eff_cohort = cohort if cohort in COHORT_NAMES else COHORT_INTERACTIVE
    runtime = str(controls.get("runtime") or "claude")
    main_ttl = str(controls.get("main_ttl") or "1h")
    main_src = str(controls.get("main_source") or "host_default")

    if runtime != "claude":
        return {
            "cohort": eff_cohort, "recommended_ttl": "automatic",
            "state": STATE_OVERRIDDEN, "reason": "non_claude_runtime",
            "kill_switch_enabled": False, "explicit_override_active": False,
        }
    if controls.get("settings_state") != "ok" or main_ttl == "unknown":
        return {
            "cohort": eff_cohort, "recommended_ttl": "1h",
            "state": STATE_OVERRIDDEN, "reason": "unknown_settings_or_env",
            "kill_switch_enabled": False, "explicit_override_active": True,
        }
    if bool(controls.get("force_5m_active")) or main_src != "host_default":
        return {
            "cohort": eff_cohort, "recommended_ttl": main_ttl,
            "state": STATE_OVERRIDDEN, "reason": f"explicit_override:{main_src}",
            "kill_switch_enabled": is_kill_switch_enabled(env=env, config_path=config_path),
            "explicit_override_active": True,
        }

    if main_ttl == "5m":  # API billing: nothing to change, so nothing to claim.
        return {
            "cohort": eff_cohort, "recommended_ttl": "5m",
            "state": STATE_OVERRIDDEN, "reason": "host_default_already_5m",
            "kill_switch_enabled": is_kill_switch_enabled(env=env, config_path=config_path),
            "explicit_override_active": False,
        }

    enabled = is_kill_switch_enabled(env=env, config_path=config_path)
    if not enabled:
        return {
            "cohort": eff_cohort, "recommended_ttl": "1h",
            "state": STATE_OVERRIDDEN, "reason": "kill_switch_off",
            "kill_switch_enabled": False, "explicit_override_active": False,
        }

    state, status = load_state(snapshot_dir)
    if state is None or status not in ("ok", "absent"):
        return {
            "cohort": eff_cohort, "recommended_ttl": "1h",
            "state": STATE_COLD_START, "reason": f"state_fail_closed:{status}",
            "kill_switch_enabled": True, "explicit_override_active": False,
        }

    entry = state["cohorts"][eff_cohort]
    ttl, reason, st = _eval_cohort_decision(
        entry, min_mature_segments=min_mature_segments, margin=margin,
    )
    return {
        "cohort": eff_cohort,
        "recommended_ttl": ttl,
        "state": st,
        "reason": reason,
        "kill_switch_enabled": True,
        "explicit_override_active": False,
        "mature_segments": len(entry.get("mature_obs") or []),
        "mature_5m_segments": _nonneg_int(entry.get("mature_5m_segments")),
        "mature_5m_net_units": round(float(_finite_float(entry.get("mature_5m_net_units")) or 0.0), 2),
        "shutoff": bool(entry.get("shutoff")) or st == STATE_SHUTOFF,
        "generation": int(state.get("generation") or 0),
    }


def make_segment_id(session_id: str, segment_index: int) -> str:
    raw = f"{session_id}:{int(segment_index)}".encode("utf-8", errors="replace")
    return hashlib.sha256(raw).hexdigest()[:24]


def _settle_pending_in_place(
    state: dict[str, Any],
    now_s: float,
    *,
    min_mature_segments: int = COHORT_MIN_MATURE_SEGMENTS,
    margin: float = COHORT_EV_MARGIN,
) -> dict[str, Any]:
    """Settle only observations with `mature_at <= now_s` and update cohort state machine."""
    still_pending: list[dict[str, Any]] = []
    settled_count = 0
    newly_shutoff: list[str] = []

    for item in state["pending"]:
        if not isinstance(item, dict):
            continue
        mature_at = _finite_float(item.get("mature_at"))
        coh = str(item.get("cohort") or "")
        if mature_at is None or coh not in COHORT_NAMES:
            continue
        if mature_at > now_s:
            still_pending.append(item)
            continue

        entry = state["cohorts"][coh]
        cur_state = entry["state"]
        obs_rec = {
            "segment_id": str(item.get("segment_id") or ""),
            "discounted_writes": _nonneg_int(item.get("discounted_writes")),
            "extra_lost_reads": _nonneg_int(item.get("extra_lost_reads")),
            "at_risk_context": _nonneg_int(item.get("at_risk_context")),
            "paused_5_60": bool(item.get("paused_5_60")),
        }
        if item.get("model"):
            obs_rec["model"] = str(item["model"])
        obs_list = list(entry.get("mature_obs") or [])
        obs_list.append(obs_rec)
        entry["mature_obs"] = obs_list[-MAX_MATURE_HISTORY_PER_COHORT:]

        if str(item.get("chosen_ttl") or "") == "5m":
            realized_net = (
                obs_rec["discounted_writes"] * _prices(obs_rec)[0]
                - obs_rec["extra_lost_reads"] * _prices(obs_rec)[1]
            )
            entry["mature_5m_segments"] = _nonneg_int(entry.get("mature_5m_segments")) + 1
            entry["mature_5m_net_units"] = round(
                float(_finite_float(entry.get("mature_5m_net_units")) or 0.0) + realized_net, 4
            )
            if entry["mature_5m_net_units"] < 0.0:
                entry["shutoff"] = True
                if entry.get("shutoff_at") is None:
                    entry["shutoff_at"] = now_s
                if cur_state != STATE_SHUTOFF:
                    newly_shutoff.append(coh)

        _ttl, _reason, next_state = _eval_cohort_decision(
            entry, min_mature_segments=min_mature_segments, margin=margin,
        )
        # Enforce sticky SHUTOFF (never auto-recovers without explicit manual reset).
        if cur_state == STATE_SHUTOFF or entry.get("shutoff"):
            next_state = STATE_SHUTOFF
        _validate_transition(cur_state, next_state, int(state["generation"]), int(state["generation"]) + 1)
        entry["state"] = next_state
        settled_count += 1

    state["pending"] = still_pending
    return {"settled": settled_count, "newly_shutoff": newly_shutoff}


def record_segment_observation(
    snapshot_dir: Path,
    *,
    session_id: str,
    segment_index: int,
    cohort: str,
    chosen_ttl: str,
    segment_end_ts: float,
    discounted_writes: int,
    extra_lost_reads: int,
    at_risk_context: int,
    paused_5_60: bool,
    unknown_gap_reads: int = 0,
    model: Optional[str] = None,
    now: Optional[float] = None,
    min_mature_segments: int = COHORT_MIN_MATURE_SEGMENTS,
    margin: float = COHORT_EV_MARGIN,
) -> dict[str, Any]:
    """Durably and idempotently record one completed segment (off-hot-path).

    Fails closed if cohort is invalid or lock cannot be acquired. Unknown-gap
    reads are folded conservatively into `extra_lost_reads`. Observation enters
    `pending` until `segment_end_ts + TTL_1H_SECONDS <= now`.
    """
    if cohort not in COHORT_NAMES or chosen_ttl not in ("5m", "1h") or not session_id:
        return {"recorded": False, "reason": "invalid_input"}
    end_ts = _finite_float(segment_end_ts)
    now_s = time.time() if now is None else _finite_float(now)
    if end_ts is None or now_s is None:
        return {"recorded": False, "reason": "invalid_timestamp"}

    seg_id = make_segment_id(session_id, segment_index)
    conservative_lost = _nonneg_int(extra_lost_reads) + _nonneg_int(unknown_gap_reads)
    try:
        with _acquire_lock(snapshot_dir) as held:
            if not held:
                return {"recorded": False, "reason": "lock_unavailable"}
            state, status = load_state(snapshot_dir)
            if state is None or status not in ("ok", "absent"):
                return {"recorded": False, "reason": f"corrupt_state:{status}"}
            seen = list(state.get("seen_segment_ids") or [])
            if seg_id in seen:
                return {
                    "recorded": False, "idempotent_hit": True,
                    "segment_id": seg_id, "generation": int(state["generation"]),
                }
            state["pending"].append({
                "segment_id": seg_id,
                "cohort": cohort,
                "chosen_ttl": chosen_ttl,
                "mature_at": end_ts + TTL_1H_SECONDS,
                "discounted_writes": _nonneg_int(discounted_writes),
                "extra_lost_reads": conservative_lost,
                "at_risk_context": _nonneg_int(at_risk_context),
                "paused_5_60": bool(paused_5_60 or unknown_gap_reads > 0),
                "model": str(model or ""),
            })
            seen.append(seg_id)
            state["seen_segment_ids"] = seen[-MAX_SEEN_SEGMENT_IDS:]
            settle_res = _settle_pending_in_place(
                state, now_s, min_mature_segments=min_mature_segments, margin=margin,
            )
            state["generation"] = int(state["generation"]) + 1
            state["updated_at"] = now_s
            _atomic_write_json(state_path(snapshot_dir), state)
            return {
                "recorded": True,
                "idempotent_hit": False,
                "segment_id": seg_id,
                "generation": int(state["generation"]),
                "settled": settle_res["settled"],
                "newly_shutoff": settle_res["newly_shutoff"],
                "cohort_state": state["cohorts"][cohort]["state"],
            }
    except (OSError, InvalidStateTransition) as exc:
        return {"recorded": False, "reason": f"error:{exc}"}


def settle_matured(
    snapshot_dir: Path,
    *,
    now: Optional[float] = None,
    min_mature_segments: int = COHORT_MIN_MATURE_SEGMENTS,
    margin: float = COHORT_EV_MARGIN,
) -> dict[str, Any]:
    """Explicitly settle any pending segment observations whose 1h window has closed."""
    now_s = time.time() if now is None else _finite_float(now)
    if now_s is None:
        return {"settled": 0, "newly_shutoff": [], "reason": "invalid_timestamp"}
    try:
        with _acquire_lock(snapshot_dir) as held:
            if not held:
                return {"settled": 0, "newly_shutoff": [], "reason": "lock_unavailable"}
            state, status = load_state(snapshot_dir)
            if state is None or status not in ("ok", "absent"):
                return {"settled": 0, "newly_shutoff": [], "reason": f"corrupt_state:{status}"}
            if not state["pending"]:
                return {"settled": 0, "newly_shutoff": [], "generation": int(state["generation"])}
            res = _settle_pending_in_place(
                state, now_s, min_mature_segments=min_mature_segments, margin=margin,
            )
            if res["settled"] > 0:
                state["generation"] = int(state["generation"]) + 1
                state["updated_at"] = now_s
                _atomic_write_json(state_path(snapshot_dir), state)
            return {
                "settled": res["settled"],
                "newly_shutoff": res["newly_shutoff"],
                "generation": int(state["generation"]),
            }
    except (OSError, InvalidStateTransition) as exc:
        return {"settled": 0, "newly_shutoff": [], "reason": f"error:{exc}"}


def reset_cohort_shutoff(snapshot_dir: Path, cohort: str, *, now: Optional[float] = None) -> dict[str, Any]:
    """Explicit manual reset of a cohort in SHUTOFF -> COLD_START (clears stale history)."""
    if cohort not in COHORT_NAMES:
        return {"reset": False, "reason": "invalid_cohort"}
    now_s = time.time() if now is None else float(now)
    try:
        with _acquire_lock(snapshot_dir) as held:
            if not held:
                return {"reset": False, "reason": "lock_unavailable"}
            state, status = load_state(snapshot_dir)
            if state is None or status not in ("ok", "absent"):
                return {"reset": False, "reason": f"corrupt_state:{status}"}
            cur_state = state["cohorts"][cohort]["state"]
            next_gen = int(state["generation"]) + 1
            _validate_transition(cur_state, STATE_COLD_START, int(state["generation"]), next_gen, explicit_reset=True)
            state["cohorts"][cohort] = _empty_cohort_entry()
            state["generation"] = next_gen
            state["updated_at"] = now_s
            _atomic_write_json(state_path(snapshot_dir), state)
            return {"reset": True, "cohort": cohort, "state": STATE_COLD_START, "generation": next_gen}
    except (OSError, InvalidStateTransition) as exc:
        return {"reset": False, "reason": f"error:{exc}"}


def summarize_cohorts(snapshot_dir: Path) -> dict[str, Any]:
    """Read-only snapshot of all 4 cohort states (fail-closed on corrupt state)."""
    state, status = load_state(snapshot_dir)
    if state is None or status not in ("ok", "absent"):
        return {
            "status": status, "generation": 0, "pending_count": 0,
            "cohorts": {c: {"state": STATE_COLD_START, "shutoff": False, "mature_segments": 0,
                            "mature_5m_segments": 0, "mature_5m_net_units": 0.0} for c in COHORT_NAMES},
            "shutoff_cohorts": [],
        }
    out_cohorts = {}
    shutoffs = []
    for c in COHORT_NAMES:
        e = state["cohorts"][c]
        is_off = bool(e.get("shutoff")) or e.get("state") == STATE_SHUTOFF
        if is_off:
            shutoffs.append(c)
        out_cohorts[c] = {
            "state": e["state"],
            "shutoff": is_off,
            "mature_segments": len(e.get("mature_obs") or []),
            "mature_5m_segments": _nonneg_int(e.get("mature_5m_segments")),
            "mature_5m_net_units": round(float(_finite_float(e.get("mature_5m_net_units")) or 0.0), 2),
        }
    return {
        "status": status,
        "generation": int(state.get("generation") or 0),
        "pending_count": len(state.get("pending") or []),
        "cohorts": out_cohorts,
        "shutoff_cohorts": shutoffs,
    }


def record_cohort_ttl_saving(
    db_path: Path,
    *,
    session_id: str,
    segment_id: str,
    cohort: str,
    tokens_saved: int,
    net_usd: float,
    reference_units: float,
    model: str = "unknown",
    timestamp: Optional[str] = None,
    snapshot_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """Idempotently record one per-user estimated cohort-TTL savings event with read-back check.

    Credits ONLY sessions with a verified applied launch receipt in `snapshot_dir` proving
    Token Optimizer set `CLAUDE_CODE_PROMPT_CACHE_TTL=5m` for a bounded cohort. Returns
    `recorded=False, reason="env_not_applied"` everywhere else. Always tags `tier="estimated"`.
    """
    import cache_ttl_launch as _launch

    if (
        not session_id or not segment_id or cohort not in _launch.BOUNDED_DELIVERABLE_COHORTS
        or not isinstance(tokens_saved, int) or isinstance(tokens_saved, bool)
        or not isinstance(net_usd, (int, float)) or isinstance(net_usd, bool) or not math.isfinite(net_usd)
    ):
        return {"recorded": False, "reason": "invalid_input", "changes": 0}
    receipt = _launch.verify_session_launch_applied(snapshot_dir, session_id, cohort=cohort)
    if receipt is None:
        return {"recorded": False, "reason": "env_not_applied", "changes": 0}
    path = Path(db_path)
    if path.is_symlink() or not path.parent.exists():
        return {"recorded": False, "reason": "invalid_db_path", "changes": 0}

    ts = timestamp or datetime.now(timezone.utc).isoformat()
    bkey = f"lever:cache_ttl:cohort:{cohort}:{session_id}:{segment_id}"
    detail = json.dumps({
        "tier": "estimated",
        "lever": "cache_write_policy",
        "sub_lever": "cohort_5m",
        "cohort": cohort,
        "segment_id": segment_id,
        "env_applied": True,
        "env_var": _launch.ENV_CLAUDE_TTL,
        "applied_ttl": "5m",
        "launch_id": receipt["launch_id"],
        "launch_surface": receipt.get("launch_surface") or "headless_runner",
        "reference_units": round(float(reference_units), 4),
    }, sort_keys=True, separators=(",", ":"))
    try:
        conn = sqlite3.connect(str(path), timeout=1.0)
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS savings_events ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp TEXT NOT NULL, "
                "event_type TEXT NOT NULL, tokens_saved INTEGER NOT NULL DEFAULT 0, "
                "cost_saved_usd REAL NOT NULL DEFAULT 0.0, session_id TEXT, "
                "session_uuid TEXT, detail TEXT, model TEXT, unjoinable INTEGER DEFAULT 0, "
                "origin TEXT, backfill_key TEXT)"
            )
            cols = {r[1] for r in conn.execute("PRAGMA table_info(savings_events)").fetchall()}
            for col, ctype in (("session_uuid", "TEXT"), ("model", "TEXT"), ("unjoinable", "INTEGER DEFAULT 0"),
                               ("origin", "TEXT"), ("backfill_key", "TEXT")):
                if col not in cols:
                    conn.execute(f"ALTER TABLE savings_events ADD COLUMN {col} {ctype}")
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_savings_events_backfill_key "
                "ON savings_events (backfill_key) WHERE backfill_key IS NOT NULL"
            )
            cur = conn.execute(
                "INSERT OR IGNORE INTO savings_events "
                "(timestamp, event_type, tokens_saved, cost_saved_usd, session_id, "
                "session_uuid, detail, model, unjoinable, origin, backfill_key) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
                (ts, EVENT_CACHE_TTL, int(tokens_saved), round(float(net_usd), 6),
                 session_id, session_id, detail, str(model or "unknown"), ORIGIN, bkey),
            )
            changes = int(cur.rowcount or 0)
            conn.commit()
            row = conn.execute(
                "SELECT id, tokens_saved, cost_saved_usd FROM savings_events WHERE backfill_key = ?",
                (bkey,),
            ).fetchone()
            if row is None:
                return {"recorded": False, "reason": "readback_failed", "changes": 0}
            _launch.mark_launch_credited(Path(snapshot_dir), launch_id=receipt["launch_id"], session_id=session_id)
            return {
                "recorded": True,
                "idempotent_hit": (changes == 0),
                "row_id": int(row[0]),
                "changes": changes,
                "launch_id": receipt["launch_id"],
            }
        finally:
            conn.close()
    except sqlite3.Error:
        return {"recorded": False, "reason": "db_error", "changes": 0}
