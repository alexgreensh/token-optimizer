#!/usr/bin/env python3
"""Off-hot-path per-user savings accounting for the post-compact re-read guide.

Reads active ledgers from `SNAPSHOT_DIR/postcompact-reread/`, prices avoided
post-compaction file re-read tokens honestly (net of ranged slices, steer
messages, and extra-turn cache-read + output cost when steered on PreToolUse)
using dated model cards (`as_of`), and records at most one idempotent
`savings_events` row (`event_type='postcompact_reread_guided'`,
`tier='estimated'`) per `(session_id, boundary_key, path_key)` via atomic
`postcompact_reread_receipts` plus read-back verification.

Files that transitioned to INSISTED_FULL, WIDENED_FULL, PASSTHROUGH_CHANGED,
or PASSTHROUGH_SMALL transition to RESOLVED_ZERO and earn zero credit.

Runs strictly off hook hot paths (0 ms added hook latency). Python 3.9+ stdlib.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sqlite3
import time
from typing import Any, Mapping, Optional, Sequence

import postcompact_reread as _prr
import postcompact_savings as _pcs

LABEL = _prr.LABEL
PILOT_LABEL = _prr.PILOT_LABEL
EVENT_TYPE = _prr.EVENT_TYPE
SUMMARY_KEY = _prr.SUMMARY_KEY
ORIGIN = _prr.ORIGIN
NOT_MEASURED = _prr.NOT_MEASURED

_ESTIMATE_FALLBACK_AGE_S = 300.0
_RETRY_OUTPUT_TOKENS = 80
_MAX_RANGED_KEEP_RATIO = 0.70
_MULT_READ = 0.1
_MULT_WRITE_5M = 1.25
_MULT_WRITE_1H = 2.0
_MULT_OUTPUT = 5.0

_RECEIPTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS postcompact_reread_receipts (
    receipt_key TEXT PRIMARY KEY,
    savings_event_id INTEGER,
    recorded_at TEXT NOT NULL
);
"""


def _parse_iso_epoch(raw: Any) -> Optional[float]:
    return _pcs._parse_iso_epoch(raw)


def _utc_naive(raw: Any) -> Optional[datetime]:
    return _pcs._utc_naive(raw)


def _card_for(
    facade,
    model: str,
    tier_data: Mapping[str, Any],
    prompt_tokens: Optional[int],
    *,
    as_of: Any,
) -> Optional[dict[str, Any]]:
    if not model:
        return None
    try:
        card = facade._counted_exact_card(model, tier_data, prompt_tokens=prompt_tokens, as_of=as_of)
    except Exception:
        return None
    if not isinstance(card, dict):
        return None
    inp = card.get("input")
    if isinstance(inp, (int, float)) and not isinstance(inp, bool) and math.isfinite(inp) and inp > 0:
        return card
    return None


def _extra_turn_usd(card: Mapping[str, Any], prefix_tokens: int) -> float:
    inp = float(card["input"])
    r_cr = float(card.get("cache_read", inp * _MULT_READ))
    r_out = float(card.get("output", inp * _MULT_OUTPUT))
    return (max(0, int(prefix_tokens)) * r_cr + _RETRY_OUTPUT_TOKENS * r_out) / 1e6


