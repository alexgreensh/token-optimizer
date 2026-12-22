"""Delivery, safety, reversibility, crash-consistency, and observed-only tests
for real `~/.claude/settings.json` `skillOverrides` delivery.

KNOWN-BAD CONTROL: Every test in this module MUST FAIL on the pre-fix commit
(where `skill_listing_policy.py` wrote a dead `--settings` overlay and credited
estimated savings) and PASS after the fix.

Uses synthetic fixtures only; never opens real transcripts or /private/tmp.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
ASSETS = REPO / "skills" / "token-optimizer" / "assets"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import skill_listing_policy as slp  # noqa: E402
from _measure import lever_materialize, lever_savings, poc_commands, skill_listing_savings  # noqa: E402

pytestmark = pytest.mark.usefixtures("aged_by_mtime")


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _set_mtime_days_ago(path: Path, days: int) -> None:
    ts = (datetime.now(timezone.utc) - timedelta(days=days)).timestamp()
    os.utime(path, (ts, ts))


def _write_skill(skills_root: Path, dirname: str, *, description: str, age_days: int = 60) -> None:
    sdir = skills_root / dirname
    sdir.mkdir(parents=True, exist_ok=True)
    md = sdir / "SKILL.md"
    md.write_text(
        f"---\nname: {dirname}\ndescription: {description}\n---\n\nSkill body for {dirname}.\n",
        encoding="utf-8",
    )
    _set_mtime_days_ago(md, age_days)
    _set_mtime_days_ago(sdir, age_days)


def _node_eval(js_code: str, payload: dict) -> str:
    proc = subprocess.run(
        ["node", "-e", js_code, "arg0", json.dumps(payload)],
        capture_output=True, text=True, check=True, timeout=15,
    )
    return proc.stdout


def _make_env(tmp_path: Path, monkeypatch, *, raw_settings: str, span_days: int = 35):
    import measure  # noqa: E402

    home = tmp_path / "home"
    claude_dir = home / ".claude"
    snap_dir = claude_dir / "token-optimizer"
    skills_dir = claude_dir / "skills"
    proj_dir = claude_dir / "projects" / "synth-proj"
    work_dir = tmp_path / "work"
    for d in (snap_dir, skills_dir, proj_dir, work_dir / ".claude"):
        d.mkdir(parents=True, exist_ok=True)

    user_settings = claude_dir / "settings.json"
    user_settings.write_bytes(raw_settings.encode("utf-8"))
    config_json = snap_dir / "config.json"
    config_json.write_text("{}\n", encoding="utf-8")

    long_desc = (
        "Specialized multi-step workflow that transforms quarterly financial "
        "workbooks into formatted executive charts and presentation summaries."
    )
    _write_skill(skills_dir, "quarterly-chart-renderer", description=long_desc, age_days=60)
    _write_skill(skills_dir, "legacy-invoice-formatter", description=long_desc, age_days=55)
    _write_skill(skills_dir, "weekly-digest-builder", description=long_desc, age_days=60)
    _write_skill(skills_dir, "user-pinned-workflow", description=long_desc, age_days=60)
    _write_skill(skills_dir, "repo-security-gate", description=long_desc, age_days=60)
    _write_skill(skills_dir, "brand-new-helper", description=long_desc, age_days=5)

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
            "requestId": "req-e1",
            "message": {
                "model": "claude-sonnet-4-5-20250929",
                "content": [{"type": "text", "text": "done"}],
                "usage": {"input_tokens": 400, "cache_creation_input_tokens": 8000, "cache_read_input_tokens": 0, "output_tokens": 80},
            },
        }),
    ]) + "\n", encoding="utf-8")

    t2 = proj_dir / "22222222-2222-4222-8222-222222222222.jsonl"
    t2.write_text(json.dumps({
        "type": "assistant", "timestamp": recent_dt.isoformat(),
        "requestId": "req-r1",
        "message": {
            "model": "claude-sonnet-4-5-20250929",
            "content": [{"type": "text", "text": "ok"}],
            "usage": {"input_tokens": 300, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 8000, "output_tokens": 60},
        },
    }) + "\n", encoding="utf-8")

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_dir))
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(snap_dir))
    monkeypatch.setenv(slp.ENV_OPT_OUT_VAR, "1")   # off by default since the skill-picking test
    monkeypatch.setattr(measure, "HOME", home)
    monkeypatch.setattr(measure, "CLAUDE_DIR", claude_dir)
    monkeypatch.setattr(measure, "SNAPSHOT_DIR", snap_dir)
    monkeypatch.setattr(measure, "SETTINGS_PATH", user_settings)
    monkeypatch.setattr(measure, "_SETTINGS_LOCK_PATH", claude_dir / ".settings.lock")
    monkeypatch.setattr(measure, "CONFIG_PATH", config_json)
    monkeypatch.setattr(measure, "TRENDS_DB", snap_dir / "trends.db")
    monkeypatch.setattr(measure, "detect_runtime", lambda: "claude")
    monkeypatch.setattr(measure, "is_cowork", lambda: False)
    monkeypatch.chdir(work_dir)

    conn = measure._init_trends_db()
    try:
        ed, rd = early_dt.date().isoformat(), recent_dt.date().isoformat()
        conn.execute(
            "INSERT INTO session_log (jsonl_path, date, first_activity_day, last_activity_day, daily_usage_json, daily_metrics_json, incomplete) "
            "VALUES (?, ?, ?, ?, ?, ?, 0)",
            (str(t1), ed, ed, rd,
             json.dumps({ed: {"requests": 2}, rd: {"requests": 2}}),
             json.dumps({ed: {"skills": {"weekly-digest-builder": 1}, "tool_calls": {}},
                         rd: {"skills": {}, "tool_calls": {}}})),
        )
        conn.commit()
    finally:
        conn.close()

    return {
        "measure": measure,
        "claude_dir": claude_dir,
        "snap_dir": snap_dir,
        "skills_dir": skills_dir,
        "work_dir": work_dir,
        "user_settings": user_settings,
    }


def test_dead_overlay_path_is_removed():
    """Dead `--settings` overlay APIs must be removed completely."""
    for dead in ("emit_session_settings", "build_session_settings_payload", "session_settings_path"):
        assert not hasattr(slp, dead), f"dead overlay symbol still present: {dead}"


def test_apply_writes_to_owned_name_only_preserves_user_entries_formatting_and_backs_up(tmp_path, monkeypatch):
    """Apply writes ONLY TO-owned `name-only` entries into ~/.claude/settings.json,
    preserves every other key + custom formatting, backs up first, and is idempotent on Day 2."""
    raw = (
        '{\n'
        '    "theme": "dark",\n'
        '    "compactArray": [1, 2, 3],\n'
        '    "skillOverrides": {\n'
        '        "user-pinned-workflow": "on",\n'
        '        "user-hidden": "off",\n'
        '        "user-slash-only": "user-invocable-only"\n'
        '    }\n'
        '}\n'
    )
    env = _make_env(tmp_path, monkeypatch, raw_settings=raw)
    measure = env["measure"]
    settings = env["user_settings"]

    res1 = slp.apply_policy(measure, automatic=False, cwd=env["work_dir"])
    assert res1["state"] == slp.STATE_APPLIED
    assert res1["changed"] is True
    assert res1["applied_in_settings"] is True
    assert res1["owned_keys"] == ["legacy-invoice-formatter", "quarterly-chart-renderer"]

    # Backup exists and equals exact original bytes!
    backup = Path(res1["backup_path"])
    assert backup.is_file()
    assert backup.read_bytes() == raw.encode("utf-8")

    # Formatting of untouched keys (4-space indent + inline array) preserved verbatim!
    after_text = settings.read_text(encoding="utf-8")
    assert '    "theme": "dark",' in after_text
    assert '    "compactArray": [1, 2, 3],' in after_text

    parsed = json.loads(after_text)
    so = parsed["skillOverrides"]
    assert so["user-pinned-workflow"] == "on"
    assert so["user-hidden"] == "off"
    assert so["user-slash-only"] == "user-invocable-only"
    assert so["legacy-invoice-formatter"] == "name-only"
    assert so["quarterly-chart-renderer"] == "name-only"
    assert "weekly-digest-builder" not in so
    assert "repo-security-gate" not in so
    assert "brand-new-helper" not in so

    # Day-2 re-apply is idempotent (no oscillation, zero redundant writes!)
    sha_after = _sha256(settings)
    res2 = slp.apply_policy(
        measure, automatic=True,
        now=datetime.now(timezone.utc) + timedelta(days=2),
        cwd=env["work_dir"],
    )
    assert res2["changed"] is False
    assert res2["owned_keys"] == ["legacy-invoice-formatter", "quarterly-chart-renderer"]
    assert _sha256(settings) == sha_after


@pytest.mark.parametrize("name,raw_settings", [
    ("no_skill_overrides_4space_no_eol", '{\n    "theme": "dark",\n    "arr": [1, 2, 3]\n}'),
    ("existing_user_override_crlf", '{\r\n    "theme": "dark",\r\n    "skillOverrides": {\r\n        "user-pinned-workflow": "on"\r\n    }\r\n}\r\n'),
    ("existing_empty_skill_overrides_tabs", '{\n\t"theme": "dark",\n\t"skillOverrides": {}\n}\n'),
    ("compact_single_line", '{"theme": "dark", "skillOverrides": {"user-pinned-workflow": "on"}}'),
])
def test_revert_restores_exact_prior_file_byte_for_byte(tmp_path, monkeypatch, name, raw_settings):
    """Apply followed by revert MUST restore the exact prior settings.json byte-for-byte."""
    env = _make_env(tmp_path / name, monkeypatch, raw_settings=raw_settings)
    measure = env["measure"]
    settings = env["user_settings"]
    before_bytes = settings.read_bytes()

    applied = slp.apply_policy(measure, automatic=False, cwd=env["work_dir"])
    assert applied["changed"] is True
    assert settings.read_bytes() != before_bytes

    reverted = slp.revert_policy(measure, reason="test_revert", user_initiated=True)
    assert reverted["state"] == slp.STATE_REVERTED
    assert reverted["changed"] is True
    assert settings.read_bytes() == before_bytes

    # Second revert is idempotent
    reverted2 = slp.revert_policy(measure, reason="test_revert", user_initiated=True)
    assert reverted2["changed"] is False
    assert settings.read_bytes() == before_bytes


def test_to_never_edits_or_removes_user_modified_or_user_added_entry(tmp_path, monkeypatch):
    """If the user modifies a TO-owned entry or adds their own, TO never overwrites or removes it."""
    raw = json.dumps({"theme": "dark", "skillOverrides": {"user-pinned-workflow": "on"}}, indent=2) + "\n"
    env = _make_env(tmp_path, monkeypatch, raw_settings=raw)
    measure = env["measure"]
    settings = env["user_settings"]

    res = slp.apply_policy(measure, automatic=False, cwd=env["work_dir"])
    assert set(res["owned_keys"]) == {"legacy-invoice-formatter", "quarterly-chart-renderer"}

    # User changes one TO-owned entry to "off" and adds their own entry
    cur = json.loads(settings.read_text(encoding="utf-8"))
    cur["skillOverrides"]["quarterly-chart-renderer"] = "off"
    cur["skillOverrides"]["custom-user-entry"] = "user-invocable-only"
    settings.write_text(json.dumps(cur, indent=2) + "\n", encoding="utf-8")

    # Automatic apply next day respects user's edit and never overwrites it!
    res_auto = slp.apply_policy(
        measure, automatic=True,
        now=datetime.now(timezone.utc) + timedelta(days=2),
        cwd=env["work_dir"],
    )
    assert "quarterly-chart-renderer" not in res_auto["owned_keys"]
    after_auto = json.loads(settings.read_text(encoding="utf-8"))["skillOverrides"]
    assert after_auto["quarterly-chart-renderer"] == "off"
    assert after_auto["custom-user-entry"] == "user-invocable-only"
    assert after_auto["user-pinned-workflow"] == "on"

    # Revert removes ONLY the remaining TO-owned entry (`legacy-invoice-formatter`).
    rev = slp.revert_policy(measure)
    assert rev["removed_keys"] == ["legacy-invoice-formatter"]
    after_rev = json.loads(settings.read_text(encoding="utf-8"))["skillOverrides"]
    assert "legacy-invoice-formatter" not in after_rev
    assert after_rev["quarterly-chart-renderer"] == "off"
    assert after_rev["custom-user-entry"] == "user-invocable-only"
    assert after_rev["user-pinned-workflow"] == "on"


def test_refuses_parse_error_non_dict_readonly_and_backup_failure(tmp_path, monkeypatch):
    """Fail-closed: refuse on parse error, non-dict skillOverrides, read-only file, or backup error."""
    import skill_listing_settings as sls  # noqa: E402

    # 1. Parse error
    env = _make_env(tmp_path / "c1", monkeypatch, raw_settings="{broken json!!!")
    orig = env["user_settings"].read_bytes()
    r1 = slp.apply_policy(env["measure"], automatic=False, cwd=env["work_dir"])
    assert r1["changed"] is False and "settings_refused" in r1["reason"]
    assert env["user_settings"].read_bytes() == orig

    # 2. Non-dict skillOverrides
    env2 = _make_env(tmp_path / "c2", monkeypatch, raw_settings='{"skillOverrides": ["not-a-dict"]}\n')
    orig2 = env2["user_settings"].read_bytes()
    r2 = slp.apply_policy(env2["measure"], automatic=False, cwd=env2["work_dir"])
    assert r2["changed"] is False and "settings_refused" in r2["reason"]
    assert env2["user_settings"].read_bytes() == orig2

    # 3. Read-only file (chmod 0444)
    env3 = _make_env(tmp_path / "c3", monkeypatch, raw_settings='{"theme": "dark"}\n')
    os.chmod(env3["user_settings"], 0o444)
    try:
        r3 = slp.apply_policy(env3["measure"], automatic=False, cwd=env3["work_dir"])
        assert r3["changed"] is False and "settings_refused" in r3["reason"]
        assert json.loads(env3["user_settings"].read_text(encoding="utf-8")) == {"theme": "dark"}
    finally:
        os.chmod(env3["user_settings"], 0o644)

    # 4. Backup failure refuses write
    env4 = _make_env(tmp_path / "c4", monkeypatch, raw_settings='{"theme": "dark"}\n')
    orig4 = env4["user_settings"].read_bytes()
    monkeypatch.setattr(sls, "backup_settings_file", lambda *a, **k: None)
    r4 = slp.apply_policy(env4["measure"], automatic=False, cwd=env4["work_dir"])
    assert r4["changed"] is False and r4["reason"] == "backup_failed_refusing_write"
    assert env4["user_settings"].read_bytes() == orig4


def test_crash_mid_write_leaves_valid_file_and_recovers_without_orphans(tmp_path, monkeypatch):
    """Kill/crash at every step of apply and revert -> settings.json stays valid JSON,
    policy.json stays in a named state, and recovery leaves zero orphaned entries."""
    import skill_listing_settings as sls  # noqa: E402

    raw = '{\n  "theme": "dark",\n  "skillOverrides": {\n    "user-pinned-workflow": "on"\n  }\n}\n'
    env = _make_env(tmp_path, monkeypatch, raw_settings=raw)
    measure = env["measure"]
    settings = env["user_settings"]
    snap = env["snap_dir"]

    # Crash A: right AFTER policy.json wrote APPLYING, BEFORE settings.json replace.
    class _SimulatedCrash(RuntimeError):
        pass

    def _boom_before(_doc):
        raise _SimulatedCrash("crash before settings replace")

    with pytest.raises(_SimulatedCrash):
        slp.apply_policy(measure, automatic=False, cwd=env["work_dir"], before_settings_write=_boom_before)

    # settings.json is still valid original JSON; policy.json is in named state APPLYING!
    assert settings.read_bytes() == raw.encode("utf-8")
    p_after_a = json.loads(slp.policy_path(snap).read_text(encoding="utf-8"))
    assert p_after_a["state"] == slp.STATE_APPLYING

    # Crash B: os.replace fails mid-write -> temp cleaned up, settings.json valid!
    real_replace = os.replace
    def _fail_settings_replace(src, dst):
        if Path(dst).resolve() == settings.resolve():
            raise OSError("simulated disk full during replace")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", _fail_settings_replace)
    r_fail = slp.apply_policy(measure, automatic=False, cwd=env["work_dir"])
    assert r_fail["changed"] is False and "write_refused" in r_fail["reason"]
    assert settings.read_bytes() == raw.encode("utf-8")
    assert not list(settings.parent.glob(".settings-slp-*.writing"))
    monkeypatch.setattr(os, "replace", real_replace)

    # Crash C: crash AFTER settings.json replace succeeded, BEFORE policy.json commits APPLIED!
    real_atomic_policy = slp._atomic_write_json
    write_count = {"n": 0}
    def _crash_on_second_policy_write(dest, payload, **kw):
        write_count["n"] += 1
        if write_count["n"] == 2 and Path(dest) == slp.policy_path(snap):
            raise _SimulatedCrash("crash after settings replace, before APPLIED commit")
        return real_atomic_policy(dest, payload, **kw)

    monkeypatch.setattr(slp, "_atomic_write_json", _crash_on_second_policy_write)
    with pytest.raises(_SimulatedCrash):
        slp.apply_policy(measure, automatic=False, cwd=env["work_dir"])
    monkeypatch.setattr(slp, "_atomic_write_json", real_atomic_policy)

    # settings.json has the new TO entries and is valid JSON; policy.json is in APPLYING.
    mid_so = json.loads(settings.read_text(encoding="utf-8"))["skillOverrides"]
    assert mid_so["quarterly-chart-renderer"] == "name-only"
    assert json.loads(slp.policy_path(snap).read_text(encoding="utf-8"))["state"] == slp.STATE_APPLYING

    # Recovery via revert STILL knows TO owns those pending_add_keys and restores exact original bytes!
    rev = slp.revert_policy(measure, reason="recover_after_crash")
    assert rev["state"] == slp.STATE_REVERTED
    assert set(rev["removed_keys"]) == {"legacy-invoice-formatter", "quarterly-chart-renderer"}
    assert settings.read_bytes() == raw.encode("utf-8")


def _record_first_listing(snap):
    """The first automatic apply waits for a full listing from before any change."""
    assert skill_listing_savings.save_baseline_listing(
        snap, listing_chars=400, listing_tokens=120, observed_at="2026-12-01T00:00:00+00:00", session_uuid="before",
        entries={"legacy-invoice-formatter": 60, "quarterly-chart-renderer": 60})


def test_daily_cadence_and_used_skill_restored_on_next_apply(tmp_path, monkeypatch):
    """Automatic apply runs at most once per 24h; a skill used since last apply
    is restored to complete on the next apply."""
    raw = '{\n  "theme": "dark",\n  "skillOverrides": {\n    "user-pinned-workflow": "on"\n  }\n}\n'
    env = _make_env(tmp_path, monkeypatch, raw_settings=raw)
    measure = env["measure"]
    settings = env["user_settings"]
    snap = env["snap_dir"]

    t0 = datetime.now(timezone.utc)
    _record_first_listing(snap)
    r0 = slp.maybe_daily_apply(measure, now=t0, cwd=env["work_dir"])
    assert r0["state"] == slp.STATE_APPLIED and r0["changed"] is True
    assert set(r0["owned_keys"]) == {"legacy-invoice-formatter", "quarterly-chart-renderer"}

    # 6 hours later: rate-limited (< 24h)
    r_soon = slp.maybe_daily_apply(measure, now=t0 + timedelta(hours=6), cwd=env["work_dir"])
    assert r_soon["changed"] is False and r_soon["reason"] == "daily_rate_limited"

    # Skill used since last apply
    assert slp.record_recently_used_skills(snap, ["quarterly-chart-renderer"]) is True

    # 25 hours later: next daily apply restores quarterly-chart-renderer to complete!
    r_next = slp.maybe_daily_apply(measure, now=t0 + timedelta(hours=25), cwd=env["work_dir"])
    assert r_next["state"] == slp.STATE_APPLIED and r_next["changed"] is True
    assert r_next["removed_keys"] == ["quarterly-chart-renderer"]
    assert r_next["owned_keys"] == ["legacy-invoice-formatter"]
    so = json.loads(settings.read_text(encoding="utf-8"))["skillOverrides"]
    assert "quarterly-chart-renderer" not in so
    assert so["legacy-invoice-formatter"] == "name-only"


def test_cli_commands_and_one_time_plain_notice_cli_and_sessionstart(tmp_path, monkeypatch, capsys):
    """`measure.py skill-listing status|apply|revert` works via poc_commands, emits
    a one-time plain notice on first apply (CLI or next SessionStart), never twice."""
    raw = '{\n  "theme": "dark",\n  "skillOverrides": {\n    "user-pinned-workflow": "on"\n  }\n}\n'
    env = _make_env(tmp_path / "cli", monkeypatch, raw_settings=raw)
    measure = env["measure"]

    assert poc_commands.has_command("skill-listing")
    assert "skill-listing" in measure._CLAUDE_TARGET_CMDS

    # status before apply
    assert poc_commands.run(measure, ["skill-listing", "status", "--json"]) == 0
    st0 = json.loads(capsys.readouterr().out)
    assert st0["applied_in_settings"] is False
    assert st0["observed_savings"]["display_value"] == "not measured yet"

    # first apply emits one-time plain notice with what changed + undo command
    assert poc_commands.run(measure, ["skill-listing", "apply"]) == 0
    out1 = capsys.readouterr().out
    assert "shortened 2 unused skill descriptions to name-only" in out1
    assert "skill-listing revert" in out1
    assert slp.ENV_OPT_OUT_VAR in out1

    # second apply does NOT repeat the notice
    assert poc_commands.run(measure, ["skill-listing", "apply"]) == 0
    out2 = capsys.readouterr().out
    assert "shortened 2 unused skill" not in out2

    # revert via CLI restores exact prior file
    assert poc_commands.run(measure, ["skill-listing", "revert"]) == 0
    out_rev = capsys.readouterr().out
    assert "removed 2 TO-owned" in out_rev
    assert env["user_settings"].read_bytes() == raw.encode("utf-8")

    # Off-hot-path automatic first apply -> notice delivered ONCE on next SessionStart!
    env2 = _make_env(tmp_path / "auto", monkeypatch, raw_settings=raw)
    _record_first_listing(env2["snap_dir"])
    r_auto = slp.maybe_daily_apply(env2["measure"], cwd=env2["work_dir"])
    assert r_auto["changed"] is True and r_auto["notice"] is None  # not printed in background
    ss1 = slp.session_start_observe({"session_id": "s1"}, env2["snap_dir"], facade=env2["measure"])
    assert ss1["active"] is True and ss1["notice"] is not None and "skill-listing revert" in ss1["notice"]
    ss2 = slp.session_start_observe({"session_id": "s2"}, env2["snap_dir"], facade=env2["measure"])
    assert ss2["active"] is True and ss2["notice"] is None  # one-time only!


def test_uninstall_cleanup_and_env_opt_out_revert_to_owned_entries(tmp_path, monkeypatch):
    """Uninstall (`cleanup`) and `TOKEN_OPTIMIZER_SKILL_LISTING_POLICY=off` both
    revert TO-owned entries while leaving user-owned entries intact."""
    raw = '{\n  "theme": "dark",\n  "skillOverrides": {\n    "user-pinned-workflow": "on"\n  }\n}\n'
    env = _make_env(tmp_path, monkeypatch, raw_settings=raw)
    measure = env["measure"]
    settings = env["user_settings"]

    slp.apply_policy(measure, automatic=False, cwd=env["work_dir"])
    assert "quarterly-chart-renderer" in json.loads(settings.read_text(encoding="utf-8"))["skillOverrides"]

    # 1. Dry-run cleanup previews without modifying settings.json
    prev_bytes = settings.read_bytes()
    dry = slp.cleanup_preview_and_revert(measure, dry_run=True)
    assert set(dry["owned_keys"]) == {"legacy-invoice-formatter", "quarterly-chart-renderer"}
    assert settings.read_bytes() == prev_bytes

    # 2. Real cleanup reverts TO-owned entries, restores exact prior bytes!
    real = slp.cleanup_preview_and_revert(measure, dry_run=False)
    assert real["changed"] is True
    assert settings.read_bytes() == raw.encode("utf-8")

    # 3. Re-apply, then set TOKEN_OPTIMIZER_SKILL_LISTING_POLICY=off -> SessionStart reverts!
    slp.apply_policy(measure, automatic=False, cwd=env["work_dir"])
    assert "quarterly-chart-renderer" in json.loads(settings.read_text(encoding="utf-8"))["skillOverrides"]
    monkeypatch.setenv(slp.ENV_OPT_OUT_VAR, "off")
    ss = slp.session_start_observe({"session_id": "optout-s1"}, env["snap_dir"], facade=measure)
    assert ss["state"] == slp.STATE_OPTED_OUT
    assert settings.read_bytes() == raw.encode("utf-8")


def test_no_credit_without_observed_drop_and_legacy_estimated_zeroed(tmp_path, monkeypatch):
    """No estimated credits ever written; legacy estimated rows zeroed/ignored;
    dashboard shows 'not measured yet' until a later session observes a real drop."""
    raw = '{\n  "theme": "dark",\n  "skillOverrides": {\n    "user-pinned-workflow": "on"\n  }\n}\n'
    env = _make_env(tmp_path, monkeypatch, raw_settings=raw)
    measure = env["measure"]
    snap = env["snap_dir"]
    conn = measure._init_trends_db()
    try:
        lever_savings.ensure_schema(conn)
        ts0 = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        ts1 = (datetime.now(timezone.utc) - timedelta(minutes=50)).isoformat()
        turns = [
            {"timestamp": ts0, "model": "claude-sonnet-4-5-20250929", "input_tokens": 500,
             "cache_creation_1h": 10000, "cache_creation": 10000, "cache_read": 0, "output_tokens": 100},
            {"timestamp": ts1, "model": "claude-sonnet-4-5-20250929", "input_tokens": 200,
             "cache_creation_1h": 0, "cache_creation": 0, "cache_read": 10200, "output_tokens": 80},
        ]

        # Seed a legacy fake estimated row (as if produced by old dead overlay)
        conn.execute(
            "INSERT INTO savings_events (timestamp, event_type, tokens_saved, cost_saved_usd, "
            "session_id, session_uuid, detail, model, unjoinable, origin, backfill_key) "
            "VALUES (?, ?, 50000, 1.23, 'old-s', 'old-s', '{\"tier\":\"estimated\"}', 'claude-sonnet-4-5-20250929', 0, 'skill_listing_policy', 'legacy:est:1')",
            (ts0, skill_listing_savings.EVENT_ESTIMATED),
        )
        conn.commit()

        cutoff = (datetime.now() - timedelta(days=7)).isoformat()
        # Even BEFORE cleanup, summarize() ignores estimated rows -> "not measured yet"!
        summ0 = lever_savings.summarize(measure, conn, cutoff)
        assert summ0["skill_listing_policy"]["status"] == "not_measured"
        assert summ0["skill_listing_policy"]["display_value"] == "not measured yet"

        # Dashboard JS also renders "not measured yet" even if given an estimated entry!
        esc = "const esc = x => String(x == null ? '' : x).replace(/[&<>\"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','\"':'&quot;',\"'\":'&#39;'}[c]));\n"
        js = esc + (ASSETS / "lever_savings.js").read_text(encoding="utf-8") + "\nprocess.stdout.write(leverSavingsHtml(JSON.parse(process.argv[2])));\n"
        html0 = _node_eval(js, {"savings": {"lever_savings": summ0}})
        li0 = html0.split('data-lever="skill_listing_policy"')[1].split("</li>")[0]
        assert "not measured yet" in li0

        # zero_unapplied_estimated_credits deletes legacy estimated rows and verifies count == 0
        removed = skill_listing_savings.zero_unapplied_estimated_credits(conn)
        assert removed == 1
        assert conn.execute(
            "SELECT COUNT(*) FROM savings_events WHERE event_type = ?",
            (skill_listing_savings.EVENT_ESTIMATED,),
        ).fetchone()[0] == 0

        # Pre-apply session captures baseline listing, records 0 credit
        pre_records = [{"type": "attachment", "timestamp": ts0,
                        "attachment": {"type": "skill_listing", "isInitial": True, "content": "Available skills:\n- quarterly-chart-renderer: " + "desc " * 220 + "\n- legacy-invoice-formatter: " + "desc " * 220}}]
        r_pre = skill_listing_savings.record_session(
            measure, conn, session_uuid="pre-1", turns=turns, transcript_records=pre_records,
        )
        assert r_pre["inserted"] == 0
        base = skill_listing_savings.load_baseline_listing(snap)
        assert base is not None and base["listing_tokens"] > 300

        # Apply real overrides to settings.json
        slp.apply_policy(measure, automatic=False, cwd=env["work_dir"])
        slp.session_start_observe({"session_id": "post-no-att"}, snap, facade=measure)

        # Post-apply session WITHOUT skill_listing attachment -> 0 credit (no fabrication!)
        r_no_att = skill_listing_savings.record_session(measure, conn, session_uuid="post-no-att", turns=turns)
        assert r_no_att["inserted"] == 0

        # Post-apply session WITH observed smaller skill_listing attachment -> measured credit!
        slp.session_start_observe({"session_id": "post-obs"}, snap, facade=measure)
        post_records = [{"type": "attachment", "timestamp": ts0,
                         "attachment": {"type": "skill_listing", "isInitial": True, "content": "Available skills:\n- quarterly-chart-renderer\n- legacy-invoice-formatter\n"}}]
        r_obs = skill_listing_savings.record_session(
            measure, conn, session_uuid="post-obs", turns=turns, transcript_records=post_records,
        )
        assert r_obs["inserted"] == 1 and r_obs["tier"] == "measured" and r_obs["cost_saved_usd"] > 0

        summ1 = lever_savings.summarize(measure, conn, cutoff)
        assert summ1["skill_listing_policy"]["status"] == "ok"
        assert summ1["skill_listing_policy"]["tier"] == "measured"
        html1 = _node_eval(js, {"savings": {"lever_savings": summ1}})
        li1 = html1.split('data-lever="skill_listing_policy"')[1].split("</li>")[0]
        assert "[measured]" in li1 and "not measured yet" not in li1
    finally:
        conn.close()


def test_state_machine_non_vacuous_all_named_states_and_monotonic_generation(tmp_path, monkeypatch):
    """Non-vacuous state-machine coverage: explicitly reach every named state in
    `slp.VALID_STATES`, verify monotonic generation, and reject invalid transitions."""
    raw = '{\n  "theme": "dark",\n  "skillOverrides": {\n    "user-pinned-workflow": "on"\n  }\n}\n'
    env = _make_env(tmp_path, monkeypatch, raw_settings=raw)
    measure = env["measure"]
    snap = env["snap_dir"]
    reached = set()

    # ABSENT
    assert slp.load_active_policy(snap)["state"] == slp.STATE_ABSENT
    reached.add(slp.STATE_ABSENT)

    with pytest.raises(slp.PolicyInvariantError):
        slp.validate_transition(slp.STATE_ABSENT, slp.STATE_APPLIED)
    with pytest.raises(slp.PolicyInvariantError):
        slp.validate_transition(slp.STATE_APPLIED, slp.STATE_REVERTED)  # must pass through REVERTING

    # APPLYING -> APPLIED (capture APPLYING via callback!)
    def _see_applying(doc):
        assert doc["state"] == slp.STATE_APPLYING
        reached.add(slp.STATE_APPLYING)

    r_app = slp.apply_policy(measure, automatic=False, cwd=env["work_dir"], before_settings_write=_see_applying)
    assert r_app["state"] == slp.STATE_APPLIED
    gen1 = r_app["generation"]
    assert gen1 >= 2
    reached.add(slp.STATE_APPLIED)

    # REVERTING -> REVERTED (capture REVERTING via callback!)
    def _see_reverting(doc):
        assert doc["state"] == slp.STATE_REVERTING
        reached.add(slp.STATE_REVERTING)

    r_rev = slp.revert_policy(measure, before_settings_write=_see_reverting)
    assert r_rev["state"] == slp.STATE_REVERTED
    gen2 = r_rev["generation"]
    assert gen2 > gen1
    reached.add(slp.STATE_REVERTED)

    # OPTED_OUT
    r_oo = slp.revert_policy(measure, target_state=slp.STATE_OPTED_OUT, reason="optout")
    assert r_oo["state"] == slp.STATE_OPTED_OUT and r_oo["generation"] > gen2
    reached.add(slp.STATE_OPTED_OUT)

    # QUARANTINED
    r_q = slp.quarantine_policy(snap, reason="tripwire")
    assert r_q["state"] == slp.STATE_QUARANTINED and r_q["generation"] > r_oo["generation"]
    reached.add(slp.STATE_QUARANTINED)

    # IDLE (e.g. <30d window leaves 0 owned keys)
    env_short = _make_env(tmp_path / "short", monkeypatch, raw_settings=raw, span_days=10)
    r_idle = slp.apply_policy(env_short["measure"], automatic=False, cwd=env_short["work_dir"])
    assert r_idle["state"] == slp.STATE_IDLE
    reached.add(slp.STATE_IDLE)

    assert reached == slp.VALID_STATES


def test_uninstall_reverts_first_keeps_backup_outside_then_removes_policy_dir(tmp_path, monkeypatch):
    """KNOWN-BAD CONTROL (Fix 1): cleanup never creates skill-listing-policy/ when absent,
    fails closed (keeps policy_dir) if revert fails, and on success reverts settings.json FIRST
    with backup kept outside the deleted policy_dir, then removes policy_dir across identities."""
    raw = '{\n  "theme": "dark",\n  "skillOverrides": {\n    "user-pinned-workflow": "on"\n  }\n}\n'
    env = _make_env(tmp_path, monkeypatch, raw_settings=raw)
    measure = env["measure"]
    settings = env["user_settings"]
    snap = env["snap_dir"]
    pdir = slp.policy_dir(snap)

    # 1. Absent policy_dir: cleanup creates NOTHING (no directory, no policy.json).
    assert not pdir.exists()
    r_absent = slp.cleanup_preview_and_revert(measure, dry_run=False)
    assert r_absent["changed"] is False
    assert r_absent["removed_policy_dirs"] == []
    assert not pdir.exists()

    # 2. Apply policy + observe session so policy.json, sessions/, backups/ all exist.
    slp.apply_policy(measure, automatic=False, cwd=env["work_dir"])
    slp.session_start_observe({"session_id": "s-uninst"}, snap, facade=measure)
    assert pdir.is_dir() and slp.policy_path(snap).is_file()
    pre_revert_bytes = settings.read_bytes()

    # 3. Fail-closed: if settings.json is read-only, revert fails and policy_dir is KEPT!
    if os.name != "nt":
        os.chmod(settings, 0o444)
        try:
            r_fail = slp.cleanup_preview_and_revert(measure, dry_run=False)
            assert r_fail["changed"] is False
            assert r_fail["errors"]
            assert str(pdir) in r_fail["kept_policy_dirs"]
            assert pdir.is_dir() and slp.policy_path(snap).is_file()
        finally:
            os.chmod(settings, 0o644)

    # 4. Real cleanup reverts settings.json FIRST, keeps backup OUTSIDE policy_dir, then deletes policy_dir.
    r_ok = slp.cleanup_preview_and_revert(measure, dry_run=False)
    assert r_ok["changed"] is True
    assert not r_ok["errors"]
    assert set(r_ok["removed_keys"]) == {"legacy-invoice-formatter", "quarterly-chart-renderer"}
    assert settings.read_bytes() == raw.encode("utf-8")
    assert not pdir.exists()
    assert str(pdir) in r_ok["removed_policy_dirs"]

    bpath = Path(r_ok["backup_path"])
    assert bpath.is_file()
    assert bpath.read_bytes() == pre_revert_bytes
    assert pdir not in bpath.parents
    assert bpath.parent == env["claude_dir"] / "_backups" / "token-optimizer"

    # 5. Idempotent second run creates nothing.
    r_again = slp.cleanup_preview_and_revert(measure, dry_run=False)
    assert r_again["changed"] is False
    assert r_again["removed_policy_dirs"] == []
    assert not pdir.exists()

    # 6. Multi-identity sweep respects this_install_only.
    sibling = tmp_path / "sibling-data"
    sib_pdir = slp.policy_dir(sibling)
    sib_pdir.mkdir(parents=True)
    (sib_pdir / "policy.json").write_text('{"schema_version": 2, "state": "idle", "generation": 1}\n', encoding="utf-8")
    monkeypatch.setattr(measure, "_daemon_snapshot_sandboxed", lambda: False)
    monkeypatch.setattr(measure, "_daemon_identity_snapshot_dirs", lambda _only: [snap, sibling])

    r_only = slp.cleanup_preview_and_revert(measure, dry_run=False, this_install_only=True)
    assert r_only["removed_policy_dirs"] == []
    assert sib_pdir.is_dir()

    r_all = slp.cleanup_preview_and_revert(measure, dry_run=False, this_install_only=False)
    assert str(sib_pdir) in r_all["removed_policy_dirs"]
    assert not sib_pdir.exists()


def test_pilot_report_preserves_four_lever_contract_and_fifth_skill_listing_line():
    """KNOWN-BAD CONTROL (Fix 2): fallback pilot_report keeps the 6 core levers at lines[-6:],
    while explicit 9-lever reports keep all 9 within the 12-line Slack cap."""
    from _measure import pilot_report  # noqa: E402

    base = {
        "version": "5.13.88",
        "install_date": "2026-10-01",
        "transformation_state": "net_negative",
        "net_shortfall_usd": -8.50,
        "paired_unavailable": True,
        "paired": [
            {"feature": "bash_compress", "verdict": "inconclusive", "paused": None, "pairs": 2,
             "treatment": {"dropped": 0, "success": 2}, "control": {"dropped": 0, "success": 2},
             "net_tokens": -500, "net_usd": 0.02, "missing_tokens": 0, "missing_usd": 0,
             "median_token_change_pct": -5.0, "median_elapsed_change_pct": None,
             "unpaired": 0, "partial": 0, "crossovers": 0, "incomplete": 0},
        ],
        "saved_since_install_usd": 20.0,
        "saved_7d_usd": 5.0,
        "split": {"measured_usd": 15.0, "estimated_usd": 2.0, "routing_usd": 3.0},
        "split_7d": {"measured_usd": 4.0, "estimated_usd": 0.5, "routing_usd": 0.5},
        "routing": {"on": True, "since": "2026-10-15"},
        "setup_trims_applied": 2,
        "nudges": {"followed": 3, "total": 5},
    }
    lines4 = pilot_report.render(base)
    assert len(lines4) <= 12
    assert lines4[-6:] == [
        "Tool-result shrink: not measured yet",
        "Tools on demand: not measured yet",
        "Shorter MCP guides: not measured yet",
        "Unused-setup trims: not measured yet",
        "Cache-write & breaks: not measured yet",
        "Keep-warm: not measured yet",
    ]

    with_five = dict(base, levers=lever_savings.pilot_levers({
        "lever_savings": {
            "skill_listing_policy": {
                "key": "skill_listing_policy",
                "label": "Skill-listing policy",
                "pilot_label": "Skill-listing policy",
                "tier": "measured",
                "status": "ok",
                "events": 2,
                "tokens_saved": 4000,
                "cost_saved_usd": 0.42,
            },
        },
    }))
    lines5 = pilot_report.render(with_five)
    assert len(lines5) <= 12
    assert lines5[-9:] == [
        "Tool-result shrink: not measured yet",
        "Tools on demand: not measured yet",
        "Shorter MCP guides: not measured yet",
        "Unused-setup trims: not measured yet",
        "Cache-write & breaks: not measured yet",
        "Keep-warm: not measured yet",
        "Shared session listings: not measured yet",
        "Unused prompt guesses: not measured yet",
        "Skill-listing policy: $0.42 [measured]",
    ]
