#!/usr/bin/env python3
"""Task-boundary clean-restart guard with per-user savings_events accounting.

Extends Token Optimizer's existing cold-session guard (`cold_guard.py`) and
`UserPromptSubmit` / `SessionStart` checkpoint controls to capture the two
high-headroom task-boundary gaps identified by `scripts/oracle_savings_hunt.py`:
  1. Mid-to-large cold-idle resumes (default 100K-299K context after >= 60m idle,
     below `cold_guard`'s 300K floor, where the 1h cache has already expired).
  2. Explicit project/repo `cwd` switches mid-session while carrying >= 60K
     context tokens from the prior repository.

Explicit state machine (per-session marker in SNAPSHOT_DIR/task-boundary/<sha256>.json):
  States:
    CLEAN                     - no marker or no active boundary record
    WARNED                    - boundary detected; tax-free systemMessage shown
    HELD                      - ask mode: checkpoint verified on disk; prompt held once
    RESOLVED_FRESH            - transcript proved fresh session handover; 1 savings_events row written
    RESOLVED_COMPACT          - transcript proved /compact; 0 savings_events
    RESOLVED_CONTINUE         - transcript proved resend in same session; 0 savings_events
    RESOLVED_OVERLAP_SKIPPED  - fresh handover proved, already credited by resume_lean/checkpoint_restore
    RESOLVED_UNKNOWN          - choice window elapsed with ambiguous evidence; 0 savings_events

  Allowed transitions:
    CLEAN     -> WARNED | HELD
    WARNED    -> WARNED | HELD | RESOLVED_*
    HELD      -> RESOLVED_*
    RESOLVED_* -> WARNED | HELD   (only on a strictly newer boundary_key & generation + 1)

Invariants:
  - Zero model-context tax: never emits `additionalContext`; only UI `systemMessage` or hold.
  - Zero raw prompts/paths persisted: only salted blake2b prompt fingerprint & sha256 cwd hashes.
  - Single writer + monotonic generation: LeaseLock around read-modify-write; rejects rollback.
  - Crash consistency: mkstemp(0o600) + flush + fsync(file) + os.replace + fsync(dir).
  - Idempotency: replaying same boundary_key -> PASS; replaying resolve() -> 0 duplicate
    savings_events rows (atomic `INSERT OR IGNORE INTO task_boundary_receipts` + `savings_events`
    in one SQLite transaction with read-back verification).
  - Fail-closed: corrupt/symlinked marker, missing pricing, or net <= 0 -> PASS / 0 credit.

Pure Python 3.9 stdlib only. Lives outside `_measure/` mandatory hook bytecode sources.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import tempfile
import time
from typing import Any, Mapping, Optional

LABEL = "Task-boundary clean-restart guard"
EVENT_TYPE = "task_boundary_restart"
CONFIG_MODE_KEY = "task_boundary_guard_mode"
CONFIG_MIN_CTX_KEY = "task_boundary_min_context"
ENV_MODE_KEY = "TOKEN_OPTIMIZER_TASK_BOUNDARY_GUARD"
ENV_MIN_CTX_KEY = "TOKEN_OPTIMIZER_TASK_BOUNDARY_MIN_CONTEXT"

MODES = ("off", "warn", "ask")
BOUNDARY_TYPES = ("long_idle_gt_60m", "cwd_repo_switch")

STATE_CLEAN = "CLEAN"
STATE_WARNED = "WARNED"
STATE_HELD = "HELD"
STATE_RESOLVED_FRESH = "RESOLVED_FRESH"
STATE_RESOLVED_COMPACT = "RESOLVED_COMPACT"
STATE_RESOLVED_CONTINUE = "RESOLVED_CONTINUE"
STATE_RESOLVED_OVERLAP_SKIPPED = "RESOLVED_OVERLAP_SKIPPED"
STATE_RESOLVED_UNKNOWN = "RESOLVED_UNKNOWN"

TERMINAL_RESOLVED_STATES = frozenset({
    STATE_RESOLVED_FRESH,
    STATE_RESOLVED_COMPACT,
    STATE_RESOLVED_CONTINUE,
    STATE_RESOLVED_OVERLAP_SKIPPED,
    STATE_RESOLVED_UNKNOWN,
})

VALID_STATES = frozenset({
    STATE_CLEAN, STATE_WARNED, STATE_HELD, *TERMINAL_RESOLVED_STATES,
})

ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    STATE_CLEAN: frozenset({STATE_WARNED, STATE_HELD}),
    STATE_WARNED: frozenset({STATE_WARNED, STATE_HELD, *TERMINAL_RESOLVED_STATES}),
    STATE_HELD: frozenset(TERMINAL_RESOLVED_STATES),
    STATE_RESOLVED_FRESH: frozenset({STATE_WARNED, STATE_HELD}),
    STATE_RESOLVED_COMPACT: frozenset({STATE_WARNED, STATE_HELD}),
    STATE_RESOLVED_CONTINUE: frozenset({STATE_WARNED, STATE_HELD}),
    STATE_RESOLVED_OVERLAP_SKIPPED: frozenset({STATE_WARNED, STATE_HELD}),
    STATE_RESOLVED_UNKNOWN: frozenset({STATE_WARNED, STATE_HELD}),
}

DEFAULT_IDLE_MIN_CONTEXT = 100_000
COLD_GUARD_FLOOR_CONTEXT = 300_000
DEFAULT_CWD_SWITCH_MIN_CONTEXT = 60_000
IDLE_THRESHOLD_SECONDS = 3600.0
CHOICE_WINDOW_SECONDS = 600.0
RETENTION_SECONDS = 14 * 86400.0
CHECKPOINT_EST_TOKENS = 1500
_TAIL_READ_BYTES = 65_536  # 64KB tail keeps warm-path stat+read < 1 ms!

_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9_.:@/-]{1,160}$")
_MARKER_NAME_RE = re.compile(r"^[0-9a-f]{64}\.json$")
_FINGERPRINT_RE = re.compile(r"^[0-9a-f]{32}:[0-9a-f]{64}$")
_PASS: dict[str, Any] = {"kind": "pass"}

_PRICES_PATH = Path(__file__).resolve().parent.parent / "pricing" / "prices.json"
_PRICES_CACHE: Optional[dict[str, Any]] = None

_SAVINGS_SCHEMA = """
CREATE TABLE IF NOT EXISTS savings_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    event_type TEXT NOT NULL,
    tokens_saved INTEGER NOT NULL,
    cost_saved_usd REAL NOT NULL,
    session_id TEXT,
    session_uuid TEXT,
    detail TEXT,
    model TEXT,
    unjoinable INTEGER DEFAULT 0,
    origin TEXT
);
CREATE TABLE IF NOT EXISTS task_boundary_receipts (
    receipt_key TEXT PRIMARY KEY,
    savings_event_id INTEGER,
    recorded_at TEXT NOT NULL
);
"""


class InvalidStateTransition(ValueError):
    """Raised when a marker state transition violates the explicit state machine."""


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _cwd_root_hash(cwd: str) -> Optional[str]:
    if not isinstance(cwd, str) or not cwd.strip():
        return None
    norm = cwd.strip().replace("\\", "/").rstrip("/")
    parts = [p for p in norm.split("/") if p]
    if not parts:
        return None
    root = "/".join(parts[:4]) if len(parts) >= 4 else "/".join(parts)
    return _sha256_hex("root:" + root.lower())[:24]


def _prompt_fingerprint(prompt: str, salt_hex: str) -> str:
    digest = hashlib.blake2b(
        prompt.strip().encode("utf-8", errors="surrogatepass"),
        key=bytes.fromhex(salt_hex),
        digest_size=32,
    )
    return f"{salt_hex}:{digest.hexdigest()}"


def _parse_iso_epoch(raw: Any) -> Optional[float]:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(raw):
        return float(raw)
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _safe_int(val: Any) -> int:
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
        return 0
    return max(0, int(val))


def _load_prices() -> dict[str, Any]:
    global _PRICES_CACHE
    if _PRICES_CACHE is None:
        try:
            _PRICES_CACHE = json.loads(_PRICES_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _PRICES_CACHE = {}
    return _PRICES_CACHE


def _resolve_model_card(model: Optional[str], context_tokens: int = 0) -> Optional[dict[str, float]]:
    if not model or not isinstance(model, str):
        return None
    data = _load_prices()
    if not data:
        return None
    low = model.strip().lower()
    thresholds = data.get("thresholds") or {}
    anth = data.get("anthropic") or {}
    m = re.search(r"(opus|sonnet|haiku|fable|mythos)[-_ ]?(\d+)(?:[-_.](\d+))?", low)
    key = None
    if low in anth:
        key = low
    elif m:
        fam, maj, mn = m.group(1), m.group(2), m.group(3)
        cands = [f"{fam}_{maj}_{mn}", f"{fam}_{maj}", fam] if mn else [f"{fam}_{maj}", fam]
        key = next((c for c in cands if c in anth), None)
    else:
        key = next((f for f in ("opus", "sonnet", "haiku", "fable", "mythos") if f in low and f in anth), None)
    if key:
        lc = data.get("anthropic_long_context") or {}
        if context_tokens > int(thresholds.get("anthropic_long_context_input", 100_000)) and key in lc:
            return lc[key]
        return anth[key]
    openai_tbl = data.get("openai") or {}
    stripped = re.sub(r"-\d{4}-\d{2}-\d{2}$|-\d{8}$", "", low)
    if stripped not in openai_tbl:  # "gpt-6.3-astra-high"; a real name ("-codex-max") has its own card
        stripped = re.sub(r"-\d{4}-\d{2}-\d{2}$|-\d{8}$", "", re.sub(r"-(minimal|low|medium|high|xhigh|(?<!-codex-)max)$", "", low))
    if stripped in openai_tbl:
        lc = data.get("openai_long_context") or {}
        if context_tokens > int(thresholds.get("openai_long_context_input", 272_000)) and stripped in lc:
            return lc[stripped]
        return openai_tbl[stripped]
    return None


def _fsync_dir(directory: Path) -> None:
    if os.name != "posix":
        return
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


def _atomic_write_json(path: Path, state: dict[str, Any]) -> None:
    """Crash-consistent atomic write: mkstemp(0o600) -> flush -> fsync -> replace -> fsync(dir)."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tb-marker-", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    replaced = False
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            if hasattr(os, "fchmod"):
                os.fchmod(stream.fileno(), 0o600)
            json.dump(state, stream, separators=(",", ":"), sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, str(path))
        replaced = True
        _fsync_dir(path.parent)
    finally:
        if not replaced:
            tmp_path.unlink(missing_ok=True)


