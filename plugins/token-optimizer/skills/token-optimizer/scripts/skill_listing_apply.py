#!/usr/bin/env python3
"""Off-hot-path apply, revert, status, daily scheduler, and CLI for skill-listing policy.

Split out of `skill_listing_policy.py` so the SessionStart hot path stays tiny
and every file remains well under the 1,000-line ceiling.

Delivers TO-owned `"name-only"` entries through `~/.claude/settings.json`
`skillOverrides` using two-phase durable intent (`APPLYING`/`REVERTING`),
backup-first, formatting-preserving surgical patching, and atomic write.

Python 3.9+ stdlib only.
"""
from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import stat
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

import skill_listing_policy as _slp


def _settings_lock_ctx(facade, *, user_initiated: bool):
    if facade is not None and hasattr(facade, "_settings_lock"):
        return facade._settings_lock(user_initiated=user_initiated)
    return nullcontext(True)


def _settings_guard_fn(facade):
    if facade is not None and hasattr(facade, "_settings_write_guard"):
        return facade._settings_write_guard
    return None


def apply_policy(
    facade,
    *,
    automatic: bool = False,
    now: Optional[datetime] = None,
    window_days: int = _slp.DEFAULT_WINDOW_DAYS,
    cwd: Optional[Path] = None,
    force: bool = False,
    before_settings_write=None,
) -> Dict[str, Any]:
    """Recompute from usage_evidence/usage_coverage and apply TO-owned `"name-only"`
    entries to `~/.claude/settings.json` `skillOverrides` safely.

    Never touches user-owned entries, backs up first, preserves formatting,
    uses two-phase durable intent (`APPLYING` -> settings replace -> `APPLIED`).
    """
    import skill_listing_classify as _slc  # noqa: PLC0415
    import skill_listing_settings as _sls  # noqa: PLC0415

    if not _slp._is_claude_only(facade):
        return {"state": "platform_gap", "changed": False, "applied_in_settings": False,
                "owned_keys": [], "reason": "not_claude_code", "notice": None}

    now_dt = now or datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    now_ts = now_dt.timestamp()
    now_iso = now_dt.isoformat()

    snap = Path(facade.SNAPSHOT_DIR)
    settings_path = Path(facade.SETTINGS_PATH)
    cfg_path = getattr(facade, "CONFIG_PATH", None)

    opted, oo_reason = _slp.is_opted_out(snap, config_path=cfg_path)
    if opted and (oo_reason == "env_opt_out" or automatic):
        rev = revert_policy(
            facade,
            target_state=_slp.STATE_OPTED_OUT,
            reason=str(oo_reason or "opted_out"),
            user_initiated=not automatic,
            now=now_dt,
            create_if_absent=oo_reason != "default_off",
        )
        if rev.get("state") == _slp.STATE_QUARANTINED:
            return rev
        return dict(rev, state=_slp.STATE_OPTED_OUT, reason=str(oo_reason or "opted_out"))
    if not automatic and opted and oo_reason != "env_opt_out":
        _slp.opt_in(snap)

    # An interrupted revert is finished first: applying over it would undo the user's request.
    raw_prev, prev_status = _slp._read_regular_json(_slp.policy_path(snap))
    if prev_status == "ok" and raw_prev and raw_prev.get("state") == _slp.STATE_REVERTING:
        target = raw_prev.get("target_state")
        if target not in (_slp.STATE_REVERTED, _slp.STATE_OPTED_OUT, _slp.STATE_QUARANTINED):
            target = _slp.STATE_REVERTED
        rev = revert_policy(facade, target_state=target,
                            reason=str(raw_prev.get("reason") or "finish_interrupted_revert"),
                            user_initiated=not automatic, now=now_dt)
        if automatic or rev.get("state") != target:
            return dict(rev, applied_in_settings=False, owned_keys=list(rev.get("owned_keys") or ()), notice=None)

    with _settings_lock_ctx(facade, user_initiated=not automatic) as acquired:
        if not acquired:
            return {"state": "lock_denied", "changed": False, "applied_in_settings": False,
                    "owned_keys": [], "reason": "settings_lock_denied", "notice": None}
        pdir = _slp.policy_dir(snap)
        dir_existed = os.path.lexists(pdir)
        cleanup_empty_dir = False
        result: Optional[Dict[str, Any]] = None
        with _slp._PolicyWriterLock(pdir):
            raw_existing, pstatus = _slp._read_regular_json(_slp.policy_path(snap))
            doc = _slp._normalize_existing_state(raw_existing, pstatus)
            prev_state = doc["state"]
            prev_gen = doc["generation"]

            if automatic and prev_state in (_slp.STATE_REVERTED, _slp.STATE_QUARANTINED, _slp.STATE_OPTED_OUT):
                return {"state": prev_state, "changed": False, "applied_in_settings": False,
                        "owned_keys": [], "reason": f"sticky_{prev_state}", "notice": None,
                        "generation": prev_gen}

            if automatic and not force and doc["last_apply_ts"] > 0.0:
                if (now_ts - doc["last_apply_ts"]) < _slp.DAILY_APPLY_INTERVAL_SECONDS:
                    return {"state": prev_state, "changed": False,
                            "applied_in_settings": bool(doc["applied_in_settings"]),
                            "owned_keys": list(doc["owned_keys"]),
                            "reason": "daily_rate_limited", "notice": None,
                            "generation": prev_gen}

            # Without a full listing from before the first change there is nothing to
            # compare with, so the saving could never be shown. Wait for one.
            if automatic and not force and not (doc["owned_keys"] or doc.get("pending_add_keys")):
                from _measure.skill_listing_savings import load_baseline_listing  # noqa: PLC0415
                if load_baseline_listing(snap) is None:
                    return {"state": prev_state, "changed": False, "applied_in_settings": False,
                            "owned_keys": [], "reason": "waiting_for_first_listing", "notice": None,
                            "generation": prev_gen}

            ext_overrides, ext_err = _sls.read_external_skill_overrides(cwd=cwd)
            if ext_err is not None:
                return {"state": prev_state, "changed": False,
                        "applied_in_settings": bool(doc["applied_in_settings"]),
                        "owned_keys": list(doc["owned_keys"]),
                        "reason": f"external_settings_unreadable:{ext_err}", "notice": None,
                        "generation": prev_gen}

            sinfo = _sls.read_settings_checked(settings_path, allow_missing=not automatic)
            if not sinfo["ok"]:
                return {"state": prev_state, "changed": False,
                        "applied_in_settings": bool(doc["applied_in_settings"]),
                        "owned_keys": list(doc["owned_keys"]),
                        "reason": f"settings_refused:{sinfo['error']}", "notice": None,
                        "generation": prev_gen}

            cur_data: Dict[str, Any] = sinfo["data"]
            cur_so: Dict[str, Any] = dict(cur_data.get("skillOverrides") or {})
            effective_owned, user_declined = _slp._reconcile_owned_against_settings(doc, cur_so)
            if not automatic:
                user_declined = {k for k in user_declined if k in cur_so}

            user_owned_keys = {k for k in cur_so if k not in effective_owned}
            recently_used = list(doc.get("recently_used_since_apply") or ())

            classification, inv_digest = _slc.classify_from_facade(
                facade,
                now=now_dt,
                window_days=window_days,
                cwd=cwd,
                to_owned_keys=effective_owned,
                extra_used_skills=recently_used,
            )

            raw_desired = {
                k for k, v in (classification.get("overrides") or {}).items()
                if v == "name-only"
            }
            desired_keys = {
                k for k in raw_desired
                if k not in user_owned_keys
                and k not in ext_overrides
                and (not automatic or k not in user_declined)
            }

            to_add = sorted(desired_keys - effective_owned)
            to_remove = sorted(k for k in (effective_owned - desired_keys) if cur_so.get(k) == "name-only")
            new_owned = sorted((effective_owned - set(to_remove)) | set(to_add))

            existed_before = doc["skill_overrides_existed_before"]
            if existed_before is None or not effective_owned:
                existed_before = "skillOverrides" in cur_data

            backup_path_str = doc.get("last_backup_path")
            settings_changed = bool(to_add or to_remove)
            final_state = _slp.STATE_APPLIED if new_owned else _slp.STATE_IDLE
            notice_shown = bool(doc["notice_shown"])
            notice_pending = bool(doc["notice_pending"])
            emitted_notice: Optional[str] = None

            if settings_changed:
                if sinfo["exists"]:
                    bpath = _sls.backup_settings_file(settings_path, _slp.backups_dir(snap))
                    if bpath is None:
                        return {"state": prev_state, "changed": False,
                                "applied_in_settings": bool(effective_owned),
                                "owned_keys": sorted(effective_owned),
                                "reason": "backup_failed_refusing_write", "notice": None,
                                "generation": prev_gen}
                    backup_path_str = str(bpath)

                target_so = dict(cur_so)
                for k in to_remove:
                    if target_so.get(k) == "name-only":
                        target_so.pop(k, None)
                for k in to_add:
                    if k not in target_so:
                        target_so[k] = "name-only"

                remove_top_level = (not target_so) and (not bool(existed_before))
                target_dict = dict(cur_data)
                if remove_top_level:
                    target_dict.pop("skillOverrides", None)
                else:
                    target_dict["skillOverrides"] = target_so

                patched_text = _sls.patch_skill_overrides_text(
                    sinfo["raw_text"],
                    expected_dict=target_dict,
                    add_overrides={k: "name-only" for k in to_add},
                    remove_keys=to_remove,
                    remove_top_level=remove_top_level,
                )

                _slp.validate_transition(prev_state, _slp.STATE_APPLYING)
                gen_applying = prev_gen + 1
                applying_doc = _slp._build_state_payload(
                    state=_slp.STATE_APPLYING,
                    generation=gen_applying,
                    prev_generation=prev_gen,
                    owned_keys=sorted(effective_owned),
                    pending_add_keys=to_add,
                    pending_remove_keys=to_remove,
                    user_declined_keys=sorted(user_declined),
                    recently_used_since_apply=recently_used,
                    skill_overrides_existed_before=bool(existed_before),
                    notice_shown=notice_shown,
                    notice_pending=notice_pending,
                    last_apply_ts=doc["last_apply_ts"],
                    last_apply_at=doc.get("last_apply_at"),
                    last_backup_path=backup_path_str,
                    settings_path=str(sinfo["dest"]),
                    classification=classification,
                    inventory_digest=inv_digest,
                )
                _slp.validate_policy_payload(applying_doc)
                _slp._atomic_write_json(_slp.policy_path(snap), applying_doc)

                if before_settings_write is not None:
                    before_settings_write(applying_doc)

                allow_rm = {"skillOverrides"} if remove_top_level else None
                ok_write, err_write = _sls.atomic_write_settings_text(
                    settings_path,
                    patched_text,
                    bom=sinfo["bom"],
                    expected_identity=sinfo["identity"],
                    dest_mode=sinfo["mode"],
                    target_dict=target_dict,
                    guard_fn=_settings_guard_fn(facade),
                    allow_removing_keys=allow_rm,
                )
                if not ok_write:
                    recover_state = _slp.STATE_APPLIED if effective_owned else _slp.STATE_IDLE
                    _slp.validate_transition(_slp.STATE_APPLYING, recover_state)
                    rec_doc = _slp._build_state_payload(
                        state=recover_state,
                        generation=gen_applying + 1,
                        prev_generation=gen_applying,
                        owned_keys=sorted(effective_owned),
                        user_declined_keys=sorted(user_declined),
                        recently_used_since_apply=recently_used,
                        skill_overrides_existed_before=bool(existed_before) if effective_owned else None,
                        notice_shown=notice_shown,
                        notice_pending=notice_pending,
                        last_apply_ts=doc["last_apply_ts"],
                        last_apply_at=doc.get("last_apply_at"),
                        last_backup_path=backup_path_str,
                        settings_path=str(sinfo["dest"]),
                        classification=classification,
                        inventory_digest=inv_digest,
                        reason=f"write_refused:{err_write}",
                    )
                    _slp.validate_policy_payload(rec_doc)
                    _slp._atomic_write_json(_slp.policy_path(snap), rec_doc)
                    return {"state": recover_state, "changed": False,
                            "applied_in_settings": bool(effective_owned),
                            "owned_keys": sorted(effective_owned),
                            "reason": f"write_refused:{err_write}", "notice": None,
                            "generation": rec_doc["generation"]}

                if new_owned and not notice_shown:
                    emitted_notice = _slp._format_first_apply_notice(len(new_owned), facade)
                    if not automatic:
                        notice_shown = True
                        notice_pending = False
                    else:
                        notice_pending = True

                _slp.validate_transition(_slp.STATE_APPLYING, final_state)
                gen_final = gen_applying + 1
                final_doc = _slp._build_state_payload(
                    state=final_state,
                    generation=gen_final,
                    prev_generation=gen_applying,
                    owned_keys=new_owned,
                    user_declined_keys=sorted(user_declined),
                    recently_used_since_apply=[],
                    skill_overrides_existed_before=bool(existed_before) if new_owned else None,
                    notice_shown=notice_shown,
                    notice_pending=notice_pending,
                    last_apply_ts=now_ts,
                    last_apply_at=now_iso,
                    last_backup_path=backup_path_str,
                    settings_path=str(sinfo["dest"]),
                    classification=classification,
                    inventory_digest=inv_digest,
                )
                _slp.validate_policy_payload(final_doc)
                _slp._atomic_write_json(_slp.policy_path(snap), final_doc)
                return dict(
                    final_doc,
                    changed=True,
                    added_keys=to_add,
                    removed_keys=to_remove,
                    backup_path=backup_path_str,
                    notice=emitted_notice if not automatic else None,
                )

            next_state = _slp.STATE_APPLIED if new_owned else _slp.STATE_IDLE
            if automatic and prev_state == _slp.STATE_ABSENT and not new_owned and not user_declined:
                cleanup_empty_dir = not dir_existed
                result = {
                    "state": _slp.STATE_IDLE,
                    "changed": False,
                    "applied_in_settings": False,
                    "owned_keys": [],
                    "added_keys": [],
                    "removed_keys": [],
                    "backup_path": backup_path_str,
                    "notice": None,
                    "generation": prev_gen,
                }
            elif (prev_state in (_slp.STATE_APPLYING, _slp.STATE_REVERTING)
                    or prev_state != next_state
                    or new_owned != list(doc.get("owned_keys") or ())
                    or sorted(user_declined) != list(doc.get("user_declined_keys") or ())
                    or doc["last_apply_ts"] <= 0.0):
                if next_state not in _slp.ALLOWED_TRANSITIONS[prev_state]:
                    _slp.validate_transition(prev_state, _slp.STATE_APPLYING)
                    _slp.validate_transition(_slp.STATE_APPLYING, next_state)
                else:
                    _slp.validate_transition(prev_state, next_state)
                final_doc = _slp._build_state_payload(
                    state=next_state,
                    generation=prev_gen + 1,
                    prev_generation=prev_gen,
                    owned_keys=new_owned,
                    user_declined_keys=sorted(user_declined),
                    recently_used_since_apply=[],
                    skill_overrides_existed_before=bool(existed_before) if new_owned else None,
                    notice_shown=notice_shown,
                    notice_pending=notice_pending,
                    last_apply_ts=now_ts,
                    last_apply_at=now_iso,
                    last_backup_path=backup_path_str,
                    settings_path=str(sinfo["dest"]),
                    classification=classification,
                    inventory_digest=inv_digest,
                )
                _slp.validate_policy_payload(final_doc)
                _slp._atomic_write_json(_slp.policy_path(snap), final_doc)
                result = dict(final_doc, changed=False, added_keys=[], removed_keys=[],
                              backup_path=backup_path_str, notice=None)
            else:
                result = dict(doc, changed=False, added_keys=[], removed_keys=[],
                              backup_path=backup_path_str, notice=None)

        if cleanup_empty_dir:
            try:
                os.rmdir(str(pdir))
            except OSError:
                pass
        return result