def _price_reread_savings(
    facade,
    *,
    arrival_tokens_saved: int,
    turns: Sequence[Mapping[str, Any]],
    fallback_model: str,
    recorded_at: str,
    via: str,
    prefix_tokens: int,
    allow_estimated_fallback: bool,
) -> Optional[dict[str, Any]]:
    """Price avoided post-compact file re-read tokens (estimated tier, net of extra turn)."""
    if arrival_tokens_saved <= 0:
        return None
    tier_name = facade._load_pricing_tier()
    tier_data = facade.PRICING_TIERS.get(tier_name, facade.PRICING_TIERS.get("anthropic", {}))
    used_steer_turn = (via == "pretool_steer")

    if turns:
        total_usd = 0.0
        total_tok = 0
        priced_turns = 0
        last_model = fallback_model
        first_card: Optional[dict[str, Any]] = None
        first_prefix = prefix_tokens
        for idx, turn in enumerate(turns):
            model = str(turn.get("model") or fallback_model or "")
            as_of = _utc_naive(turn.get("timestamp")) or _utc_naive(recorded_at)
            pt = int(turn.get("prompt_tokens") or 0)
            card = _card_for(facade, model, tier_data, pt, as_of=as_of)
            if card is None:
                continue
            if first_card is None:
                first_card = card
                if pt > 0:
                    first_prefix = pt
            inp = float(card["input"])
            r_cr = float(card.get("cache_read", inp * _MULT_READ))
            r_w5 = float(card.get("cache_write", inp * _MULT_WRITE_5M))
            r_w1 = float(card.get("cache_write_1h", inp * _MULT_WRITE_1H))
            cw1 = int(turn.get("cache_write_1h") or 0)
            cw5 = int(turn.get("cache_write_5m") or 0)
            cw_tot = cw1 + cw5
            if idx == 0:
                rate = ((cw1 * r_w1 + cw5 * r_w5) / float(cw_tot)) if cw_tot > 0 else inp
            else:
                rate = r_cr if int(turn.get("cache_read") or 0) > 0 else (
                    ((cw1 * r_w1 + cw5 * r_w5) / float(cw_tot)) if cw_tot > 0 else inp
                )
            total_usd += arrival_tokens_saved * rate / 1e6
            total_tok += arrival_tokens_saved
            priced_turns += 1
            last_model = model or last_model
        if priced_turns > 0 and first_card is not None:
            overhead_usd = _extra_turn_usd(first_card, first_prefix) if used_steer_turn else 0.0
            net_usd = total_usd - overhead_usd
            return {
                "tier": "estimated",
                "tokens_saved": total_tok,
                "arrival_tokens": arrival_tokens_saved,
                "turns_counted": priced_turns,
                "overhead_usd": round(overhead_usd, 6),
                "cost_saved_usd": round(net_usd, 6),
                "model": last_model or "unknown",
                "basis": "postcompact_reread_turns_net",
            }

    if not allow_estimated_fallback:
        return None
    as_of = _utc_naive(recorded_at)
    card = _card_for(facade, fallback_model, tier_data, None, as_of=as_of)
    if card is None:
        return None
    gross_usd = arrival_tokens_saved * float(card["input"]) / 1e6
    overhead_usd = _extra_turn_usd(card, prefix_tokens) if used_steer_turn else 0.0
    net_usd = gross_usd - overhead_usd
    return {
        "tier": "estimated",
        "tokens_saved": arrival_tokens_saved,
        "arrival_tokens": arrival_tokens_saved,
        "turns_counted": 1,
        "overhead_usd": round(overhead_usd, 6),
        "cost_saved_usd": round(net_usd, 6),
        "model": fallback_model or "unknown",
        "basis": "postcompact_reread_arrival_floor_net",
    }


def _steer_loss(facade, entry, turns, fallback_model, prefix_tokens, recorded_at) -> Optional[dict[str, Any]]:
    """The extra request (and the notice) of a stop that saved nothing, as a negative saving."""
    tier_name = facade._load_pricing_tier()
    tier_data = facade.PRICING_TIERS.get(tier_name, facade.PRICING_TIERS.get("anthropic", {}))
    first = turns[0] if turns else {}
    model = str(first.get("model") or fallback_model or "")
    prefix = int(first.get("prompt_tokens") or 0) or prefix_tokens
    card = _card_for(facade, model, tier_data, prefix or None,
                     as_of=_utc_naive(first.get("timestamp")) or _utc_naive(recorded_at))
    if card is None:
        return None
    usd = _extra_turn_usd(card, prefix) + int(entry.get("steer_tokens") or 0) * float(card["input"]) / 1e6
    return {"tokens_saved": 0, "arrival_tokens": 0, "turns_counted": 0, "overhead_usd": round(usd, 6),
            "cost_saved_usd": round(-usd, 6), "model": model or "unknown", "basis": "postcompact_reread_steer_loss"}