def _read_marker(path: Path) -> Optional[dict[str, Any]]:
    """Fail-closed marker read (rejects symlinks and malformed or unknown-state payloads)."""
    try:
        if path.is_symlink():  # Windows has no O_NOFOLLOW
            return None
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(path), flags)
    except FileNotFoundError:
        return None
    except OSError:
        return None
    try:
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            data = json.load(stream)
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    st = data.get("state")
    gen = data.get("generation")
    if st not in VALID_STATES or not isinstance(gen, int) or isinstance(gen, bool) or gen < 0:
        return None
    return data


def _validate_transition(current_state: str, next_state: str, current_gen: int, next_gen: int) -> None:
    if current_state not in VALID_STATES or next_state not in VALID_STATES:
        raise InvalidStateTransition(f"unknown state: {current_state!r} -> {next_state!r}")
    if next_state not in ALLOWED_TRANSITIONS.get(current_state, frozenset()):
        raise InvalidStateTransition(f"disallowed transition: {current_state} -> {next_state}")
    if next_gen <= current_gen:
        raise InvalidStateTransition(f"generation rollback: {next_gen} <= {current_gen}")


def _marker_dir(snapshot_dir: Path) -> Path:
    return Path(snapshot_dir) / "task-boundary"


def _marker_path(snapshot_dir: Path, session_id: str) -> Path:
    return _marker_dir(snapshot_dir) / (_sha256_hex(session_id) + ".json")