def _undo_blocked_by_damage(facade, raw, status: str) -> Optional[str]:
    """Why an undo cannot be claimed: our record of which entries are ours is
    damaged AND settings.json still holds entries that could be ours. None when
    the record is readable or nothing is left to undo."""
    import skill_listing_settings as _sls  # noqa: PLC0415

    if status == "absent" or (status == "ok" and "schema_version" in (raw or {})):
        return None
    settings, sstatus = _slp._read_regular_json(Path(facade.SETTINGS_PATH), max_bytes=_sls.MAX_SETTINGS_BYTES)
    if sstatus == "absent":
        return None
    overrides = settings.get("skillOverrides") if sstatus == "ok" else None
    left = sum(v == "name-only" for v in overrides.values()) if isinstance(overrides, dict) else 0
    if sstatus == "ok" and not left:
        return None
    count = f"{left} name-only entries are" if sstatus == "ok" else "settings.json cannot be read, so entries may be"
    return (f"nothing undone: our record of the skill list (policy.json) is damaged. {count} still in "
            f"skillOverrides in {facade.SETTINGS_PATH}; delete the ones you did not set yourself")


def revert_policy(
    facade,
    *,
    target_state: str = _slp.STATE_REVERTED,
    reason: str = "user_revert",
    user_initiated: bool = True,
    now: Optional[datetime] = None,
    before_settings_write=None,
    snapshot_dir: Optional[Path] = None,
    backup_dir: Optional[Path] = None,
    create_if_absent: bool = True,
) -> Dict[str, Any]:
    """Remove ONLY TO-owned `"name-only"` entries from `~/.claude/settings.json`.

    Never touches user-owned or user-changed entries. Restores the exact prior
    formatting (removing empty `skillOverrides` iff TO created it). Idempotent.
    """
    import skill_listing_settings as _sls  # noqa: PLC0415

    if target_state not in (_slp.STATE_REVERTED, _slp.STATE_OPTED_OUT, _slp.STATE_QUARANTINED):
        raise _slp.PolicyInvariantError(f"invalid revert target_state: {target_state!r}")

    if not _slp._is_claude_only(facade):
        return {"state": "platform_gap", "changed": False, "removed_keys": [],
                "reason": "not_claude_code", "backup_path": None}

    snap = Path(snapshot_dir) if snapshot_dir is not None else Path(facade.SNAPSHOT_DIR)
    settings_path = Path(facade.SETTINGS_PATH)

    if not create_if_absent and not os.path.lexists(_slp.policy_path(snap)):
        return {"state": _slp.STATE_ABSENT, "changed": False, "owned_keys": [],
                "removed_keys": [], "reason": reason, "backup_path": None}

    with _settings_lock_ctx(facade, user_initiated=user_initiated) as acquired:
        if not acquired:
            return {"state": "lock_denied", "changed": False, "removed_keys": [],
                    "reason": "settings_lock_denied", "backup_path": None}
        with _slp._PolicyWriterLock(_slp.policy_dir(snap)):
            raw_existing, pstatus = _slp._read_regular_json(_slp.policy_path(snap))
            doc = _slp._normalize_existing_state(raw_existing, pstatus)
            prev_state = doc["state"]
            prev_gen = doc["generation"]

            blocked = _undo_blocked_by_damage(facade, raw_existing, pstatus)
            if blocked:
                return {"state": _slp.STATE_QUARANTINED, "changed": False, "owned_keys": [],
                        "removed_keys": [], "reason": blocked, "backup_path": None}

            candidates = set(doc.get("owned_keys") or ()) | set(doc.get("pending_add_keys") or ())
            backup_path_str = doc.get("last_backup_path")

            if not candidates:
                if not create_if_absent and prev_state == _slp.STATE_ABSENT:
                    return dict(doc, changed=False, removed_keys=[], backup_path=backup_path_str)
                if prev_state != target_state:
                    _slp.validate_transition(prev_state, target_state)
                    final_doc = _slp._build_state_payload(
                        state=target_state,
                        generation=prev_gen + 1,
                        prev_generation=prev_gen,
                        owned_keys=[],
                        user_declined_keys=list(doc.get("user_declined_keys") or ()),
                        skill_overrides_existed_before=None,
                        notice_shown=bool(doc["notice_shown"]),
                        notice_pending=False,
                        last_apply_ts=doc["last_apply_ts"],
                        last_apply_at=doc.get("last_apply_at"),
                        last_backup_path=backup_path_str,
                        settings_path=str(settings_path),
                        reason=reason,
                    )
                    _slp.validate_policy_payload(final_doc)
                    _slp._atomic_write_json(_slp.policy_path(snap), final_doc)
                    return dict(final_doc, changed=False, removed_keys=[], backup_path=backup_path_str)
                return dict(doc, changed=False, removed_keys=[], backup_path=backup_path_str)

            # A missing file holds no entries of ours: allow_missing lets the revert complete.
            sinfo = _sls.read_settings_checked(settings_path, allow_missing=True)
            if not sinfo["ok"]:
                return {"state": prev_state, "changed": False, "removed_keys": [],
                        "reason": f"settings_refused:{sinfo['error']}", "backup_path": backup_path_str}

            cur_data = sinfo["data"]
            cur_so = dict(cur_data.get("skillOverrides") or {})
            to_remove = sorted(k for k in candidates if cur_so.get(k) == "name-only")

            if not to_remove:
                if prev_state == _slp.STATE_APPLIED:
                    _slp.validate_transition(prev_state, _slp.STATE_REVERTING)
                    _slp.validate_transition(_slp.STATE_REVERTING, target_state)
                else:
                    _slp.validate_transition(prev_state, target_state)
                final_doc = _slp._build_state_payload(
                    state=target_state,
                    generation=prev_gen + 1,
                    prev_generation=prev_gen,
                    owned_keys=[],
                    user_declined_keys=list(doc.get("user_declined_keys") or ()),
                    skill_overrides_existed_before=None,
                    notice_shown=bool(doc["notice_shown"]),
                    notice_pending=False,
                    last_apply_ts=doc["last_apply_ts"],
                    last_apply_at=doc.get("last_apply_at"),
                    last_backup_path=backup_path_str,
                    settings_path=str(sinfo["dest"]),
                    reason=reason,
                )
                _slp.validate_policy_payload(final_doc)
                _slp._atomic_write_json(_slp.policy_path(snap), final_doc)
                return dict(final_doc, changed=False, removed_keys=[], backup_path=backup_path_str)

            effective_backup_dir = Path(backup_dir) if backup_dir is not None else _slp.backups_dir(snap)
            bpath = _sls.backup_settings_file(settings_path, effective_backup_dir)
            if bpath is None:
                return {"state": prev_state, "changed": False, "removed_keys": [],
                        "reason": "backup_failed_refusing_write", "backup_path": backup_path_str}
            backup_path_str = str(bpath)

            target_so = dict(cur_so)
            for k in to_remove:
                if target_so.get(k) == "name-only":
                    target_so.pop(k, None)

            existed_before = doc.get("skill_overrides_existed_before")
            remove_top_level = (not target_so) and (existed_before is False)
            target_dict = dict(cur_data)
            if remove_top_level:
                target_dict.pop("skillOverrides", None)
            else:
                target_dict["skillOverrides"] = target_so

            patched_text = _sls.patch_skill_overrides_text(
                sinfo["raw_text"],
                expected_dict=target_dict,
                add_overrides={},
                remove_keys=to_remove,
                remove_top_level=remove_top_level,
            )

            if prev_state != _slp.STATE_REVERTING:
                _slp.validate_transition(prev_state, _slp.STATE_REVERTING)
            gen_rev = prev_gen + 1
            reverting_doc = _slp._build_state_payload(
                state=_slp.STATE_REVERTING,
                generation=gen_rev,
                prev_generation=prev_gen,
                owned_keys=to_remove,
                user_declined_keys=list(doc.get("user_declined_keys") or ()),
                skill_overrides_existed_before=existed_before,
                notice_shown=bool(doc["notice_shown"]),
                notice_pending=False,
                last_apply_ts=doc["last_apply_ts"],
                last_apply_at=doc.get("last_apply_at"),
                last_backup_path=backup_path_str,
                settings_path=str(sinfo["dest"]),
                reason=reason,
                target_state=target_state,
            )
            _slp.validate_policy_payload(reverting_doc)
            _slp._atomic_write_json(_slp.policy_path(snap), reverting_doc)

            if before_settings_write is not None:
                before_settings_write(reverting_doc)

            allow_rm = {"skillOverrides"} if remove_top_level else None
            ok_write, err_write = _sls.atomic_write_settings_text(
                settings_path,
                patched_text,
                bom=sinfo["bom"],
                expected_identity=sinfo["identity"],
                dest_mode=sinfo["mode"],
                target_dict=target_dict,
                guard_fn=_settings_guard_fn(facade),
                allow_removing_keys=allow_rm,
            )
            if not ok_write:
                return {"state": _slp.STATE_REVERTING, "changed": False, "removed_keys": [],
                        "reason": f"write_refused:{err_write}", "backup_path": backup_path_str,
                        "generation": gen_rev}

            _slp.validate_transition(_slp.STATE_REVERTING, target_state)
            final_doc = _slp._build_state_payload(
                state=target_state,
                generation=gen_rev + 1,
                prev_generation=gen_rev,
                owned_keys=[],
                user_declined_keys=list(doc.get("user_declined_keys") or ()),
                skill_overrides_existed_before=None,
                notice_shown=bool(doc["notice_shown"]),
                notice_pending=False,
                last_apply_ts=doc["last_apply_ts"],
                last_apply_at=doc.get("last_apply_at"),
                last_backup_path=backup_path_str,
                settings_path=str(sinfo["dest"]),
                reason=reason,
            )
            _slp.validate_policy_payload(final_doc)
            _slp._atomic_write_json(_slp.policy_path(snap), final_doc)
            return dict(final_doc, changed=True, removed_keys=to_remove, backup_path=backup_path_str)


