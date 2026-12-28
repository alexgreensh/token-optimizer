#!/usr/bin/env python3
"""Attachments (16.21%) & Remaining "Other" (8.99%) Deep-Dive Oracle (aggregates only).

Reads an approved folder of exported main-session JSONL transcripts and:
  1. Splits ALL attachments by closed-set (class, source) AND by closed-set
     known `attachment.type`: arrival & carried tokens, reconciled carry tokens,
     units, % of reference bill, exact-hash repeat rate (same epoch + cross
     epoch), later-turn usage vs unused rate, base64 inflation prevention, and
     non-context telemetry exclusion.
  2. Names the remaining "other" carry residual into 8 disjoint, exact-summing
     causes grounded in API usage deltas and observed transcript events
     (reconciling bit-for-bit with `scripts/oracle_savings_hunt.py`).
  3. Prices the zero-quality-loss controllable ceiling per class and ranks
     controllable levers cleanly.

Strict closed-set allowlist privacy check (`privacy_self_check(..., check_short=True)`).
Compatible with Python 3.9 and isolated stdlib-only invocation:
  python3 -I -S -B scripts/oracle_attachments_other.py <main_dir> [--aggregates-only] [--json]
"""

from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import sys
from typing import Any, Optional, Sequence

_SCRIPTS_DIR = Path(__file__).resolve().parent

try:
    from scripts import bench_replay as _replay
    from scripts import oracle_attachments_catalog as _catalog
    from scripts import oracle_attachments_other_parts as _parts
    from scripts import oracle_savings_hunt_parts as _hunt
    from scripts import oracle_workload_billing as _billing
    from scripts import oracle_workload_format as _fmt
    from scripts import oracle_workload_session as _sess
except ImportError:
    if str(_SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(_SCRIPTS_DIR))
    import bench_replay as _replay
    import oracle_attachments_catalog as _catalog
    import oracle_attachments_other_parts as _parts
    import oracle_savings_hunt_parts as _hunt
    import oracle_workload_billing as _billing
    import oracle_workload_format as _fmt
    import oracle_workload_session as _sess

SCHEMA_VERSION = 2

_ALL_META_STRINGS: set[str] = set()
for _cls, (_src, _grp, _ctrl, _mech) in _parts.ATTACHMENT_CLASS_META.items():
    _ALL_META_STRINGS.update((_cls, _src, _grp, _ctrl, _mech))
for _oth, (_ctrl, _mech) in _parts.OTHER_SUBPART_META.items():
    _ALL_META_STRINGS.update((_oth, _ctrl, _mech))

ALLOWED_REPORT_STRINGS: frozenset[str] = frozenset(
    {
        "schema_version", "aggregates_only", "estimator", "estimate_tokens_3.3_ascii_1.0_cjk",
        "corpus", "main_sessions", "subagent_sessions_skipped", "sessions_by_runtime",
        "main_requests_with_usage", "main_reference_bill_units", "main_cache_read_tokens",
        "main_cache_read_units", "main_cache_read_pct_of_bill", "claude", "codex", "unknown",
        "section_1_attachments_breakdown", "totals", "hunt_attachments_reconciled",
        "by_class", "by_known_attachment_type", "diagnostics",
        "source", "hunt_group", "controllability", "zero_loss_mechanism",
        "events", "unique_content_events", "exact_hash_repeat_events",
        "exact_hash_repeat_rate_pct", "cross_epoch_repeat_events",
        "arrival_tokens", "carried_tokens", "reconciled_carried_tokens",
        "arrival_units", "carry_units", "total_units", "pct_of_bill",
        "reconciled_carry_units", "reconciled_pct_of_bill",
        "repeat_arrival_tokens", "repeat_carried_tokens", "repeat_total_units",
        "repeat_pct_of_bill", "used_in_later_turn_events", "unused_in_later_turn_events",
        "used_rate_pct", "unused_rate_pct", "unused_total_units", "unused_pct_of_bill",
        "zero_loss_ceiling_units", "zero_loss_ceiling_pct_of_bill",
        "raw_uncorrected_tokens", "base64_inflation_prevented_tokens",
        "telemetry_excluded_events", "telemetry_excluded_raw_tokens",
        "distinct_unrecognized_type_count",
        "hunt_attachments_tokens", "hunt_attachments_units", "hunt_attachments_pct_of_bill",
        "section_2_other_decomposition", "legacy_other_reconciled_tokens",
        "legacy_other_units", "legacy_other_pct_of_bill", "named_other_tokens",
        "named_other_pct_of_other", "unattributed_tokens", "unattributed_pct_of_other",
        "reconciliation_exact", "by_cause", "tokens", "units", "pct_of_other",
        "section_3_controllable_ranking", "rank", "class_id", "section",
        "section_1_attachments", "section_2_other", "ceiling_summary",
        "total_attachment_zero_loss_units", "total_attachment_zero_loss_pct",
        "total_other_zero_loss_units", "total_other_zero_loss_pct",
        "hook_controllable_units", "hook_controllable_pct_of_bill",
        "config_or_rec_units", "config_or_rec_pct_of_bill",
        "top_controllable_attachment_class", "privacy_self_check", "passed",
        "category", "reducible_policy", "byte_identical_resend_events",
        "stale_reminder_events", "token_share_pct", "auto_reducible",
        "auto_reducible_events", "auto_reducible_tokens", "auto_reducible_units",
        "auto_reducible_pct_of_bill", "auto_reducible_summary",
        "named_type_count", "unrecognized_type_count", "unknown_units",
        "unknown_pct_of_bill", "unknown_savings_credit_units",
        "total_auto_reducible_events", "total_auto_reducible_tokens",
        "total_auto_reducible_units", "total_auto_reducible_pct_of_bill",
        "byte_identical_resend_units", "exact_hash_repeat_only_units",
        "stale_reminder_only_units", "reducible_types_ranked", "attachment_type",
        "unreviewed_type_inventory", "unreviewed_zero_credit", "none",
    }
    | _ALL_META_STRINGS
    | set(_parts.KNOWN_ATTACHMENT_TYPES)
    | set(_catalog.VALID_REDUCIBLE_POLICIES)
)