def _ensure_receipt_schema(conn: sqlite3.Connection) -> None:
    conn.execute(_RECEIPTS_SCHEMA)  # not executescript: that commits a caller's transaction
    cols = {r[1] for r in conn.execute("PRAGMA table_info(savings_events)").fetchall()}
    if "origin" not in cols:
        conn.execute("ALTER TABLE savings_events ADD COLUMN origin TEXT")
    if "backfill_key" not in cols:
        conn.execute("ALTER TABLE savings_events ADD COLUMN backfill_key TEXT")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_savings_events_backfill_key "
        "ON savings_events (backfill_key) WHERE backfill_key IS NOT NULL"
    )


def record_event_idempotent(
    conn: sqlite3.Connection,
    *,
    session_id: str,
    boundary_key: str,
    path_key: str,
    timestamp: str,
    tokens_saved: int,
    cost_saved_usd: float,
    model: str,
    detail: Mapping[str, Any],
) -> int:
    """Atomically insert at most one savings_events row per (session_id, boundary_key, path_key).

    Returns 1 iff a new row was written and verified on read-back, 0 on replay.
    """
    receipt_key = f"lever:postcompact_reread:{session_id}:{boundary_key}:{path_key}"
    _ensure_receipt_schema(conn)
    now_iso = datetime.now(timezone.utc).isoformat()
    cur = conn.execute(
        "INSERT OR IGNORE INTO postcompact_reread_receipts (receipt_key, savings_event_id, recorded_at) "
        "VALUES (?, NULL, ?)",
        (receipt_key, now_iso),
    )
    if int(cur.rowcount or 0) <= 0:
        return 0
    ev_cur = conn.execute(
        "INSERT OR IGNORE INTO savings_events "
        "(timestamp, event_type, tokens_saved, cost_saved_usd, session_id, session_uuid, "
        "detail, model, unjoinable, origin, backfill_key) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
        (
            str(timestamp),
            EVENT_TYPE,
            int(tokens_saved),
            round(float(cost_saved_usd), 6),
            str(session_id),
            str(session_id),
            json.dumps(dict(detail), sort_keys=True, separators=(",", ":")),
            str(model or "unknown"),
            ORIGIN,
            receipt_key,
        ),
    )
    if int(ev_cur.rowcount or 0) <= 0:
        return 0
    ev_id = int(ev_cur.lastrowid or 0)
    conn.execute(
        "UPDATE postcompact_reread_receipts SET savings_event_id = ? WHERE receipt_key = ?",
        (ev_id, receipt_key),
    )
    verify = conn.execute(
        "SELECT id FROM savings_events WHERE id = ? AND backfill_key = ?",
        (ev_id, receipt_key),
    ).fetchone()
    return 1 if verify is not None else 0


def _compute_arrival_tokens_saved(entry: Mapping[str, Any]) -> int:
    fstate = str(entry.get("file_state") or "")
    ftok = int(entry.get("tokens_est") or 0)
    steer_tok = int(entry.get("steer_tokens") or 0)
    ranged_tok = int(entry.get("cumulative_ranged_tokens") or 0)
    if ftok <= 0:
        return 0
    # A ranged read is only our doing if we showed the hint, and only avoided a whole read
    # if this session used to read the file whole.
    if entry.get("via") != "pretool_steer" and not (entry.get("hinted") and entry.get("read_whole")):
        return 0
    if fstate == _prr.FILE_RANGED_FOLLOWED:
        if ranged_tok >= int(ftok * _MAX_RANGED_KEEP_RATIO):
            return 0
        return max(0, ftok - ranged_tok - steer_tok)
    if fstate == _prr.FILE_STEERED_ONCE:
        if str(entry.get("steer_strategy") or "") not in ("host_restored", "code_outline", "working_range"):
            return 0
        return max(0, ftok - steer_tok)
    return 0