def maybe_daily_apply(
    facade,
    *,
    now: Optional[datetime] = None,
    cwd: Optional[Path] = None,
) -> Dict[str, Any]:
    """Off-hot-path entry point (SessionEnd / background queue). Runs at most daily."""
    if not _slp._is_claude_only(facade):
        return {"state": "platform_gap", "changed": False}
    if hasattr(facade, "_remote_lean_profile") and facade._remote_lean_profile():
        return {"state": "skipped_lean", "changed": False}
    return apply_policy(facade, automatic=True, now=now, cwd=cwd, force=False)


def status_policy(facade) -> Dict[str, Any]:
    """Strictly read-only status report (never writes settings.json)."""
    import skill_listing_settings as _sls  # noqa: PLC0415

    if not _slp._is_claude_only(facade):
        return {
            "state": "platform_gap",
            "applied_in_settings": False,
            "owned_keys": [],
            "user_owned_keys": [],
            "reason": "not Claude Code",
            "undo_command": _slp._undo_command(facade),
        }

    snap = Path(facade.SNAPSHOT_DIR)
    settings_path = Path(facade.SETTINGS_PATH)
    opted, oo_reason = _slp.is_opted_out(snap, config_path=getattr(facade, "CONFIG_PATH", None))
    raw, status = _slp._read_regular_json(_slp.policy_path(snap))
    doc = _slp._normalize_existing_state(raw, status)

    cur_so: Dict[str, Any] = {}
    sdata, sstatus = _slp._read_regular_json(settings_path, max_bytes=_sls.MAX_SETTINGS_BYTES)
    if sstatus == "ok" and isinstance(sdata, dict) and isinstance(sdata.get("skillOverrides"), dict):
        cur_so = dict(sdata["skillOverrides"])

    effective_owned, _ = _slp._reconcile_owned_against_settings(doc, cur_so)
    user_owned = sorted(k for k in cur_so if k not in effective_owned)

    observed_summary: Dict[str, Any] = {"status": "not_measured", "display_value": "not measured yet"}
    try:
        from _measure import skill_listing_savings  # noqa: PLC0415
        conn = facade._open_trends_db_readonly(timeout=1.0)
        try:
            observed_summary = skill_listing_savings.summarize(facade, conn, "1970-01-01T00:00:00")
        finally:
            conn.close()
    except Exception:
        pass

    state_out = _slp.STATE_OPTED_OUT if opted else doc["state"]
    return {
        "state": state_out,
        "reason": oo_reason if opted else doc.get("reason"),
        "applied_in_settings": bool(effective_owned) and not opted,
        "owned_keys": sorted(effective_owned),
        "owned_count": len(effective_owned),
        "user_owned_keys": user_owned,
        "generation": doc["generation"],
        "last_apply_at": doc.get("last_apply_at"),
        "last_backup_path": doc.get("last_backup_path"),
        "notice_shown": bool(doc["notice_shown"]),
        "settings_path": str(settings_path),
        "observed_savings": observed_summary,
        "undo_command": _slp._undo_command(facade),
    }