def _pct(part: float, whole: float) -> float:
    return round((part * 100.0 / whole), 2) if whole > 0 else 0.0


def _parse_main_sessions(
    main_dir: Path,
    *,
    catalog: Optional[dict[str, tuple[str, str]]] = None,
    capture_safe_unreviewed_names: bool = False,
) -> tuple[list[tuple[_parts.AttachmentDeepObserver, list[_parts.DeepRequestSnapshot], str, float]], int, list[Path]]:
    paths = list(_replay.exports(main_dir))
    if not paths:
        raise ValueError("no_transcripts")

    seen: set[Path] = set()
    parsed: list[tuple[_parts.AttachmentDeepObserver, list[_parts.DeepRequestSnapshot], str, float]] = []
    skipped_sub = 0
    all_paths: list[Path] = []

    for p in paths:
        rp = p.resolve()
        if rp in seen:
            continue
        seen.add(rp)
        all_paths.append(p)
        obs = _parts.AttachmentDeepObserver(
            p,
            catalog=catalog,
            capture_safe_unreviewed_names=capture_safe_unreviewed_names,
        )
        sess = _sess.parse_session(p, observer=obs)
        if not sess.calls and sess.counts["api_requests"] == 0:
            continue
        if obs.is_subagent:
            skipped_sub += 1
            continue
        snaps = [obs.snapshots[r.req_index] for r in sess.requests if r.req_index in obs.snapshots]
        usage_snaps = [s for s in snaps if s.has_usage]
        _parts.evaluate_attachment_usage(obs, usage_snaps)
        ref_u = sum(s.ref_units for s in usage_snaps)
        parsed.append((obs, usage_snaps, sess.runtime or "unknown", ref_u))

    if not parsed:
        raise ValueError("no_nonempty_sessions")
    return parsed, skipped_sub, all_paths


def _empty_att_bucket(cls: str) -> dict[str, Any]:
    src, grp, ctrl, mech = _parts.ATTACHMENT_CLASS_META[cls]
    return {
        "source": src,
        "hunt_group": grp,
        "controllability": ctrl,
        "zero_loss_mechanism": mech,
        "events": 0,
        "unique_content_events": 0,
        "exact_hash_repeat_events": 0,
        "exact_hash_repeat_rate_pct": 0.0,
        "cross_epoch_repeat_events": 0,
        "arrival_tokens": 0,
        "carried_tokens": 0,
        "reconciled_carried_tokens": 0,
        "arrival_units": 0.0,
        "carry_units": 0.0,
        "total_units": 0.0,
        "pct_of_bill": 0.0,
        "reconciled_carry_units": 0.0,
        "reconciled_pct_of_bill": 0.0,
        "repeat_arrival_tokens": 0,
        "repeat_carried_tokens": 0,
        "repeat_total_units": 0.0,
        "repeat_pct_of_bill": 0.0,
        "used_in_later_turn_events": 0,
        "unused_in_later_turn_events": 0,
        "used_rate_pct": 0.0,
        "unused_rate_pct": 0.0,
        "unused_total_units": 0.0,
        "unused_pct_of_bill": 0.0,
        "zero_loss_ceiling_units": 0.0,
        "zero_loss_ceiling_pct_of_bill": 0.0,
    }


def _zero_loss_ceiling_for_class(cls: str, b: dict[str, Any]) -> float:
    """Price conservative zero-quality-loss ceiling per attachment class.

    Invariant: `non_context_telemetry` and `other_attachment` (unreviewed/unknown
    types) receive STRICTLY ZERO savings credit.
    """
    if cls in ("non_context_telemetry", "other_attachment"):
        return 0.0
    rep_u = float(b["repeat_total_units"])
    unused_u = float(b["unused_total_units"])
    if cls in ("file_ide_context", "diagnostics"):
        # Unused IDE/diagnostic attachments + exact repeats are safely removable via settings/toggles.
        return max(rep_u, unused_u)
    if cls in ("file_edited_snapshot", "todo_and_task", "file_post_compact", "mcp_resource"):
        # Exact repeats are 100% zero-loss; unused repeat snapshots never referenced in epoch are safe ceiling.
        return max(rep_u, round(unused_u * 0.5, 2))
    if cls in ("hook_additional_context_to", "hook_additional_context_other", "file_at_mention", "plan_mode",
               "memory_and_instructions", "image_and_media"):
        # Strict exact-hash repeat floor guarantees zero quality loss.
        return rep_u
    # Deferred tools & skill listings: exact repeats only here (unused-setup ceiling is owned by oracle_prefix_carry).
    return rep_u