def resolve(
    facade,
    *,
    snapshot_dir: Path,
    projects_dir: Optional[Path] = None,
    trends_db: Optional[Path] = None,
    conn: Optional[sqlite3.Connection] = None,
    now: Optional[float] = None,
    allow_estimated_fallback: bool = False,
) -> dict[str, int]:
    """Off-hot-path resolver: price guided post-compact re-reads and write idempotent savings_events."""
    sdir = _prr._state_dir(snapshot_dir)
    out = {"resolved_estimated": 0, "resolved_zero": 0, "inserted": 0}
    if not sdir.is_dir():
        return out

    now_ts = time.time() if now is None else float(now)
    own_conn = False
    db_conn = conn
    if db_conn is None and trends_db is not None and Path(trends_db).exists():
        try:
            db_conn = sqlite3.connect(str(trends_db), timeout=2.0)
            own_conn = True
        except sqlite3.Error:
            return out

    try:
        for path in sorted(sdir.glob("*.json")):
            if path.is_symlink() or not path.is_file():
                continue
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict) or data.get("state") != _prr.SESSION_ACTIVE:
                continue
            sid = str(data.get("session_id") or "").strip()
            bkey = str(data.get("boundary_key") or "").strip()
            files = data.get("files")
            if not sid or not bkey or not isinstance(files, dict) or not files:
                continue

            tp = _pcs._find_session_transcript(projects_dir, sid)
            epoch_turns = _pcs._postcompact_turns_from_transcript(
                tp, str(data.get("boundary_ts") or ""), str(data.get("recorded_at") or "")) if tp else []
            fallback_model = str(data.get("model") or "")
            prefix_tok = int(data.get("prefix_tokens") or 0)

            def _settle(pk, fstate, new_state, priced=None, **extra) -> bool:
                """Book `priced` and settle the file as one step, if it is still ours to settle.

                The database lock comes first, so a hook waiting for the session lock waits
                for one insert at most. The booking is committed last: after a crash in between
                a file may be settled without its saving, never the other way round. With a
                caller's `conn` that is already in a transaction, the caller commits.
                """
                if priced is None:
                    return _settle_locked(pk, fstate, new_state, None, extra)[0]
                if own_conn and not db_conn.in_transaction:
                    db_conn.execute("BEGIN IMMEDIATE")
                db_conn.execute("SAVEPOINT reread_settle")
                done = False
                try:
                    done, booked = _settle_locked(pk, fstate, new_state, priced, extra)
                finally:
                    if not done:
                        db_conn.execute("ROLLBACK TO reread_settle")
                    db_conn.execute("RELEASE reread_settle")
                    if own_conn:
                        db_conn.commit()
                if done:
                    out["inserted"] += booked
                return done

            def _settle_locked(pk, fstate, new_state, priced, extra) -> tuple[bool, int]:
                with _prr._session_lock(snapshot_dir, sid):
                    cur = _prr.read_ledger(snapshot_dir, sid)
                    ce = (cur.get("files") or {}).get(pk)
                    if (cur.get("state") != _prr.SESSION_ACTIVE
                            or cur.get("boundary_key") != bkey or ce != files.get(pk)):
                        return False, 0
                    _prr.validate_file_transition(fstate, new_state)
                    pgen = int(cur.get("generation") or 0)
                    _prr.validate_session_transition(_prr.SESSION_ACTIVE, _prr.SESSION_ACTIVE, pgen, pgen + 1)
                    booked = _book(ce, pk, priced) if priced is not None else 0
                    nf = dict(cur["files"])
                    nf[pk] = dict(ce, file_state=new_state, **extra)
                    return _prr._atomic_write_json(path, dict(cur, generation=pgen + 1, files=nf)), booked

            def _book(entry, pk, priced) -> int:
                return record_event_idempotent(
                    db_conn,
                    session_id=sid,
                    boundary_key=bkey,
                    path_key=pk,
                    timestamp=str(entry.get("recorded_at") or data.get("recorded_at") or datetime.now(timezone.utc).isoformat()),
                    tokens_saved=int(priced["tokens_saved"]),
                    cost_saved_usd=float(priced["cost_saved_usd"]),
                    model=str(priced["model"]),
                    detail={
                        "lever": "postcompact_reread",
                        "tier": "estimated",
                        "boundary_key": bkey,
                        "path_key": pk[:16],
                        "via": str(entry.get("via") or ""),
                        "strategy": str(entry.get("steer_strategy") or "restore_hint"),
                        "arrival_tokens": int(priced["arrival_tokens"]),
                        "turns_counted": int(priced["turns_counted"]),
                        "file_tokens_est": int(entry.get("tokens_est") or 0),
                        "ranged_tokens": int(entry.get("cumulative_ranged_tokens") or 0),
                        "steer_tokens": int(entry.get("steer_tokens") or 0),
                        "overhead_usd": float(priced["overhead_usd"]),
                        "basis": priced["basis"],
                    },
                )

            def _settle_without_saving(entry, pk, fstate, turns) -> None:
                """A stopped read that saved nothing still cost one extra request: book the loss."""
                cost = None
                if entry.get("via") == "pretool_steer":
                    cost = _steer_loss(facade, entry, turns, fallback_model, prefix_tok,
                                       str(entry.get("recorded_at") or data.get("recorded_at") or ""))
                    if cost is not None and db_conn is None:
                        return      # settle it when the loss can be written down
                if _settle(pk, fstate, _prr.FILE_RESOLVED_ZERO, cost):
                    out["resolved_zero"] += 1

            for pk, entry in list(files.items()):
                if not isinstance(entry, dict):
                    continue
                fstate = str(entry.get("file_state") or "")
                if fstate in (_prr.FILE_RESOLVED_ESTIMATED, _prr.FILE_RESOLVED_ZERO, _prr.FILE_ELIGIBLE):
                    continue

                # Zero-credit states (insisted full, widened full, changed, small) settle to RESOLVED_ZERO.
                if fstate in (
                    _prr.FILE_INSISTED_FULL, _prr.FILE_WIDENED_FULL,
                    _prr.FILE_PASSTHROUGH_CHANGED, _prr.FILE_PASSTHROUGH_SMALL,
                ):
                    _settle_without_saving(entry, pk, fstate, epoch_turns)
                    continue

                # Only turns after the read carried the smaller text. Settle once the read is old
                # enough that a widen or insist would have shown up; with a transcript that never
                # got another request, wait a day and then credit nothing.
                acted = _parse_iso_epoch(entry.get("acted_at"))
                age = (now_ts - acted) if acted is not None else 0.0
                turns = [t for t in epoch_turns if acted is not None and (_parse_iso_epoch(t.get("timestamp")) or 0.0) >= acted]
                stale_enough = age >= (_ESTIMATE_FALLBACK_AGE_S if tp is None else _pcs._NO_TURN_GIVE_UP_S)
                if not (allow_estimated_fallback or stale_enough or (turns and age >= _ESTIMATE_FALLBACK_AGE_S)):
                    continue

                arr_saved = _compute_arrival_tokens_saved(entry)
                if arr_saved <= 0:
                    _settle_without_saving(entry, pk, fstate, turns)
                    continue

                priced = _price_reread_savings(
                    facade,
                    arrival_tokens_saved=arr_saved,
                    turns=turns,
                    fallback_model=fallback_model,
                    recorded_at=str(entry.get("recorded_at") or data.get("recorded_at") or ""),
                    via=str(entry.get("via") or "restore_hint"),
                    prefix_tokens=prefix_tok,
                    allow_estimated_fallback=bool(tp is None and (allow_estimated_fallback or stale_enough)),
                )
                if priced is None:
                    if stale_enough or allow_estimated_fallback:
                        _settle_without_saving(entry, pk, fstate, turns)
                    continue
                if db_conn is None:
                    continue
                if _settle(pk, fstate, _prr.FILE_RESOLVED_ESTIMATED, priced,
                           resolved_tier="estimated", resolved_usd=priced["cost_saved_usd"]):
                    out["resolved_estimated"] += 1
    finally:
        if own_conn and db_conn is not None:
            db_conn.close()
    return out


