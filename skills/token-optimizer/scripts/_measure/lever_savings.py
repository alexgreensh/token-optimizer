"""Per-user savings accounting for the combined savings levers.

Measures each lever ONLY when the action actually occurred in that user's own
session, priced with that session's real model card and actual cache state,
labelled measured vs estimated, and persisted idempotently in `savings_events`.

Levers:
  1. `carry_result_shrink` (measured): lossless tool-result shrink
     (`carry_file_read_shrink`, `carry_search_shrink`, `carry_dup_block_shrink`,
     `carry_log_noise_shrink`) priced across arrival + subsequent carry turns up
     to the next compaction via `_counted_score_detail` (parity with
     `scripts/oracle_result_carry.py` / `oracle_workload_billing.py`).
  2. `unused_setup` (measured when verified before/after, else estimated):
     applied unused-setup trims (`defer_mcp`, `enable_tool_search`,
     `dedupe_instructions`, `trim_skill_listing`, `unused_skill`,
     `duplicate_skill`, `unused_mcp`) counted ONLY after the user applies them
     and priced across that user's own post-trim requests with each request's
     real model card and cache state (parity with `scripts/oracle_prefix_carry.py`).
  3. `cache_write_policy` (estimated): realized net value of an active cache-TTL
     policy (1h subagent hits over 5m..60m gaps net of 1h write premium) and
     post-stabilization avoidable within-TTL cache-break reduction vs the user's
     own pre-fix baseline (parity with `scripts/oracle_cache_ttl.py`).
  4. `keepwarm` (estimated): warm-resume reloads avoided net of actual ping
     spend from `keepwarm_detect_realized` + `keepwarm_economics.headline_pool`
     (parity with `scripts/oracle_cache_ttl.py::_eval_keepwarm`).
  5. `tool_loading` (measured): schemas of hardly used built-in tools kept behind
     ToolSearch, net of every cost; recorded by `_measure/tool_loading.py`.
  6. `shared_prefix` (estimated): session listings read from the shared system
     prompt instead of rewritten (see `shared_prefix_savings`).
  7. `suggestion_pause` (estimated): next-prompt guesses not made for a person who
     never uses them (see `suggestion_savings`).
  8. `listing_trim` (measured): opening sentences in place of whole instructions for
     hardly used MCP servers; recorded by `_measure/listing_trim.py`.
  9. `skill_bodies` (measured): long skills come back shorter after a compaction;
     recorded by `_measure/skill_bodies.py`.

Explicit state machine per lever event key (`backfill_key` / `pause_key`):
  UNOBSERVED -> APPLIED_PENDING_SESSIONS -> RECORDED -> SUPERSEDED_OR_UNDONE
  - UNOBSERVED / APPLIED_PENDING_SESSIONS: no row in `savings_events`; UI shows
    "not measured yet" (never 0, never fabricated).
  - RECORDED: one immutable row per unique key via `INSERT OR IGNORE` on the
    partial unique index (`idx_savings_events_backfill_key` / `pause_key`).
  - SUPERSEDED_OR_UNDONE: structural trims closed on undo stop accruing in
    later sessions while preserving prior realized rows.

Runs strictly off hook hot paths (0 ms added hook latency). Python 3.9+ stdlib.
"""
from __future__ import annotations

import bisect
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import sqlite3
import tempfile
from typing import Any, Mapping, Optional, Sequence

from . import carry_netting, shared_prefix_savings, skill_listing_savings, structural_ledger, structural_value, suggestion_savings

ORIGIN = "lever_savings"
CARRY_FEATURES = frozenset({
    "carry_file_read_shrink", "carry_search_shrink",
    "carry_dup_block_shrink", "carry_log_noise_shrink", "carry_shell_noise_shrink",
})

EVENT_CARRY_SHRINK = "carry_result_shrink"
EVENT_UNUSED_SETUP = "unused_setup_trim"
EVENT_CACHE_TTL = "cache_ttl_policy_estimated"
EVENT_CACHE_BREAK = "cache_break_avoided_estimated"
EVENT_KEEPWARM = "keepwarm_estimated"
EVENT_TOOL_LOADING = "tool_schema_deferral"
EVENT_LISTING_TRIM = "listing_trim"
EVENT_SKILL_BODIES = "skill_bodies"
EVENT_SKILL_LISTING_OBSERVED = skill_listing_savings.EVENT_OBSERVED
EVENT_SKILL_LISTING_ESTIMATED = skill_listing_savings.EVENT_ESTIMATED
EVENT_SKILL_LISTING_REVERSAL = skill_listing_savings.EVENT_REVERSAL

# Popped out of raw _net_realized_savings measured totals so carry_result_shrink
# never double-counts compression_events + counted_reread, unused_setup_trim never
# double-counts structural_savings, and cache_* stay in the estimated tier.
EVENT_SHARED_PREFIX = shared_prefix_savings.EVENT
EVENT_SUGGESTION = suggestion_savings.EVENT
POPPED_EVENT_TYPES = (
    EVENT_CARRY_SHRINK, EVENT_UNUSED_SETUP, EVENT_CACHE_TTL, EVENT_CACHE_BREAK,
    EVENT_SHARED_PREFIX, EVENT_SUGGESTION,
    EVENT_SKILL_LISTING_OBSERVED, EVENT_SKILL_LISTING_ESTIMATED, EVENT_SKILL_LISTING_REVERSAL,
)
# tool_schema_deferral, listing_trim and skill_bodies are counted nowhere else, so they stay in the measured total.
LEVER_EVENT_TYPES = POPPED_EVENT_TYPES + (EVENT_TOOL_LOADING, EVENT_LISTING_TRIM, EVENT_SKILL_BODIES)
CORE_LEVER_ORDER = ("carry_result_shrink", "tool_loading", "listing_trim", "unused_setup", "cache_write_policy", "keepwarm")
LEVER_ORDER = CORE_LEVER_ORDER + ("shared_prefix", "suggestion_pause", "skill_listing_policy", "skill_bodies")
SHOWN_ONCE_BOOKED = ("skill_bodies",)  # only long sessions with long skills ever have this line
MEASURED_BY_DEFAULT = ("carry_result_shrink", "tool_loading", "listing_trim", "skill_bodies", "skill_listing_policy")
LEVER_LABELS = {
    "carry_result_shrink": "Lossless tool-result shrink",
    "tool_loading": "Tools loaded on demand",
    "listing_trim": "Shorter MCP guides",
    "skill_bodies": "Shorter skills after a compaction",
    "unused_setup": "Unused-setup trims",
    "cache_write_policy": "Cache-write policy & breaks",
    "keepwarm": "Keep-warm across breaks",
    "shared_prefix": shared_prefix_savings.LABEL,
    "suggestion_pause": suggestion_savings.LABEL,
    "skill_listing_policy": "Skill-listing policy",
}
PILOT_LABELS = {
    "carry_result_shrink": "Tool-result shrink",
    "tool_loading": "Tools on demand",
    "listing_trim": "Shorter MCP guides",
    "skill_bodies": "Shorter re-sent skills",
    "unused_setup": "Unused-setup trims",
    "cache_write_policy": "Cache-write & breaks",
    "keepwarm": "Keep-warm",
    "shared_prefix": shared_prefix_savings.LABEL,
    "suggestion_pause": suggestion_savings.LABEL,
    "skill_listing_policy": "Skill-listing policy",
}
NOT_MEASURED = "not measured yet"
CACHE_BREAK_BASELINE_FILE = "cache_break_baseline.json"
_TTL_5M_S, _TTL_1H_S = 300.0, 3600.0
_MULT_READ, _MULT_WRITE_5M, _MULT_WRITE_1H = 0.1, 1.25, 2.0