def _build_section_1(
    sessions: Sequence[tuple[_parts.AttachmentDeepObserver, list[_parts.DeepRequestSnapshot], str, float]],
    main_bill_units: float,
    *,
    include_unreviewed_names: bool = False,
    forbidden_path_tokens: frozenset[str] = frozenset(),
) -> tuple[dict[str, Any], int, set[str]]:
    by_class = {cls: _empty_att_bucket(cls) for cls in _parts.ATTACHMENT_CLASSES}
    by_raw_type: dict[str, dict[str, Any]] = {}
    unreviewed_inv: dict[str, dict[str, Any]] = {}
    emitted_unreviewed_names: set[str] = set()
    reconciled_by_class: Counter = Counter()
    hunt_att_reconciled_tok = 0
    total_cr = 0

    b64_prevented = 0
    tel_events = 0
    tel_raw_tok = 0
    unrec_hashes: set[str] = set()
    auto_byte_u = 0.0
    auto_exact_u = 0.0
    auto_stale_u = 0.0

    for obs, usage_snaps, _rt, _ref_u in sessions:
        b64_prevented += obs.base64_inflation_prevented_tokens
        tel_events += obs.telemetry_excluded_events
        tel_raw_tok += obs.telemetry_excluded_raw_tokens
        unrec_hashes.update(obs.unrecognized_type_hashes)

        # Reconcile carried tokens per class against cache_read (exact parity with oracle_savings_hunt.py).
        cur_epoch: Optional[int] = None
        epoch_inherited = 0
        for snap in usage_snaps:
            cr = snap.cache_read
            if cr <= 0:
                continue
            total_cr += cr
            direct = snap.direct_buckets
            direct_sum = sum(direct.values())
            if cur_epoch is None or snap.epoch_full != cur_epoch:
                cur_epoch = snap.epoch_full
                epoch_inherited = max(0, cr - direct_sum)
            with_inh = dict(direct)
            with_inh["inherited_history"] = epoch_inherited
            est_tot = direct_sum + epoch_inherited
            if cr < est_tot and est_tot > 0:
                scale = cr / float(est_tot)
                alloc = _billing._allocate_proportional(with_inh, cr)
                hunt_att_reconciled_tok += int(alloc.get("attachments", 0))
            else:
                scale = 1.0
                hunt_att_reconciled_tok += int(direct.get("attachments", 0))
            for cls, ctok in snap.att_class_carried.items():
                if ctok > 0:
                    reconciled_by_class[cls] += int(round(ctok * scale))

        # Per-event arrival, carry, exact-hash repeat, byte-resend, stale-reminder, and usage accounting.
        for att in obs.attachments:
            cls = att.att_class
            b = by_class[cls]
            rt = by_raw_type.setdefault(att.raw_type_key, {
                "category": cls,
                "reducible_policy": att.reducible_policy,
                "events": 0,
                "exact_hash_repeat_events": 0,
                "byte_identical_resend_events": 0,
                "stale_reminder_events": 0,
                "used_in_later_turn_events": 0,
                "unused_in_later_turn_events": 0,
                "arrival_tokens": 0,
                "carried_tokens": 0,
                "token_share_pct": 0.0,
                "total_units": 0.0,
                "pct_of_bill": 0.0,
                "repeat_total_units": 0.0,
                "auto_reducible": False,
                "auto_reducible_events": 0,
                "auto_reducible_tokens": 0,
                "auto_reducible_units": 0.0,
                "auto_reducible_pct_of_bill": 0.0,
                "raw_uncorrected_tokens": 0,
            })

            tok = att.tokens
            carry_tok = tok * att.turns_carried
            arr_u = tok * att.arrival_mult
            carry_u = sum(tok * m for m in att.carry_mults)
            tot_u = arr_u + carry_u

            b["events"] += 1
            rt["events"] += 1
            rt["raw_uncorrected_tokens"] += att.raw_uncorrected_tokens

            if include_unreviewed_names and att.raw_type_key == "unrecognized_type":
                sname = att.safe_unreviewed_type
                if sname and sname not in forbidden_path_tokens:
                    emitted_unreviewed_names.add(sname)
                    uentry = unreviewed_inv.setdefault(sname, {
                        "category": "unreviewed_zero_credit",
                        "reducible_policy": _catalog.POLICY_UNKNOWN_ZERO_CREDIT,
                        "events": 0,
                        "arrival_tokens": 0,
                        "carried_tokens": 0,
                        "token_share_pct": 0.0,
                        "total_units": 0.0,
                        "pct_of_bill": 0.0,
                        "auto_reducible": False,
                        "auto_reducible_units": 0.0,
                    })
                    uentry["events"] += 1
                    uentry["arrival_tokens"] += tok
                    uentry["carried_tokens"] += carry_tok
                    uentry["total_units"] += tot_u

            if tok <= 0:
                continue

            if att.is_byte_identical_resend:
                rt["byte_identical_resend_events"] += 1
            if att.is_stale_reminder:
                rt["stale_reminder_events"] += 1

            if att.is_exact_repeat_in_epoch:
                b["exact_hash_repeat_events"] += 1
                b["repeat_arrival_tokens"] += tok
                b["repeat_carried_tokens"] += carry_tok
                b["repeat_total_units"] += tot_u
                rt["exact_hash_repeat_events"] += 1
                rt["repeat_total_units"] += tot_u
            else:
                b["unique_content_events"] += 1
                if att.is_cross_epoch_repeat:
                    b["cross_epoch_repeat_events"] += 1

            # Strict zero-loss automatic reducibility (unknown types always have mechanism == "none").
            mech = att.auto_reducible_mechanism
            if mech != "none" and att.raw_type_key != "unrecognized_type":
                rt["auto_reducible"] = True
                rt["auto_reducible_events"] += 1
                rt["auto_reducible_tokens"] += tok + carry_tok
                rt["auto_reducible_units"] += tot_u
                if mech == "byte_identical_resend":
                    auto_byte_u += tot_u
                elif mech == "exact_hash_repeat":
                    auto_exact_u += tot_u
                elif mech == "stale_reminder":
                    auto_stale_u += tot_u

            b["arrival_tokens"] += tok
            b["carried_tokens"] += carry_tok
            b["arrival_units"] += arr_u
            b["carry_units"] += carry_u
            b["total_units"] += tot_u
            rt["arrival_tokens"] += tok
            rt["carried_tokens"] += carry_tok
            rt["total_units"] += tot_u

            if att.used_in_later_turn:
                b["used_in_later_turn_events"] += 1
                rt["used_in_later_turn_events"] += 1
            else:
                b["unused_in_later_turn_events"] += 1
                b["unused_total_units"] += tot_u
                rt["unused_in_later_turn_events"] += 1

    tot_events = 0
    tot_unique = 0
    tot_rep = 0
    tot_cross = 0
    tot_arr_tok = 0
    tot_carry_tok = 0
    tot_rec_tok = 0
    tot_arr_u = 0.0
    tot_carry_u = 0.0
    tot_u = 0.0
    tot_rep_u = 0.0
    tot_used = 0
    tot_unused = 0
    tot_unused_u = 0.0
    tot_zl_u = 0.0

    for cls, b in by_class.items():
        rec_tok = int(reconciled_by_class[cls])
        rec_u = rec_tok * _parts.MULT_READ
        b["reconciled_carried_tokens"] = rec_tok
        b["reconciled_carry_units"] = round(rec_u, 2)
        b["reconciled_pct_of_bill"] = _pct(rec_u, main_bill_units)
        b["arrival_units"] = round(b["arrival_units"], 2)
        b["carry_units"] = round(b["carry_units"], 2)
        b["total_units"] = round(b["total_units"], 2)
        b["pct_of_bill"] = _pct(b["total_units"], main_bill_units)
        b["repeat_total_units"] = round(b["repeat_total_units"], 2)
        b["repeat_pct_of_bill"] = _pct(b["repeat_total_units"], main_bill_units)
        b["unused_total_units"] = round(b["unused_total_units"], 2)
        b["unused_pct_of_bill"] = _pct(b["unused_total_units"], main_bill_units)
        non_empty = b["used_in_later_turn_events"] + b["unused_in_later_turn_events"]
        b["exact_hash_repeat_rate_pct"] = _pct(b["exact_hash_repeat_events"], non_empty)
        b["used_rate_pct"] = _pct(b["used_in_later_turn_events"], non_empty)
        b["unused_rate_pct"] = _pct(b["unused_in_later_turn_events"], non_empty)
        zl = round(_zero_loss_ceiling_for_class(cls, b), 2)
        b["zero_loss_ceiling_units"] = zl
        b["zero_loss_ceiling_pct_of_bill"] = _pct(zl, main_bill_units)

        tot_events += b["events"]
        tot_unique += b["unique_content_events"]
        tot_rep += b["exact_hash_repeat_events"]
        tot_cross += b["cross_epoch_repeat_events"]
        tot_arr_tok += b["arrival_tokens"]
        tot_carry_tok += b["carried_tokens"]
        tot_rec_tok += rec_tok
        tot_arr_u += b["arrival_units"]
        tot_carry_u += b["carry_units"]
        tot_u += b["total_units"]
        tot_rep_u += b["repeat_total_units"]
        tot_used += b["used_in_later_turn_events"]
        tot_unused += b["unused_in_later_turn_events"]
        tot_unused_u += b["unused_total_units"]
        tot_zl_u += zl

    tot_att_tokens = tot_arr_tok + tot_carry_tok
    for rtype, rt in by_raw_type.items():
        rt["token_share_pct"] = _pct(rt["arrival_tokens"] + rt["carried_tokens"], tot_att_tokens)
        rt["total_units"] = round(rt["total_units"], 2)
        rt["pct_of_bill"] = _pct(rt["total_units"], main_bill_units)
        rt["repeat_total_units"] = round(rt["repeat_total_units"], 2)
        if rtype == "unrecognized_type":
            rt["auto_reducible"] = False
            rt["auto_reducible_events"] = 0
            rt["auto_reducible_tokens"] = 0
            rt["auto_reducible_units"] = 0.0
            rt["auto_reducible_pct_of_bill"] = 0.0
        else:
            rt["auto_reducible_units"] = round(rt["auto_reducible_units"], 2)
            rt["auto_reducible_pct_of_bill"] = _pct(rt["auto_reducible_units"], main_bill_units)

    for uentry in unreviewed_inv.values():
        uentry["token_share_pct"] = _pct(uentry["arrival_tokens"] + uentry["carried_tokens"], tot_att_tokens)
        uentry["total_units"] = round(uentry["total_units"], 2)
        uentry["pct_of_bill"] = _pct(uentry["total_units"], main_bill_units)

    sorted_raw = {
        k: by_raw_type[k]
        for k in sorted(by_raw_type, key=lambda n: (-by_raw_type[n]["total_units"], -by_raw_type[n]["events"], n))
    }
    sorted_unrev = {
        k: unreviewed_inv[k]
        for k in sorted(unreviewed_inv, key=lambda n: (-unreviewed_inv[n]["total_units"], -unreviewed_inv[n]["events"], n))
    }

    reducible_ranked = [
        {
            "attachment_type": k,
            "category": rt["category"],
            "reducible_policy": rt["reducible_policy"],
            "events": rt["events"],
            "auto_reducible_events": rt["auto_reducible_events"],
            "auto_reducible_tokens": rt["auto_reducible_tokens"],
            "auto_reducible_units": rt["auto_reducible_units"],
            "auto_reducible_pct_of_bill": rt["auto_reducible_pct_of_bill"],
            "token_share_pct": rt["token_share_pct"],
            "pct_of_bill": rt["pct_of_bill"],
        }
        for k, rt in sorted_raw.items()
        if k != "unrecognized_type" and rt["auto_reducible_units"] > 0.0
    ]
    reducible_ranked.sort(key=lambda r: (-r["auto_reducible_units"], -r["auto_reducible_events"], r["attachment_type"]))

    auto_tot_u = round(auto_byte_u + auto_exact_u + auto_stale_u, 2)
    auto_tot_ev = sum(r["auto_reducible_events"] for r in reducible_ranked)
    auto_tot_tok = sum(r["auto_reducible_tokens"] for r in reducible_ranked)
    unk_row = sorted_raw.get("unrecognized_type")
    unk_u = float(unk_row["total_units"]) if unk_row else 0.0

    non_empty_tot = tot_used + tot_unused
    hunt_att_u = round(hunt_att_reconciled_tok * _parts.MULT_READ, 2)
    section_1: dict[str, Any] = {
        "totals": {
            "events": tot_events,
            "unique_content_events": tot_unique,
            "exact_hash_repeat_events": tot_rep,
            "exact_hash_repeat_rate_pct": _pct(tot_rep, non_empty_tot),
            "cross_epoch_repeat_events": tot_cross,
            "arrival_tokens": tot_arr_tok,
            "carried_tokens": tot_carry_tok,
            "reconciled_carried_tokens": tot_rec_tok,
            "arrival_units": round(tot_arr_u, 2),
            "carry_units": round(tot_carry_u, 2),
            "total_units": round(tot_u, 2),
            "pct_of_bill": _pct(tot_u, main_bill_units),
            "repeat_total_units": round(tot_rep_u, 2),
            "repeat_pct_of_bill": _pct(tot_rep_u, main_bill_units),
            "used_in_later_turn_events": tot_used,
            "unused_in_later_turn_events": tot_unused,
            "used_rate_pct": _pct(tot_used, non_empty_tot),
            "unused_rate_pct": _pct(tot_unused, non_empty_tot),
            "unused_total_units": round(tot_unused_u, 2),
            "unused_pct_of_bill": _pct(tot_unused_u, main_bill_units),
            "zero_loss_ceiling_units": round(tot_zl_u, 2),
            "zero_loss_ceiling_pct_of_bill": _pct(tot_zl_u, main_bill_units),
        },
        "hunt_attachments_reconciled": {
            "hunt_attachments_tokens": hunt_att_reconciled_tok,
            "hunt_attachments_units": hunt_att_u,
            "hunt_attachments_pct_of_bill": _pct(hunt_att_u, main_bill_units),
        },
        "by_class": by_class,
        "by_known_attachment_type": sorted_raw,
        "auto_reducible_summary": {
            "named_type_count": sum(1 for k in sorted_raw if k != "unrecognized_type"),
            "unrecognized_type_count": len(unrec_hashes),
            "unknown_units": round(unk_u, 2),
            "unknown_pct_of_bill": _pct(unk_u, main_bill_units),
            "unknown_savings_credit_units": 0.0,
            "total_auto_reducible_events": auto_tot_ev,
            "total_auto_reducible_tokens": auto_tot_tok,
            "total_auto_reducible_units": auto_tot_u,
            "total_auto_reducible_pct_of_bill": _pct(auto_tot_u, main_bill_units),
            "byte_identical_resend_units": round(auto_byte_u, 2),
            "exact_hash_repeat_only_units": round(auto_exact_u, 2),
            "stale_reminder_only_units": round(auto_stale_u, 2),
            "reconciliation_exact": abs(sum(r["auto_reducible_units"] for r in reducible_ranked) - auto_tot_u) < 0.05,
            "reducible_types_ranked": reducible_ranked,
        },
        "diagnostics": {
            "base64_inflation_prevented_tokens": b64_prevented,
            "telemetry_excluded_events": tel_events,
            "telemetry_excluded_raw_tokens": tel_raw_tok,
            "distinct_unrecognized_type_count": len(unrec_hashes),
        },
    }
    if include_unreviewed_names:
        section_1["unreviewed_type_inventory"] = sorted_unrev
    return section_1, total_cr, emitted_unreviewed_names


