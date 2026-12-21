"""Per-user accounting ledger for the automatic skill-listing policy lever.

Keeps observed (`tier="measured"`) and estimated (`tier="estimated"`) savings
strictly separate in both `savings_events` rows and dashboard summaries:
  - `skill_listing_policy_observed`  (measured): verified pre-policy vs
    post-policy `skill_listing` attachment token drop in real transcripts,
    minus restore-on-use overhead tokens, priced per request with each turn's
    exact dated model card and actual cache state.
  - `skill_listing_policy_estimated` (estimated): policy-projected per-request
    token delta on sessions governed by an active policy without paired
    transcript `skill_listing` attachments, minus restore-on-use overhead.
  - `skill_listing_policy_reversal`: compensating negative receipt for a
    reversed/quarantined event (never silently deletes immutable receipts).

Every DB write verifies `rowcount == 1` and reads the row back before claiming
it. Runs strictly off blocking hook hot paths (0 ms added hook latency).
Python 3.9+ stdlib only.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import sqlite3
import stat
import tempfile
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

EVENT_OBSERVED = "skill_listing_policy_observed"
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
        # Charge restore arrival at 1.0x input plus remaining carry turns at cache_read.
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
    """Price and record idempotent per-user savings_events for one session.

    Observed (`measured`) and estimated (`estimated`) tiers are strictly separate:
      - If BOTH pre-policy baseline listing tokens AND this session's observed
        post-policy listing tokens are available -> records `skill_listing_policy_observed`
        (`tier="measured"`). Never writes an estimated row for the same session.
      - Otherwise, if a verified active `session_meta` receipt governed this session ->
        records `skill_listing_policy_estimated` (`tier="estimated"`).
      - If no active policy governed this session -> records nothing (and may store
        an observed baseline listing for future before/after comparisons).
    """
    import skill_listing_policy as slp  # noqa: PLC0415
    from . import lever_savings  # noqa: PLC0415

    snap = Path(facade.SNAPSHOT_DIR)
    lever_savings.ensure_schema(conn)

    meta = dict(session_meta) if isinstance(session_meta, Mapping) else slp.load_session_meta(snap, session_uuid)
    records_list = list(transcript_records or ())

    # If no active policy governed this session, capture pre-policy baseline if observed.
    if not meta or meta.get("state") != slp.STATE_ACTIVE:
        if records_list and slp.load_active_policy(snap).get("state") != slp.STATE_ACTIVE:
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
        }

    gen = int(meta.get("policy_generation") or 0)
    shortened = list(meta.get("shortened_skills") or ())
    if gen <= 0 or not shortened or not turns:
        return {
            "inserted": 0, "tier": None, "tokens_saved": 0,
            "cost_saved_usd": 0.0, "reference_units": 0.0,
        }

    # Detect restore-on-use overhead via canonical usage_evidence.
    restore_info = slp.detect_shortened_skill_invocations(
        records_list, shortened, components=components,
    ) if records_list else {"invoked": [], "restore_events": 0, "restore_overhead_tokens": 0}
    restore_overhead = int(restore_info.get("restore_overhead_tokens") or 0)

    # Determine observed vs estimated tier strictly.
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

    if base_tok is not None and base_tok > 0 and after_tok is not None and after_tok > 0:
        tier = "measured"
        event_type = EVENT_OBSERVED
        delta_per_req = max(0, int(base_tok) - int(after_tok))
        idem_key = f"lever:skill_listing:obs:{gen}:{session_uuid}"
        # If listing was at cap and remained unchanged with no restores, credit 0 (never fabricate).
        if delta_per_req == 0 and restore_overhead == 0:
            return {
                "inserted": 0, "tier": "measured", "tokens_saved": 0,
                "cost_saved_usd": 0.0, "reference_units": 0.0, "cap_absorbed": True,
            }
    else:
        # Never record an estimated row if an observed row already exists for this session/gen.
        obs_exists = conn.execute(
            "SELECT 1 FROM savings_events WHERE backfill_key = ?",
            (f"lever:skill_listing:obs:{gen}:{session_uuid}",),
        ).fetchone()
        if obs_exists is not None:
            return {
                "inserted": 0, "tier": "measured", "tokens_saved": 0,
                "cost_saved_usd": 0.0, "reference_units": 0.0, "deduped_by_observed": True,
            }
        tier = "estimated"
        event_type = EVENT_ESTIMATED
        delta_per_req = max(0, int(meta.get("tokens_saved_per_request") or 0))
        idem_key = f"lever:skill_listing:est:{gen}:{session_uuid}"
        if delta_per_req == 0 and restore_overhead == 0:
            return {
                "inserted": 0, "tier": "estimated", "tokens_saved": 0,
                "cost_saved_usd": 0.0, "reference_units": 0.0,
            }

    priced = _price_turns(
        facade,
        turns,
        tokens_per_request=delta_per_req,
        restore_overhead_tokens=restore_overhead,
    )
    if priced["priced_requests"] <= 0:
        return {
            "inserted": 0, "tier": tier, "tokens_saved": 0,
            "cost_saved_usd": 0.0, "reference_units": 0.0,
        }

    detail = {
        "tier": tier,
        "lever": LEVER_KEY,
        "policy_generation": gen,
        "shortened_count": len(shortened),
        "tokens_per_request": delta_per_req,
        "baseline_listing_tokens": base_tok,
        "observed_after_listing_tokens": after_tok,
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
        event_type=event_type,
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

    # Falsifier tripwire: net-negative session quarantines the policy.
    if quarantine_on_net_loss and inserted > 0 and priced["net_usd"] < 0:
        try:
            slp.quarantine_policy(snap, reason=f"net_loss_session:{session_uuid}")
        except Exception:
            pass

    return {
        "inserted": inserted,
        "tier": tier,
        "event_type": event_type,
        "idempotency_key": idem_key,
        "tokens_saved": priced["net_tokens"] if inserted else 0,
        "cost_saved_usd": round(priced["net_usd"], 6) if inserted else 0.0,
        "reference_units": round(priced["net_ref_units"], 4) if inserted else 0.0,
        "invoked_shortened": list(restore_info.get("invoked") or ()),
    }


def record_reversal(
    conn: sqlite3.Connection,
    *,
    original_key: str,
    reason: str = "policy_reversed",
    commit: bool = True,
) -> Dict[str, Any]:
    """Create an idempotent compensating receipt reversing a prior skill-listing event."""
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
    """Summarize per-user skill-listing savings with observed and estimated strictly separate."""
    from . import lever_savings  # noqa: PLC0415

    obs = {"events": 0, "tokens": 0, "usd": 0.0}
    est = {"events": 0, "tokens": 0, "usd": 0.0}

    if conn is not None:
        try:
            table = facade._counted_table(conn, "savings_events")
            marks = ",".join("?" for _ in ALL_EVENT_TYPES)
            rows = conn.execute(
                f"SELECT event_type, tokens_saved, cost_saved_usd, detail "
                f"FROM {table} WHERE event_type IN ({marks}) AND timestamp >= ?",
                (*ALL_EVENT_TYPES, cutoff),
            ).fetchall()
            for et, tok, usd, detail_raw in rows:
                t_val = int(tok or 0)
                u_val = float(usd or 0.0)
                if et == EVENT_OBSERVED:
                    obs["events"] += 1
                    obs["tokens"] += t_val
                    obs["usd"] += u_val
                elif et == EVENT_ESTIMATED:
                    est["events"] += 1
                    est["tokens"] += t_val
                    est["usd"] += u_val
                elif et == EVENT_REVERSAL:
                    rev_tier = "estimated"
                    if detail_raw:
                        try:
                            parsed = json.loads(detail_raw)
                            if isinstance(parsed, dict) and parsed.get("tier") == "measured":
                                rev_tier = "measured"
                        except ValueError:
                            pass
                    bucket = obs if rev_tier == "measured" else est
                    bucket["tokens"] += t_val
                    bucket["usd"] += u_val
        except sqlite3.Error:
            pass

    extra: Dict[str, Any] = {
        "observed_events": obs["events"],
        "observed_tokens": obs["tokens"],
        "observed_usd": round(obs["usd"], 4) if obs["events"] > 0 else None,
        "estimated_events": est["events"],
        "estimated_tokens": est["tokens"],
        "estimated_usd": round(est["usd"], 4) if est["events"] > 0 else None,
    }

    # Never blend observed and estimated into one combined dollar number.
    if obs["events"] > 0:
        return lever_savings._lever_entry(
            LEVER_KEY,
            tier="measured",
            events=obs["events"],
            tokens_saved=obs["tokens"],
            cost_saved_usd=obs["usd"],
            extra=extra,
        )
    if est["events"] > 0:
        return lever_savings._lever_entry(
            LEVER_KEY,
            tier="estimated",
            events=est["events"],
            tokens_saved=est["tokens"],
            cost_saved_usd=est["usd"],
            extra=extra,
        )
    return lever_savings._lever_entry(
        LEVER_KEY,
        tier="estimated",
        events=0,
        tokens_saved=0,
        cost_saved_usd=None,
        extra=extra,
    )
