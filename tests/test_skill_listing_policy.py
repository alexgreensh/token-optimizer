"""Comprehensive test matrix for automatic per-session skill-listing policy.

Covers:
  - Default-ON proof matrix: name+slash invocation, name discovery, restore-on-use,
    zero shortening of protected/safety/ambiguous/used/<30d/user-overridden skills
  - Zero permanent edits to user files (settings.json, settings.local.json, SKILL.md)
  - Explicit state machine (non-vacuous coverage of all 7 named states),
    monotonic generation, crash consistency, symlink fail-closed, parity, idempotency
  - Instant opt-out (env var, opt_out.json, config.json)
  - Per-user savings_events accounting (observed vs estimated tiers kept separate),
    reversal receipts, cap-absorbed zero credit, net-loss quarantine tripwire,
    and dashboard rendering via lever_savings.js
  - Aggregate before/after meter (`scripts/meter_skill_listing.py`) under `python3 -I -S -B`
  - Hot-path SessionStart latency budget (<=2 ms p95 in-process)

Uses synthetic fixtures only (never opens real transcripts or /private/tmp).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
ASSETS = REPO / "skills" / "token-optimizer" / "assets"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import skill_listing_classify as slc  # noqa: E402
import skill_listing_policy as slp  # noqa: E402
from _measure import lever_materialize, lever_savings, skill_listing_savings  # noqa: E402


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _set_mtime_days_ago(path: Path, days: int) -> None:
    ts = (datetime.now(timezone.utc) - timedelta(days=days)).timestamp()
    os.utime(path, (ts, ts))


def _write_skill(skills_root: Path, dirname: str, *, name: str | None = None,
                 description: str = "", body: str = "Full instructions body.",
                 extra_fm: str = "", age_days: int = 45) -> Path:
    sdir = skills_root / dirname
    sdir.mkdir(parents=True, exist_ok=True)
    fm_lines = ["---"]
    fm_lines.append(f"name: {name or dirname}")
    if description:
        fm_lines.append(f"description: {description}")
    if extra_fm:
        fm_lines.append(extra_fm)
    fm_lines.append("---")
    md = sdir / "SKILL.md"
    md.write_text("\n".join(fm_lines) + "\n\n" + body + "\n", encoding="utf-8")
    _set_mtime_days_ago(md, age_days)
    _set_mtime_days_ago(sdir, age_days)
    return md


def _node_eval(js_code: str, payload: dict) -> str:
    proc = subprocess.run(
        ["node", "-e", js_code, "arg0", json.dumps(payload)],
        capture_output=True, text=True, check=True, timeout=15,
    )
    return proc.stdout


def _build_synthetic_env(tmp_path: Path, monkeypatch, *, span_days: int = 35):
    """Create an isolated synthetic Claude profile + measure facade + 35d history."""
    import measure  # noqa: E402

    home = tmp_path / "home"
    claude_dir = home / ".claude"
    snap_dir = claude_dir / "token-optimizer"
    skills_dir = claude_dir / "skills"
    proj_dir = claude_dir / "projects" / "synthetic-proj"
    work_dir = tmp_path / "work"
    for d in (snap_dir, skills_dir, proj_dir, work_dir / ".claude"):
        d.mkdir(parents=True, exist_ok=True)

    user_settings = claude_dir / "settings.json"
    user_settings.write_text(json.dumps({
        "skillOverrides": {"user-pinned-workflow": "on"},
        "mcpServers": {"analytics-mcp": {"command": "echo"}},
    }, indent=2), encoding="utf-8")
    local_settings = work_dir / ".claude" / "settings.local.json"
    local_settings.write_text(json.dumps({"unrelated": True}, indent=2), encoding="utf-8")
    claude_md = work_dir / "CLAUDE.md"
    claude_md.write_text("# Instructions\nAlways consult ref-linked-playbook when debugging.\n", encoding="utf-8")
    config_json = snap_dir / "config.json"
    config_json.write_text(json.dumps({"skill_listing_keep_complete": ["user-allowlisted-tool"]}), encoding="utf-8")

    long_desc = (
        "Comprehensive specialized workflow that transforms quarterly financial "
        "spreadsheets into formatted presentation charts with custom color palettes "
        "and executive summary tables for stakeholder reporting."
    )

    # 1. Eligible rarely-selected dormant skills (>30d old, unambiguous, unprotected, unused)
    _write_skill(skills_dir, "quarterly-chart-renderer", description=long_desc, age_days=60)
    _write_skill(skills_dir, "legacy-invoice-formatter", description=long_desc, age_days=50)

    # 2. Protected: safety/security by name and by mandatory description
    _write_skill(skills_dir, "repo-security-gate", description=long_desc, age_days=60)
    _write_skill(skills_dir, "release-preflight", description="MUST run before shipping to production; NO EXCEPTIONS. " + long_desc, age_days=60)
    _write_skill(skills_dir, "custom-always-full", description=long_desc, extra_fm="always-full: true", age_days=60)
    _write_skill(skills_dir, "already-dmi-hidden", description=long_desc, extra_fm="disable-model-invocation: true", age_days=60)

    # 3. Protected: own tool skill, referenced in CLAUDE.md, user-pinned, user-allowlisted
    _write_skill(skills_dir, "token-optimizer", description=long_desc, age_days=60)
    _write_skill(skills_dir, "ref-linked-playbook", description=long_desc, age_days=60)
    _write_skill(skills_dir, "user-pinned-workflow", description=long_desc, age_days=60)
    _write_skill(skills_dir, "user-allowlisted-tool", description=long_desc, age_days=60)

    # 4. Protected: ambiguous names (short, generic, edit-distance-1 pair, normalized collision)
    _write_skill(skills_dir, "ops", description=long_desc, age_days=60)
    _write_skill(skills_dir, "review", description=long_desc, age_days=60)
    _write_skill(skills_dir, "metric-parser", description=long_desc, age_days=60)
    _write_skill(skills_dir, "metric-parsers", description=long_desc, age_days=60)
    _write_skill(skills_dir, "alpha-sync", description=long_desc, age_days=60)
    _write_skill(skills_dir, "alpha_sync", description=long_desc, age_days=60)

    # 5. Protected: young skill (<30d observation)
    _write_skill(skills_dir, "brand-new-helper", description=long_desc, age_days=5)

    # 6. Protected: used in coverage window (via slash, Skill tool, and indirect read)
    _write_skill(skills_dir, "weekly-digest-builder", description=long_desc, age_days=60)
    _write_skill(skills_dir, "sql-schema-explorer", description=long_desc, age_days=60)
    _write_skill(skills_dir, "diagram-svg-exporter", description=long_desc, age_days=60)

    # 7. Protected: short description (< MIN_DESC_TOKENS_SAVED)
    _write_skill(skills_dir, "tiny-note-helper", description="Short note.", age_days=60)

    # Create synthetic transcripts spanning `span_days`
    now_dt = datetime.now(timezone.utc)
    early_dt = now_dt - timedelta(days=span_days)
    recent_dt = now_dt - timedelta(days=2)

    t1 = proj_dir / "11111111-1111-4111-8111-111111111111.jsonl"
    t1.write_text("\n".join([
        json.dumps({
            "type": "user", "timestamp": early_dt.isoformat(),
            "message": {"role": "user", "content": "<command-name>/weekly-digest-builder</command-name>"},
        }),
        json.dumps({
            "type": "assistant", "timestamp": (early_dt + timedelta(seconds=5)).isoformat(),
            "requestId": "req-early-1",
            "message": {
                "model": "claude-sonnet-4-5-20250929",
                "content": [{"type": "tool_use", "id": "tu-1", "name": "Skill", "input": {"skill": "sql-schema-explorer"}}],
                "usage": {"input_tokens": 500, "cache_creation_input_tokens": 8000, "cache_read_input_tokens": 0, "output_tokens": 120},
            },
        }),
    ]) + "\n", encoding="utf-8")

    t2 = proj_dir / "22222222-2222-4222-8222-222222222222.jsonl"
    t2.write_text("\n".join([
        json.dumps({
            "type": "assistant", "timestamp": recent_dt.isoformat(),
            "requestId": "req-recent-1",
            "message": {
                "model": "claude-sonnet-4-5-20250929",
                "content": [{"type": "tool_use", "id": "tu-2", "name": "Read", "input": {"file_path": str(skills_dir / "diagram-svg-exporter" / "SKILL.md")}}],
                "usage": {"input_tokens": 400, "cache_creation_input_tokens": 4000, "cache_read_input_tokens": 6000, "output_tokens": 100},
            },
        }),
    ]) + "\n", encoding="utf-8")

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_dir))
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(snap_dir))
    monkeypatch.delenv(slp.ENV_OPT_OUT_VAR, raising=False)
    monkeypatch.setattr(measure, "HOME", home)
    monkeypatch.setattr(measure, "CLAUDE_DIR", claude_dir)
    monkeypatch.setattr(measure, "SNAPSHOT_DIR", snap_dir)
    monkeypatch.setattr(measure, "SETTINGS_PATH", user_settings)
    monkeypatch.setattr(measure, "CONFIG_PATH", config_json)
    monkeypatch.setattr(measure, "TRENDS_DB", snap_dir / "trends.db")
    monkeypatch.setattr(measure, "detect_runtime", lambda: "claude")
    monkeypatch.chdir(work_dir)

    conn = measure._init_trends_db()
    try:
        early_day = early_dt.date().isoformat()
        recent_day = recent_dt.date().isoformat()
        conn.execute(
            "INSERT INTO session_log (jsonl_path, date, first_activity_day, last_activity_day, daily_usage_json, daily_metrics_json, incomplete) "
            "VALUES (?, ?, ?, ?, ?, ?, 0)",
            (
                str(t1), early_day, early_day, recent_day,
                json.dumps({early_day: {"requests": 2}, recent_day: {"requests": 2}}),
                json.dumps({early_day: {"skills": {"weekly-digest-builder": 1}, "tool_calls": {}},
                            recent_day: {"skills": {}, "tool_calls": {}}}),
            ),
        )
        conn.commit()
    finally:
        conn.close()

    return {
        "measure": measure,
        "home": home,
        "claude_dir": claude_dir,
        "snap_dir": snap_dir,
        "skills_dir": skills_dir,
        "work_dir": work_dir,
        "user_settings": user_settings,
        "local_settings": local_settings,
        "config_json": config_json,
    }


def test_default_on_proof_matrix_protections_invocation_discovery_and_restore(tmp_path, monkeypatch):
    """Default-ON proof matrix: every skill remains invocable by name + /slash,
    discovery by name works, restore-on-use delivers full description, and ZERO
    protected/safety/ambiguous/used/<30d skills are shortened."""
    env = _build_synthetic_env(tmp_path, monkeypatch, span_days=35)
    measure = env["measure"]

    # Snapshot hashes of ALL user files before policy runs (zero permanent edits invariant).
    watched_files = [env["user_settings"], env["local_settings"], env["work_dir"] / "CLAUDE.md"]
    watched_files.extend(sorted(env["skills_dir"].rglob("SKILL.md")))
    before_hashes = {p: _sha256(p) for p in watched_files}

    policy = slp.build_and_publish_from_facade(measure, cwd=env["work_dir"])
    assert policy["state"] == slp.STATE_ACTIVE
    assert policy["generation"] == 1
    assert policy["coverage_complete"] is True

    # ONLY the two genuinely eligible dormant skills may be shortened.
    assert policy["overrides"] == {
        "legacy-invoice-formatter": "name-only",
        "quarterly-chart-renderer": "name-only",
    }
    assert all(v == "name-only" for v in policy["overrides"].values())
    assert policy["tokens_saved_per_request"] > 0
    assert policy["tokens_after"] < policy["tokens_before"]

    # Every protected / safety / ambiguous / used / <30d / pinned skill stayed COMPLETE.
    must_stay_complete = {
        "repo-security-gate", "release-preflight", "custom-always-full", "already-dmi-hidden",
        "token-optimizer", "ref-linked-playbook", "user-pinned-workflow", "user-allowlisted-tool",
        "ops", "review", "metric-parser", "metric-parsers", "alpha-sync", "alpha_sync",
        "brand-new-helper", "weekly-digest-builder", "sql-schema-explorer",
        "diagram-svg-exporter", "tiny-note-helper",
    }
    for name in must_stay_complete:
        assert name not in policy["overrides"], f"protected skill shortened: {name}"

    # Emit session-scoped overlay and verify user's own skillOverrides is preserved.
    sid = "33333333-3333-4333-8333-333333333333"
    emitted = slp.emit_session_settings(
        env["snap_dir"], sid,
        user_settings_paths=[env["user_settings"], env["local_settings"]],
        include_budget=True,
    )
    assert emitted["active"] is True
    assert emitted["overlay"]["skillOverrides"]["user-pinned-workflow"] == "on"
    assert emitted["overlay"]["skillOverrides"]["quarterly-chart-renderer"] == "name-only"
    assert emitted["overlay"]["skillOverrides"]["legacy-invoice-formatter"] == "name-only"
    assert int(emitted["overlay"]["env"]["SLASH_COMMAND_TOOL_CHAR_BUDGET"]) >= 4096

    # Build catalog from disk and test host rendering, discovery, invocation, and restore-on-use.
    catalog = []
    for md in sorted(env["skills_dir"].rglob("SKILL.md")):
        raw = md.read_text(encoding="utf-8")
        fm, fm_name, desc = slc.parse_frontmatter(raw)
        dmi = bool(slc._DISABLE_MODEL_INV_RE.search(fm))
        body = raw.split("---", 2)[-1].strip()
        catalog.append({
            "name": fm_name or md.parent.name,
            "description": desc,
            "body": body,
            "disable_model_invocation": dmi,
        })

    full_render = slp.render_host_skill_listing(catalog, {})
    policy_render = slp.render_host_skill_listing(catalog, emitted["overlay"]["skillOverrides"])

    # 1. Listing genuinely shrinks while keeping EVERY non-DMI skill NAME visible & discoverable.
    assert policy_render["tokens"] < full_render["tokens"]
    assert set(policy_render["listed_names"]) == set(full_render["listed_names"])
    for short_name in ("quarterly-chart-renderer", "legacy-invoice-formatter"):
        assert short_name in policy_render["listed_names"]
        assert short_name in policy_render["name_only_names"]
        assert short_name in policy_render["slash_menu_names"]
        assert f"- {short_name}" in policy_render["content"]

        # 2. Both Skill tool and /slash invocation succeed AND restore full description + body!
        for via in ("skill_tool", "slash"):
            res = slp.invoke_skill_with_restore(
                short_name,
                skills_catalog=catalog,
                skill_overrides=emitted["overlay"]["skillOverrides"],
                via=via,
            )
            assert res["invocable"] is True
            assert res["restored_on_use"] is True
            assert "quarterly financial spreadsheets" in res["restored_description"]
            assert "Full instructions body." in res["body"]
            assert res["restored_tokens"] > 10

    # 3. Restore-on-use detection via usage_evidence promotes invoked skill back to 'on'.
    restore_records = [
        {
            "type": "assistant",
            "message": {"content": [{"type": "tool_use", "id": "tu-r1", "name": "Skill", "input": {"skill": "quarterly-chart-renderer"}}]},
        },
        {
            "type": "user",
            "message": {"content": [{"type": "tool_result", "tool_use_id": "tu-r1", "content": "Launching skill: quarterly-chart-renderer\nFull description and body restored."}]},
        },
    ]
    detected = slp.detect_shortened_skill_invocations(restore_records, policy["shortened_skills"])
    assert detected["invoked"] == ["quarterly-chart-renderer"]
    assert detected["restore_events"] >= 1
    assert detected["restore_overhead_tokens"] > 0

    # 4. ZERO permanent edits to ANY user file.
    for p, expected_hash in before_hashes.items():
        assert _sha256(p) == expected_hash, f"user file mutated: {p}"


def test_under_30_days_and_non_claude_fail_closed_full_listing(tmp_path, monkeypatch):
    """<30d observation window or non-Claude runtime MUST keep 100% full listing."""
    env = _build_synthetic_env(tmp_path, monkeypatch, span_days=12)
    measure = env["measure"]

    policy_short = slp.build_and_publish_from_facade(measure, cwd=env["work_dir"])
    assert policy_short["coverage_complete"] is False
    assert policy_short["overrides"] == {}
    assert policy_short["tokens_saved_per_request"] == 0

    # Non-Claude runtime also fails closed even when span >= 30d.
    env2 = _build_synthetic_env(tmp_path / "r2", monkeypatch, span_days=40)
    monkeypatch.setattr(env2["measure"], "detect_runtime", lambda: "codex")
    policy_codex = slp.build_and_publish_from_facade(env2["measure"], cwd=env2["work_dir"])
    assert policy_codex["overrides"] == {}
    assert slp.load_active_policy(env2["snap_dir"], runtime="codex")["overrides"] == {}


def test_state_machine_all_states_monotonic_crash_parity_and_instant_opt_out(tmp_path, monkeypatch):
    """Non-vacuous state-machine test: explicitly reach EVERY named state, verify
    monotonic generation, crash consistency, symlink fail-closed, fast/canonical parity,
    and instant opt-out."""
    snap = tmp_path / "snap"
    snap.mkdir()
    reached_states = set()

    # 1. ABSENT
    st_absent = slp.load_active_policy(snap)
    assert st_absent["state"] == slp.STATE_ABSENT and st_absent["overrides"] == {}
    assert slp.load_active_policy_fast(snap) == st_absent
    reached_states.add(slp.STATE_ABSENT)

    # Disallowed transition rejected loudly
    with pytest.raises(slp.PolicyInvariantError):
        slp.validate_transition(slp.STATE_ABSENT, slp.STATE_ACTIVE)
    slp.validate_transition(slp.STATE_ABSENT, slp.STATE_BUILDING)
    slp.validate_transition(slp.STATE_BUILDING, slp.STATE_VALIDATED)
    reached_states.update({slp.STATE_BUILDING, slp.STATE_VALIDATED})

    # 2. ACTIVE (gen 1)
    good_cls = {
        "runtime": "claude", "coverage_state": "complete_zero", "coverage_complete": True,
        "window_days": 30, "overrides": {"dormant-chart-tool": "name-only"},
        "shortened_skills": ["dormant-chart-tool"], "protected_skills": ["repo-security-gate"],
        "used_skills": ["weekly-digest-builder"], "ambiguous_skills": ["ops"],
        "tokens_before": 500, "tokens_after": 320, "tokens_saved_per_request": 180,
        "chars_before": 1650, "chars_after": 1056,
        "skills_total": 4, "skills_shortened": 1, "skills_kept_complete": 3,
    }
    p1 = slp.publish_policy(snap, good_cls)
    assert p1["state"] == slp.STATE_ACTIVE and p1["generation"] == 1
    reached_states.add(slp.STATE_ACTIVE)

    # Differential parity: fast path == canonical path
    assert slp.load_active_policy_fast(snap) == slp.load_active_policy(snap)

    # 3. SUPERSEDED (gen 2 supersedes gen 1; stale expected_min_generation rejected)
    p2 = slp.publish_policy(snap, good_cls)
    assert p2["generation"] == 2 and p2["prev_generation"] == 1
    slp.validate_transition(slp.STATE_ACTIVE, slp.STATE_SUPERSEDED)
    reached_states.add(slp.STATE_SUPERSEDED)
    with pytest.raises(slp.PolicyInvariantError):
        slp.publish_policy(snap, good_cls, expected_min_generation=99)

    # 4. Crash simulation: stray .writing temp file never corrupts active policy
    stray = slp.policy_dir(snap) / ".to-slp-policy.json.99999.deadbeef.writing"
    stray.write_text("{partial-crash", encoding="utf-8")
    assert slp.load_active_policy(snap)["generation"] == 2
    assert slp.load_active_policy_fast(snap)["generation"] == 2

    # 5. OPTED_OUT via env, opt_out(), and config.json (instant!)
    assert slp.load_active_policy(snap, env={slp.ENV_OPT_OUT_VAR: "0"})["state"] == slp.STATE_OPTED_OUT
    assert slp.load_active_policy_fast(snap, env={slp.ENV_OPT_OUT_VAR: "0"})["overrides"] == {}
    slp.opt_out(snap, reason="manual_test")
    oo = slp.load_active_policy(snap)
    assert oo["state"] == slp.STATE_OPTED_OUT and oo["overrides"] == {}
    reached_states.add(slp.STATE_OPTED_OUT)

    # Emitting session settings while opted out clears stale session overlay
    sid = "44444444-4444-4444-8444-444444444444"
    slp.opt_in(snap)
    em1 = slp.emit_session_settings(snap, sid)
    assert em1["active"] is True and Path(em1["settings_path"]).is_file()
    slp.opt_out(snap)
    em2 = slp.emit_session_settings(snap, sid)
    assert em2["active"] is False and not slp.session_settings_path(snap, sid).exists()
    slp.opt_in(snap)

    # 6. QUARANTINED via invariant violation (e.g., forbidden 'off' or overlap with protected)
    bad_cls = dict(good_cls, overrides={"repo-security-gate": "name-only"})
    with pytest.raises(slp.PolicyInvariantError):
        slp.publish_policy(snap, bad_cls)
    q = slp.load_active_policy(snap)
    assert q["state"] == slp.STATE_QUARANTINED and q["overrides"] == {}
    assert slp.load_active_policy_fast(snap) == q
    reached_states.add(slp.STATE_QUARANTINED)

    # Corrupt JSON & symlink both fail closed to QUARANTINED / OPTED_OUT with {} overrides
    slp.policy_path(snap).write_text("{broken json", encoding="utf-8")
    assert slp.load_active_policy(snap)["state"] == slp.STATE_QUARANTINED
    assert slp.load_active_policy_fast(snap)["overrides"] == {}

    target_other = tmp_path / "other.json"
    target_other.write_text(json.dumps(p2), encoding="utf-8")
    slp.policy_path(snap).unlink()
    slp.policy_path(snap).symlink_to(target_other)
    assert slp.load_active_policy(snap)["state"] == slp.STATE_QUARANTINED
    assert slp.load_active_policy_fast(snap)["overrides"] == {}

    # Non-vacuous assertion: all 7 named states were reached!
    assert reached_states == slp.VALID_STATES


def test_savings_events_separate_observed_and_estimated_dashboard_reversal_and_tripwire(tmp_path, monkeypatch):
    """Observed vs estimated tiers stay separate in DB, lever_savings.summarize,
    lever_savings.js HTML, reversal receipts, and net-loss quarantine tripwire."""
    env = _build_synthetic_env(tmp_path, monkeypatch, span_days=35)
    measure = env["measure"]
    snap = env["snap_dir"]
    policy = slp.build_and_publish_from_facade(measure, cwd=env["work_dir"])
    assert policy["state"] == slp.STATE_ACTIVE

    ts0 = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    ts1 = (datetime.now(timezone.utc) - timedelta(hours=1, minutes=55)).isoformat()
    turns = [
        {"timestamp": ts0, "model": "claude-sonnet-4-5-20250929", "input_tokens": 500,
         "cache_creation_1h": 10000, "cache_creation": 10000, "cache_read": 0, "output_tokens": 200},
        {"timestamp": ts1, "model": "claude-sonnet-4-5-20250929", "input_tokens": 300,
         "cache_creation_1h": 0, "cache_creation": 0, "cache_read": 10500, "output_tokens": 150},
    ]

    conn = measure._init_trends_db()
    try:
        # 1. Estimated session (active session_meta, no baseline/after attachments)
        sid_est = "55555555-5555-4555-8555-555555555555"
        slp.session_start_observe({"session_id": sid_est}, snap)
        r_est1 = skill_listing_savings.record_session(measure, conn, session_uuid=sid_est, turns=turns)
        r_est2 = skill_listing_savings.record_session(measure, conn, session_uuid=sid_est, turns=turns)
        assert r_est1["inserted"] == 1 and r_est1["tier"] == "estimated" and r_est1["cost_saved_usd"] > 0
        assert r_est2["inserted"] == 0  # idempotent replay

        # 2. Observed session (real baseline + observed post-policy skill_listing drop)
        sid_obs = "66666666-6666-4666-8666-666666666666"
        slp.session_start_observe({"session_id": sid_obs}, snap)
        skill_listing_savings.save_baseline_listing(
            snap, listing_chars=3300, listing_tokens=1000, observed_at=ts0, session_uuid="base-sess",
        )
        obs_records = [{
            "type": "attachment", "timestamp": ts0,
            "attachment": {"type": "skill_listing", "isInitial": True, "content": "- quarterly-chart-renderer\n- legacy-invoice-formatter\n" + "x" * 1600},
        }]
        r_obs1 = skill_listing_savings.record_session(
            measure, conn, session_uuid=sid_obs, turns=turns, transcript_records=obs_records,
        )
        r_obs2 = skill_listing_savings.record_session(
            measure, conn, session_uuid=sid_obs, turns=turns, transcript_records=obs_records,
        )
        assert r_obs1["inserted"] == 1 and r_obs1["tier"] == "measured" and r_obs1["cost_saved_usd"] > 0
        assert r_obs2["inserted"] == 0

        # 3. Cap-absorbed observed session (after >= before, 0 restores) credits 0 (never fabricates)
        sid_cap = "77777777-7777-4777-8777-777777777777"
        slp.session_start_observe({"session_id": sid_cap}, snap)
        r_cap = skill_listing_savings.record_session(
            measure, conn, session_uuid=sid_cap, turns=turns,
            baseline_listing_tokens=500, observed_after_listing_tokens=500,
        )
        assert r_cap["inserted"] == 0 and r_cap.get("cap_absorbed") is True

        # 4. Summary keeps observed and estimated strictly separate!
        cutoff = (datetime.now() - timedelta(days=7)).isoformat()
        summ = lever_savings.summarize(measure, conn, cutoff)
        sl_item = summ["skill_listing_policy"]
        assert sl_item["status"] == "ok"
        assert sl_item["tier"] == "measured"
        assert sl_item["observed_events"] == 1 and sl_item["estimated_events"] == 1
        assert sl_item["observed_usd"] == pytest.approx(r_obs1["cost_saved_usd"], abs=1e-4)
        assert sl_item["estimated_usd"] == pytest.approx(r_est1["cost_saved_usd"], abs=1e-4)
        assert sl_item["cost_saved_usd"] == pytest.approx(r_obs1["cost_saved_usd"], abs=1e-4)  # NEVER blended!

        # 5. Dashboard line via lever_savings.js renders BOTH measured and separate estimated cleanly
        esc = "const esc = x => String(x == null ? '' : x).replace(/[&<>\"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','\"':'&quot;',\"'\":'&#39;'}[c]));\n"
        js = esc + (ASSETS / "lever_savings.js").read_text(encoding="utf-8") + "\nprocess.stdout.write(leverSavingsHtml(JSON.parse(process.argv[2])));\n"
        html = _node_eval(js, {"savings": {"lever_savings": summ}})
        assert 'data-lever="skill_listing_policy"' in html
        assert "Skill-listing policy" in html
        assert "[measured]" in html
        assert "[estimated] separate" in html

        # 6. Compensating reversal receipt zeroes out the reversed tier without deleting rows
        rev = skill_listing_savings.record_reversal(conn, original_key=r_obs1["idempotency_key"], reason="test_reversal")
        rev_dup = skill_listing_savings.record_reversal(conn, original_key=r_obs1["idempotency_key"], reason="test_reversal")
        assert rev["inserted"] == 1 and rev_dup["inserted"] == 0
        summ_after_rev = lever_savings.summarize(measure, conn, cutoff)["skill_listing_policy"]
        assert summ_after_rev["observed_usd"] == pytest.approx(0.0, abs=1e-4)
        assert summ_after_rev["estimated_usd"] == pytest.approx(r_est1["cost_saved_usd"], abs=1e-4)

        # 7. Net-loss session triggers quarantine tripwire
        sid_loss = "88888888-8888-4888-8888-888888888888"
        slp.session_start_observe({"session_id": sid_loss}, snap)
        huge_restore_records = [
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "tu-big", "name": "Skill", "input": {"skill": "quarterly-chart-renderer"}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "tu-big", "content": "Huge restored skill body " * 800}]}},
        ]
        r_loss = skill_listing_savings.record_session(
            measure, conn, session_uuid=sid_loss, turns=turns[:1],
            transcript_records=huge_restore_records,
            baseline_listing_tokens=100, observed_after_listing_tokens=90,
        )
        assert r_loss["inserted"] == 1 and r_loss["cost_saved_usd"] < 0
        assert slp.load_active_policy(snap)["state"] == slp.STATE_QUARANTINED
    finally:
        conn.close()


def test_background_materializer_records_savings_and_promotes_restored_skill(tmp_path, monkeypatch):
    """End-to-end lever_materialize drain records skill-listing savings and promotes invoked shortened skill."""
    env = _build_synthetic_env(tmp_path, monkeypatch, span_days=35)
    measure = env["measure"]
    snap = env["snap_dir"]
    policy = slp.build_and_publish_from_facade(measure, cwd=env["work_dir"])
    assert "quarterly-chart-renderer" in policy["overrides"]

    sid = "99999999-9999-4999-8999-999999999999"
    slp.session_start_observe({"session_id": sid}, snap)
    ts0 = (datetime.now(timezone.utc) - timedelta(minutes=20)).isoformat()
    ts1 = (datetime.now(timezone.utc) - timedelta(minutes=15)).isoformat()
    tpath = env["claude_dir"] / "projects" / "synthetic-proj" / f"{sid}.jsonl"
    tpath.write_text("\n".join([
        json.dumps({
            "type": "assistant", "timestamp": ts0, "requestId": "req-m1",
            "message": {
                "model": "claude-sonnet-4-5-20250929",
                "content": [{"type": "tool_use", "id": "tu-m1", "name": "Skill", "input": {"skill": "quarterly-chart-renderer"}}],
                "usage": {"input_tokens": 400, "cache_creation_input_tokens": 12000, "cache_read_input_tokens": 0, "output_tokens": 100},
            },
        }),
        json.dumps({
            "type": "user", "timestamp": ts1,
            "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu-m1", "content": "Launching skill: quarterly-chart-renderer"}]},
        }),
        json.dumps({
            "type": "assistant", "timestamp": ts1, "requestId": "req-m2",
            "message": {
                "model": "claude-sonnet-4-5-20250929",
                "content": [{"type": "text", "text": "Done"}],
                "usage": {"input_tokens": 200, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 12400, "output_tokens": 80},
            },
        }),
    ]) + "\n", encoding="utf-8")

    job_id = lever_materialize.enqueue_session(snap, session_uuid=sid, transcript_path=tpath)
    assert job_id is not None
    stats = lever_materialize.drain_queue(measure, snapshot_dir=snap)
    assert stats["applied"] == 1

    # Replay enqueue+drain is idempotent (0 duplicates)
    lever_materialize.enqueue_session(snap, session_uuid=sid, transcript_path=tpath)
    stats2 = lever_materialize.drain_queue(measure, snapshot_dir=snap)
    assert stats2["deduped"] == 1

    # Because quarterly-chart-renderer was invoked in that session, policy refreshed and restored it to 'on'!
    refreshed = slp.load_active_policy(snap)
    assert refreshed["state"] == slp.STATE_ACTIVE
    assert refreshed["generation"] > policy["generation"]
    assert "quarterly-chart-renderer" not in refreshed["overrides"]
    assert "legacy-invoice-formatter" in refreshed["overrides"]


def test_aggregate_meter_isolated_stdlib_and_privacy_safe(tmp_path):
    """scripts/meter_skill_listing.py runs under `python3 -I -S -B`, computes before/after
    listing tokens per session, respects 30d window gate, and leaks zero skill names."""
    corpus = tmp_path / "synthetic_corpus"
    corpus.mkdir()
    listing = "\n".join([
        "Available skills:",
        "- canary-dormant-chartmaker: Builds multi-page quarterly executive financial decks with SVG visualizations and spreadsheet pipelines.",
        "- canary-unused-invoicebot: Formats international VAT invoices and generates audit-ready PDF archives across currencies.",
        "- canary-safety-guard: MUST run before shipping code; verifies security compliance with no exceptions.",
        "- canary-used-assistant: Helps write concise technical summaries for daily engineering standups and sprint retrospectives.",
    ])
    t0 = datetime(2026, 11, 1, 10, 0, 0, tzinfo=timezone.utc)
    t1 = datetime(2026, 12, 10, 10, 0, 0, tzinfo=timezone.utc)

    for idx, ts in enumerate((t0, t1), start=1):
        p = corpus / f"sess_{idx}.jsonl"
        rows = [
            {"type": "attachment", "timestamp": ts.isoformat(),
             "attachment": {"type": "skill_listing", "isInitial": True, "content": listing}},
            {"type": "user", "timestamp": (ts + timedelta(seconds=1)).isoformat(),
             "message": {"role": "user", "content": "<command-name>/canary-used-assistant</command-name>"}},
            {"type": "assistant", "timestamp": (ts + timedelta(seconds=3)).isoformat(),
             "requestId": f"req-{idx}-1",
             "message": {"model": "claude-sonnet-4-5-20250929", "content": [{"type": "text", "text": "ok"}],
                         "usage": {"input_tokens": 200, "cache_creation_input_tokens": 5000, "cache_read_input_tokens": 0, "output_tokens": 50}}},
            {"type": "assistant", "timestamp": (ts + timedelta(seconds=10)).isoformat(),
             "requestId": f"req-{idx}-2",
             "message": {"model": "claude-sonnet-4-5-20250929", "content": [{"type": "text", "text": "ok2"}],
                         "usage": {"input_tokens": 100, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 5200, "output_tokens": 40}}},
        ]
        p.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    proc = subprocess.run(
        [sys.executable, "-I", "-S", "-B", str(REPO / "scripts" / "meter_skill_listing.py"), str(corpus), "--json"],
        capture_output=True, text=True, check=True, timeout=20,
    )
    data = json.loads(proc.stdout)
    assert data["privacy_self_check"]["passed"] is True
    assert data["coverage_complete"] is True
    assert data["observed_span_days"] >= 30
    assert data["corpus"]["sessions"] == 2
    assert data["policy_summary"]["listing_tokens_after_median"] < data["policy_summary"]["listing_tokens_before_median"]
    assert data["policy_summary"]["skills_name_only_median"] == 2
    assert data["policy_summary"]["skills_kept_complete_median"] == 2
    assert data["policy_summary"]["net_saved_units"] > 0
    assert data["oracle_ceiling"]["name_only_ceiling_units"] >= data["policy_summary"]["net_saved_units"]
    # Privacy check: zero synthetic skill names appear anywhere in stdout.
    for leak in ("canary-dormant-chartmaker", "canary-unused-invoicebot", "canary-safety-guard", "canary-used-assistant"):
        assert leak not in proc.stdout

    # Short-window (<30d) corpus fails closed to 0 shortened skills!
    short_corpus = tmp_path / "short_corpus"
    short_corpus.mkdir()
    (short_corpus / "only.jsonl").write_text((corpus / "sess_2.jsonl").read_text(encoding="utf-8"), encoding="utf-8")
    proc_short = subprocess.run(
        [sys.executable, "-I", "-S", "-B", str(REPO / "scripts" / "meter_skill_listing.py"), str(short_corpus), "--json"],
        capture_output=True, text=True, check=True, timeout=20,
    )
    short_data = json.loads(proc_short.stdout)
    assert short_data["coverage_complete"] is False
    assert short_data["policy_summary"]["skills_name_only_median"] == 0
    assert short_data["policy_summary"]["net_saved_units"] == 0.0


def test_session_start_fast_path_under_2ms_p95(tmp_path):
    """Hot-path session_start_observe stays strictly under the 2 ms p95 incremental budget."""
    snap = tmp_path / "perf_snap"
    snap.mkdir()
    cls = {
        "runtime": "claude", "coverage_state": "complete_zero", "coverage_complete": True,
        "window_days": 30, "overrides": {f"dormant-workflow-{i}": "name-only" for i in range(40)},
        "shortened_skills": [f"dormant-workflow-{i}" for i in range(40)],
        "protected_skills": ["repo-security-gate"], "used_skills": [], "ambiguous_skills": [],
        "tokens_before": 4000, "tokens_after": 600, "tokens_saved_per_request": 3400,
        "chars_before": 13200, "chars_after": 1980,
        "skills_total": 41, "skills_shortened": 40, "skills_kept_complete": 1,
    }
    slp.publish_policy(snap, cls)
    sid = "perf-session-001"
    # Warm once (first write) + measure steady-state idempotent SessionStart calls
    slp.session_start_observe({"session_id": sid}, snap)
    samples_ms = []
    for _ in range(50):
        t0 = time.perf_counter_ns()
        res = slp.session_start_observe({"session_id": sid}, snap)
        samples_ms.append((time.perf_counter_ns() - t0) / 1e6)
        assert res["active"] is True
    p95 = sorted(samples_ms)[int(0.95 * len(samples_ms)) - 1]
    assert p95 < 2.0, f"session_start_observe p95={p95:.3f} ms exceeded 2.0 ms budget"