def _nonneg_int(val: Any) -> int:
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val) or val < 0:
        return 0
    return int(val)


def _finite_float(val: Any) -> Optional[float]:
    if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
        return None
    return float(val)


def _parse_iso_epoch(raw: Any) -> Optional[float]:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(raw):
        return float(raw)
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        dt = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        return (dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt).timestamp()
    except ValueError:
        return None


def _utc_naive(raw: Any) -> Optional[datetime]:
    ep = _parse_iso_epoch(raw)
    return datetime.fromtimestamp(ep, tz=timezone.utc).replace(tzinfo=None) if ep is not None else None


def _local_naive_iso(raw: Any) -> str:
    ep = _parse_iso_epoch(raw)
    return datetime.fromtimestamp(ep).isoformat() if ep is not None else datetime.now().isoformat()


def _tier_data(facade) -> dict[str, Any]:
    tier = facade._load_pricing_tier()
    return facade.PRICING_TIERS.get(tier, facade.PRICING_TIERS["anthropic"])


def _card_for(facade, model: Optional[str], tier_data: dict[str, Any],
              prompt_tokens: Optional[int] = None, *, as_of: Any) -> Optional[dict[str, Any]]:
    if not model:
        return None
    try:
        card = facade._counted_exact_card(model, tier_data, prompt_tokens=prompt_tokens, as_of=as_of)
    except Exception:
        return None
    if not isinstance(card, dict):
        return None
    inp = _finite_float(card.get("input"))
    return card if (inp is not None and inp > 0.0) else None


def _turn_cache_class(turn: Mapping[str, Any]) -> tuple[int, int, int, int]:
    cw1 = _nonneg_int(turn.get("cache_creation_1h", turn.get("cache_write_1h")))
    cw5 = _nonneg_int(turn.get("cache_creation_5m", turn.get("cache_write_5m")))
    cw_tot = max(_nonneg_int(turn.get("cache_creation", turn.get("cache_write_total"))), cw1 + cw5)
    cr = _nonneg_int(turn.get("cache_read"))
    if cw_tot > 0 and cw1 == 0 and cw5 == 0:
        if str(turn.get("ttl") or "").lower() == "5m":
            cw5 = cw_tot
        else:
            cw1 = cw_tot
    return (cw_tot, cw1, cw5, cr)


def _turn_prompt_tokens(turn: Mapping[str, Any]) -> int:
    cw_tot, _, _, cr = _turn_cache_class(turn)
    return _nonneg_int(turn.get("input_tokens", turn.get("fresh_input"))) + cr + cw_tot


def _normalize_turns_for_counted(turns: Sequence[Any]) -> list[tuple]:
    out: list[tuple] = []
    for turn in turns:
        if isinstance(turn, tuple) and len(turn) >= 2:
            out.append(turn)
            continue
        if not isinstance(turn, Mapping):
            continue
        dt = _utc_naive(turn.get("timestamp"))
        if dt is not None:
            out.append((dt, str(turn.get("model") or ""), _turn_prompt_tokens(turn), _turn_cache_class(turn)))
    out.sort(key=lambda r: r[0])
    return out


def _normalize_compacts(compacts: Optional[Sequence[Any]]) -> list[datetime]:
    out: list[datetime] = []
    for c in compacts or ():
        dt = (c.astimezone(timezone.utc).replace(tzinfo=None) if c.tzinfo else c) if isinstance(c, datetime) else _utc_naive(c)
        if dt is not None:
            out.append(dt)
    out.sort()
    return out


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Ensure idempotency columns and partial unique index exist on savings_events."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(savings_events)").fetchall()}
    if "origin" not in cols:
        conn.execute("ALTER TABLE savings_events ADD COLUMN origin TEXT")
    if "backfill_key" not in cols:
        conn.execute("ALTER TABLE savings_events ADD COLUMN backfill_key TEXT")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_savings_events_backfill_key "
        "ON savings_events (backfill_key) WHERE backfill_key IS NOT NULL"
    )


def _insert_event_idempotent(
    conn: sqlite3.Connection, *, timestamp: str, event_type: str, tokens_saved: int,
    cost_saved_usd: float, session_id: Optional[str], session_uuid: Optional[str],
    detail: dict[str, Any], model: Optional[str], idempotency_key: str,
    unjoinable: int = 0, origin: str = ORIGIN,
) -> int:
    """Insert one savings_events row idempotently. Returns 1 if inserted, 0 if replay."""
    if not idempotency_key:
        raise ValueError("idempotency_key is required")
    ensure_schema(conn)
    cur = conn.execute(
        "INSERT OR IGNORE INTO savings_events "
        "(timestamp, event_type, tokens_saved, cost_saved_usd, session_id, "
        "session_uuid, detail, model, unjoinable, origin, backfill_key) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (timestamp, event_type, int(tokens_saved), round(float(cost_saved_usd), 6),
         session_id, session_uuid, json.dumps(detail, sort_keys=True, separators=(",", ":")),
         model or "unknown", int(unjoinable), origin, idempotency_key),
    )
    return int(cur.rowcount or 0)


# ------------------------------------------------------------------ Lever 1