def _build_section_2(
    sessions: Sequence[tuple[_parts.AttachmentDeepObserver, list[_parts.DeepRequestSnapshot], str, float]],
    main_bill_units: float,
) -> dict[str, Any]:
    totals: Counter = Counter()
    legacy_other_tok = 0

    for _obs, usage_snaps, _rt, _ref_u in sessions:
        sparts, srem = _parts.decompose_other_for_session(usage_snaps)
        totals.update(sparts)
        legacy_other_tok += srem

    by_cause: dict[str, Any] = {}
    for cause in _parts.OTHER_SUBPARTS:
        tok = int(totals[cause])
        u = round(tok * _parts.MULT_READ, 2)
        ctrl, mech = _parts.OTHER_SUBPART_META[cause]
        # Zero-loss ceiling per "other" cause (conservative: 0 for measurement gaps & host-only).
        if cause == "post_compaction_unlogged_restore":
            zl = round(u * 0.5, 2)
        elif cause in ("unlogged_host_initial_prefix", "mid_epoch_dynamic_tool_or_skill_load",
                       "mid_epoch_unlogged_host_context"):
            zl = round(u * 0.25, 2)
        elif cause == "opaque_thinking_usage_step":
            zl = round(u * 0.20, 2)
        else:
            zl = 0.0
        by_cause[cause] = {
            "tokens": tok,
            "units": u,
            "pct_of_other": _pct(tok, legacy_other_tok),
            "pct_of_bill": _pct(u, main_bill_units),
            "controllability": ctrl,
            "zero_loss_mechanism": mech,
            "zero_loss_ceiling_units": zl,
            "zero_loss_ceiling_pct_of_bill": _pct(zl, main_bill_units),
        }

    unattr_tok = int(totals["unattributed_other_residual"])
    named_tok = max(0, legacy_other_tok - unattr_tok)
    sum_parts = sum(int(totals[c]) for c in _parts.OTHER_SUBPARTS)
    other_u = round(legacy_other_tok * _parts.MULT_READ, 2)

    return {
        "legacy_other_reconciled_tokens": legacy_other_tok,
        "legacy_other_units": other_u,
        "legacy_other_pct_of_bill": _pct(other_u, main_bill_units),
        "named_other_tokens": named_tok,
        "named_other_pct_of_other": _pct(named_tok, legacy_other_tok),
        "unattributed_tokens": unattr_tok,
        "unattributed_pct_of_other": _pct(unattr_tok, legacy_other_tok),
        "reconciliation_exact": (sum_parts == legacy_other_tok),
        "by_cause": by_cause,
    }


