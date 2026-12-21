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
from pathlib import Path
import sys
from typing import Any, Dict, Optional, Sequence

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
        )
        return dict(rev, state=_slp.STATE_OPTED_OUT, reason=str(oo_reason or "opted_out"))
    if not automatic and opted and oo_reason != "env_opt_out":
        _slp.opt_in(snap)

    with _settings_lock_ctx(facade, user_initiated=not automatic) as acquired:
        if not acquired:
            return {"state": "lock_denied", "changed": False, "applied_in_settings": False,
                    "owned_keys": [], "reason": "settings_lock_denied", "notice": None}
        with _slp._PolicyWriterLock(_slp.policy_dir(snap)):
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
                    expected_identity=sinfo["identity"] if sinfo["exists"] else None,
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
            if (prev_state in (_slp.STATE_APPLYING, _slp.STATE_REVERTING)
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
                return dict(final_doc, changed=False, added_keys=[], removed_keys=[],
                            backup_path=backup_path_str, notice=None)

            return dict(doc, changed=False, added_keys=[], removed_keys=[],
                        backup_path=backup_path_str, notice=None)


def revert_policy(
    facade,
    *,
    target_state: str = _slp.STATE_REVERTED,
    reason: str = "user_revert",
    user_initiated: bool = True,
    now: Optional[datetime] = None,
    before_settings_write=None,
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

    snap = Path(facade.SNAPSHOT_DIR)
    settings_path = Path(facade.SETTINGS_PATH)

    with _settings_lock_ctx(facade, user_initiated=user_initiated) as acquired:
        if not acquired:
            return {"state": "lock_denied", "changed": False, "removed_keys": [],
                    "reason": "settings_lock_denied", "backup_path": None}
        with _slp._PolicyWriterLock(_slp.policy_dir(snap)):
            raw_existing, pstatus = _slp._read_regular_json(_slp.policy_path(snap))
            doc = _slp._normalize_existing_state(raw_existing, pstatus)
            prev_state = doc["state"]
            prev_gen = doc["generation"]

            candidates = set(doc.get("owned_keys") or ()) | set(doc.get("pending_add_keys") or ())
            backup_path_str = doc.get("last_backup_path")

            if not candidates:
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

            sinfo = _sls.read_settings_checked(settings_path, allow_missing=False)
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

            bpath = _sls.backup_settings_file(settings_path, _slp.backups_dir(snap))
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


def cleanup_preview_and_revert(facade, *, dry_run: bool = False) -> Dict[str, Any]:
    """Uninstall hook called by `measure.py cleanup`: preview or revert TO-owned entries."""
    if not _slp._is_claude_only(facade):
        return {"state": "platform_gap", "changed": False, "owned_keys": [], "removed_keys": []}
    if dry_run:
        st = status_policy(facade)
        return {"state": st["state"], "changed": False, "owned_keys": list(st["owned_keys"]), "removed_keys": []}
    return revert_policy(facade, target_state=_slp.STATE_REVERTED, reason="uninstall", user_initiated=True)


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
    return 0