def _uninstall_backup_dir(facade) -> Path:
    claude_dir = getattr(facade, "CLAUDE_DIR", None)
    if claude_dir is not None:
        return Path(claude_dir) / "_backups" / "token-optimizer"
    return Path(facade.SETTINGS_PATH).parent / "_backups" / "token-optimizer"


def _cleanup_target_snapshot_dirs(facade, this_install_only: bool) -> List[Path]:
    only = bool(this_install_only) or (
        hasattr(facade, "_daemon_snapshot_sandboxed")
        and bool(facade._daemon_snapshot_sandboxed())
    )
    raw_dirs: List[Path] = []
    if not only and hasattr(facade, "_daemon_identity_snapshot_dirs"):
        try:
            raw_dirs.extend(Path(p) for p in facade._daemon_identity_snapshot_dirs(False))
        except Exception:
            pass
    raw_dirs.append(Path(facade.SNAPSHOT_DIR))
    seen = set()
    out: List[Path] = []
    for folder in raw_dirs:
        try:
            key = str(folder.resolve(strict=False))
        except (OSError, RuntimeError, ValueError):
            key = str(folder)
        if key not in seen:
            seen.add(key)
            out.append(folder)
    return out


def _remove_policy_dir_safe(pdir: Path) -> Tuple[bool, Optional[str]]:
    """Safely remove a TO-owned skill-listing-policy dir without following symlinks."""
    try:
        st = os.lstat(str(pdir))
    except FileNotFoundError:
        return True, None
    except OSError as exc:
        return False, str(exc)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        return False, "refusing non-directory or symlinked policy dir"
    if hasattr(os, "geteuid") and st.st_uid != os.geteuid():
        return False, "refusing policy dir owned by another user"
    try:
        for root, dirs, files in os.walk(str(pdir), topdown=False, followlinks=False):
            for fname in files:
                os.unlink(os.path.join(root, fname))
            for dname in dirs:
                dpath = os.path.join(root, dname)
                if os.path.islink(dpath):
                    os.unlink(dpath)
                else:
                    os.rmdir(dpath)
        os.rmdir(str(pdir))
        _slp._fsync_dir(pdir.parent)
        return True, None
    except OSError as exc:
        return False, str(exc)