def record_carry_shrink_session(
    facade, conn: sqlite3.Connection, *, session_uuid: str,
    events: Sequence[Mapping[str, Any]], turns: Optional[Sequence[Any]] = None,
    compacts: Optional[Sequence[Any]] = None, transcript_path: Optional[Path] = None,
    commit: bool = True,
) -> dict[str, Any]:
    """Price and record idempotent savings_events for Lever 1 (lossless tool-result shrink)."""
    ensure_schema(conn)
    tier_data = _tier_data(facade)
    norm_turns: list[tuple] = []
    norm_compacts: list[datetime] = []
    if turns is not None:
        norm_turns = _normalize_turns_for_counted(turns)
        norm_compacts = _normalize_compacts(compacts)
    elif transcript_path is not None and Path(transcript_path).exists():
        w_turns, w_compacts, _ = facade._counted_walk_transcript(Path(transcript_path))
        norm_turns, norm_compacts = list(w_turns or []), list(w_compacts or [])

    inserted = total_tokens = 0
    total_usd = total_ref_units = 0.0
    for ev in events:
        feature = str(ev.get("feature") or "")
        removed = _nonneg_int(ev.get("tokens_removed"))
        if feature not in CARRY_FEATURES or removed <= 0:
            continue
        ev_id = str(ev.get("id") or ev.get("tool_use_id") or "")
        if not ev_id:
            ev_id = hashlib.sha1(f"{session_uuid}|{feature}|{ev.get('timestamp')}|{removed}".encode()).hexdigest()[:16]
        ev_ts_raw, ev_model = ev.get("timestamp"), str(ev.get("model") or "")
        ev_dt = _utc_naive(ev_ts_raw)
        oneshot_usd = reread_usd = ref_units = 0.0
        reread_tokens = turns_counted = 0
        basis = "unobserved_turns"

        if norm_turns and ev_dt is not None:
            score = facade._counted_score_detail(norm_turns, norm_compacts, ev_dt, removed, tier_data)
            if score.get("observed"):
                oneshot_usd = float(score.get("oneshot_usd") or 0.0)
                reread_usd = float(score.get("reread_usd") or 0.0)
                reread_tokens = int(score.get("reread_tokens") or 0)
                turns_counted = int(score.get("turns_counted") or 0)
                basis = "transcript_counted"
                ref_units = _carry_reference_units(facade, norm_turns, norm_compacts, ev_dt, removed, tier_data)
                if not ev_model or ev_model == "unknown":
                    idx = bisect.bisect_right([t[0] for t in norm_turns], ev_dt)
                    if idx < len(norm_turns):
                        ev_model = str(norm_turns[idx][1] or "")
        if basis == "unobserved_turns":
            card = _card_for(facade, ev_model, tier_data, as_of=_utc_naive(ev_ts_raw))
            if card is None:
                continue
            oneshot_usd = removed * float(card["input"]) / 1e6
            ref_units = float(removed)
            basis = "arrival_input_floor"

        ev_usd, ev_tokens = oneshot_usd + reread_usd, removed + reread_tokens
        n = _insert_event_idempotent(
            conn, timestamp=_local_naive_iso(ev_ts_raw), event_type=EVENT_CARRY_SHRINK,
            tokens_saved=ev_tokens, cost_saved_usd=ev_usd, session_id=session_uuid,
            session_uuid=session_uuid, model=ev_model or "unknown",
            idempotency_key=f"lever:carry_shrink:{session_uuid}:{ev_id}",
            detail={
                "tier": "measured", "lever": "carry_result_shrink", "feature": feature,
                "arrival_tokens": removed, "reread_tokens": reread_tokens, "turns_counted": turns_counted,
                "oneshot_usd": round(oneshot_usd, 6), "reread_usd": round(reread_usd, 6),
                "reference_units": round(ref_units, 4), "basis": basis,
            },
        )
        inserted += n
        if n > 0:
            total_tokens += ev_tokens
            total_usd += ev_usd
            total_ref_units += ref_units

    if commit:
        conn.commit()
    return {"inserted": inserted, "tokens_saved": total_tokens,
            "cost_saved_usd": round(total_usd, 6), "reference_units": round(total_ref_units, 4)}


def _carry_reference_units(facade, turns: Sequence[tuple], compacts: Sequence[datetime],
                           ev_dt: datetime, tokens: int, tier_data: dict[str, Any]) -> float:
    times = [t[0] for t in turns]
    first = bisect.bisect_right(times, ev_dt)
    boundary = next((c for c in compacts if c > ev_dt), None)
    end = bisect.bisect_left(times, boundary) if boundary else len(turns)
    units = 0.0
    for i in range(first, end):
        card = _card_for(facade, turns[i][1], tier_data,
                         turns[i][2] if len(turns[i]) > 2 else None, as_of=turns[i][0])
        if not card:
            continue
        inp, cc = float(card["input"]), (turns[i][3] if len(turns[i]) > 3 else None)
        if i == first:
            rate, _ = facade._counted_oneshot_rate(card, cc)
        else:
            rate, _ = facade._counted_pricing_v5.reread_turn_rate(
                card, cc, tokens, facade._counted_oneshot_rate,
                turns[i][2] if len(turns[i]) > 2 else None,
                turns[first][2] if len(turns[first]) > 2 else None,
            )
        if isinstance(rate, (int, float)) and math.isfinite(rate) and rate >= 0.0:
            units += tokens * (float(rate) / inp)
    return units


# ------------------------------------------------------------------ Lever 2

def _prefix_request_rate_and_mult(facade, card: dict[str, Any], turn: Mapping[str, Any],
                                  is_first: bool) -> tuple[float, float]:
    inp = float(card["input"])
    cw_tot, cw1, cw5, cr = _turn_cache_class(turn)
    fresh = _nonneg_int(turn.get("input_tokens", turn.get("fresh_input")))
    if is_first or (cr == 0 and cw_tot > 0):
        rate, _ = facade._counted_oneshot_rate(card, (cw_tot, cw1, cw5, cr))
        r = float(rate if rate is not None else inp)
        return r, (r / inp if inp > 0 else 1.0)
    if cr > 0:
        r = float(card.get("cache_read", 0.0) or 0.0)
        return r, (r / inp if inp > 0 else 0.1)
    if fresh > 0:
        return inp, 1.0
    r = float(card.get("cache_read", 0.0) or 0.0)
    return r, (r / inp if inp > 0 else 0.1)