def _build_section_3(
    s1: dict[str, Any],
    s2: dict[str, Any],
    main_bill_units: float,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for cls, b in s1["by_class"].items():
        if b["controllability"] == "non_context_zero_cost":
            continue
        rows.append({
            "class_id": cls,
            "section": "section_1_attachments",
            "controllability": b["controllability"],
            "zero_loss_mechanism": b["zero_loss_mechanism"],
            "total_units": b["total_units"],
            "repeat_total_units": b["repeat_total_units"],
            "zero_loss_ceiling_units": b["zero_loss_ceiling_units"],
            "zero_loss_ceiling_pct_of_bill": b["zero_loss_ceiling_pct_of_bill"],
        })
    for cause, c in s2["by_cause"].items():
        if c["controllability"] == "non_context_zero_cost":
            continue
        rows.append({
            "class_id": cause,
            "section": "section_2_other",
            "controllability": c["controllability"],
            "zero_loss_mechanism": c["zero_loss_mechanism"],
            "total_units": c["units"],
            "repeat_total_units": 0.0,
            "zero_loss_ceiling_units": c["zero_loss_ceiling_units"],
            "zero_loss_ceiling_pct_of_bill": c["zero_loss_ceiling_pct_of_bill"],
        })

    rows.sort(key=lambda r: (-r["zero_loss_ceiling_units"], -r["total_units"], r["class_id"]))
    ranked: list[dict[str, Any]] = []
    for idx, r in enumerate(rows, 1):
        item = dict(r)
        item["rank"] = idx
        ranked.append(item)

    att_zl = round(sum(r["zero_loss_ceiling_units"] for r in ranked if r["section"] == "section_1_attachments"), 2)
    oth_zl = round(sum(r["zero_loss_ceiling_units"] for r in ranked if r["section"] == "section_2_other"), 2)
    hook_zl = round(sum(r["zero_loss_ceiling_units"] for r in ranked if r["controllability"] == "to_hook_controllable"), 2)
    cfg_zl = round(sum(r["zero_loss_ceiling_units"] for r in ranked if r["controllability"] == "to_config_or_recommendation"), 2)
    top_att = next(
        (r["class_id"] for r in ranked
         if r["section"] == "section_1_attachments" and r["controllability"] != "host_controlled_only"),
        "file_edited_snapshot",
    )

    summary = {
        "total_attachment_zero_loss_units": att_zl,
        "total_attachment_zero_loss_pct": _pct(att_zl, main_bill_units),
        "total_other_zero_loss_units": oth_zl,
        "total_other_zero_loss_pct": _pct(oth_zl, main_bill_units),
        "hook_controllable_units": hook_zl,
        "hook_controllable_pct_of_bill": _pct(hook_zl, main_bill_units),
        "config_or_rec_units": cfg_zl,
        "config_or_rec_pct_of_bill": _pct(cfg_zl, main_bill_units),
        "top_controllable_attachment_class": top_att,
    }
    return ranked, summary


def analyze_attachments_and_other(
    main_dir: Path,
    *,
    allowlist_path: Optional[Path] = None,
    name_all_types: bool = False,
) -> tuple[dict[str, Any], list[Path]]:
    catalog = _catalog.load_reviewed_allowlist(allowlist_path, frozenset(_parts.ATTACHMENT_CLASSES))
    sessions, skipped_sub, all_paths = _parse_main_sessions(
        main_dir,
        catalog=catalog,
        capture_safe_unreviewed_names=name_all_types,
    )
    rt_counts: Counter = Counter()
    for _obs, _snaps, rt, _ref in sessions:
        rt_counts[rt] += 1

    forbidden = frozenset(
        part.lower()
        for p in all_paths
        for part in (p.stem, p.name, *(x.lower() for x in p.parts))
    )
    main_bill = sum(ref for _obs, _snaps, _rt, ref in sessions)
    s1, total_cr, _emitted_unrev = _build_section_1(
        sessions,
        main_bill,
        include_unreviewed_names=name_all_types,
        forbidden_path_tokens=forbidden,
    )
    s2 = _build_section_2(sessions, main_bill)
    ranked, ceiling = _build_section_3(s1, s2, main_bill)

    report: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "aggregates_only": True,
        "estimator": "estimate_tokens_3.3_ascii_1.0_cjk",
        "corpus": {
            "main_sessions": len(sessions),
            "subagent_sessions_skipped": skipped_sub,
            "sessions_by_runtime": {k: rt_counts[k] for k in sorted(rt_counts)},
            "main_requests_with_usage": sum(len(snaps) for _obs, snaps, _rt, _ref in sessions),
            "main_reference_bill_units": round(main_bill, 2),
            "main_cache_read_tokens": total_cr,
            "main_cache_read_units": round(total_cr * _parts.MULT_READ, 2),
            "main_cache_read_pct_of_bill": _pct(total_cr * _parts.MULT_READ, main_bill),
        },
        "section_1_attachments_breakdown": s1,
        "section_2_other_decomposition": s2,
        "section_3_controllable_ranking": ranked,
        "ceiling_summary": ceiling,
        "privacy_self_check": "passed",
    }
    return report, all_paths