def cleanup_preview_and_revert(
    facade,
    *,
    dry_run: bool = False,
    this_install_only: bool = False,
) -> Dict[str, Any]:
    """Uninstall hook called by `measure.py cleanup`: revert TO-owned entries FIRST
    (backing up settings.json outside the deleted dir), then remove `skill-listing-policy/`."""
    import skill_listing_settings as _sls  # noqa: PLC0415

    if not _slp._is_claude_only(facade):
        return {
            "state": "platform_gap",
            "changed": False,
            "owned_keys": [],
            "removed_keys": [],
            "policy_dirs": [],
            "removed_policy_dirs": [],
            "kept_policy_dirs": [],
            "backup_path": None,
            "errors": [],
        }

    snaps = _cleanup_target_snapshot_dirs(facade, bool(this_install_only))

    if dry_run:
        settings_path = Path(facade.SETTINGS_PATH)
        cur_so: Dict[str, Any] = {}
        sdata, sstatus = _slp._read_regular_json(settings_path, max_bytes=_sls.MAX_SETTINGS_BYTES)
        if sstatus == "ok" and isinstance(sdata, dict) and isinstance(sdata.get("skillOverrides"), dict):
            cur_so = dict(sdata["skillOverrides"])
        owned_all = set()
        policy_dirs: List[str] = []
        blocked_dirs: List[str] = []
        state = _slp.STATE_ABSENT
        for snap in snaps:
            pdir = _slp.policy_dir(snap)
            if os.path.lexists(pdir):
                policy_dirs.append(str(pdir))
            raw, pstatus = _slp._read_regular_json(_slp.policy_path(snap))
            doc = _slp._normalize_existing_state(raw, pstatus)
            if doc["state"] != _slp.STATE_ABSENT:
                state = doc["state"]
            eff, _ = _slp._reconcile_owned_against_settings(doc, cur_so)
            owned_all |= eff
            blocked = _undo_blocked_by_damage(facade, raw, pstatus)
            if blocked:
                blocked_dirs.append(blocked)
        return {
            "state": state,
            "changed": False,
            "owned_keys": sorted(owned_all),
            "removed_keys": [],
            "policy_dirs": policy_dirs,
            "removed_policy_dirs": [],
            "kept_policy_dirs": [],
            "backup_path": None,
            "errors": blocked_dirs,
        }

    uninstall_bdir = _uninstall_backup_dir(facade)
    removed_keys = set()
    removed_policy_dirs: List[str] = []
    kept_policy_dirs: List[str] = []
    backup_paths: List[str] = []
    errors: List[str] = []
    any_changed = False
    last_state = _slp.STATE_ABSENT

    for snap in snaps:
        pdir = _slp.policy_dir(snap)
        if not os.path.lexists(pdir):
            continue
        if os.path.islink(pdir) or not os.path.isdir(pdir):
            errors.append(f"refused non-directory policy path: {pdir}")
            kept_policy_dirs.append(str(pdir))
            continue

        raw, pstatus = _slp._read_regular_json(_slp.policy_path(snap))
        doc = _slp._normalize_existing_state(raw, pstatus)
        candidates = set(doc.get("owned_keys") or ()) | set(doc.get("pending_add_keys") or ())

        if candidates or _undo_blocked_by_damage(facade, raw, pstatus):
            rev = revert_policy(
                facade,
                snapshot_dir=snap,
                target_state=_slp.STATE_REVERTED,
                reason="uninstall",
                user_initiated=True,
                backup_dir=uninstall_bdir,
                create_if_absent=False,
            )
            if rev.get("backup_path"):
                backup_paths.append(str(rev["backup_path"]))
            if rev.get("changed"):
                any_changed = True
                removed_keys.update(rev.get("removed_keys") or ())
            revert_ok = (rev.get("state") == _slp.STATE_REVERTED and not (rev.get("owned_keys") or ()))
            if not revert_ok:
                errors.append(f"revert failed for {pdir}: {rev.get('reason') or rev.get('state')}")
                kept_policy_dirs.append(str(pdir))
                last_state = str(rev.get("state") or doc["state"])
                continue
            last_state = _slp.STATE_REVERTED

        ok_rm, rm_err = _remove_policy_dir_safe(pdir)
        if ok_rm:
            removed_policy_dirs.append(str(pdir))
            if last_state == _slp.STATE_ABSENT:
                last_state = _slp.STATE_REVERTED
        else:
            errors.append(f"could not remove {pdir}: {rm_err}")
            kept_policy_dirs.append(str(pdir))

    return {
        "state": last_state,
        "changed": any_changed,
        "owned_keys": [],
        "removed_keys": sorted(removed_keys),
        "policy_dirs": removed_policy_dirs + kept_policy_dirs,
        "removed_policy_dirs": removed_policy_dirs,
        "kept_policy_dirs": kept_policy_dirs,
        "backup_path": backup_paths[-1] if backup_paths else None,
        "errors": errors,
    }