def record_unused_setup_session(
    facade, conn: sqlite3.Connection, *, session_uuid: str,
    turns: Sequence[Mapping[str, Any]], project: str = "",
    session_start_epoch: Optional[float] = None,
    trims: Optional[Sequence[Mapping[str, Any]]] = None,
    observed_before_after_drop: Optional[int] = None,
    commit: bool = True,
) -> dict[str, Any]:
    """Price and record idempotent savings_events for Lever 2 (applied unused-setup trims)."""
    ensure_schema(conn)
    if trims is None:
        trims = structural_ledger.load_trims(facade.SNAPSHOT_DIR)
    usage_turns = [
        t for t in (turns or ())
        if isinstance(t, Mapping) and (_turn_prompt_tokens(t) > 0 or _nonneg_int(t.get("output_tokens")) > 0)
    ]
    if not trims or not usage_turns:
        return {"inserted": 0, "tokens_saved": 0, "cost_saved_usd": 0.0, "reference_units": 0.0}

    if session_start_epoch is None:
        valid_ts = [x for x in (_parse_iso_epoch(t.get("timestamp")) for t in usage_turns) if x is not None]
        session_start_epoch = min(valid_ts) if valid_ts else None

    tier_data, home_str = _tier_data(facade), str(getattr(facade, "HOME", ""))
    inserted = total_tokens = 0
    total_usd = total_ref_units = 0.0
    for trim in trims:
        if str(trim.get("source") or "") not in ("audit_action", "apply_safe", "dated_archive", "attested"):
            continue
        trim_tokens = _nonneg_int(trim.get("tokens") or (
            _nonneg_int(trim.get("tokens_before")) - _nonneg_int(trim.get("tokens_after"))
        ))
        if observed_before_after_drop is not None:
            trim_tokens = min(trim_tokens, max(0, int(observed_before_after_drop)))
        if trim_tokens <= 0:
            continue
        trim_ep = trim.get("ts_epoch") if trim.get("ts_epoch") is not None else structural_ledger.to_epoch(trim.get("ts"))
        if trim_ep is None or session_start_epoch is None or session_start_epoch < float(trim_ep):
            continue
        closed_ep = trim.get("closed_epoch")
        if closed_ep is None and trim.get("closed_at"):
            closed_ep = structural_ledger.to_epoch(trim.get("closed_at"))
        if closed_ep is not None and session_start_epoch >= float(closed_ep):
            continue
        if not structural_value.scope_matches(str(trim.get("scope") or "global"), project, home_str):
            continue

        sess_usd = sess_ref_u = 0.0
        sess_tokens = write_reqs = priced_reqs = 0
        last_model, last_ts = "unknown", usage_turns[-1].get("timestamp")
        for idx, turn in enumerate(usage_turns):
            model = str(turn.get("model") or "")
            if model:
                last_model = model
            card = _card_for(facade, model, tier_data, _turn_prompt_tokens(turn), as_of=_utc_naive(turn.get("timestamp")))
            if card is None:
                continue
            is_first = (idx == 0)
            rate, mult = _prefix_request_rate_and_mult(facade, card, turn, is_first)
            if is_first or (_nonneg_int(turn.get("cache_read")) == 0 and _turn_cache_class(turn)[0] > 0):
                write_reqs += 1
            sess_usd += trim_tokens * rate / 1e6
            sess_ref_u += trim_tokens * mult
            sess_tokens += trim_tokens
            priced_reqs += 1
        if priced_reqs <= 0:
            continue

        tier = "measured" if (str(trim.get("tier") or "") == "measured" or observed_before_after_drop is not None) else "estimated"
        trim_id = str(trim.get("id") or "trim")
        n = _insert_event_idempotent(
            conn, timestamp=_local_naive_iso(last_ts), event_type=EVENT_UNUSED_SETUP,
            tokens_saved=sess_tokens, cost_saved_usd=sess_usd, session_id=session_uuid,
            session_uuid=session_uuid, model=last_model,
            idempotency_key=f"lever:unused_setup:{trim_id}:{session_uuid}",
            detail={
                "tier": tier, "lever": "unused_setup", "trim_id": trim_id,
                "component": str(trim.get("component") or ""), "item": str(trim.get("item") or ""),
                "tokens_per_request": trim_tokens, "requests": priced_reqs, "write_requests": write_reqs,
                "reference_units": round(sess_ref_u, 4), "before_after_verified": observed_before_after_drop is not None,
            },
        )
        inserted += n
        if n > 0:
            total_tokens += sess_tokens
            total_usd += sess_usd
            total_ref_units += sess_ref_u

    if commit:
        conn.commit()
    return {"inserted": inserted, "tokens_saved": total_tokens,
            "cost_saved_usd": round(total_usd, 6), "reference_units": round(total_ref_units, 4)}


# ------------------------------------------------------------------ Lever 3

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


def save_cache_break_baseline(
    snapshot_dir: Path, *, baseline_id: str, applied_at: str,
    baseline_rebuilt_tokens_per_session: float, baseline_break_events_per_session: float,
    pre_sessions: int, reason: str = "prefix_stabilized",
) -> Path:
    """Atomically write the user's pre-fix avoidable cache-break baseline (temp+fsync+rename)."""
    if pre_sessions <= 0 or baseline_rebuilt_tokens_per_session <= 0:
        raise ValueError("baseline requires positive pre-fix break evidence")
    dest = Path(snapshot_dir) / CACHE_BREAK_BASELINE_FILE
    dest.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps({
        "schema_version": 1, "baseline_id": str(baseline_id), "applied_at": str(applied_at),
        "baseline_rebuilt_tokens_per_session": round(float(baseline_rebuilt_tokens_per_session), 2),
        "baseline_break_events_per_session": round(float(baseline_break_events_per_session), 4),
        "pre_sessions": int(pre_sessions), "reason": str(reason),
    }, indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd, tmp = tempfile.mkstemp(prefix=".cache-break-base-", dir=str(dest.parent))
    try:
        with os.fdopen(fd, "wb") as out:
            if hasattr(os, "fchmod"):
                os.fchmod(out.fileno(), 0o600)
            out.write(raw)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, dest)
        _fsync_dir(dest.parent)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass
    return dest


def load_cache_break_baseline(snapshot_dir: Path) -> Optional[dict[str, Any]]:
    """Read cache_break_baseline.json fail-closed (None if absent/corrupt/symlink)."""
    path = Path(snapshot_dir) / CACHE_BREAK_BASELINE_FILE
    try:
        if path.is_symlink() or not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        if (not isinstance(data, dict) or not data.get("baseline_id") or not data.get("applied_at")
                or float(data.get("baseline_rebuilt_tokens_per_session") or 0) <= 0):
            return None
        return data
    except (OSError, ValueError, TypeError):
        return None