def _acquire_lock(snapshot_dir: Path, acquire_timeout: float = 0.025):
    from hook_runtime import LeaseLock
    mdir = _marker_dir(snapshot_dir)
    mdir.mkdir(mode=0o700, parents=True, exist_ok=True)
    return LeaseLock(mdir / ".markers.lease", acquire_timeout=acquire_timeout, reclaim_released=True)


def _read_config_dict(config_path: Path) -> dict[str, Any]:
    try:
        if config_path.is_symlink() or not config_path.is_file():
            return {}
        data = json.loads(config_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def resolved_mode(
    config_path: Optional[Path] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
) -> str:
    env_map = os.environ if env is None else env
    raw_env = (env_map.get(ENV_MODE_KEY) or "").strip().lower()
    if raw_env in MODES:
        return raw_env
    if config_path is not None:
        val = str(_read_config_dict(config_path).get(CONFIG_MODE_KEY, "off")).strip().lower()
        if val in MODES:
            return val
    return "off"


def resolved_min_context(
    config_path: Optional[Path] = None,
    *,
    env: Optional[Mapping[str, str]] = None,
) -> int:
    env_map = os.environ if env is None else env
    raw_env = (env_map.get(ENV_MIN_CTX_KEY) or "").strip()
    if raw_env.isdigit():
        return max(20_000, int(raw_env))
    if config_path is not None:
        cfg_val = _read_config_dict(config_path).get(CONFIG_MIN_CTX_KEY)
        if isinstance(cfg_val, int) and not isinstance(cfg_val, bool) and cfg_val >= 20_000:
            return cfg_val
    return DEFAULT_IDLE_MIN_CONTEXT


def _read_tail_usage_and_cwd(transcript_path: Path) -> tuple[Optional[dict[str, Any]], Optional[str], Optional[float], Optional[str]]:
    """Bounded 64KB tail scan (< 1 ms) returning (usage, model, timestamp_s, last_cwd)."""
    try:
        if transcript_path.is_symlink() or not transcript_path.is_file():
            return None, None, None, None
        with transcript_path.open("rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            start = max(0, size - _TAIL_READ_BYTES)
            stream.seek(start)
            raw_lines = stream.read(_TAIL_READ_BYTES).split(b"\n")
    except OSError:
        return None, None, None, None

    last_cwd: Optional[str] = None
    for line in reversed(raw_lines[bool(start):]):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(row, dict):
            continue
        if row.get("isSidechain") or row.get("agentId") or row.get("teamName"):
            continue
        if last_cwd is None and isinstance(row.get("cwd"), str) and row["cwd"].strip():
            last_cwd = row["cwd"].strip()
        if row.get("type") == "assistant" and isinstance(row.get("message"), dict):
            msg = row["message"]
            usage = msg.get("usage")
            model = msg.get("model") or row.get("model")
            if isinstance(usage, dict) and usage and model != "<synthetic>":
                ts = _parse_iso_epoch(row.get("timestamp") or row.get("ts"))
                return usage, (str(model) if isinstance(model, str) and _MODEL_ID_RE.fullmatch(model) else None), ts, last_cwd
    return None, None, None, last_cwd


def _usage_context_and_ttl(usage: dict[str, Any]) -> tuple[int, str]:
    inp = _safe_int(usage.get("input_tokens"))
    cr = _safe_int(usage.get("cache_read_input_tokens"))
    cc = _safe_int(usage.get("cache_creation_input_tokens"))
    cdict = usage.get("cache_creation") if isinstance(usage.get("cache_creation"), dict) else {}
    w1 = _safe_int(cdict.get("ephemeral_1h_input_tokens"))
    w5 = _safe_int(cdict.get("ephemeral_5m_input_tokens"))
    total_cc = max(cc, w1 + w5)
    ttl = "1h" if w1 > 0 else ("5m" if w5 > 0 else "1h")
    return inp + cr + total_cc, ttl


def _estimate_notice_net_savings_usd(
    boundary_type: str, context: int, model: Optional[str], ttl: str
) -> Optional[float]:
    """Mirror `_compute_net_savings` for notice pricing (net of ~1.5K checkpoint write)."""
    card = _resolve_model_card(model, context) or {}
    wkey = "cache_write_1h" if ttl == "1h" else "cache_write"
    w_rate, r_rate = card.get(wkey), card.get("cache_read")
    if not (isinstance(w_rate, (int, float)) and isinstance(r_rate, (int, float))
            and math.isfinite(w_rate) and math.isfinite(r_rate) and w_rate > 0 and r_rate >= 0):
        return None
    net_tok = max(0, context - CHECKPOINT_EST_TOKENS)
    if net_tok <= 0:
        return None
    if boundary_type == "long_idle_gt_60m":
        gross = context * max(0.0, float(w_rate) - float(r_rate)) / 1_000_000.0
    else:
        gross = (net_tok * float(r_rate) * 5.0) / 1_000_000.0
    handover_card = _resolve_model_card(model, CHECKPOINT_EST_TOKENS) or card
    h_rate = handover_card.get(wkey, w_rate)
    handover_cost = (CHECKPOINT_EST_TOKENS * float(h_rate)) / 1_000_000.0
    net = round(gross - handover_cost, 4)
    return net if net > 0.0 else None


def format_notices(boundary_type: str, context: int, model: Optional[str], idle_s: float, ttl: str) -> dict[str, str]:
    """Build privacy-safe user notices with priced net savings (zero raw paths/prompts)."""
    net_usd = _estimate_notice_net_savings_usd(boundary_type, context, model, ttl)
    size = f"{context / 1000:,.0f}K tokens"
    if net_usd is not None:
        size += f" (est. ~${net_usd:,.2f} net savings at API rates)"
    if boundary_type == "cwd_repo_switch":
        lead = f"switched project while carrying {size} of prior-repo history."
    else:
        mins = int(max(0.0, idle_s) // 60)
        hrs, rem_m = divmod(mins, 60)
        lead = f"cache went cold (idle {hrs}h {rem_m}m) with {size}."
    return {
        "warn": (
            f"Token Optimizer: {lead} A clean /clear with checkpoint drops stale history "
            "and avoids carrying it on every turn. Nothing was changed automatically."
        ),
        "block": (
            "Token Optimizer held this prompt at a task boundary. Nothing was sent or lost.\n"
            f"Reason: {lead} A recovery checkpoint is saved.\n"
            "  1. Start fresh: run /clear, then resend. The checkpoint restores your working state.\n"
            "  2. Compact: run /compact, then resend.\n"
            "  3. Continue: resend the same prompt as-is to proceed without interruption.\n"
            "This boundary will not be held again."
        ),
    }


def evaluate(
    hook_input: Mapping[str, Any],
    *,
    snapshot_dir: Path,
    config_path: Optional[Path] = None,
    now: Optional[float] = None,
    env: Optional[Mapping[str, str]] = None,
    checkpoint_saver=None,
) -> dict[str, Any]:
    """Evaluate a UserPromptSubmit event for a task-boundary clean restart.

    Fast-path: when mode == 'off', returns PASS immediately with zero I/O.
    When enabled, reads at most 64KB of transcript tail (< 1 ms on warm turns).
    """
    mode = resolved_mode(config_path, env=env)
    if mode == "off":
        return dict(_PASS)

    env_map = os.environ if env is None else env
    if env_map.get("TOKEN_OPTIMIZER_KEEPWARM_PING"):
        return dict(_PASS)
    if "agent_id" in hook_input:
        return dict(_PASS)

    prompt = hook_input.get("prompt") or hook_input.get("current_prompt") or hook_input.get("user_prompt")
    session_id = hook_input.get("session_id")
    tpath_raw = hook_input.get("transcript_path")
    if (
        not isinstance(prompt, str) or not prompt.strip() or prompt.lstrip().startswith("/")
        or not isinstance(session_id, str) or not _SESSION_ID_RE.fullmatch(session_id)
        or not isinstance(tpath_raw, str) or not tpath_raw.strip()
    ):
        return dict(_PASS)

    tpath = Path(tpath_raw)
    usage, model, last_ts, last_cwd = _read_tail_usage_and_cwd(tpath)
    if usage is None:
        return dict(_PASS)

    context, ttl = _usage_context_and_ttl(usage)
    now_s = time.time() if now is None else float(now)
    idle_s = (now_s - last_ts) if last_ts is not None else 0.0

    # Determine boundary type (disjoint from cold_guard's >= 300K idle band!).
    cur_cwd_hash = _cwd_root_hash(str(hook_input.get("cwd") or ""))
    prev_cwd_hash = _cwd_root_hash(last_cwd or "")
    min_idle_ctx = resolved_min_context(config_path, env=env)

    boundary_type: Optional[str] = None
    boundary_key: Optional[str] = None

    if (
        cur_cwd_hash is not None
        and prev_cwd_hash is not None
        and cur_cwd_hash != prev_cwd_hash
        and context >= DEFAULT_CWD_SWITCH_MIN_CONTEXT
    ):
        boundary_type = "cwd_repo_switch"
        boundary_key = f"cwd:{prev_cwd_hash}->{cur_cwd_hash}:{int(last_ts or 0)}"
    elif (
        last_ts is not None
        and idle_s >= IDLE_THRESHOLD_SECONDS
        and min_idle_ctx <= context < COLD_GUARD_FLOOR_CONTEXT
    ):
        boundary_type = "long_idle_gt_60m"
        boundary_key = f"idle:{int(last_ts)}"

    if boundary_type is None or boundary_key is None:
        return dict(_PASS)

    mpath = _marker_path(snapshot_dir, session_id)
    notices = format_notices(boundary_type, context, model, idle_s, ttl)

    # Decide target state (ask mode requires verified checkpoint on disk; otherwise degrade to warn).
    target_state = STATE_WARNED
    fingerprint: Optional[str] = None
    if (
        mode == "ask"
        and not hook_input.get("attachments")
        and "[Image #" not in prompt
        and "[Pasted text #" not in prompt
        and callable(checkpoint_saver)
    ):
        try:
            if checkpoint_saver(tpath, session_id):
                target_state = STATE_HELD
                fingerprint = _prompt_fingerprint(prompt, os.urandom(16).hex())
        except Exception:
            target_state = STATE_WARNED

    try:
        with _acquire_lock(snapshot_dir) as held:
            if not held:
                return dict(_PASS)
            current = _read_marker(mpath)
            cur_state = current["state"] if current else STATE_CLEAN
            cur_gen = int(current["generation"]) if current else 0

            # Idempotency: never re-fire or re-hold the same boundary_key!
            if current and current.get("boundary_key") == boundary_key:
                return dict(_PASS)
            # Do not hold a second time within 1 hour if already HELD recently.
            if (
                target_state == STATE_HELD
                and current
                and current.get("state") == STATE_HELD
                and 0 <= now_s - float(current.get("told_at") or 0.0) < IDLE_THRESHOLD_SECONDS
            ):
                target_state = STATE_WARNED
                fingerprint = None

            # Only transition from HELD if a new boundary occurs after resolution, else degrade cleanly.
            if cur_state == STATE_HELD:
                return dict(_PASS)

            next_gen = cur_gen + 1
            _validate_transition(cur_state, target_state, cur_gen, next_gen)
            new_record: dict[str, Any] = {
                "schema_version": 1,
                "state": target_state,
                "generation": next_gen,
                "session_id": session_id,
                "project_hash": _sha256_hex(tpath.parent.name)[:24],
                "boundary_type": boundary_type,
                "boundary_key": boundary_key,
                "told_at": now_s,
                "context": context,
                "model": model,
                "ttl": ttl,
                "prev_cwd_hash": prev_cwd_hash,
                "cur_cwd_hash": cur_cwd_hash,
            }
            if fingerprint is not None:
                new_record["prompt_fingerprint"] = fingerprint
            _atomic_write_json(mpath, new_record)
    except (OSError, InvalidStateTransition):
        return dict(_PASS)

    kind = "block" if target_state == STATE_HELD else "warn"
    return {
        "kind": kind,
        "text": notices[kind],
        "boundary_type": boundary_type,
        "boundary_key": boundary_key,
        "state": target_state,
    }


def _scan_session_rows(path: Path) -> list[tuple[float, dict[str, Any]]]:
    out: list[tuple[float, dict[str, Any]]] = []
    try:
        if path.is_symlink() or not path.is_file():
            return out
        with path.open("r", encoding="utf-8", errors="replace") as stream:
            for line in stream:
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict) or row.get("isSidechain") or row.get("agentId"):
                    continue
                ts = _parse_iso_epoch(row.get("timestamp") or row.get("ts"))
                if ts is not None:
                    out.append((ts, row))
    except OSError:
        return []
    return out


def _extract_user_prompt(row: dict[str, Any]) -> Optional[str]:
    if row.get("type") != "user" or row.get("isMeta") or row.get("isCompactSummary"):
        return None
    msg = row.get("message")
    if not isinstance(msg, dict) or msg.get("role") != "user":
        return None
    content = msg.get("content")
    if isinstance(content, str):
        if content.lstrip().startswith(("<command-name>", "<local-command-stdout>")):
            return None
        return content
    if isinstance(content, list) and content and all(
        isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)
        for b in content
    ):
        return "\n".join(b["text"] for b in content)
    return None


def _extract_first_usage(rows: list[tuple[float, dict[str, Any]]]) -> Optional[dict[str, Any]]:
    for _ts, row in rows:
        if row.get("type") != "assistant":
            continue
        msg = row.get("message")
        if not isinstance(msg, dict):
            continue
        usage = msg.get("usage")
        model = msg.get("model") or row.get("model")
        if isinstance(usage, dict) and usage and model != "<synthetic>":
            ctx, ttl = _usage_context_and_ttl(usage)
            cdict = usage.get("cache_creation") if isinstance(usage.get("cache_creation"), dict) else {}
            w1 = _safe_int(cdict.get("ephemeral_1h_input_tokens"))
            w5 = _safe_int(cdict.get("ephemeral_5m_input_tokens"))
            cc = _safe_int(usage.get("cache_creation_input_tokens"))
            return {
                "model": str(model) if isinstance(model, str) and _MODEL_ID_RE.fullmatch(model) else None,
                "context": ctx,
                "ttl": ttl,
                "write_1h": w1,
                "write_5m": w5,
                "write_unknown": max(0, cc - w1 - w5),
            }
    return None


def _detect_outcome(project_dir: Optional[Path], marker: dict[str, Any]) -> dict[str, Any]:
    if project_dir is None or not project_dir.is_dir() or project_dir.is_symlink():
        return {"state": STATE_RESOLVED_UNKNOWN}
    sid = marker.get("session_id")
    told_at = float(marker.get("told_at") or 0.0)
    if not isinstance(sid, str) or not _SESSION_ID_RE.fullmatch(sid) or told_at <= 0:
        return {"state": STATE_RESOLVED_UNKNOWN}

    old_path = project_dir / f"{sid}.jsonl"
    saw_compact = False
    for ts, row in _scan_session_rows(old_path):
        if not (told_at <= ts <= told_at + CHOICE_WINDOW_SECONDS):
            continue
        if row.get("type") == "system" and row.get("subtype") == "compact_boundary":
            saw_compact = True
        if row.get("type") == "assistant" and isinstance((row.get("message") or {}).get("usage"), dict):
            return {"state": STATE_RESOLVED_COMPACT if saw_compact else STATE_RESOLVED_CONTINUE}

    # Check sibling fresh sessions in the same project directory.
    fp = marker.get("prompt_fingerprint")
    salt = fp.split(":", 1)[0] if isinstance(fp, str) and _FINGERPRINT_RE.fullmatch(fp) else None
    matches: list[dict[str, Any]] = []
    for cand in sorted(project_dir.glob("*.jsonl")):
        if cand == old_path or cand.is_symlink() or not _SESSION_ID_RE.fullmatch(cand.stem):
            continue
        try:
            if cand.stat().st_mtime < told_at:
                continue
        except OSError:
            continue
        rows = _scan_session_rows(cand)
        if not rows or not (told_at <= rows[0][0] <= told_at + CHOICE_WINDOW_SECONDS):
            continue
        matched = False
        if salt is not None:
            for ts, row in rows:
                if ts > told_at + CHOICE_WINDOW_SECONDS or row.get("type") == "assistant":
                    break
                txt = _extract_user_prompt(row)
                if txt is not None:
                    matched = (_prompt_fingerprint(txt, salt) == fp)
                    break
        else:
            # In warn mode without prompt_fingerprint, only accept if exactly ONE new session started
            # within the choice window AND old session had no further turns.
            matched = True
        if matched:
            handover = _extract_first_usage(rows)
            matches.append({"fresh_session_id": cand.stem, "handover": handover})

    if len(matches) == 1 and matches[0]["handover"] is not None:
        return {
            "state": STATE_RESOLVED_FRESH,
            "fresh_session_id": matches[0]["fresh_session_id"],
            "handover": matches[0]["handover"],
        }
    return {"state": STATE_RESOLVED_UNKNOWN}


def _compute_net_savings(marker: dict[str, Any], handover: dict[str, Any]) -> Optional[tuple[int, float]]:
    """Compute exact (net_tokens_saved, net_cost_saved_usd) using prices.json rate cards."""
    if not handover or handover.get("write_unknown"):
        return None
    old_ctx = _safe_int(marker.get("context"))
    new_ctx = _safe_int(handover.get("context"))
    net_tokens = old_ctx - new_ctx
    if net_tokens <= 0:
        return None
    old_card = _resolve_model_card(marker.get("model"), old_ctx)
    new_card = _resolve_model_card(handover.get("model") or marker.get("model"), new_ctx)
    if not old_card or not new_card:
        return None
    old_wkey = "cache_write_1h" if marker.get("ttl") == "1h" else "cache_write"
    old_write = old_card.get(old_wkey)
    old_read = old_card.get("cache_read")
    if not isinstance(old_write, (int, float)) or not isinstance(old_read, (int, float)):
        return None

    # Avoided cold rewrite (for long_idle_gt_60m) or conservative 1-turn avoided carry + write differential.
    btype = marker.get("boundary_type")
    if btype == "long_idle_gt_60m":
        gross_usd = old_ctx * max(0.0, float(old_write) - float(old_read)) / 1_000_000.0
    else:
        # Repo switch while warm: conservative 5-turn carry saving of dropped context.
        gross_usd = (net_tokens * float(old_read) * 5.0) / 1_000_000.0

    handover_cost = 0.0
    for ttl_k, wkey in (("write_1h", "cache_write_1h"), ("write_5m", "cache_write")):
        wtok = _safe_int(handover.get(ttl_k))
        if wtok > 0:
            rate = new_card.get(wkey)
            if not isinstance(rate, (int, float)):
                return None
            handover_cost += wtok * float(rate) / 1_000_000.0

    net_usd = round(gross_usd - handover_cost, 6)
    if net_usd <= 0.0:
        return None
    return net_tokens, net_usd


def _record_savings_event_idempotent(
    trends_db: Path,
    *,
    receipt_key: str,
    tokens_saved: int,
    cost_saved_usd: float,
    session_id: str,
    fresh_session_id: str,
    boundary_type: str,
    model: Optional[str],
    origin: str = "local",
) -> str:
    """Atomically claim receipt and insert one savings_events row with read-back verification.

    Returns 'inserted', 'duplicate', or 'overlap_skipped'.
    """
    trends_db.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    conn = sqlite3.connect(str(trends_db), timeout=1.0)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript(_SAVINGS_SCHEMA)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(savings_events)").fetchall()}
        for col, ctype in (("session_uuid", "TEXT"), ("model", "TEXT"), ("unjoinable", "INTEGER DEFAULT 0"), ("origin", "TEXT")):
            if col not in cols:
                conn.execute(f"ALTER TABLE savings_events ADD COLUMN {col} {ctype}")

        # Overlap exclusion: skip if resume_lean or checkpoint_restore already credited this handover.
        overlap = conn.execute(
            "SELECT 1 FROM savings_events WHERE event_type IN ('resume_lean', 'checkpoint_restore') "
            "AND (session_id IN (?, ?) OR session_uuid IN (?, ?)) LIMIT 1",
            (session_id, fresh_session_id, session_id, fresh_session_id),
        ).fetchone()
        if overlap is not None:
            return "overlap_skipped"

        now_iso = datetime.now(timezone.utc).isoformat()
        conn.execute("BEGIN IMMEDIATE")
        claimed = conn.execute(
            "INSERT OR IGNORE INTO task_boundary_receipts (receipt_key, savings_event_id, recorded_at) "
            "VALUES (?, NULL, ?)",
            (receipt_key, now_iso),
        )
        if claimed.rowcount != 1:
            conn.rollback()
            return "duplicate"

        detail = f"task_boundary:{boundary_type} dropped={tokens_saved}"
        cur = conn.execute(
            "INSERT INTO savings_events "
            "(timestamp, event_type, tokens_saved, cost_saved_usd, session_id, session_uuid, "
            "detail, model, unjoinable, origin) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?)",
            (now_iso, EVENT_TYPE, int(tokens_saved), float(cost_saved_usd), session_id,
             fresh_session_id, detail, model or "", origin),
        )
        if cur.rowcount != 1 or not conn.execute(
            "SELECT 1 FROM savings_events WHERE rowid = ?", (cur.lastrowid,)
        ).fetchone():
            conn.rollback()
            raise sqlite3.IntegrityError("savings_events insert verification failed")

        conn.execute(
            "UPDATE task_boundary_receipts SET savings_event_id = ? WHERE receipt_key = ?",
            (cur.lastrowid, receipt_key),
        )
        conn.commit()
        try:
            os.chmod(str(trends_db), 0o600)
        except OSError:
            pass
        return "inserted"
    finally:
        conn.close()


def resolve(
    *,
    snapshot_dir: Path,
    projects_dir: Path,
    trends_db: Path,
    now: Optional[float] = None,
    origin: str = "local",
) -> dict[str, int]:
    """Off-hot-path resolver: reconciles pending boundaries and writes idempotent savings_events."""
    now_s = time.time() if now is None else float(now)
    mdir = _marker_dir(snapshot_dir)
    stats = {"resolved_fresh": 0, "inserted_events": 0, "overlap_skipped": 0, "other_resolved": 0}
    if not mdir.is_dir() or mdir.is_symlink():
        return stats

    project_map: dict[str, Path] = {}
    if projects_dir.is_dir() and not projects_dir.is_symlink():
        for p in projects_dir.iterdir():
            if p.is_dir() and not p.is_symlink():
                project_map[_sha256_hex(p.name)[:24]] = p

    for entry in sorted(mdir.iterdir()):
        if not _MARKER_NAME_RE.fullmatch(entry.name) or entry.is_symlink() or not entry.is_file():
            continue
        marker = _read_marker(entry)
        if marker is None:
            continue
        cur_state = marker["state"]
        told_at = float(marker.get("told_at") or 0.0)
        if cur_state in TERMINAL_RESOLVED_STATES:
            if now_s - told_at > RETENTION_SECONDS:
                try:
                    entry.unlink(missing_ok=True)
                except OSError:
                    pass
            continue
        if now_s - told_at < CHOICE_WINDOW_SECONDS:
            continue

        outcome = _detect_outcome(project_map.get(str(marker.get("project_hash") or "")), marker)
        next_state = outcome["state"]
        saved_tokens = 0
        saved_usd = 0.0

        if next_state == STATE_RESOLVED_FRESH:
            net = _compute_net_savings(marker, outcome["handover"])
            if net is None:
                next_state = STATE_RESOLVED_UNKNOWN
            else:
                saved_tokens, saved_usd = net
                receipt_key = f"{marker['session_id']}:{marker['boundary_key']}:{outcome['fresh_session_id']}"
                status = _record_savings_event_idempotent(
                    trends_db,
                    receipt_key=receipt_key,
                    tokens_saved=saved_tokens,
                    cost_saved_usd=saved_usd,
                    session_id=marker["session_id"],
                    fresh_session_id=outcome["fresh_session_id"],
                    boundary_type=str(marker.get("boundary_type") or "long_idle_gt_60m"),
                    model=marker.get("model"),
                    origin=origin,
                )
                if status == "overlap_skipped":
                    next_state = STATE_RESOLVED_OVERLAP_SKIPPED
                    stats["overlap_skipped"] += 1
                elif status == "inserted":
                    stats["inserted_events"] += 1
                    stats["resolved_fresh"] += 1
                else:
                    stats["resolved_fresh"] += 1

        if next_state not in (STATE_RESOLVED_FRESH, STATE_RESOLVED_OVERLAP_SKIPPED):
            stats["other_resolved"] += 1

        # Linearizable update under lock with generation check.
        try:
            with _acquire_lock(snapshot_dir) as held:
                if not held:
                    continue
                latest = _read_marker(entry)
                if latest is None or latest.get("generation") != marker["generation"]:
                    continue
                next_gen = int(latest["generation"]) + 1
                _validate_transition(latest["state"], next_state, int(latest["generation"]), next_gen)
                updated = dict(latest)
                updated["state"] = next_state
                updated["generation"] = next_gen
                updated["resolved_at"] = now_s
                if next_state == STATE_RESOLVED_FRESH:
                    updated["fresh_session_id"] = outcome["fresh_session_id"]
                    updated["tokens_saved"] = saved_tokens
                    updated["cost_saved_usd"] = saved_usd
                _atomic_write_json(entry, updated)
        except (OSError, InvalidStateTransition):
            continue

    return stats


def set_mode(config_path: Path, mode: str) -> dict[str, Any]:
    """Safely update task_boundary_guard_mode in config.json (atomic write, fail-closed)."""
    if mode not in MODES:
        raise ValueError(f"invalid mode: {mode!r}")
    cfg = _read_config_dict(config_path)
    before = str(cfg.get(CONFIG_MODE_KEY, "off"))
    had_key = CONFIG_MODE_KEY in cfg
    cfg[CONFIG_MODE_KEY] = mode
    _atomic_write_json(config_path, cfg)
    verify = _read_config_dict(config_path)
    if verify.get(CONFIG_MODE_KEY) != mode:
        raise OSError("config verification failed")
    return {"ok": True, "before": before, "after": mode, "had_key": had_key}


def undo_mode(config_path: Path, receipt: Mapping[str, Any]) -> bool:
    """Fail-closed undo of set_mode() verifying current value matches receipt['after']."""
    before = receipt.get("before")
    after = receipt.get("after")
    if before not in MODES or after not in MODES:
        return False
    cfg = _read_config_dict(config_path)
    if cfg.get(CONFIG_MODE_KEY) != after:
        return False
    if receipt.get("had_key"):
        cfg[CONFIG_MODE_KEY] = before
    else:
        cfg.pop(CONFIG_MODE_KEY, None)
    _atomic_write_json(config_path, cfg)
    verify = _read_config_dict(config_path)
    if receipt.get("had_key"):
        return verify.get(CONFIG_MODE_KEY) == before
    return CONFIG_MODE_KEY not in verify
