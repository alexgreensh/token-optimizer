"""Per-user observed-only accounting ledger for the automatic skill-listing policy lever.

Credits ONLY verified observed drops:
  - `skill_listing_policy_observed` (measured): recorded ONLY when TO-owned
    `skillOverrides` were actually applied in `~/.claude/settings.json` AND a
    later session's actual `skill_listing` attachment token size is smaller
    than the stored pre-policy baseline (`baseline_listing.json`), minus
    restore-on-use overhead tokens, priced per request with each turn's exact
    dated model card and actual cache state.
  - `skill_listing_policy_reversal`: compensating negative receipt for a
    reversed/quarantined observed event (never silently deletes observed rows).
  - Never emits `skill_listing_policy_estimated`; `zero_unapplied_estimated_credits`
    removes any legacy estimated rows where overrides were not in force.
  - Before any observed drop is recorded, `summarize()` returns
    `status="not_measured"` / `"not measured yet"` (never estimated, never 0).

Every DB write verifies `rowcount` and reads back before claiming success.
Runs strictly off blocking hook hot paths (0 ms added hook latency).
Python 3.9+ stdlib only.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import stat
import tempfile
from typing import Any, Dict, Iterable, Mapping, Optional, Sequence, Tuple

EVENT_OBSERVED = "skill_listing_policy_observed"
# Retained as a constant so legacy rows from the dead overlay path can be purged/ignored.
EVENT_ESTIMATED = "skill_listing_policy_estimated"
EVENT_REVERSAL = "skill_listing_policy_reversal"
ALL_EVENT_TYPES = (EVENT_OBSERVED, EVENT_ESTIMATED, EVENT_REVERSAL)

LEVER_KEY = "skill_listing_policy"
LEVER_LABEL = "Skill-listing policy"
PILOT_LABEL = "Skill-listing policy"
BASELINE_FILE = "baseline_listing.json"
ORIGIN = "skill_listing_policy"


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


def _baseline_path(snapshot_dir: Path) -> Path:
    return Path(snapshot_dir) / "skill-listing-policy" / BASELINE_FILE


def save_baseline_listing(
    snapshot_dir: Path,
    *,
    listing_chars: int,
    listing_tokens: int,
    observed_at: str,
    session_uuid: str = "",
) -> Optional[Path]:
    """Atomically store pre-policy observed skill_listing size for before/after checks."""
    if listing_chars <= 0 or listing_tokens <= 0:
        return None
    dest = _baseline_path(snapshot_dir)
    dest.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if dest.parent.is_symlink() or dest.is_symlink():
        return None
    raw = (json.dumps({
        "schema_version": 1,
        "listing_chars": int(listing_chars),
        "listing_tokens": int(listing_tokens),
        "observed_at": str(observed_at),
        "session_uuid": str(session_uuid),
    }, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
    fd, tmp = tempfile.mkstemp(prefix=".slp-base-", dir=str(dest.parent))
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


def load_baseline_listing(snapshot_dir: Path) -> Optional[Dict[str, Any]]:
    """Read baseline_listing.json fail-closed (None if absent/corrupt/symlink)."""
    path = _baseline_path(snapshot_dir)
    try:
        st = path.lstat()
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        if (
            not isinstance(data, dict)
            or int(data.get("listing_tokens") or 0) <= 0
            or int(data.get("listing_chars") or 0) <= 0
        ):
            return None
        return data
    except (OSError, ValueError, TypeError):
        return None


def extract_initial_skill_listing(records: Iterable[Mapping[str, Any]]) -> Optional[Tuple[int, int]]:
    """Extract (chars, tokens) of the first skill_listing attachment in a transcript."""
    import skill_listing_policy as slp  # noqa: PLC0415

    fallback: Optional[Tuple[int, int]] = None
    for row in records:
        if not isinstance(row, Mapping) or row.get("type") != "attachment":
            continue
        att = row.get("attachment")
        if not isinstance(att, Mapping) or att.get("type") != "skill_listing":
            continue
        content = att.get("content")
        if not isinstance(content, str) or not content.strip():
            continue
        pair = (len(content), slp.estimate_tokens_fast(content))
        if att.get("isInitial"):
            return pair
        if fallback is None:
            fallback = pair
    return fallback


def zero_unapplied_estimated_credits(
    conn: sqlite3.Connection,
    *,
    commit: bool = True,
) -> int:
    """Remove every legacy `skill_listing_policy_estimated` row (and estimated reversals)
    where overrides were never observed in force. Verifies removal via read-back."""
    try:
        existing = conn.execute(
            "SELECT COUNT(*) FROM savings_events WHERE event_type = ?",
            (EVENT_ESTIMATED,),
        ).fetchone()
        if not existing or int(existing[0] or 0) == 0:
            return 0
        cur = conn.execute(
            "DELETE FROM savings_events WHERE event_type = ?",
            (EVENT_ESTIMATED,),
        )
        removed = int(cur.rowcount or 0)
        # Also remove compensating reversals that pointed at estimated rows.
        conn.execute(
            "DELETE FROM savings_events WHERE event_type = ? AND detail LIKE ?",
            (EVENT_REVERSAL, '%"tier":"estimated"%'),
        )
        if commit:
            conn.commit()
        rem_check = conn.execute(
            "SELECT COUNT(*) FROM savings_events WHERE event_type = ?",
            (EVENT_ESTIMATED,),
        ).fetchone()
        if rem_check is None or int(rem_check[0] or 0) != 0:
            return 0
        return removed
    except sqlite3.Error:
        return 0


def _insert_verified(
    conn: sqlite3.Connection,
    *,
    timestamp: str,
    event_type: str,
    tokens_saved: int,
    cost_saved_usd: float,
    session_id: str,
    session_uuid: str,
    detail: Mapping[str, Any],
    model: str,
    idempotency_key: str,
) -> int:
    """Insert one savings_events row idempotently and verify via read-back."""
    from . import lever_savings  # noqa: PLC0415

    if not idempotency_key:
        raise ValueError("idempotency_key is required")
    lever_savings.ensure_schema(conn)
    cur = conn.execute(
        "INSERT OR IGNORE INTO savings_events "
        "(timestamp, event_type, tokens_saved, cost_saved_usd, session_id, "
        "session_uuid, detail, model, unjoinable, origin, backfill_key) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
        (
            timestamp,
            event_type,
            int(tokens_saved),
            round(float(cost_saved_usd), 6),
            session_id,
            session_uuid,
            json.dumps(detail, sort_keys=True, separators=(",", ":")),
            model or "unknown",
            ORIGIN,
            idempotency_key,
        ),
    )
    if int(cur.rowcount or 0) != 1:
        return 0
    row = conn.execute(
        "SELECT 1 FROM savings_events WHERE backfill_key = ?",
        (idempotency_key,),
    ).fetchone()
    return 1 if row is not None else 0


def _price_turns(
    facade,
    turns: Sequence[Mapping[str, Any]],
    *,
    tokens_per_request: int,
    restore_overhead_tokens: int,
) -> Dict[str, Any]:
    """Price per-request listing delta minus restore-on-use overhead using exact dated cards."""
    from . import lever_savings  # noqa: PLC0415

    tier_data = lever_savings._tier_data(facade)
    usage_turns = [
        t for t in (turns or ())
        if isinstance(t, Mapping)
        and (lever_savings._turn_prompt_tokens(t) > 0 or lever_savings._nonneg_int(t.get("output_tokens")) > 0)
    ]
    saved_usd = 0.0
    saved_ref_units = 0.0
    saved_tokens = 0
    priced_reqs = 0
    write_reqs = 0
    last_model = "unknown"
    last_ts = None
    first_card = None

    for idx, turn in enumerate(usage_turns):
        model = str(turn.get("model") or "")
        if model:
            last_model = model
        ts_raw = turn.get("timestamp")
        if ts_raw is not None:
            last_ts = ts_raw
        card = lever_savings._card_for(
            facade,
            model,
            tier_data,
            lever_savings._turn_prompt_tokens(turn),
            as_of=lever_savings._utc_naive(ts_raw),
        )
        if card is None:
            continue
        if first_card is None:
            first_card = card
        is_first = idx == 0
        rate, mult = lever_savings._prefix_request_rate_and_mult(facade, card, turn, is_first)
        if is_first or (lever_savings._nonneg_int(turn.get("cache_read")) == 0 and lever_savings._turn_cache_class(turn)[0] > 0):
            write_reqs += 1
        saved_usd += tokens_per_request * rate / 1e6
        saved_ref_units += tokens_per_request * mult
        saved_tokens += tokens_per_request
        priced_reqs += 1

    restore_usd = 0.0
    restore_ref_units = 0.0
    if restore_overhead_tokens > 0 and first_card is not None:
        inp = float(first_card["input"])
        r_cr = float(first_card.get("cache_read", inp * 0.1))
        carry_turns = max(0, priced_reqs - 1)
        restore_usd = (restore_overhead_tokens * inp + restore_overhead_tokens * carry_turns * r_cr) / 1e6
        restore_ref_units = restore_overhead_tokens * (1.0 + carry_turns * (r_cr / inp if inp > 0 else 0.1))

    return {
        "priced_requests": priced_reqs,
        "write_requests": write_reqs,
        "saved_tokens": saved_tokens,
        "saved_usd": saved_usd,
        "saved_ref_units": saved_ref_units,
        "restore_overhead_tokens": int(restore_overhead_tokens),
        "restore_usd": restore_usd,
        "restore_ref_units": restore_ref_units,
        "net_tokens": int(saved_tokens - restore_overhead_tokens),
        "net_usd": saved_usd - restore_usd,
        "net_ref_units": saved_ref_units - restore_ref_units,
        "model": last_model,
        "last_ts": last_ts,
    }


def record_session(
    facade,
    conn: sqlite3.Connection,
    *,
    session_uuid: str,
    turns: Sequence[Mapping[str, Any]],
    transcript_records: Optional[Sequence[Mapping[str, Any]]] = None,
    session_meta: Optional[Mapping[str, Any]] = None,
    baseline_listing_tokens: Optional[int] = None,
    observed_after_listing_tokens: Optional[int] = None,
    components: Optional[Mapping[str, Any]] = None,
    commit: bool = True,
    quarantine_on_net_loss: bool = True,
) -> Dict[str, Any]:
    """Price and record idempotent OBSERVED-ONLY savings_events for one session.

    Strict observed-only contract:
      - Records `skill_listing_policy_observed` (`tier="measured"`) ONLY when:
          1. TO-owned `skillOverrides` were actually APPLIED in `~/.claude/settings.json`
             (`meta["state"] == "applied"` and `meta["applied_in_settings"] is True`),
          2. A stored pre-policy baseline listing exists (`base_tok > 0`), AND
          3. This later session has an observed `skill_listing` attachment (`after_tok > 0`)
             showing an actual drop (`base_tok - after_tok > 0`) or restore overhead.
      - NEVER writes `skill_listing_policy_estimated`.
      - When overrides were NOT applied in settings for this session, captures
        `baseline_listing.json` from the transcript's `skill_listing` attachment
        (if absent) and records 0 credit.
    """
    import skill_listing_policy as slp  # noqa: PLC0415
    from . import lever_savings  # noqa: PLC0415

    snap = Path(facade.SNAPSHOT_DIR)
    lever_savings.ensure_schema(conn)

    meta = dict(session_meta) if isinstance(session_meta, Mapping) else slp.load_session_meta(snap, session_uuid)
    records_list = list(transcript_records or ())

    # Overrides were NOT in force in settings.json for this session -> capture pre-policy baseline, credit 0.
    if not meta or meta.get("state") != slp.STATE_APPLIED or meta.get("applied_in_settings") is not True:
        if records_list and not slp.load_active_policy(snap).get("applied_in_settings"):
            obs_pair = extract_initial_skill_listing(records_list)
            if obs_pair is not None and load_baseline_listing(snap) is None:
                save_baseline_listing(
                    snap,
                    listing_chars=obs_pair[0],
                    listing_tokens=obs_pair[1],
                    observed_at=datetime.now(timezone.utc).isoformat(),
                    session_uuid=session_uuid,
                )
        return {
            "inserted": 0, "tier": None, "tokens_saved": 0,
            "cost_saved_usd": 0.0, "reference_units": 0.0,
            "invoked_shortened": [],
        }

    gen = int(meta.get("policy_generation") or 0)
    shortened = list(meta.get("owned_keys") or meta.get("shortened_skills") or ())
    if gen <= 0 or not shortened or not turns:
        return {
            "inserted": 0, "tier": None, "tokens_saved": 0,
            "cost_saved_usd": 0.0, "reference_units": 0.0,
            "invoked_shortened": [],
        }

    # Always detect shortened skill invocations so restore-on-use promotes them on next apply,
    # even if this session has no skill_listing attachment.
    restore_info = slp.detect_shortened_skill_invocations(
        records_list, shortened, components=components,
    ) if records_list else {"invoked": [], "restore_events": 0, "restore_overhead_tokens": 0}
    restore_overhead = int(restore_info.get("restore_overhead_tokens") or 0)
    invoked_list = list(restore_info.get("invoked") or ())

    # Resolve observed before/after listing sizes strictly.
    after_tok = observed_after_listing_tokens
    if after_tok is None and records_list:
        obs_pair = extract_initial_skill_listing(records_list)
        if obs_pair is not None:
            after_tok = obs_pair[1]

    base_tok = baseline_listing_tokens
    if base_tok is None:
        base_rec = load_baseline_listing(snap)
        if base_rec is not None:
            base_tok = int(base_rec.get("listing_tokens") or 0)

    # Observed-only: without BOTH stored baseline and this session's observed skill_listing, credit 0.
    if base_tok is None or base_tok <= 0 or after_tok is None or after_tok <= 0:
        return {
            "inserted": 0, "tier": None, "tokens_saved": 0,
            "cost_saved_usd": 0.0, "reference_units": 0.0,
            "reason": "no_observed_before_after",
            "invoked_shortened": invoked_list,
        }

    delta_per_req = max(0, int(base_tok) - int(after_tok))
    if delta_per_req == 0 and restore_overhead == 0:
        return {
            "inserted": 0, "tier": "measured", "tokens_saved": 0,
            "cost_saved_usd": 0.0, "reference_units": 0.0,
            "cap_absorbed": True,
            "invoked_shortened": invoked_list,
        }

    priced = _price_turns(
        facade,
        turns,
        tokens_per_request=delta_per_req,
        restore_overhead_tokens=restore_overhead,
    )
    if priced["priced_requests"] <= 0:
        return {
            "inserted": 0, "tier": "measured", "tokens_saved": 0,
            "cost_saved_usd": 0.0, "reference_units": 0.0,
            "invoked_shortened": invoked_list,
        }

    idem_key = f"lever:skill_listing:obs:{gen}:{session_uuid}"
    detail = {
        "tier": "measured",
        "lever": LEVER_KEY,
        "policy_generation": gen,
        "shortened_count": len(shortened),
        "tokens_per_request": delta_per_req,
        "baseline_listing_tokens": int(base_tok),
        "observed_after_listing_tokens": int(after_tok),
        "requests": priced["priced_requests"],
        "write_requests": priced["write_requests"],
        "restore_events": int(restore_info.get("restore_events") or 0),
        "restore_overhead_tokens": restore_overhead,
        "restore_usd": round(priced["restore_usd"], 6),
        "saved_usd_gross": round(priced["saved_usd"], 6),
        "reference_units": round(priced["net_ref_units"], 4),
    }
    inserted = _insert_verified(
        conn,
        timestamp=lever_savings._local_naive_iso(priced["last_ts"]),
        event_type=EVENT_OBSERVED,
        tokens_saved=priced["net_tokens"],
        cost_saved_usd=priced["net_usd"],
        session_id=session_uuid,
        session_uuid=session_uuid,
        detail=detail,
        model=priced["model"],
        idempotency_key=idem_key,
    )
    if commit:
        conn.commit()

    # Falsifier tripwire: net-negative observed session quarantines AND reverts TO-owned entries.
    if quarantine_on_net_loss and inserted > 0 and priced["net_usd"] < 0:
        try:
            slp.quarantine_policy(snap, reason=f"net_loss_session:{session_uuid}", facade=facade)
        except Exception:
            pass

    return {
        "inserted": inserted,
        "tier": "measured",
        "event_type": EVENT_OBSERVED,
        "idempotency_key": idem_key,
        "tokens_saved": priced["net_tokens"] if inserted else 0,
        "cost_saved_usd": round(priced["net_usd"], 6) if inserted else 0.0,
        "reference_units": round(priced["net_ref_units"], 4) if inserted else 0.0,
        "invoked_shortened": invoked_list,
    }


def record_reversal(
    conn: sqlite3.Connection,
    *,
    original_key: str,
    reason: str = "policy_reversed",
    commit: bool = True,
) -> Dict[str, Any]:
    """Create an idempotent compensating receipt reversing a prior observed event."""
    from . import lever_savings  # noqa: PLC0415

    lever_savings.ensure_schema(conn)
    row = conn.execute(
        "SELECT event_type, tokens_saved, cost_saved_usd, session_id, session_uuid, detail, model "
        "FROM savings_events WHERE backfill_key = ?",
        (original_key,),
    ).fetchone()
    if row is None:
        return {"inserted": 0, "reason": "original_not_found"}

    orig_et, orig_tok, orig_usd, sid, suuid, raw_detail, model = row
    orig_tier = "measured" if orig_et == EVENT_OBSERVED else "estimated"
    if raw_detail:
        try:
            parsed = json.loads(raw_detail)
            if isinstance(parsed, dict) and parsed.get("tier") in ("measured", "estimated"):
                orig_tier = parsed["tier"]
        except ValueError:
            pass

    rev_key = f"lever:skill_listing:reversal:{original_key}"
    inserted = _insert_verified(
        conn,
        timestamp=datetime.now().isoformat(),
        event_type=EVENT_REVERSAL,
        tokens_saved=-int(orig_tok or 0),
        cost_saved_usd=-float(orig_usd or 0.0),
        session_id=str(sid or ""),
        session_uuid=str(suuid or ""),
        detail={
            "tier": orig_tier,
            "lever": LEVER_KEY,
            "reverses_key": original_key,
            "reverses_event_type": orig_et,
            "reason": str(reason or "policy_reversed"),
        },
        model=str(model or "unknown"),
        idempotency_key=rev_key,
    )
    if commit:
        conn.commit()
    return {"inserted": inserted, "reversal_key": rev_key, "tier": orig_tier}


def summarize(
    facade,
    conn: Optional[sqlite3.Connection],
    cutoff: str,
) -> Dict[str, Any]:
    """Summarize per-user skill-listing savings strictly from OBSERVED events only.

    Ignores any legacy `skill_listing_policy_estimated` rows completely.
    Before an observed drop is recorded, returns `status="not_measured"` and
    `display_value="not measured yet"`.
    """
    from . import lever_savings  # noqa: PLC0415

    obs = {"events": 0, "tokens": 0, "usd": 0.0}

    if conn is not None:
        try:
            table = facade._counted_table(conn, "savings_events")
            rows = conn.execute(
                f"SELECT event_type, tokens_saved, cost_saved_usd, detail "
                f"FROM {table} WHERE event_type IN (?, ?) AND timestamp >= ?",
                (EVENT_OBSERVED, EVENT_REVERSAL, cutoff),
            ).fetchall()
            for et, tok, usd, detail_raw in rows:
                t_val = int(tok or 0)
                u_val = float(usd or 0.0)
                if et == EVENT_OBSERVED:
                    obs["events"] += 1
                    obs["tokens"] += t_val
                    obs["usd"] += u_val
                elif et == EVENT_REVERSAL:
                    rev_tier = None
                    if detail_raw:
                        try:
                            parsed = json.loads(detail_raw)
                            if isinstance(parsed, dict):
                                rev_tier = parsed.get("tier")
                        except ValueError:
                            pass
                    if rev_tier == "measured":
                        obs["tokens"] += t_val
                        obs["usd"] += u_val
        except sqlite3.Error:
            pass

    extra: Dict[str, Any] = {
        "observed_events": obs["events"],
        "observed_tokens": obs["tokens"],
        "observed_usd": round(obs["usd"], 4) if obs["events"] > 0 else None,
    }

    if obs["events"] > 0:
        return lever_savings._lever_entry(
            LEVER_KEY,
            tier="measured",
            events=obs["events"],
            tokens_saved=obs["tokens"],
            cost_saved_usd=obs["usd"],
            extra=extra,
        )
    return lever_savings._lever_entry(
        LEVER_KEY,
        tier="measured",
        events=0,
        tokens_saved=0,
        cost_saved_usd=None,
        extra=extra,
    )
