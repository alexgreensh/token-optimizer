#!/usr/bin/env python3
"""Attachment waste guard & exact-epoch context dedup with per-user savings_events.

Targets the top controllable attachment waste classes from `scripts/oracle_attachments_other.py`:
  1. Direct zero-loss runtime control: exact-epoch deduplication of Token Optimizer's
     own `hook_additional_context` emissions (zero SQLite lock on the hot path;
     pending receipts flushed idempotently off-hot-path).
  2. Host attachment repeat/bloat guard (`file_edited_snapshot`, `file_ide_context`,
     `todo_and_task`, `file_at_mention`, `memory_and_instructions`,
     `hook_additional_context_other`, `diagnostics`, `plan_mode`):
     - Off-hot-path `scan_transcript()` detects repeat/bloat waste -> `DETECTED` marker.
     - Hot-path `evaluate()` reads ONLY the tiny marker (< 0.1 ms warm; 0 imports when
       mode == 'off') and emits at most one UI `systemMessage` (`SUGGESTED`, zero
       `additionalContext`) with priced savings. Never automatic.
     - `record_action()` / `undo_action()` manage reversible user hygiene actions.
     - Off-hot-path `resolve()` verifies real transcript drop and writes one idempotent
       `savings_events` row (`event_type = "attachment_waste_reduction"`, `unjoinable = 0`)
       via atomic `INSERT OR IGNORE INTO attachment_guard_receipts` + read-back check.

Explicit state machine (SNAPSHOT_DIR/attachment-guard/<sha256>.json):
  States: CLEAN, DETECTED, SUGGESTED, APPLIED, RESOLVED_SAVED, RESOLVED_NO_CHANGE, RESOLVED_UNDONE.
  Transitions:
    CLEAN -> DETECTED | APPLIED
    DETECTED -> DETECTED | SUGGESTED | APPLIED | RESOLVED_NO_CHANGE
    SUGGESTED -> APPLIED | RESOLVED_SAVED | RESOLVED_NO_CHANGE
    APPLIED -> RESOLVED_SAVED | RESOLVED_NO_CHANGE | RESOLVED_UNDONE
    RESOLVED_SAVED -> DETECTED | APPLIED | RESOLVED_UNDONE
    RESOLVED_NO_CHANGE -> DETECTED | APPLIED
    RESOLVED_UNDONE -> DETECTED | APPLIED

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

LABEL = "Attachment waste avoided"
EVENT_TYPE = "attachment_waste_reduction"
SUMMARY_KEY = "attachment_waste_estimated"
CONFIG_MODE_KEY = "attachment_guard_mode"
ENV_MODE_KEY = "TOKEN_OPTIMIZER_ATTACHMENT_GUARD"
MODES = ("off", "warn")

STATE_CLEAN = "CLEAN"
STATE_DETECTED = "DETECTED"
STATE_SUGGESTED = "SUGGESTED"
STATE_APPLIED = "APPLIED"
STATE_RESOLVED_SAVED = "RESOLVED_SAVED"
STATE_RESOLVED_NO_CHANGE = "RESOLVED_NO_CHANGE"
STATE_RESOLVED_UNDONE = "RESOLVED_UNDONE"

TERMINAL_STATES = frozenset({STATE_RESOLVED_SAVED, STATE_RESOLVED_NO_CHANGE, STATE_RESOLVED_UNDONE})
VALID_STATES = frozenset({STATE_CLEAN, STATE_DETECTED, STATE_SUGGESTED, STATE_APPLIED, *TERMINAL_STATES})
ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    STATE_CLEAN: frozenset({STATE_DETECTED, STATE_APPLIED}),
    STATE_DETECTED: frozenset({STATE_DETECTED, STATE_SUGGESTED, STATE_APPLIED, STATE_RESOLVED_NO_CHANGE}),
    STATE_SUGGESTED: frozenset({STATE_APPLIED, STATE_RESOLVED_SAVED, STATE_RESOLVED_NO_CHANGE}),
    STATE_APPLIED: frozenset({STATE_RESOLVED_SAVED, STATE_RESOLVED_NO_CHANGE, STATE_RESOLVED_UNDONE}),
    STATE_RESOLVED_SAVED: frozenset({STATE_DETECTED, STATE_APPLIED, STATE_RESOLVED_UNDONE}),
    STATE_RESOLVED_NO_CHANGE: frozenset({STATE_DETECTED, STATE_APPLIED}),
    STATE_RESOLVED_UNDONE: frozenset({STATE_DETECTED, STATE_APPLIED}),
}

CONTROLLABLE_CLASSES: dict[str, tuple[str, str]] = {
    "file_edited_snapshot": (
        "repeatedly re-attached edited file snapshots",
        "add generated/build/watch outputs to .claudeignore or pause auto-formatters during edits",
    ),
    "file_ide_context": (
        "repeated IDE opened-file/selection attachments",
        "toggle /ide off or disable auto-IDE context when working in the terminal",
    ),
    "todo_and_task": (
        "oversized or repeated todo/task list attachments",
        "prune completed todo items so finished tasks stop carrying on every turn",
    ),
    "file_at_mention": (
        "repeated @-mention file attachments",
        "avoid re-mentioning files already in context (Read cache serves them without re-attaching)",
    ),
    "memory_and_instructions": (
        "repeated nested memory/instruction reloads",
        "run /token-optimizer:apply-safe to dedupe overlapping instruction files",
    ),
    "hook_additional_context_other": (
        "repeated third-party hook context injections",
        "audit settings.json hooks that emit identical additionalContext on every turn",
    ),
    "diagnostics": (
        "repeated identical IDE/linter diagnostics",
        "mute unrelated workspace diagnostics or disconnect IDE diagnostics during non-edit turns",
    ),
    "plan_mode": (
        "repeated plan-mode attachments",
        "exit plan mode once implementation begins or run /clear with checkpoint",
    ),
    "hook_additional_context_to": (
        "duplicate Token Optimizer context injections",
        "exact-epoch dedup suppresses identical repeats automatically",
    ),
}

_RAW_TYPE_TO_CLASS: dict[str, str] = {
    "edited_text_file": "file_edited_snapshot", "changed_files": "file_edited_snapshot",
    "file_delta": "file_edited_snapshot", "external_file_edit": "file_edited_snapshot",
    "modified_file": "file_edited_snapshot",
    "opened_file_in_ide": "file_ide_context", "selected_lines_in_ide": "file_ide_context",
    "ide_selection": "file_ide_context", "ide_opened_file": "file_ide_context",
    "ide_at_mention": "file_ide_context", "ide_context": "file_ide_context",
    "file": "file_at_mention", "at_mention": "file_at_mention", "directory": "file_at_mention",
    "already_read_file": "file_at_mention", "pasted_text": "file_at_mention",
    "todo": "todo_and_task", "todo_reminder": "todo_and_task", "todo_reminder_delta": "todo_and_task",
    "todo_list": "todo_and_task", "todo_nudge": "todo_and_task",
    "task_reminder": "todo_and_task", "task_status": "todo_and_task",
    "task_progress": "todo_and_task", "tasks": "todo_and_task",
    "nested_memory": "memory_and_instructions", "claude_md": "memory_and_instructions",
    "agents_md": "memory_and_instructions", "memory": "memory_and_instructions",
    "relevant_memories": "memory_and_instructions", "auto_memory": "memory_and_instructions",
    "memory_reload": "memory_and_instructions", "output_style": "memory_and_instructions",
    "system_reminder": "memory_and_instructions", "context_reminder": "memory_and_instructions",
    "hook_additional_context": "hook_additional_context_other",
    "async_hook_response": "hook_additional_context_other",
    "diagnostics": "diagnostics", "new_diagnostics": "diagnostics", "ide_diagnostics": "diagnostics",
    "plan_mode": "plan_mode", "plan_mode_reentry": "plan_mode", "plan_mode_reminder": "plan_mode",
    "verify_plan_reminder": "plan_mode",
}

MIN_REPEAT_EVENTS = 3
MIN_WASTE_TOKENS = 2_000
RESOLVE_WINDOW_SECONDS = 300.0
RETENTION_SECONDS = 14 * 86400.0
MAX_DEDUP_HASHES = 64
MAX_PENDING_RECEIPTS = 128

_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9_.:@/-]{1,160}$")
_MARKER_NAME_RE = re.compile(r"^[0-9a-f]{64}\.json$")
_PASS: dict[str, Any] = {"kind": "pass"}
_PRICES_PATH = Path(__file__).resolve().parent.parent / "pricing" / "prices.json"
_PRICES_CACHE: Optional[dict[str, Any]] = None

_SAVINGS_SCHEMA = """
CREATE TABLE IF NOT EXISTS savings_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL, event_type TEXT NOT NULL,
    tokens_saved INTEGER NOT NULL, cost_saved_usd REAL NOT NULL,
    session_id TEXT, session_uuid TEXT, detail TEXT, model TEXT,
    unjoinable INTEGER DEFAULT 0, origin TEXT
);
CREATE TABLE IF NOT EXISTS attachment_guard_receipts (
    receipt_key TEXT PRIMARY KEY, savings_event_id INTEGER, recorded_at TEXT NOT NULL
);
"""


class InvalidStateTransition(ValueError):
    """Raised when a state transition violates the explicit attachment-guard state machine."""


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _estimate_tokens(text: str) -> int:
    if not text:
        return 0
    try:
        from token_estimate import estimate_host_billed_tokens
        return int(estimate_host_billed_tokens(text))
    except Exception:
        return max(1, int(round(len(text) / 3.3)))


def _safe_int(val: Any) -> int:
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
        return 0
    return max(0, int(val))


def _parse_iso_epoch(raw: Any) -> Optional[float]:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(raw):
        return float(raw)
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()
    except ValueError:
        return None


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


def _atomic_write_json(path: Path, state: dict[str, Any]) -> None:
    """Crash-consistent atomic write: mkstemp(0o600) -> flush -> fsync -> replace -> fsync(dir)."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".ag-state-", dir=str(path.parent))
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