def record_cache_policy_session(
    facade, conn: sqlite3.Connection, *, session_uuid: str, turns: Sequence[Mapping[str, Any]],
    is_subagent: bool = False, subagent_1h_active: Optional[bool] = None,
    ttl_policy_action: Optional[str] = None, break_baseline: Optional[Mapping[str, Any]] = None,
    default_ttl_seconds: float = _TTL_1H_S, commit: bool = True,
    include_cache_break: bool = True, cohort: Optional[str] = None,
) -> dict[str, Any]:
    """Price and record idempotent savings_events for Lever 3 (cache-write policy & breaks)."""
    ensure_schema(conn)
    if not turns:
        return {"inserted": 0, "tokens_saved": 0, "cost_saved_usd": 0.0, "reference_units": 0.0}

    tier_data = _tier_data(facade)
    inserted = total_tokens = 0
    total_usd = total_ref_units = 0.0

    policy_kind: Optional[str] = ttl_policy_action
    if policy_kind is None and is_subagent:
        if subagent_1h_active is None:
            try:
                marker = facade._subagent_cache_read_marker()
                subagent_1h_active = isinstance(marker, dict) and marker.get("state") == "set"
            except Exception:
                subagent_1h_active = False
        if subagent_1h_active:
            policy_kind = "subagent_1h"

    launch_receipt = None
    if policy_kind == "cohort_5m":
        import cache_ttl_launch as _launch
        launch_receipt = _launch.verify_session_launch_applied(Path(facade.SNAPSHOT_DIR), session_uuid, cohort=cohort)
        if launch_receipt is None:
            policy_kind = None
    elif policy_kind not in ("subagent_1h", None):
        policy_kind = None

    if policy_kind in ("subagent_1h", "cohort_5m"):
        ttl_res = _score_ttl_policy_turns(facade, turns, tier_data, policy_kind=policy_kind)
        if ttl_res["eligible"]:
            cohort_slug = str((launch_receipt or {}).get("cohort") or cohort or "unknown")
            idem = (
                f"lever:cache_ttl:cohort:{cohort_slug}:{session_uuid}"
                if policy_kind == "cohort_5m"
                else f"lever:cache_ttl:{policy_kind}:{session_uuid}"
            )
            det = {
                "tier": "estimated", "lever": "cache_write_policy", "sub_lever": policy_kind,
                "saved_usd": round(ttl_res["saved_usd"], 6), "premium_usd": round(ttl_res["premium_usd"], 6),
                "read_5_60_tokens": ttl_res["read_5_60_tokens"], "write_1h_tokens": ttl_res["write_1h_tokens"],
                "write_5m_tokens": ttl_res["write_5m_tokens"], "reference_units": round(ttl_res["net_ref_units"], 4),
            }
            if policy_kind == "cohort_5m" and launch_receipt is not None:
                det.update(
                    cohort=cohort_slug, env_applied=True, env_var="CLAUDE_CODE_PROMPT_CACHE_TTL",
                    applied_ttl="5m", launch_id=launch_receipt["launch_id"],
                    launch_surface=launch_receipt.get("launch_surface") or "headless_runner",
                )
            n = _insert_event_idempotent(
                conn, timestamp=_local_naive_iso(ttl_res["last_ts"]), event_type=EVENT_CACHE_TTL,
                tokens_saved=ttl_res["tokens_saved"], cost_saved_usd=ttl_res["net_usd"],
                session_id=session_uuid, session_uuid=session_uuid, model=ttl_res["model"],
                idempotency_key=idem, detail=det,
            )
            inserted += n
            if n > 0:
                total_tokens += ttl_res["tokens_saved"]
                total_usd += ttl_res["net_usd"]
                total_ref_units += ttl_res["net_ref_units"]
                if commit and launch_receipt is not None:
                    import cache_ttl_launch as _launch
                    _launch.mark_launch_credited(Path(facade.SNAPSHOT_DIR), launch_id=launch_receipt["launch_id"], session_id=session_uuid)

    baseline = (
        None if not include_cache_break else (
            dict(break_baseline) if break_baseline is not None
            else load_cache_break_baseline(facade.SNAPSHOT_DIR)
        )
    )
    if baseline is not None:
        base_ep = _parse_iso_epoch(baseline.get("applied_at"))
        ts_valid = [x for x in (_parse_iso_epoch(t.get("timestamp")) for t in turns if isinstance(t, Mapping)) if x is not None]
        sess_start = min(ts_valid) if ts_valid else None
        if base_ep is not None and sess_start is not None and sess_start >= base_ep:
            import cache_ttl_policy
            br = cache_ttl_policy.detect_runtime_cache_breaks(turns, default_ttl_seconds=default_ttl_seconds)
            base_rebuilt = float(baseline.get("baseline_rebuilt_tokens_per_session") or 0.0)
            actual_rebuilt = float(br.get("rebuilt_tokens") or 0)
            avoided_tok = base_rebuilt - actual_rebuilt
            rate_info = _session_break_rewrite_rate(facade, turns, tier_data, default_ttl_seconds)
            if rate_info is not None:
                delta_rate, delta_mult, model_name, last_ts = rate_info
                br_usd, br_ref_u = avoided_tok * delta_rate / 1e6, avoided_tok * delta_mult
                base_id = str(baseline.get("baseline_id") or "base")
                n = _insert_event_idempotent(
                    conn, timestamp=_local_naive_iso(last_ts), event_type=EVENT_CACHE_BREAK,
                    tokens_saved=int(round(avoided_tok)), cost_saved_usd=br_usd,
                    session_id=session_uuid, session_uuid=session_uuid, model=model_name,
                    idempotency_key=f"lever:cache_break:{base_id}:{session_uuid}",
                    detail={
                        "tier": "estimated", "lever": "cache_write_policy", "sub_lever": "avoidable_cache_breaks",
                        "baseline_id": base_id, "baseline_rebuilt_tokens": round(base_rebuilt, 2),
                        "actual_rebuilt_tokens": int(actual_rebuilt),
                        "actual_break_events": int(br.get("break_events") or 0),
                        "reference_units": round(br_ref_u, 4),
                    },
                )
                inserted += n
                if n > 0:
                    total_tokens += int(round(avoided_tok))
                    total_usd += br_usd
                    total_ref_units += br_ref_u

    if commit:
        conn.commit()
    return {"inserted": inserted, "tokens_saved": total_tokens,
            "cost_saved_usd": round(total_usd, 6), "reference_units": round(total_ref_units, 4)}