def _format_usd(val: float) -> str:
    from _measure.savings_headline import shown
    val = shown(val)
    return f"${val:,.4f}" if 0.0 < val < 0.005 else f"${val:,.2f}"


def _format_display_value(usd: float) -> str:
    return f"{_format_usd(usd)} [estimated]"


def summarize_from_db(facade, conn: Optional[sqlite3.Connection], cutoff: str) -> dict[str, Any]:
    """Summarize per-user postcompact_reread_guided events (always estimated tier; never fabricates)."""
    events = 0
    tokens_saved = 0
    cost_usd = 0.0
    if conn is not None:
        try:
            table = facade._counted_table(conn, "savings_events")
            rows = conn.execute(
                f"SELECT tokens_saved, cost_saved_usd FROM {table} "
                "WHERE event_type = ? AND timestamp >= ?",
                (EVENT_TYPE, cutoff),
            ).fetchall()
            for tok, usd in rows:
                events += 1
                tokens_saved += int(tok or 0)
                cost_usd += float(usd or 0.0)
        except sqlite3.Error:
            pass

    has_data = events > 0
    usd_val = round(cost_usd, 4) if has_data else None
    return {
        "key": "postcompact_reread",
        "label": LABEL,
        "pilot_label": PILOT_LABEL,
        "tier": "estimated",
        "status": "ok" if has_data else "not_measured",
        "events": events,
        "tokens_saved": tokens_saved,
        "cost_saved_usd": usd_val,
        "is_loss": bool(has_data and usd_val is not None and usd_val < 0),
        "display_value": _format_display_value(usd_val) if (has_data and usd_val is not None) else NOT_MEASURED,
    }