def cli_main(facade=None, argv: Optional[Sequence[str]] = None) -> int:
    """CLI handler for `measure.py skill-listing status|apply|revert [--json]`."""
    if facade is not None and not hasattr(facade, "SNAPSHOT_DIR") and argv is None:
        argv = facade
        facade = None

    args = list(sys.argv[1:] if argv is None else argv)
    as_json = "--json" in args
    pos = [a for a in args if not a.startswith("-")]
    sub = pos[0] if pos else "status"
    if sub not in ("status", "apply", "revert"):
        print("usage: measure.py skill-listing status|apply|revert [--json]")
        return 2

    if facade is None:
        scripts_dir = str(Path(__file__).resolve().parent)
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import measure as facade  # noqa: PLC0415

    if sub == "status":
        res = status_policy(facade)
        if as_json:
            print(json.dumps(res, indent=2, sort_keys=True))
            return 0
        print(f"[Token Optimizer] skill-listing: {res['state']} ({res.get('owned_count', 0)} TO-owned in settings.json)")
        if res.get("reason"):
            print(f"  why: {res['reason']}")
        if res.get("user_owned_keys"):
            print(f"  user-owned overrides (untouched): {len(res['user_owned_keys'])}")
        obs = res.get("observed_savings") or {}
        print(f"  observed savings: {obs.get('display_value', 'not measured yet')}")
        if res.get("owned_keys"):
            print(f"  undo: {res['undo_command']}")
        return 0

    if sub == "apply":
        res = apply_policy(facade, automatic=False, force=True)
        if as_json:
            print(json.dumps(res, indent=2, sort_keys=True))
            return 0
        print("Heads-up: in our test Claude found the right skill about half as often with names only.")
        if res.get("notice"):
            print(res["notice"])
        else:
            why = f": {res['reason']}" if res.get("reason") else ""
            owned_n = len(res.get("owned_keys") or ())
            print(f"[Token Optimizer] skill-listing: {res['state']} ({owned_n} TO-owned){why}")
        return 0

    res = revert_policy(facade, target_state=_slp.STATE_REVERTED, reason="user_revert", user_initiated=True)
    if as_json:
        print(json.dumps(res, indent=2, sort_keys=True))
        return 0
    removed_n = len(res.get("removed_keys") or ())
    why = f": {res['reason']}" if res.get("reason") else ""
    print(f"[Token Optimizer] skill-listing: {res['state']} (removed {removed_n} TO-owned){why}")
    return 1 if res["state"] == _slp.STATE_QUARANTINED else 0