def _score_ttl_policy_turns(facade, turns: Sequence[Mapping[str, Any]],
                            tier_data: dict[str, Any], *, policy_kind: str) -> dict[str, Any]:
    saved_usd = premium_usd = saved_u = premium_u = 0.0
    read_5_60_tok = w1h_tok = w5m_tok = priced_events = 0
    last_model, last_ts = "unknown", None
    prev: Optional[Mapping[str, Any]] = None
    prev_was_1h = policy_kind in ("subagent_1h", "main_1h")

    for turn in turns:
        if not isinstance(turn, Mapping):
            continue
        model = str(turn.get("model") or "")
        if model:
            last_model = model
        ts_raw = turn.get("timestamp")
        if ts_raw is not None:
            last_ts = ts_raw
        card = _card_for(facade, model, tier_data, _turn_prompt_tokens(turn), as_of=_utc_naive(ts_raw))
        cw_tot, cw1, cw5, cr = _turn_cache_class(turn)
        if cw_tot > 0 and cw1 == 0 and cw5 == 0:
            if prev_was_1h:
                cw1 = cw_tot
            else:
                cw5 = cw_tot

        if card is not None:
            inp = float(card["input"])
            r_cr = float(card.get("cache_read", inp * _MULT_READ))
            r_w5 = float(card.get("cache_write", inp * _MULT_WRITE_5M))
            r_w1 = float(card.get("cache_write_1h", inp * _MULT_WRITE_1H))
            if policy_kind in ("subagent_1h", "main_1h"):
                if cw1 > 0:
                    w1h_tok += cw1
                    premium_usd += cw1 * (r_w1 - r_w5) / 1e6
                    premium_u += cw1 * ((r_w1 - r_w5) / inp)
                    priced_events += 1
                if prev is not None and cr > 0 and prev_was_1h and not bool(turn.get("after_compaction") or turn.get("is_compaction")):
                    gap_s = _turn_gap_s(prev, turn)
                    if gap_s is not None and _TTL_5M_S < gap_s <= _TTL_1H_S:
                        read_5_60_tok += cr
                        saved_usd += cr * (r_w5 - r_cr) / 1e6
                        saved_u += cr * ((r_w5 - r_cr) / inp)
                        priced_events += 1
            elif policy_kind in ("main_5m", "cohort_5m"):
                rebuilt = 0
                if prev is not None and not bool(turn.get("after_compaction") or turn.get("is_compaction")):
                    gap_s = _turn_gap_s(prev, turn)
                    prev_cached = _nonneg_int(prev.get("cache_read")) + _turn_cache_class(prev)[0]
                    if gap_s is not None and _TTL_5M_S < gap_s <= _TTL_1H_S and cw5 > 0 and prev_cached > 0:
                        rebuilt = min(cw5, prev_cached)
                        read_5_60_tok += rebuilt
                        premium_usd += rebuilt * (r_w5 - r_cr) / 1e6
                        premium_u += rebuilt * ((r_w5 - r_cr) / inp)
                        priced_events += 1
                if cw5 > 0:  # A rebuilt prefix replaced a read, not a 1-hour write.
                    w5m_tok += cw5 - rebuilt
                    saved_usd += (cw5 - rebuilt) * (r_w1 - r_w5) / 1e6
                    saved_u += (cw5 - rebuilt) * ((r_w1 - r_w5) / inp)
                    priced_events += 1

        if cw1 > cw5:
            prev_was_1h = True
        elif cw5 > cw1:
            prev_was_1h = False
        prev = turn

    eligible = priced_events > 0 and (
        (policy_kind in ("subagent_1h", "main_1h") and w1h_tok > 0)
        or (policy_kind in ("main_5m", "cohort_5m") and w5m_tok > 0)
    )
    return {
        "eligible": eligible, "saved_usd": saved_usd, "premium_usd": premium_usd,
        "net_usd": saved_usd - premium_usd, "net_ref_units": saved_u - premium_u,
        "tokens_saved": read_5_60_tok if policy_kind in ("subagent_1h", "main_1h") else w5m_tok,
        "read_5_60_tokens": read_5_60_tok, "write_1h_tokens": w1h_tok, "write_5m_tokens": w5m_tok,
        "model": last_model, "last_ts": last_ts,
    }


def _turn_gap_s(prev: Mapping[str, Any], cur: Mapping[str, Any]) -> Optional[float]:
    raw = _finite_float(cur.get("gap_since_prev_seconds"))
    if raw is not None and raw >= 0.0:
        return raw
    t0, t1 = _parse_iso_epoch(prev.get("timestamp")), _parse_iso_epoch(cur.get("timestamp"))
    return (t1 - t0) if (t0 is not None and t1 is not None and t1 >= t0) else None


def _session_break_rewrite_rate(facade, turns: Sequence[Mapping[str, Any]], tier_data: dict[str, Any],
                                default_ttl_seconds: float) -> Optional[tuple[float, float, str, Any]]:
    w1_tot = w5_tot = 0
    best_card, best_model, last_ts = None, "unknown", None
    for turn in turns:
        if not isinstance(turn, Mapping):
            continue
        ts_raw = turn.get("timestamp")
        if ts_raw is not None:
            last_ts = ts_raw
        _, cw1, cw5, _ = _turn_cache_class(turn)
        w1_tot += cw1
        w5_tot += cw5
        model = str(turn.get("model") or "")
        card = _card_for(facade, model, tier_data, _turn_prompt_tokens(turn), as_of=_utc_naive(ts_raw))
        if card is not None:
            best_card, best_model = card, model
    if best_card is None:
        return None
    inp = float(best_card["input"])
    r_cr = float(best_card.get("cache_read", inp * _MULT_READ))
    r_w5 = float(best_card.get("cache_write", inp * _MULT_WRITE_5M))
    r_w1 = float(best_card.get("cache_write_1h", inp * _MULT_WRITE_1H))
    w_sum = w1_tot + w5_tot
    w_rate = ((w1_tot * r_w1 + w5_tot * r_w5) / float(w_sum)) if w_sum > 0 else (
        r_w1 if default_ttl_seconds >= _TTL_1H_S else r_w5
    )
    delta_rate = max(0.0, w_rate - r_cr)
    return delta_rate, (delta_rate / inp if inp > 0 else 0.0), best_model, last_ts


# ------------------------------------------------------------------ Reconciliation & Summary

def _reconcile_carry_from_db(facade, conn: sqlite3.Connection, cutoff: str) -> None:
    """Materialize idempotent savings_events rows for counted carry_* compression_events."""
    try:
        ce_table = facade._counted_table(conn, "compression_events")
        marks = ",".join("?" for _ in CARRY_FEATURES)
        rows = conn.execute(
            f"SELECT id, timestamp, session_id, session_uuid, feature, "
            f"original_tokens - compressed_tokens, model FROM {ce_table} "
            f"WHERE feature IN ({marks}) AND timestamp >= ? "
            f"AND (tier IS NULL OR tier = 'measured') AND verified = 1 "
            f"AND original_tokens > compressed_tokens",
            (*sorted(CARRY_FEATURES), cutoff),
        ).fetchall()
    except sqlite3.Error:
        return
    if not rows:
        return

    ensure_schema(conn)
    tier_data = _tier_data(facade)
    cr_map: dict[str, tuple[int, float, float, int]] = {}
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='counted_reread'").fetchone():
        keys = [f"ce:{r[0]}" for r in rows]
        for idx in range(0, len(keys), 400):
            chunk = keys[idx:idx + 400]
            qmarks = ",".join("?" for _ in chunk)
            for ek, rtok, os_usd, rr_usd, turns_n in conn.execute(
                f"SELECT event_key, reread_tokens, oneshot_usd, reread_usd, turns_counted "
                f"FROM counted_reread WHERE event_key IN ({qmarks})", chunk,
            ).fetchall():
                cr_map[ek] = (int(rtok or 0), float(os_usd or 0.0), float(rr_usd or 0.0), int(turns_n or 0))

    changed = False
    for ce_id, ts, sid, suuid, feat, removed, model in rows:
        removed_i = _nonneg_int(removed)
        if removed_i <= 0:
            continue
        ek = f"ce:{ce_id}"
        if ek in cr_map:
            reread_tok, os_usd, rr_usd, turns_n = cr_map[ek]
            ev_usd, ev_tok, basis = os_usd + rr_usd, removed_i + reread_tok, "counted_reread"
        else:
            card = _card_for(facade, model, tier_data, as_of=_utc_naive(ts))
            if card is None:
                continue
            os_usd, rr_usd, reread_tok, turns_n = removed_i * float(card["input"]) / 1e6, 0.0, 0, 0
            ev_usd, ev_tok, basis = os_usd, removed_i, "arrival_input_floor"
        if _insert_event_idempotent(
            conn, timestamp=str(ts), event_type=EVENT_CARRY_SHRINK, tokens_saved=ev_tok,
            cost_saved_usd=ev_usd, session_id=sid or suuid, session_uuid=suuid,
            model=model or "unknown", idempotency_key=f"lever:carry_shrink:ce:{ce_id}",
            detail={
                "tier": "measured", "lever": "carry_result_shrink", "feature": feat,
                "arrival_tokens": removed_i, "reread_tokens": reread_tok, "turns_counted": turns_n,
                "oneshot_usd": round(os_usd, 6), "reread_usd": round(rr_usd, 6), "basis": basis,
            },
        ) > 0:
            changed = True
    if changed:
        conn.commit()