def _read_json_safe(path: Path) -> Optional[dict[str, Any]]:
    try:
        if path.is_symlink():  # Windows has no O_NOFOLLOW
            return None
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return None
    try:
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            data = json.load(stream)
    except (OSError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _read_marker(path: Path) -> Optional[dict[str, Any]]:
    data = _read_json_safe(path)
    if data is None:
        return None
    st, gen = data.get("state"), data.get("generation")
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


def _state_dir(snapshot_dir: Path) -> Path:
    return Path(snapshot_dir) / "attachment-guard"


def _marker_path(snapshot_dir: Path, session_id: str) -> Path:
    return _state_dir(snapshot_dir) / (_sha256_hex(session_id) + ".json")


def _dedup_ledger_path(snapshot_dir: Path, session_id: str) -> Path:
    return _state_dir(snapshot_dir) / ("dedup-" + _sha256_hex(session_id)[:32] + ".json")


def _acquire_lock(snapshot_dir: Path, acquire_timeout: float = 0.025):
    from hook_runtime import LeaseLock
    sdir = _state_dir(snapshot_dir)
    sdir.mkdir(mode=0o700, parents=True, exist_ok=True)
    return LeaseLock(sdir / ".guard.lease", acquire_timeout=acquire_timeout, reclaim_released=True)


def resolved_mode(config_path: Optional[Path] = None, *, env: Optional[Mapping[str, str]] = None) -> str:
    env_map = os.environ if env is None else env
    raw_env = (env_map.get(ENV_MODE_KEY) or "").strip().lower()
    if raw_env in MODES:
        return raw_env
    if config_path is not None:
        val = str((_read_json_safe(config_path) or {}).get(CONFIG_MODE_KEY, "off")).strip().lower()
        if val in MODES:
            return val
    return "off"


def set_mode(config_path: Path, mode: str) -> dict[str, Any]:
    if mode not in MODES:
        raise ValueError(f"invalid mode: {mode!r}")
    cfg = _read_json_safe(config_path) or {}
    before, had_key = str(cfg.get(CONFIG_MODE_KEY, "off")), CONFIG_MODE_KEY in cfg
    cfg[CONFIG_MODE_KEY] = mode
    _atomic_write_json(config_path, cfg)
    if (_read_json_safe(config_path) or {}).get(CONFIG_MODE_KEY) != mode:
        raise OSError("config verification failed")
    return {"ok": True, "before": before, "after": mode, "had_key": had_key}


def undo_mode(config_path: Path, receipt: Mapping[str, Any]) -> bool:
    before, after = receipt.get("before"), receipt.get("after")
    if before not in MODES or after not in MODES:
        return False
    cfg = _read_json_safe(config_path) or {}
    if cfg.get(CONFIG_MODE_KEY) != after:
        return False
    if receipt.get("had_key"):
        cfg[CONFIG_MODE_KEY] = before
    else:
        cfg.pop(CONFIG_MODE_KEY, None)
    _atomic_write_json(config_path, cfg)
    verify = _read_json_safe(config_path) or {}
    return (verify.get(CONFIG_MODE_KEY) == before) if receipt.get("had_key") else (CONFIG_MODE_KEY not in verify)


def _render_attachment_text(a: dict[str, Any]) -> str:
    body = a.get("content") or a.get("text") or a.get("snippet") or a.get("files") or a.get("diagnostics")
    if isinstance(body, str):
        return body
    if body is None:
        return ""
    try:
        return json.dumps(body, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return str(body)


def _classify_attachment(a: dict[str, Any]) -> Optional[str]:
    low = str(a.get("type") or "").strip().lower()
    if low in ("hook_system_message", "hook_progress", "hook_cancelled", "hook_success", "token_usage", "budget_usd"):
        return None
    return _RAW_TYPE_TO_CLASS.get(low)


def _price_avoided_tokens(
    tokens_avoided: int,
    carried_turns: int,
    model: Optional[str],
    ttl: str = "1h",
    context_tokens: int = 0,
) -> Optional[float]:
    if tokens_avoided <= 0:
        return None
    card = _resolve_model_card(model, context_tokens)
    if not card:
        return None
    w_rate = card.get("cache_write_1h" if ttl == "1h" else "cache_write")
    r_rate = card.get("cache_read")
    if not isinstance(w_rate, (int, float)) or not isinstance(r_rate, (int, float)):
        return None
    usd = round((tokens_avoided * float(w_rate) + tokens_avoided * max(0, carried_turns) * float(r_rate)) / 1_000_000.0, 6)
    return usd if usd > 0.0 else None


def format_notice(
    att_class: str,
    repeat_events: int,
    repeat_tokens: int,
    est_turns: int,
    model: Optional[str],
    ttl: str = "1h",
    context_tokens: int = 0,
) -> str:
    """Build privacy-safe UI systemMessage with priced savings (zero raw paths/content)."""
    desc, action = CONTROLLABLE_CLASSES.get(
        att_class,
        ("repeated context attachments", "review active IDE/file/hook attachments"),
    )
    tok_label = f"{repeat_tokens / 1000:,.1f}K" if repeat_tokens >= 1000 else str(repeat_tokens)
    usd = _price_avoided_tokens(repeat_tokens, est_turns, model, ttl=ttl, context_tokens=context_tokens)
    price_part = f" (est. ~${usd:,.2f} avoided across next {est_turns} turns)" if usd is not None else ""
    return (
        f"Token Optimizer: detected {repeat_events}x {desc} "
        f"({tok_label} repeat tokens{price_part}). "
        f"Suggestion: {action}. Nothing was changed automatically."
    )


def dedup_additional_context(
    text: str,
    *,
    session_id: str,
    epoch_id: str,
    snapshot_dir: Path,
    model: Optional[str] = None,
    ttl: str = "1h",
    now: Optional[float] = None,
) -> tuple[Optional[str], bool]:
    """Exact-epoch dedup for Token Optimizer's own `additionalContext` (zero hot-path SQLite)."""
    if (
        not isinstance(text, str) or not text.strip()
        or not isinstance(session_id, str) or not _SESSION_ID_RE.fullmatch(session_id)
    ):
        return text, False

    norm = text.strip()
    content_hash = _sha256_hex(norm)[:24]
    ep_key = str(epoch_id or "0")[:64]
    lpath = _dedup_ledger_path(snapshot_dir, session_id)
    now_s = time.time() if now is None else float(now)

    try:
        with _acquire_lock(snapshot_dir) as held:
            if not held:
                return text, False
            ledger = _read_json_safe(lpath) or {}
            gen = int(ledger.get("generation") or 0) if isinstance(ledger.get("generation"), int) else 0
            pending = [r for r in (ledger.get("pending_receipts") or []) if isinstance(r, dict)]
            seen = (
                [h for h in (ledger.get("seen_hashes") or []) if isinstance(h, str)]
                if ledger.get("epoch_id") == ep_key else []
            )
            if content_hash in seen:
                tok = _estimate_tokens(norm)
                seq = int(ledger.get("dedup_seq") or 0) + 1
                if len(pending) < MAX_PENDING_RECEIPTS:
                    pending.append({
                        "receipt_key": f"dedup:{session_id}:{ep_key}:{content_hash}:{seq}",
                        "session_id": session_id,
                        "att_class": "hook_additional_context_to",
                        "tokens_saved": tok,
                        "carried_turns": 1,
                        "model": model if isinstance(model, str) and _MODEL_ID_RE.fullmatch(model) else None,
                        "ttl": ttl if ttl in ("5m", "1h") else "1h",
                        "recorded_at": now_s,
                    })
                _atomic_write_json(lpath, {
                    "schema_version": 1, "session_id": session_id, "epoch_id": ep_key,
                    "generation": gen + 1, "dedup_seq": seq,
                    "seen_hashes": seen[-MAX_DEDUP_HASHES:],
                    "pending_receipts": pending, "updated_at": now_s,
                })
                return None, True

            seen.append(content_hash)
            _atomic_write_json(lpath, {
                "schema_version": 1, "session_id": session_id, "epoch_id": ep_key,
                "generation": gen + 1, "dedup_seq": int(ledger.get("dedup_seq") or 0),
                "seen_hashes": seen[-MAX_DEDUP_HASHES:],
                "pending_receipts": pending, "updated_at": now_s,
            })
            return text, False
    except (OSError, TypeError, ValueError, OverflowError):
        return text, False


def _scan_transcript_attachment_stats(
    transcript_path: Path,
    *,
    since_ts: Optional[float] = None,
) -> dict[str, Any]:
    """Scan one session transcript off-hot-path for controllable attachment repeat/bloat stats."""
    out: dict[str, Any] = {"turns": 0, "model": None, "ttl": "1h", "context": 0, "by_class": {}}
    if transcript_path.is_symlink() or not transcript_path.is_file():
        return out

    epoch_hashes: dict[str, set[str]] = {}
    stats: dict[str, dict[str, int]] = {}
    try:
        with transcript_path.open("r", encoding="utf-8", errors="replace") as stream:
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
                rtype = row.get("type")
                if rtype == "system" and row.get("subtype") == "compact_boundary":
                    epoch_hashes.clear()
                    continue
                if since_ts is not None and (ts is None or ts < since_ts):
                    continue
                if rtype == "assistant" and isinstance(row.get("message"), dict):
                    msg = row["message"]
                    usage = msg.get("usage")
                    model = msg.get("model") or row.get("model")
                    if isinstance(usage, dict) and usage and model != "<synthetic>":
                        out["turns"] += 1
                        if isinstance(model, str) and _MODEL_ID_RE.fullmatch(model):
                            out["model"] = model
                        cdict = usage.get("cache_creation") if isinstance(usage.get("cache_creation"), dict) else {}
                        w1, w5 = _safe_int(cdict.get("ephemeral_1h_input_tokens")), _safe_int(cdict.get("ephemeral_5m_input_tokens"))
                        out["ttl"] = "1h" if w1 > 0 else ("5m" if w5 > 0 else "1h")
                        out["context"] = (
                            _safe_int(usage.get("input_tokens"))
                            + _safe_int(usage.get("cache_read_input_tokens"))
                            + max(_safe_int(usage.get("cache_creation_input_tokens")), w1 + w5)
                        )
                elif rtype == "attachment" and isinstance(row.get("attachment"), dict):
                    a = row["attachment"]
                    cls = _classify_attachment(a)
                    if cls is None or cls not in CONTROLLABLE_CLASSES:
                        continue
                    try:
                        from token_estimate import size_content as _size_content
                        sized = _size_content(a, walk_attachment=True, compute_hashes=True)
                        tok = sized.total_tokens
                        norm_k = sized.clean_text.strip()
                        if sized.media_hash:
                            norm_k = f"{norm_k}|media:{sized.media_hash}"
                    except Exception:
                        norm_k = _render_attachment_text(a).strip()
                        tok = _estimate_tokens(norm_k) if norm_k else 0
                    if tok <= 0 or not norm_k:
                        continue
                    h = _sha256_hex(norm_k)[:24]
                    seen = epoch_hashes.setdefault(cls, set())
                    b = stats.setdefault(cls, {"events": 0, "repeat_events": 0, "total_tokens": 0, "repeat_tokens": 0})
                    b["events"] += 1
                    b["total_tokens"] += tok
                    if h in seen:
                        b["repeat_events"] += 1
                        b["repeat_tokens"] += tok
                    else:
                        seen.add(h)
    except OSError:
        return out

    out["by_class"] = stats
    return out


def scan_transcript(
    transcript_path: Path,
    *,
    session_id: str,
    snapshot_dir: Path,
    now: Optional[float] = None,
) -> Optional[dict[str, Any]]:
    """Off-hot-path scanner (Stop / refresh): detects top controllable attachment waste -> DETECTED."""
    if not isinstance(session_id, str) or not _SESSION_ID_RE.fullmatch(session_id):
        return None
    scan = _scan_transcript_attachment_stats(transcript_path)
    candidates = [
        (st["repeat_tokens"], st["repeat_events"], cls, st)
        for cls, st in scan["by_class"].items()
        if st["repeat_events"] >= MIN_REPEAT_EVENTS or st["repeat_tokens"] >= MIN_WASTE_TOKENS
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda item: (-item[0], -item[1], item[2]))
    rep_tok, rep_ev, top_cls, top_st = candidates[0]

    turns = max(1, int(scan["turns"]))
    finding_key = f"{top_cls}:{rep_ev}:{rep_tok}"
    now_s = time.time() if now is None else float(now)
    mpath = _marker_path(snapshot_dir, session_id)

    try:
        with _acquire_lock(snapshot_dir) as held:
            if not held:
                return None
            current = _read_marker(mpath)
            cur_state = current["state"] if current else STATE_CLEAN
            cur_gen = int(current["generation"]) if current else 0
            if current and (current.get("finding_key") == finding_key or cur_state in (STATE_SUGGESTED, STATE_APPLIED)):
                return current
            next_gen = cur_gen + 1
            _validate_transition(cur_state, STATE_DETECTED, cur_gen, next_gen)
            record = {
                "schema_version": 1, "state": STATE_DETECTED, "generation": next_gen,
                "session_id": session_id, "project_hash": _sha256_hex(transcript_path.parent.name)[:24],
                "att_class": top_cls, "finding_key": finding_key,
                "repeat_events": rep_ev, "repeat_tokens": rep_tok,
                "baseline_per_turn_tokens": round(top_st["total_tokens"] / float(turns), 2),
                "baseline_turns": turns, "model": scan["model"], "ttl": scan["ttl"],
                "context": scan["context"], "detected_at": now_s,
            }
            _atomic_write_json(mpath, record)
            return record
    except (OSError, InvalidStateTransition):
        return None


def evaluate(
    hook_input: Mapping[str, Any],
    *,
    snapshot_dir: Path,
    config_path: Optional[Path] = None,
    now: Optional[float] = None,
    env: Optional[Mapping[str, str]] = None,
) -> dict[str, Any]:
    """Hot-path UserPromptSubmit evaluator (< 0.1 ms warm; 0 transcript scans, 0 SQLite)."""
    if resolved_mode(config_path, env=env) == "off":
        return dict(_PASS)
    env_map = os.environ if env is None else env
    if env_map.get("TOKEN_OPTIMIZER_KEEPWARM_PING") or "agent_id" in hook_input:
        return dict(_PASS)
    session_id = hook_input.get("session_id")
    if not isinstance(session_id, str) or not _SESSION_ID_RE.fullmatch(session_id):
        return dict(_PASS)

    mpath = _marker_path(snapshot_dir, session_id)
    peek = _read_marker(mpath)
    if peek is None or peek.get("state") != STATE_DETECTED:
        return dict(_PASS)

    now_s = time.time() if now is None else float(now)
    try:
        with _acquire_lock(snapshot_dir) as held:
            if not held:
                return dict(_PASS)
            current = _read_marker(mpath)
            if current is None or current.get("state") != STATE_DETECTED:
                return dict(_PASS)
            cur_gen = int(current["generation"])
            next_gen = cur_gen + 1
            _validate_transition(STATE_DETECTED, STATE_SUGGESTED, cur_gen, next_gen)
            updated = dict(current)
            updated["state"] = STATE_SUGGESTED
            updated["generation"] = next_gen
            updated["suggested_at"] = now_s
            _atomic_write_json(mpath, updated)
    except (OSError, InvalidStateTransition):
        return dict(_PASS)

    est_turns = max(5, min(20, int(updated.get("baseline_turns") or 5)))
    text = format_notice(
        str(updated.get("att_class") or "file_edited_snapshot"),
        int(updated.get("repeat_events") or 0),
        int(updated.get("repeat_tokens") or 0),
        est_turns,
        updated.get("model"),
        ttl=str(updated.get("ttl") or "1h"),
        context_tokens=int(updated.get("context") or 0),
    )
    return {
        "kind": "warn", "text": text, "att_class": updated.get("att_class"),
        "finding_key": updated.get("finding_key"), "state": STATE_SUGGESTED,
    }


def record_action(
    *,
    snapshot_dir: Path,
    session_id: str,
    att_class: str,
    baseline_per_turn_tokens: float,
    project_name: str,
    model: Optional[str] = None,
    ttl: str = "1h",
    now: Optional[float] = None,
) -> Optional[dict[str, Any]]:
    """Record a user-applied reversible hygiene action (-> APPLIED)."""
    if (
        not isinstance(session_id, str) or not _SESSION_ID_RE.fullmatch(session_id)
        or att_class not in CONTROLLABLE_CLASSES or baseline_per_turn_tokens <= 0
    ):
        return None
    now_s = time.time() if now is None else float(now)
    mpath = _marker_path(snapshot_dir, session_id)
    try:
        with _acquire_lock(snapshot_dir) as held:
            if not held:
                return None
            current = _read_marker(mpath)
            cur_state = current["state"] if current else STATE_CLEAN
            cur_gen = int(current["generation"]) if current else 0
            next_gen = cur_gen + 1
            _validate_transition(cur_state, STATE_APPLIED, cur_gen, next_gen)
            record = dict(current or {})
            record.update({
                "schema_version": 1, "state": STATE_APPLIED, "generation": next_gen,
                "session_id": session_id, "project_hash": _sha256_hex(project_name)[:24],
                "att_class": att_class,
                "finding_key": record.get("finding_key") or f"applied:{att_class}:{int(now_s)}",
                "baseline_per_turn_tokens": round(float(baseline_per_turn_tokens), 2),
                "model": model if isinstance(model, str) and _MODEL_ID_RE.fullmatch(model) else record.get("model"),
                "ttl": ttl if ttl in ("5m", "1h") else record.get("ttl", "1h"),
                "applied_at": now_s,
            })
            _atomic_write_json(mpath, record)
            return record
    except (OSError, InvalidStateTransition):
        return None


def undo_action(*, snapshot_dir: Path, session_id: str, now: Optional[float] = None) -> bool:
    """Transition APPLIED/RESOLVED_SAVED -> RESOLVED_UNDONE so future turns stop accruing."""
    if not isinstance(session_id, str) or not _SESSION_ID_RE.fullmatch(session_id):
        return False
    now_s = time.time() if now is None else float(now)
    mpath = _marker_path(snapshot_dir, session_id)
    try:
        with _acquire_lock(snapshot_dir) as held:
            if not held:
                return False
            current = _read_marker(mpath)
            if current is None:
                return False
            cur_state, cur_gen = current["state"], int(current["generation"])
            next_gen = cur_gen + 1
            _validate_transition(cur_state, STATE_RESOLVED_UNDONE, cur_gen, next_gen)
            updated = dict(current)
            updated["state"] = STATE_RESOLVED_UNDONE
            updated["generation"] = next_gen
            updated["undone_at"] = now_s
            _atomic_write_json(mpath, updated)
            return True
    except (OSError, InvalidStateTransition):
        return False


def _record_savings_event_idempotent(
    trends_db: Path,
    *,
    receipt_key: str,
    tokens_saved: int,
    cost_saved_usd: float,
    session_id: str,
    att_class: str,
    model: Optional[str],
    origin: str = "local",
    tier: str = "estimated",
) -> str:
    """Atomically claim receipt and insert one savings_events row with read-back verification."""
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

        now_iso = datetime.now(timezone.utc).isoformat()
        conn.execute("BEGIN IMMEDIATE")
        claimed = conn.execute(
            "INSERT OR IGNORE INTO attachment_guard_receipts (receipt_key, savings_event_id, recorded_at) VALUES (?, NULL, ?)",
            (receipt_key, now_iso),
        )
        if claimed.rowcount != 1:
            conn.rollback()
            return "duplicate"

        safe_tier = "observed" if tier == "observed" else "estimated"
        detail_json = json.dumps(
            {"tier": safe_tier, "att_class": att_class, "saved": int(tokens_saved)},
            sort_keys=True, separators=(",", ":"),
        )
        cur = conn.execute(
            "INSERT INTO savings_events (timestamp, event_type, tokens_saved, cost_saved_usd, session_id, session_uuid, detail, model, unjoinable, origin) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?)",
            (now_iso, EVENT_TYPE, int(tokens_saved), float(cost_saved_usd), session_id,
             session_id, detail_json, model or "", origin),
        )
        if cur.rowcount != 1 or not conn.execute("SELECT 1 FROM savings_events WHERE rowid = ?", (cur.lastrowid,)).fetchone():
            conn.rollback()
            raise sqlite3.IntegrityError("savings_events insert verification failed")

        conn.execute("UPDATE attachment_guard_receipts SET savings_event_id = ? WHERE receipt_key = ?", (cur.lastrowid, receipt_key))
        conn.commit()
        try:
            os.chmod(str(trends_db), 0o600)
        except OSError:
            pass
        return "inserted"
    finally:
        conn.close()


def _resolve_dedup_ledgers(sdir: Path, snapshot_dir: Path, trends_db: Path, origin: str) -> int:
    inserted = 0
    for entry in sorted(sdir.glob("dedup-*.json")):
        if entry.is_symlink() or not entry.is_file():
            continue
        ledger = _read_json_safe(entry)
        if not ledger:
            continue
        pending = [r for r in (ledger.get("pending_receipts") or []) if isinstance(r, dict)]
        if not pending:
            continue
        for rec in pending:
            tok, turns = _safe_int(rec.get("tokens_saved")), _safe_int(rec.get("carried_turns"))
            usd = _price_avoided_tokens(tok, turns, rec.get("model"), ttl=str(rec.get("ttl") or "1h"))
            rkey, sid = str(rec.get("receipt_key") or ""), str(rec.get("session_id") or "")
            if not rkey or not sid or usd is None:
                continue
            try:
                status = _record_savings_event_idempotent(
                    trends_db, receipt_key=rkey, tokens_saved=tok, cost_saved_usd=usd,
                    session_id=sid, att_class=str(rec.get("att_class") or "hook_additional_context_to"),
                    model=rec.get("model"), origin=origin, tier="observed",
                )
            except (OSError, sqlite3.Error):
                break  # Retry the batch. Already committed receipts are idempotent.
            if status == "inserted":
                inserted += 1
        else:
            try:
                with _acquire_lock(snapshot_dir) as held:
                    if not held:
                        continue
                    latest = _read_json_safe(entry)
                    if latest is None or latest.get("generation") != ledger.get("generation"):
                        continue
                    latest["pending_receipts"] = []
                    latest["generation"] = int(latest.get("generation") or 0) + 1
                    _atomic_write_json(entry, latest)
            except OSError:
                continue
    return inserted


def resolve(
    *,
    snapshot_dir: Path,
    projects_dir: Path,
    trends_db: Path,
    now: Optional[float] = None,
    origin: str = "local",
) -> dict[str, int]:
    """Off-hot-path resolver: flushes dedup receipts and verifies post-action attachment drops."""
    now_s = time.time() if now is None else float(now)
    sdir = _state_dir(snapshot_dir)
    stats = {"resolved_saved": 0, "inserted_events": 0, "no_change": 0, "dedup_inserted": 0}
    if not sdir.is_dir() or sdir.is_symlink():
        return stats

    dedup_ins = _resolve_dedup_ledgers(sdir, snapshot_dir, trends_db, origin)
    stats["dedup_inserted"] += dedup_ins
    stats["inserted_events"] += dedup_ins

    project_map: dict[str, Path] = {}
    if projects_dir.is_dir() and not projects_dir.is_symlink():
        for p in projects_dir.iterdir():
            if p.is_dir() and not p.is_symlink():
                project_map[_sha256_hex(p.name)[:24]] = p

    for entry in sorted(sdir.iterdir()):
        if not _MARKER_NAME_RE.fullmatch(entry.name) or entry.is_symlink() or not entry.is_file():
            continue
        marker = _read_marker(entry)
        if marker is None:
            continue
        cur_state = marker["state"]
        anchor_ts = float(marker.get("applied_at") or marker.get("suggested_at") or marker.get("detected_at") or 0.0)
        if cur_state in TERMINAL_STATES:
            if anchor_ts > 0 and now_s - anchor_ts > RETENTION_SECONDS:
                try:
                    entry.unlink(missing_ok=True)
                except OSError:
                    pass
            continue
        if cur_state not in (STATE_SUGGESTED, STATE_APPLIED) or anchor_ts <= 0 or now_s - anchor_ts < RESOLVE_WINDOW_SECONDS:
            continue

        pdir = project_map.get(str(marker.get("project_hash") or ""))
        sid, att_class = str(marker.get("session_id") or ""), str(marker.get("att_class") or "")
        baseline_rate = float(marker.get("baseline_per_turn_tokens") or 0.0)
        next_state, saved_tokens, saved_usd = STATE_RESOLVED_NO_CHANGE, 0, 0.0

        # A notice alone earns nothing: attachments also stop when the work moves on.
        if (cur_state == STATE_APPLIED and pdir is not None and sid
                and att_class in CONTROLLABLE_CLASSES and baseline_rate > 0):
            after_scan = _scan_transcript_attachment_stats(pdir / f"{sid}.jsonl", since_ts=anchor_ts)
            after_turns = int(after_scan["turns"])
            if after_turns >= 2:
                after_cls = after_scan["by_class"].get(att_class) or {"total_tokens": 0}
                drop_per_turn = baseline_rate - (after_cls["total_tokens"] / float(after_turns))
                if drop_per_turn > 0:
                    tok_saved = int(round(drop_per_turn * after_turns))
                    model = after_scan["model"] or marker.get("model")
                    ttl = after_scan["ttl"] or str(marker.get("ttl") or "1h")
                    ctx = int(after_scan["context"] or marker.get("context") or 0)
                    usd = _price_avoided_tokens(tok_saved, max(1, after_turns // 2), model, ttl=ttl, context_tokens=ctx)
                    if tok_saved > 0 and usd is not None:
                        status = _record_savings_event_idempotent(
                            trends_db,
                            receipt_key=f"att:{sid}:{marker.get('finding_key')}:{int(anchor_ts)}",
                            tokens_saved=tok_saved, cost_saved_usd=usd, session_id=sid,
                            att_class=att_class, model=model, origin=origin, tier="estimated",
                        )
                        next_state, saved_tokens, saved_usd = STATE_RESOLVED_SAVED, tok_saved, usd
                        stats["resolved_saved"] += 1
                        if status == "inserted":
                            stats["inserted_events"] += 1

        if next_state == STATE_RESOLVED_NO_CHANGE:
            stats["no_change"] += 1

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
                updated["state"], updated["generation"], updated["resolved_at"] = next_state, next_gen, now_s
                if next_state == STATE_RESOLVED_SAVED:
                    updated["tokens_saved"], updated["cost_saved_usd"] = saved_tokens, saved_usd
                _atomic_write_json(entry, updated)
        except (OSError, InvalidStateTransition):
            continue

    return stats
