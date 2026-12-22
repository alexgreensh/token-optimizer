#!/usr/bin/env python3
"""Off-hot-path per-user savings accounting for lean post-compaction restore.

Reads pending RESTORED_LEAN state markers from `SNAPSHOT_DIR/postcompact-restore/`,
prices avoided post-compaction restore tokens across real post-compact transcript
turns (`tier='measured'`) or an arrival input floor (`tier='estimated'`) using
dated model cards (`as_of`), and records at most one idempotent `savings_events`
row per `(session_id, boundary_key)` via atomic `postcompact_restore_receipts`
plus read-back verification.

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

import postcompact_restore as _pcr

LABEL = _pcr.LABEL
PILOT_LABEL = _pcr.PILOT_LABEL
EVENT_TYPE = _pcr.EVENT_TYPE
SUMMARY_KEY = _pcr.SUMMARY_KEY
ORIGIN = _pcr.ORIGIN
NOT_MEASURED = _pcr.NOT_MEASURED

_ESTIMATE_FALLBACK_AGE_S = 300.0
_NO_TURN_GIVE_UP_S = 86_400.0
_BOUNDARY_SKEW_S = 2.0
_MULT_READ = 0.1
_MULT_WRITE_5M = 1.25
_MULT_WRITE_1H = 2.0

_RECEIPTS_SCHEMA = """
CREATE TABLE IF NOT EXISTS postcompact_restore_receipts (
    receipt_key TEXT PRIMARY KEY,
    savings_event_id INTEGER,
    recorded_at TEXT NOT NULL
);
"""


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


def _find_session_transcript(projects_dir: Optional[Path], session_id: str) -> Optional[Path]:
    if not projects_dir or not projects_dir.is_dir() or not session_id:
        return None
    target_name = f"{session_id}.jsonl"
    try:
        for p in projects_dir.glob(f"*/{target_name}"):  # never walk subagent trees
            if not p.is_symlink() and p.is_file():
                return p
    except OSError:
        return None
    return None


def _postcompact_turns_from_transcript(
    transcript_path: Path,
    boundary_ts: str,
    recorded_at: str = "",
) -> list[dict[str, Any]]:
    """Collect assistant usage turns billed after this compaction, and before the next one.

    The restore hook runs before the host writes compact_boundary, so boundary_ts is
    normally unknown. The epoch then starts at the first boundary written after the hook
    ran. With neither time known there is no epoch, so there are no turns to credit.
    """
    b_ep = _parse_iso_epoch(boundary_ts)
    r_ep = _parse_iso_epoch(recorded_at)
    turns: list[dict[str, Any]] = []
    if b_ep is None and r_ep is None:
        return turns
    seen_req: set[str] = set()
    in_epoch = False
    try:
        with transcript_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"compact_boundary"' not in line and '"assistant"' not in line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(rec, dict):
                    continue
                rtype = rec.get("type")
                ts_raw = rec.get("timestamp")
                ep = _parse_iso_epoch(ts_raw)
                if rtype == "system" and rec.get("subtype") == "compact_boundary":
                    if ep is None:
                        continue
                    if in_epoch:
                        if ep > b_ep + _BOUNDARY_SKEW_S:
                            break
                    elif (abs(ep - b_ep) <= _BOUNDARY_SKEW_S if b_ep is not None
                          else ep >= r_ep - _BOUNDARY_SKEW_S):
                        in_epoch, b_ep = True, ep
                    continue
                if not in_epoch or rtype != "assistant" or rec.get("isSidechain"):
                    continue
                msg = rec.get("message")
                if not isinstance(msg, dict):
                    continue
                usage = msg.get("usage")
                if not isinstance(usage, dict) or not usage:
                    continue
                rid = str(rec.get("requestId") or msg.get("id") or "")
                if rid and rid in seen_req:
                    continue
                if rid:
                    seen_req.add(rid)
                cw_obj = usage.get("cache_creation") if isinstance(usage.get("cache_creation"), dict) else {}
                cw1 = int(cw_obj.get("ephemeral_1h_input_tokens") or 0)
                cw5 = int(cw_obj.get("ephemeral_5m_input_tokens") or 0)
                cw_tot = max(int(usage.get("cache_creation_input_tokens") or 0), cw1 + cw5)
                if cw_tot > 0 and cw1 == 0 and cw5 == 0:
                    cw1 = cw_tot
                cr = int(usage.get("cache_read_input_tokens") or 0)
                inp = int(usage.get("input_tokens") or 0)
                turns.append({
                    "timestamp": ts_raw,
                    "model": str(msg.get("model") or ""),
                    "prompt_tokens": inp + cr + cw_tot,
                    "cache_read": cr,
                    "cache_write_1h": cw1,
                    "cache_write_5m": cw5,
                })
    except OSError:
        return []
    return turns


def _card_for(facade, model: str, tier_data: Mapping[str, Any],
              prompt_tokens: Optional[int], *, as_of: Any) -> Optional[dict[str, Any]]:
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


def _price_postcompact_savings(
    facade,
    *,
    tokens_saved: int,
    turns: Sequence[Mapping[str, Any]],
    fallback_model: str,
    recorded_at: str,
    allow_estimated_fallback: bool,
) -> Optional[dict[str, Any]]:
    """Price avoided restore tokens across arrival + carry turns using dated model cards."""
    if tokens_saved == 0:
        return None
    tier_name = facade._load_pricing_tier()
    tier_data = facade.PRICING_TIERS.get(tier_name, facade.PRICING_TIERS.get("anthropic", {}))

    if turns:
        total_usd = 0.0
        total_tok = 0
        priced_turns = 0
        last_model = fallback_model
        for idx, turn in enumerate(turns):
            model = str(turn.get("model") or fallback_model or "")
            as_of = _utc_naive(turn.get("timestamp")) or _utc_naive(recorded_at)
            card = _card_for(facade, model, tier_data, int(turn.get("prompt_tokens") or 0), as_of=as_of)
            if card is None:
                continue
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
            total_usd += tokens_saved * rate / 1e6
            total_tok += tokens_saved
            priced_turns += 1
            last_model = model or last_model
        if priced_turns > 0 and total_usd != 0.0:
            return {
                "tier": "measured",
                "tokens_saved": total_tok,
                "arrival_tokens": tokens_saved,
                "turns_counted": priced_turns,
                "cost_saved_usd": round(total_usd, 6),
                "model": last_model or "unknown",
                "basis": "postcompact_transcript_turns",
            }

    if not allow_estimated_fallback:
        return None
    as_of = _utc_naive(recorded_at)
    card = _card_for(facade, fallback_model, tier_data, None, as_of=as_of)
    if card is None:
        return None
    usd = tokens_saved * float(card["input"]) / 1e6
    if usd == 0.0:
        return None
    return {
        "tier": "estimated",
        "tokens_saved": tokens_saved,
        "arrival_tokens": tokens_saved,
        "turns_counted": 1,
        "cost_saved_usd": round(usd, 6),
        "model": fallback_model or "unknown",
        "basis": "arrival_input_floor",
    }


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
    timestamp: str,
    tokens_saved: int,
    cost_saved_usd: float,
    model: str,
    detail: Mapping[str, Any],
) -> int:
    """Atomically insert at most one savings_events row per (session_id, boundary_key).

    Returns 1 if a new row was written and verified on read-back, 0 on replay.
    """
    receipt_key = f"lever:postcompact_restore:{session_id}:{boundary_key}"
    _ensure_receipt_schema(conn)
    now_iso = datetime.now(timezone.utc).isoformat()
    cur = conn.execute(
        "INSERT OR IGNORE INTO postcompact_restore_receipts (receipt_key, savings_event_id, recorded_at) "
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
        "UPDATE postcompact_restore_receipts SET savings_event_id = ? WHERE receipt_key = ?",
        (ev_id, receipt_key),
    )
    verify = conn.execute(
        "SELECT id FROM savings_events WHERE id = ? AND backfill_key = ?",
        (ev_id, receipt_key),
    ).fetchone()
    return 1 if verify is not None else 0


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
    """Off-hot-path resolver: price pending RESTORED_LEAN markers and write idempotent savings_events.

    A caller's ``conn`` is never committed here. Markers advance as rows are written, so a
    caller that may roll back must pass ``trends_db`` instead.
    """
    sdir = _pcr._state_dir(snapshot_dir)
    out = {"resolved_measured": 0, "resolved_estimated": 0, "resolved_zero": 0, "inserted": 0}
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
            if not isinstance(data, dict) or data.get("state") != _pcr.STATE_RESTORED_LEAN:
                continue
            sid = str(data.get("session_id") or "").strip()
            bkey = str(data.get("boundary_key") or "").strip()
            saved_tok = int(data.get("tokens_saved") or 0)
            if not sid or not bkey:
                continue
            tp = _find_session_transcript(projects_dir, sid)
            turns = (_postcompact_turns_from_transcript(
                tp, str(data.get("boundary_ts") or ""), str(data.get("recorded_at") or "")) if tp and saved_tok else [])
            rec_ep = _parse_iso_epoch(data.get("recorded_at"))
            age = (now_ts - rec_ep) if rec_ep is not None else 0.0
            # The transcript is there and no request ever followed: nothing was billed, nothing saved.
            never_billed = bool(tp and not turns and age >= _NO_TURN_GIVE_UP_S)
            if saved_tok == 0 or never_billed:
                with _pcr._marker_lock(snapshot_dir, sid):
                    cur_data = _pcr.read_state(snapshot_dir, sid)
                    if cur_data.get("state") == _pcr.STATE_RESTORED_LEAN and cur_data.get("boundary_key") == bkey:
                        pgen = int(cur_data.get("generation") or 0)
                        _pcr._validate_transition(_pcr.STATE_RESTORED_LEAN, _pcr.STATE_RESOLVED_ZERO_DELTA, pgen, pgen + 1)
                        updated = dict(cur_data, state=_pcr.STATE_RESOLVED_ZERO_DELTA, generation=pgen + 1)
                        _pcr._atomic_write_json(path, updated)
                        out["resolved_zero"] += 1
                continue

            stale_enough = tp is None and age >= _ESTIMATE_FALLBACK_AGE_S
            priced = _price_postcompact_savings(
                facade,
                tokens_saved=saved_tok,
                turns=turns,
                fallback_model=str(data.get("model") or ""),
                recorded_at=str(data.get("recorded_at") or ""),
                allow_estimated_fallback=bool(allow_estimated_fallback or stale_enough),
            )
            if priced is None or db_conn is None:
                continue

            n_ins = record_event_idempotent(
                db_conn,
                session_id=sid,
                boundary_key=bkey,
                timestamp=str(data.get("recorded_at") or datetime.now(timezone.utc).isoformat()),
                tokens_saved=int(priced["tokens_saved"]),
                cost_saved_usd=float(priced["cost_saved_usd"]),
                model=str(priced["model"]),
                detail={
                    "lever": "postcompact_restore",
                    "tier": priced["tier"],
                    "boundary_key": bkey,
                    "arrival_tokens": int(priced["arrival_tokens"]),
                    "turns_counted": int(priced["turns_counted"]),
                    "raw_tokens": int(data.get("raw_tokens") or 0),
                    "lean_tokens": int(data.get("lean_tokens") or 0),
                    "basis": priced["basis"],
                },
            )
            if own_conn:
                db_conn.commit()
            next_st = _pcr.STATE_RESOLVED_MEASURED if priced["tier"] == "measured" else _pcr.STATE_RESOLVED_ESTIMATED
            with _pcr._marker_lock(snapshot_dir, sid):
                cur_data = _pcr.read_state(snapshot_dir, sid)
                if cur_data.get("state") == _pcr.STATE_RESTORED_LEAN and cur_data.get("boundary_key") == bkey:
                    pgen = int(cur_data.get("generation") or 0)
                    _pcr._validate_transition(_pcr.STATE_RESTORED_LEAN, next_st, pgen, pgen + 1)
                    updated = dict(
                        cur_data,
                        state=next_st,
                        generation=pgen + 1,
                        resolved_tier=priced["tier"],
                        resolved_usd=priced["cost_saved_usd"],
                    )
                    _pcr._atomic_write_json(path, updated)
            out["inserted"] += n_ins
            if next_st == _pcr.STATE_RESOLVED_MEASURED:
                out["resolved_measured"] += 1
            else:
                out["resolved_estimated"] += 1
    finally:
        if own_conn and db_conn is not None:
            db_conn.close()
    return out


def _format_usd(val: float) -> str:
    sign = "-" if val < 0 else ""
    mag = abs(val)
    if 0.0 < mag < 0.005:
        return f"{sign}${mag:,.4f}"
    return f"{sign}${mag:,.2f}"


def _format_display_value(usd: float, tier: str) -> str:
    suffix = " net loss" if usd < 0 else ""
    return f"{_format_usd(usd)}{suffix} [{tier}]"


def summarize_from_db(facade, conn: Optional[sqlite3.Connection], cutoff: str) -> dict[str, Any]:
    """Summarize per-user postcompact_restore_lean events for dashboard & pilot report.

    Never fabricates: zero events -> status='not_measured', cost_saved_usd=None.
    """
    events = 0
    tokens_saved = 0
    cost_usd = 0.0
    tiers: set[str] = set()
    if conn is not None:
        try:
            table = facade._counted_table(conn, "savings_events")
            rows = conn.execute(
                f"SELECT tokens_saved, cost_saved_usd, detail FROM {table} "
                "WHERE event_type = ? AND timestamp >= ?",
                (EVENT_TYPE, cutoff),
            ).fetchall()
            for tok, usd, detail_raw in rows:
                events += 1
                tokens_saved += int(tok or 0)
                cost_usd += float(usd or 0.0)
                if detail_raw:
                    try:
                        parsed = json.loads(detail_raw)
                        if isinstance(parsed, dict) and parsed.get("tier") in ("measured", "estimated"):
                            tiers.add(parsed["tier"])
                    except ValueError:
                        pass
        except sqlite3.Error:
            pass

    tier = "measured" if tiers == {"measured"} else "estimated"
    has_data = events > 0
    usd_val = round(cost_usd, 4) if has_data else None
    return {
        "key": "postcompact_restore",
        "label": LABEL,
        "pilot_label": PILOT_LABEL,
        "tier": tier,
        "status": "ok" if has_data else "not_measured",
        "events": events,
        "tokens_saved": tokens_saved,
        "cost_saved_usd": usd_val,
        "is_loss": bool(has_data and usd_val is not None and usd_val < 0),
        "display_value": _format_display_value(usd_val, tier) if (has_data and usd_val is not None) else NOT_MEASURED,
    }


def pilot_entry(dashboard_data: Optional[Mapping[str, Any]]) -> dict[str, Any]:
    raw = (dashboard_data or {}).get(SUMMARY_KEY)
    if isinstance(raw, Mapping) and raw.get("status") == "ok" and raw.get("cost_saved_usd") is not None:
        usd = float(raw["cost_saved_usd"])
        tier = str(raw.get("tier") or "estimated")
        return {
            "key": "postcompact_restore",
            "label": str(raw.get("label") or LABEL),
            "pilot_label": str(raw.get("pilot_label") or PILOT_LABEL),
            "tier": tier,
            "status": "ok",
            "events": int(raw.get("events") or 0),
            "tokens_saved": int(raw.get("tokens_saved") or 0),
            "cost_saved_usd": round(usd, 4),
            "is_loss": bool(usd < 0),
            "display_value": _format_display_value(usd, tier),
        }
    return {
        "key": "postcompact_restore",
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
        tier = str(entry.get("tier") or "estimated")
        loss = " net loss" if usd < 0 else ""
        return f"{label}: {_format_usd(usd)}{loss} [{tier}], not in the total"
    return f"{label}: {NOT_MEASURED}"


def print_savings_line(summary: Mapping[str, Any], est_cents: Mapping[str, int],
                       per: str, money_fn) -> None:
    row = summary.get(SUMMARY_KEY) if isinstance(summary, Mapping) else None
    if not isinstance(row, Mapping) or int(row.get("events") or 0) <= 0:
        return
    cents = int(est_cents.get(SUMMARY_KEY) or 0)
    if cents == 0:
        return
    tier = str(row.get("tier") or "estimated")
    ev = int(row.get("events") or 0)
    unit = "restore" if ev == 1 else "restores"
    prefix = "measured" if tier == "measured" else "est."
    sign, loss = ("-", " net loss") if cents < 0 else ("+", "")
    print(f"  {sign} {prefix} {LABEL}{loss}: ~${money_fn(abs(cents))}{per} ({ev:,} {unit}) [{tier}]")