def pilot_entry(dashboard_data: Optional[Mapping[str, Any]]) -> dict[str, Any]:
    raw = (dashboard_data or {}).get(SUMMARY_KEY)
    if isinstance(raw, Mapping) and raw.get("status") == "ok" and raw.get("cost_saved_usd") is not None:
        usd = float(raw["cost_saved_usd"])
        return {
            "key": "postcompact_reread",
            "label": str(raw.get("label") or LABEL),
            "pilot_label": str(raw.get("pilot_label") or PILOT_LABEL),
            "tier": "estimated",
            "status": "ok",
            "events": int(raw.get("events") or 0),
            "tokens_saved": int(raw.get("tokens_saved") or 0),
            "cost_saved_usd": round(usd, 4),
            "is_loss": bool(usd < 0),
            "display_value": _format_display_value(usd),
        }
    return {
        "key": "postcompact_reread",
        "label": LABEL,
        "pilot_label": PILOT_LABEL,
        "tier": "estimated",
        "status": "not_measured",
        "events": 0,
        "tokens_saved": 0,
        "cost_saved_usd": None,
        "is_loss": False,
        "display_value": NOT_MEASURED,
    }


def format_pilot_line(entry: Mapping[str, Any]) -> str:
    label = str(entry.get("pilot_label") or entry.get("label") or PILOT_LABEL)
    if entry.get("status") == "ok" and entry.get("cost_saved_usd") is not None:
        usd = float(entry["cost_saved_usd"])
        return f"{label}: {_format_usd(usd)} [estimated]"
    return f"{label}: {NOT_MEASURED}"


def print_savings_line(summary: Mapping[str, Any], est_cents: Mapping[str, int],
                       per: str, money_fn) -> None:
    row = summary.get(SUMMARY_KEY) if isinstance(summary, Mapping) else None
    if not isinstance(row, Mapping) or int(row.get("events") or 0) <= 0:
        return
    usd = float(row.get("cost_saved_usd") or 0.0)
    if usd < 0:
        print(f"  + est. {LABEL}: {_format_display_value(usd)}")
        return
    cents = int(est_cents.get(SUMMARY_KEY) or 0)
    if cents <= 0:
        return
    ev = int(row.get("events") or 0)
    unit = "re-read" if ev == 1 else "re-reads"
    print(f"  + est. {LABEL}: ~${money_fn(cents)}{per} ({ev:,} {unit}) [estimated]")