def format_report(report: dict[str, Any]) -> str:
    """Render privacy-safe human-readable summary with zero path separators."""
    c = report["corpus"]
    s1 = report["section_1_attachments_breakdown"]
    s2 = report["section_2_other_decomposition"]
    cs = report["ceiling_summary"]
    t1 = s1["totals"]
    hr = s1["hunt_attachments_reconciled"]
    d1 = s1["diagnostics"]

    lines = [
        "Attachments & Remaining Other Oracle (aggregates only)",
        f"Corpus: main={c['main_sessions']}, runtimes={c['sessions_by_runtime']}, "
        f"reqs={c['main_requests_with_usage']}, ref_bill_units={c['main_reference_bill_units']:.2f}",
        "",
        "1. Attachments Breakdown (by class & source)",
        f"  Hunt-reconciled attachments bucket: tok={hr['hunt_attachments_tokens']} "
        f"units={hr['hunt_attachments_units']:.2f} ({hr['hunt_attachments_pct_of_bill']:.2f}% of bill)",
        f"  All attachments: events={t1['events']}, exact_repeats={t1['exact_hash_repeat_events']} "
        f"({t1['exact_hash_repeat_rate_pct']:.2f}%), used={t1['used_in_later_turn_events']} "
        f"({t1['used_rate_pct']:.2f}%), unused={t1['unused_in_later_turn_events']} "
        f"({t1['unused_rate_pct']:.2f}%)",
        f"  Totals: arrival_tok={t1['arrival_tokens']}, carried_tok={t1['carried_tokens']}, "
        f"total_units={t1['total_units']:.2f} ({t1['pct_of_bill']:.2f}% of bill), "
        f"repeat_units={t1['repeat_total_units']:.2f} ({t1['repeat_pct_of_bill']:.2f}%), "
        f"zero_loss_ceiling={t1['zero_loss_ceiling_units']:.2f} ({t1['zero_loss_ceiling_pct_of_bill']:.2f}%)",
        f"  Diagnostics: base64_prevented_tok={d1['base64_inflation_prevented_tokens']}, "
        f"telemetry_excluded_events={d1['telemetry_excluded_events']} "
        f"(raw_tok={d1['telemetry_excluded_raw_tokens']}), "
        f"distinct_unrecognized_types={d1['distinct_unrecognized_type_count']}",
    ]
    ordered_cls = sorted(
        s1["by_class"].items(),
        key=lambda kv: (-kv[1]["total_units"], -kv[1]["reconciled_carry_units"], kv[0]),
    )
    for cls, b in ordered_cls:
        if b["events"] == 0 and b["reconciled_carried_tokens"] == 0:
            continue
        lines.append(
            f"    {cls:28} src={b['source']:20} ev={b['events']:5} "
            f"rep={b['exact_hash_repeat_events']:4}({b['exact_hash_repeat_rate_pct']:5.1f}%) "
            f"used={b['used_rate_pct']:5.1f}% "
            f"tok={b['carried_tokens']:11} units={b['total_units']:11.2f} "
            f"bill={b['pct_of_bill']:5.2f}% zl={b['zero_loss_ceiling_pct_of_bill']:5.2f}%"
        )

    lines.extend([
        "",
        "  By known attachment type (top non-zero):",
    ])
    for rtype, rt in list(s1["by_known_attachment_type"].items())[:30]:
        lines.append(
            f"    {rtype:28} ev={rt['events']:5} rep={rt['exact_hash_repeat_events']:4} "
            f"resend={rt['byte_identical_resend_events']:4} stale={rt['stale_reminder_events']:4} "
            f"used={rt['used_in_later_turn_events']:4} "
            f"tok_share={rt['token_share_pct']:5.2f}% carried_tok={rt['carried_tokens']:11} "
            f"units={rt['total_units']:11.2f} bill={rt['pct_of_bill']:5.2f}% "
            f"auto_red={rt['auto_reducible_units']:9.2f}({rt['auto_reducible_pct_of_bill']:5.2f}%)"
        )
    ars = s1["auto_reducible_summary"]
    lines.extend([
        "",
        f"  Auto-reducible named types: named={ars['named_type_count']}, "
        f"unrecognized={ars['unrecognized_type_count']} "
        f"(unknown_bill={ars['unknown_pct_of_bill']:.2f}%, unknown_credit=0.00), "
        f"auto_events={ars['total_auto_reducible_events']}, "
        f"auto_units={ars['total_auto_reducible_units']:.2f} ({ars['total_auto_reducible_pct_of_bill']:.2f}% of bill) "
        f"[resend={ars['byte_identical_resend_units']:.2f}, repeat={ars['exact_hash_repeat_only_units']:.2f}, "
        f"stale={ars['stale_reminder_only_units']:.2f}]",
    ])
    for rrow in ars["reducible_types_ranked"][:15]:
        lines.append(
            f"    [auto] {rrow['attachment_type']:26} pol={rrow['reducible_policy']:22} "
            f"ev={rrow['auto_reducible_events']:4}/{rrow['events']:4} "
            f"units={rrow['auto_reducible_units']:10.2f} ({rrow['auto_reducible_pct_of_bill']:5.2f}% of bill)"
        )
    if "unreviewed_type_inventory" in s1 and s1["unreviewed_type_inventory"]:
        lines.append("  Unreviewed schema types (zero savings credit):")
        for uname, urow in list(s1["unreviewed_type_inventory"].items())[:25]:
            lines.append(
                f"    [unrev] {uname:26} ev={urow['events']:5} tok_share={urow['token_share_pct']:5.2f}% "
                f"units={urow['total_units']:11.2f} bill={urow['pct_of_bill']:5.2f}% credit=0.00"
            )

    lines.extend([
        "",
        "2. Remaining 'Other' Decomposition (reconciled exact)",
        f"  Legacy other: tok={s2['legacy_other_reconciled_tokens']} "
        f"units={s2['legacy_other_units']:.2f} ({s2['legacy_other_pct_of_bill']:.2f}% of bill), "
        f"named={s2['named_other_pct_of_other']:.2f}%, "
        f"unattributed={s2['unattributed_pct_of_other']:.2f}%, "
        f"exact={s2['reconciliation_exact']}",
    ])
    for cause in _parts.OTHER_SUBPARTS:
        c_row = s2["by_cause"][cause]
        lines.append(
            f"    {cause:36} tok={c_row['tokens']:11} units={c_row['units']:11.2f} "
            f"other={c_row['pct_of_other']:5.2f}% bill={c_row['pct_of_bill']:5.2f}% "
            f"zl={c_row['zero_loss_ceiling_pct_of_bill']:5.2f}%"
        )

    lines.extend([
        "",
        "3. Controllable Zero-Loss Ceiling Ranking (top 10)",
    ])
    for row in report["section_3_controllable_ranking"][:10]:
        lines.append(
            f"  #{row['rank']:2} {row['class_id']:36} [{row['controllability']:27}] "
            f"zl={row['zero_loss_ceiling_units']:11.2f} ({row['zero_loss_ceiling_pct_of_bill']:5.2f}% of bill)"
        )

    lines.extend([
        "",
        f"Ceiling summary: attachments_zl={cs['total_attachment_zero_loss_units']:.2f} "
        f"({cs['total_attachment_zero_loss_pct']:.2f}%), "
        f"other_zl={cs['total_other_zero_loss_units']:.2f} ({cs['total_other_zero_loss_pct']:.2f}%), "
        f"hook_ctrl={cs['hook_controllable_pct_of_bill']:.2f}%, "
        f"config_or_rec={cs['config_or_rec_pct_of_bill']:.2f}%, "
        f"top_att_class={cs['top_controllable_attachment_class']}",
        f"Privacy self-check: {report['privacy_self_check']}",
    ])
    return "\n".join(lines) + "\n"


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Privacy-safe attachments and remaining 'other' decomposition oracle (aggregates only)."
    )
    parser.add_argument("folder", type=Path, help="Approved exported main-session transcript directory.")
    parser.add_argument("--aggregates-only", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--allowlist", type=Path, default=None, help="Optional reviewed category allowlist JSON.")
    parser.add_argument(
        "--name-all-types",
        action="store_true",
        help="Emit safe lowercase schema names for unreviewed types (aggregates only, zero credit).",
    )
    args = parser.parse_args(argv)

    try:
        report, paths = analyze_attachments_and_other(
            args.folder,
            allowlist_path=args.allowlist,
            name_all_types=args.name_all_types,
        )
        extra_allowed: set[str] = set()
        if args.allowlist is not None:
            cat = _catalog.load_reviewed_allowlist(args.allowlist, frozenset(_parts.ATTACHMENT_CLASSES))
            extra_allowed.update(cat.keys())
        if args.name_all_types:
            inv = report["section_1_attachments_breakdown"].get("unreviewed_type_inventory") or {}
            extra_allowed.update(inv.keys())
        rendered = (json.dumps(report, indent=2, sort_keys=True) + "\n") if args.json else format_report(report)
        _fmt.privacy_self_check(
            rendered,
            report,
            paths,
            allowed_strings=ALLOWED_REPORT_STRINGS | extra_allowed,
            check_short=True,
        )
    except _fmt.PrivacyCheckError:
        sys.stderr.write("oracle-attachments-other: privacy_self_check_failed\n")
        return 4
    except Exception:
        sys.stderr.write("oracle-attachments-other: evaluation_failed\n")
        return 2

    sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