def _format_usd(val: float) -> str:
    sign = "-" if val < 0 else ""
    mag = abs(val)
    if 0.0 < mag < 0.005:
        return f"{sign}${mag:,.4f}"
    return f"{sign}${mag:,.2f}"


def _format_display_value(usd: float, tier: str) -> str:
    suffix = " net loss" if usd < 0 else ""
    return f"{_format_usd(usd)}{suffix} [{tier}]"


def _lever_entry(key: str, *, tier: str, events: int, tokens_saved: int,
                 cost_saved_usd: Optional[float], extra: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    has_data = events > 0 and cost_saved_usd is not None
    usd = round(float(cost_saved_usd), 4) if has_data else None
    out = {
        "key": key, "label": LEVER_LABELS[key], "pilot_label": PILOT_LABELS[key],
        "tier": tier, "status": "ok" if has_data else "not_measured",
        "events": int(events), "tokens_saved": int(tokens_saved), "cost_saved_usd": usd,
        "is_loss": bool(has_data and usd is not None and usd < 0),
        "display_value": _format_display_value(usd, tier) if (has_data and usd is not None) else NOT_MEASURED,
    }
    if extra:
        out.update(extra)
    return out


def summarize(facade, conn: Optional[sqlite3.Connection], cutoff: str, *,
              keepwarm_pool: Optional[Mapping[str, Any]] = None,
              reconcile: bool = True) -> dict[str, dict[str, Any]]:
    """Build the canonical per-lever, per-user summary from `savings_events`. Never fabricates."""
    agg: dict[str, dict[str, Any]] = {
        et: {"events": 0, "tokens": 0, "usd": 0.0, "tiers": set()} for et in LEVER_EVENT_TYPES
    }
    cohort_ttl_events, cohort_ttl_usd, cohort_ttl_tokens = 0, 0.0, 0
    import cache_ttl_launch as _launch
    if conn is not None:
        try:
            if reconcile:
                _reconcile_carry_from_db(facade, conn, cutoff)
            table = facade._counted_table(conn, "savings_events")
            marks = ",".join("?" for _ in LEVER_EVENT_TYPES)
            for et, tok, usd, detail_raw in conn.execute(
                f"SELECT event_type, tokens_saved, cost_saved_usd, detail "
                f"FROM {table} WHERE event_type IN ({marks}) AND timestamp >= ? ORDER BY timestamp",
                (*LEVER_EVENT_TYPES, cutoff),
            ).fetchall():
                bucket = agg.get(et)
                if bucket is None:
                    continue
                parsed = None
                if detail_raw:
                    try:
                        p = json.loads(detail_raw)
                        if isinstance(p, dict):
                            parsed = p
                    except ValueError:
                        pass
                if et == EVENT_CACHE_TTL and not _launch.is_valid_ttl_savings_detail(parsed):
                    continue
                bucket["events"] += 1
                bucket["tokens"] += int(tok or 0)
                bucket["usd"] += float(usd or 0.0)
                if parsed is not None:
                    if parsed.get("tier") in ("measured", "estimated"):
                        bucket["tiers"].add(parsed["tier"])
                    if et == EVENT_TOOL_LOADING and not (parsed.get("subagent") and bucket.get("tools")):
                        bucket["tools"] = [str(x) for x in parsed.get("tools") or ()]
                    if et == EVENT_LISTING_TRIM:
                        bucket["guides"] = len(parsed.get("servers") or ())
                    if et == EVENT_CACHE_TTL and parsed.get("sub_lever") == "cohort_5m":
                        cohort_ttl_events += 1
                        cohort_ttl_tokens += int(tok or 0)
                        cohort_ttl_usd += float(usd or 0.0)
            back_tok, back_usd = carry_netting.fetched_back(facade, conn, EVENT_CARRY_SHRINK, cutoff)
            agg[EVENT_CARRY_SHRINK]["tokens"] -= back_tok; agg[EVENT_CARRY_SHRINK]["usd"] -= back_usd
        except sqlite3.Error:
            pass

    c1, c2, c3a, c3b = agg[EVENT_CARRY_SHRINK], agg[EVENT_UNUSED_SETUP], agg[EVENT_CACHE_TTL], agg[EVENT_CACHE_BREAK]
    c3_ev, c5 = c3a["events"] + c3b["events"], agg[EVENT_TOOL_LOADING]
    c6, c8 = agg[EVENT_LISTING_TRIM], agg[EVENT_SKILL_BODIES]
    kw = keepwarm_pool if isinstance(keepwarm_pool, Mapping) else None
    kw_ev = int((kw or {}).get("events") or 0)
    kw_extra: dict[str, Any] = {}
    if kw_ev > 0 and kw is not None:
        if "realized_usd" in kw and _finite_float(kw.get("realized_usd")) is not None:
            kw_extra["avoided_rewrite_usd"] = round(float(kw["realized_usd"]), 4)
        if "spend_usd" in kw and _finite_float(kw.get("spend_usd")) is not None:
            kw_extra["ping_cost_usd"] = round(float(kw["spend_usd"]), 4)
        if "pings" in kw:
            kw_extra["pings"] = int(kw.get("pings") or 0)
        if "realized_count" in kw:
            kw_extra["realized_count"] = int(kw.get("realized_count") or 0)
        if "loss_count" in kw:
            kw_extra["loss_count"] = int(kw.get("loss_count") or 0)
    return {
        "carry_result_shrink": _lever_entry(
            "carry_result_shrink", tier="measured", events=c1["events"],
            tokens_saved=c1["tokens"], cost_saved_usd=c1["usd"] if c1["events"] > 0 else None,
        ),
        "tool_loading": _lever_entry(
            "tool_loading", tier="measured", events=c5["events"], tokens_saved=c5["tokens"],
            cost_saved_usd=c5["usd"] if c5["events"] > 0 else None,
            extra={"tools": c5["tools"]} if c5.get("tools") else None,
        ),
        "listing_trim": _lever_entry(
            "listing_trim", tier="measured", events=c6["events"], tokens_saved=c6["tokens"],
            cost_saved_usd=c6["usd"] if c6["events"] > 0 else None,
            extra={"guides": c6["guides"]} if c6.get("guides") else None,
        ),
        "skill_bodies": _lever_entry(
            "skill_bodies", tier="measured", events=c8["events"], tokens_saved=c8["tokens"],
            cost_saved_usd=c8["usd"] if c8["events"] > 0 else None,
        ),
        "unused_setup": _lever_entry(
            "unused_setup", tier="measured" if (c2["tiers"] == {"measured"}) else "estimated",
            events=c2["events"], tokens_saved=c2["tokens"],
            cost_saved_usd=c2["usd"] if c2["events"] > 0 else None,
        ),
        "cache_write_policy": _lever_entry(
            "cache_write_policy", tier="estimated", events=c3_ev,
            tokens_saved=c3a["tokens"] + c3b["tokens"],
            cost_saved_usd=(c3a["usd"] + c3b["usd"]) if c3_ev > 0 else None,
            extra={
                "ttl_policy_events": c3a["events"],
                "ttl_policy_tokens": c3a["tokens"],
                "ttl_policy_usd": round(c3a["usd"], 4) if c3a["events"] > 0 else None,
                "cohort_ttl_events": cohort_ttl_events,
                "cohort_ttl_tokens": cohort_ttl_tokens,
                "cohort_ttl_usd": round(cohort_ttl_usd, 4) if cohort_ttl_events > 0 else None,
                "cache_break_events": c3b["events"],
                "cache_break_usd": round(c3b["usd"], 4) if c3b["events"] > 0 else None,
            },
        ),
        "keepwarm": _lever_entry(
            "keepwarm", tier="estimated", events=kw_ev,
            tokens_saved=int((kw or {}).get("tokens_saved") or 0),
            cost_saved_usd=_finite_float((kw or {}).get("cost_saved_usd")) if kw_ev > 0 else None,
            extra=kw_extra or None,
        ),
        **{key: _lever_entry(
            key, tier="estimated", events=agg[et]["events"], tokens_saved=agg[et]["tokens"],
            cost_saved_usd=agg[et]["usd"] if agg[et]["events"] > 0 else None,
        ) for key, et in (("shared_prefix", EVENT_SHARED_PREFIX), ("suggestion_pause", EVENT_SUGGESTION))},
        "skill_listing_policy": skill_listing_savings.summarize(facade, conn, cutoff),
    }


def enrich_from_merged(levers: dict[str, dict[str, Any]], merged: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Backfill unused_setup from structural_detail when trims ran without explicit event rows."""
    out = {k: dict(v) for k, v in (levers or {}).items()}
    u2 = out.get("unused_setup")
    if u2 and u2.get("status") != "ok":
        sd = merged.get("structural_detail") if isinstance(merged, Mapping) else None
        if isinstance(sd, Mapping) and sd.get("method") == "trim_ledger":
            trims = [t for t in (sd.get("trims") or []) if isinstance(t, Mapping) and t.get("tier") in ("measured", "estimated")]
            if sum(int(t.get("requests") or 0) for t in trims) > 0:
                meas_usd, est_usd = float(sd.get("cost_saved_usd") or 0.0), float((sd.get("estimated") or {}).get("cost_saved_usd") or 0.0)
                meas_tok, est_tok = int(sd.get("tokens_saved") or 0), int((sd.get("estimated") or {}).get("tokens_saved") or 0)
                out["unused_setup"] = _lever_entry(
                    "unused_setup", tier="measured" if (meas_usd > 0 and est_usd == 0) else "estimated",
                    events=len([t for t in trims if int(t.get("requests") or 0) > 0]),
                    tokens_saved=meas_tok + est_tok, cost_saved_usd=meas_usd + est_usd,
                )
    return out


def pilot_levers(dashboard_data: Optional[Mapping[str, Any]], *, include_optional: bool = True) -> list[dict[str, Any]]:
    """Ordered lever list for pilot_report.collect() / render(). Never fabricates."""
    raw = (dashboard_data or {}).get("lever_savings")
    raw = raw if isinstance(raw, Mapping) else {}
    order = LEVER_ORDER if include_optional else CORE_LEVER_ORDER
    out: list[dict[str, Any]] = []
    for key in order:
        item = raw.get(key)
        default_tier = "measured" if key in MEASURED_BY_DEFAULT else "estimated"
        if isinstance(item, Mapping) and item.get("status") == "ok" and item.get("cost_saved_usd") is not None:
            tier, usd = str(item.get("tier") or default_tier), float(item["cost_saved_usd"])
            entry = {
                "key": key, "label": str(item.get("label") or LEVER_LABELS[key]),
                "pilot_label": str(item.get("pilot_label") or PILOT_LABELS[key]),
                "tier": tier, "status": "ok", "events": int(item.get("events") or 0),
                "tokens_saved": int(item.get("tokens_saved") or 0),
                "cost_saved_usd": round(usd, 4), "is_loss": bool(usd < 0),
                "display_value": _format_display_value(usd, tier),
            }
            for extra_key in ("avoided_rewrite_usd", "ping_cost_usd", "pings", "realized_count", "loss_count",
                              "tools", "guides", "observed_events", "observed_usd", "estimated_events", "estimated_usd"):
                if item.get(extra_key) is not None:
                    entry[extra_key] = item[extra_key]
            out.append(entry)
        elif key not in SHOWN_ONCE_BOOKED:
            out.append({
                "key": key, "label": LEVER_LABELS[key], "pilot_label": PILOT_LABELS[key],
                "tier": default_tier, "status": "not_measured", "events": 0,
                "tokens_saved": 0, "cost_saved_usd": None, "is_loss": False,
                "display_value": NOT_MEASURED,
            })
    return out


def format_pilot_line(lever: Mapping[str, Any]) -> str:
    """Format one lever line for Slack pilot-report (no paths, clear measured/estimated label)."""
    label = str(lever.get("pilot_label") or lever.get("label") or lever.get("key") or "Lever")
    if lever.get("status") == "ok" and lever.get("cost_saved_usd") is not None:
        usd = float(lever["cost_saved_usd"])
        tier = str(lever.get("tier") or "estimated")
        loss = " net loss" if usd < 0 else ""
        av, pg = _finite_float(lever.get("avoided_rewrite_usd")), _finite_float(lever.get("ping_cost_usd"))
        detail = f" (avoided {_format_usd(av)} - pings {_format_usd(pg)})" if (av is not None and pg is not None) else ""
        return f"{label}: {_format_usd(usd)}{loss}{detail} [{tier}]"
    return f"{label}: {NOT_MEASURED}"
