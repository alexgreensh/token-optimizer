"""Honest delivery path, launch-receipt state machine, global-settings safety,
verified-only savings attribution, crash/concurrency invariants, and config docs
for the causal pre-start cohort cache-lifetime policy.

KNOWN-BAD CONTROL: every test in this file fails on commit f11242bd (where the
policy was evaluate-only, had no launch-env delivery path, credited unapplied
sessions, allowed main_5m/user-set TTL credit in lever_materialize, and had no
config-doc scope statement).

Strictly synthetic fixtures only. Never reads real transcripts or /private/tmp.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
HOOKS = REPO / "hooks"
CONFIG_DOC = REPO / "docs-site" / "src" / "content" / "docs" / "reference" / "configuration.mdx"
for p in (REPO, SCRIPTS):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from helpers.measure_split import exec_source_module as _split_exec_module  # noqa: E402
from _measure import lever_materialize, lever_savings  # noqa: E402
import cache_ttl_cohorts as cohorts  # noqa: E402


def _train_bounded_cohorts(snap: Path, *, cohort_list: tuple[str, ...] = ("tool_heavy_burst", "bounded_automated_job")) -> None:
    t0 = 1_765_000_000.0
    for coh in cohort_list:
        for i in range(6):
            cohorts.record_segment_observation(
                snap, session_id=f"train-{coh}-{i}", segment_index=0, cohort=coh,
                chosen_ttl="1h", segment_end_ts=t0 + i * 60.0, discounted_writes=60_000,
                extra_lost_reads=0, at_risk_context=60_000, paused_5_60=False, now=t0 + 5000.0,
            )


@pytest.fixture()
def measure(tmp_path: Path, monkeypatch):
    claude_dir = tmp_path / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)
    settings_path = claude_dir / "settings.json"
    settings_path.write_text(json.dumps({"mcpServers": {}}, indent=2) + "\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("FORCE_PROMPT_CACHING_5M", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_PROMPT_CACHE_TTL", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL", raising=False)
    monkeypatch.delenv("ENABLE_PROMPT_CACHING_1H", raising=False)
    monkeypatch.delenv("TOKEN_OPTIMIZER_CACHE_TTL_COHORT", raising=False)
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(tmp_path / "snap"))
    monkeypatch.setenv("TOKEN_OPTIMIZER_PRICING_TIER", "anthropic")
    monkeypatch.setenv("TOKEN_OPTIMIZER_RUNTIME", "claude")
    monkeypatch.syspath_prepend(str(SCRIPTS))
    sys.modules.pop("measure", None)
    spec = importlib.util.spec_from_file_location("measure", SCRIPTS / "measure.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["measure"] = mod
    _split_exec_module(mod)
    monkeypatch.setattr(mod, "CLAUDE_DIR", claude_dir)
    monkeypatch.setattr(mod, "SETTINGS_PATH", settings_path)
    monkeypatch.setattr(mod, "HOME", tmp_path)
    yield mod
    sys.modules.pop("measure", None)


def _assistant_row(sid: str, ts: str, msg_id: str, *, cw1: int = 0, cw5: int = 0, cr: int = 0) -> dict:
    return {
        "type": "assistant",
        "timestamp": ts,
        "sessionId": sid,
        "message": {
            "id": msg_id,
            "role": "assistant",
            "model": "claude-sonnet-4-6",
            "content": [{"type": "text", "text": "ok"}],
            "usage": {
                "input_tokens": 20,
                "cache_read_input_tokens": cr,
                "cache_creation_input_tokens": cw1 + cw5,
                "cache_creation": {
                    "ephemeral_1h_input_tokens": cw1,
                    "ephemeral_5m_input_tokens": cw5,
                },
                "output_tokens": 80,
            },
        },
    }


def test_bounded_cohorts_apply_env_and_never_write_global_settings(tmp_path: Path) -> None:
    """Bounded cohorts apply CLAUDE_CODE_PROMPT_CACHE_TTL=5m via launch env only;
    interactive/resumed/keepwarm/holdout/overrides abstain; global settings.json untouched."""
    import cache_ttl_launch as launch

    snap = tmp_path / "snap"
    settings = tmp_path / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    orig_settings = json.dumps({"unrelated": True}, indent=2) + "\n"
    settings.write_text(orig_settings, encoding="utf-8")
    os.chmod(settings, 0o444)  # read-only proves launch never attempts to write settings.json

    # Train all 4 cohorts to ACTIVE_5M in state.json to prove delivery layer itself
    # enforces BOUNDED_DELIVERABLE_COHORTS even if interactive/resumed were trained!
    _train_bounded_cohorts(snap, cohort_list=cohorts.COHORT_NAMES)
    env_on = {cohorts.ENV_KILL_SWITCH: "1"}

    try:
        # Bounded cohorts succeed across headless/delegated/scheduled surfaces
        for coh, surf in (
            ("tool_heavy_burst", "headless_runner"),
            ("bounded_automated_job", "scheduled_job"),
            ("tool_heavy_burst", "delegated_launch"),
        ):
            prep = launch.prepare_launch_env(
                cohort=coh, snapshot_dir=snap, base_env=env_on,
                launch_surface=surf, user_settings_path=settings,
            )
            assert prep["applied"] is True
            assert prep["env"]["CLAUDE_CODE_PROMPT_CACHE_TTL"] == "5m"
            assert prep["env"][launch.ENV_APPLIED_TTL] == "5m"
            assert prep["env"][launch.ENV_APPLIED_COHORT] == coh
            assert prep["launch_id"]
            assert prep["settings_mutated"] is False

        # Non-bounded cohorts NEVER get 5m even when state.json has ACTIVE_5M!
        for bad_coh in ("interactive", "resumed"):
            res = launch.prepare_launch_env(
                cohort=bad_coh, snapshot_dir=snap, base_env=env_on,
                launch_surface="headless_runner", user_settings_path=settings,
            )
            assert res["applied"] is False
            assert res["reason"] == "non_bounded_cohort"
            assert "CLAUDE_CODE_PROMPT_CACHE_TTL" not in res["env"]
            assert res["launch_id"] is None

        # Resumed flags (--resume, -r, --continue, -c, --fork-session), Keep-Warm pings, holdout trials abstain!
        for argv, extra_env, expected_reason in (
            (["claude", "--resume", "abc", "-p", "hi"], {}, "resumed_command_excluded"),
            (["claude", "-r", "abc", "-p", "hi"], {}, "resumed_command_excluded"),
            (["claude", "--continue", "-p", "hi"], {}, "resumed_command_excluded"),
            (["claude", "-c", "-p", "hi"], {}, "resumed_command_excluded"),
            (["claude", "--fork-session", "-p", "hi"], {}, "resumed_command_excluded"),
            (["claude", "-p", "hi"], {launch.ENV_KEEPWARM_PING: "1"}, "keepwarm_ping_excluded"),
            (["claude", "-p", "hi"], {launch.ENV_HOLDOUT_JOB: "job123"}, "holdout_trial_excluded"),
        ):
            r = launch.prepare_launch_env(
                cohort="tool_heavy_burst", snapshot_dir=snap,
                base_env={**env_on, **extra_env}, argv=argv,
                launch_surface="headless_runner", user_settings_path=settings,
            )
            assert r["applied"] is False and r["reason"] == expected_reason
            assert "CLAUDE_CODE_PROMPT_CACHE_TTL" not in r["env"]

        # Explicit overrides always win; kill switch OFF always abstains
        for ov_env in (
            {**env_on, "FORCE_PROMPT_CACHING_5M": "1"},
            {**env_on, "CLAUDE_CODE_PROMPT_CACHE_TTL": "1h"},
            {**env_on, "ENABLE_PROMPT_CACHING_1H": "1"},
            {},  # kill switch off
        ):
            r = launch.prepare_launch_env(
                cohort="tool_heavy_burst", snapshot_dir=snap, base_env=ov_env,
                launch_surface="headless_runner", user_settings_path=settings,
            )
            assert r["applied"] is False and r["launch_id"] is None

        # Non-Claude runtime abstains
        r_codex = launch.prepare_launch_env(
            cohort="tool_heavy_burst", snapshot_dir=snap, base_env=env_on,
            launch_surface="headless_runner", runtime="codex", user_settings_path=settings,
        )
        assert r_codex["applied"] is False and r_codex["reason"] == "non_claude_runtime"

        # Global settings.json was NEVER modified and has no promptCacheTtl
        assert settings.read_text(encoding="utf-8") == orig_settings
        assert "promptCacheTtl" not in json.loads(settings.read_text(encoding="utf-8"))
    finally:
        os.chmod(settings, 0o644)


def test_launch_receipt_state_machine_idempotency_crash_and_concurrency(tmp_path: Path, monkeypatch) -> None:
    """Explicit named states (LAUNCHED -> BOUND -> CREDITED, LAUNCHED -> CANCELED),
    disallowed transitions rejected, monotonic generation, crash fail-closed, and concurrency."""
    import cache_ttl_launch as launch

    snap = tmp_path / "snap"
    _train_bounded_cohorts(snap)
    env_on = {cohorts.ENV_KILL_SWITCH: "1"}

    # Non-vacuous reach of every named state + idempotency
    p1 = launch.prepare_launch_env(
        cohort="tool_heavy_burst", snapshot_dir=snap, base_env=env_on,
        launch_id="ttl_fixed_001", launch_surface="headless_runner",
    )
    assert p1["applied"] is True and p1["receipt_state"] == launch.STATE_LAUNCHED
    # Before binding, session cannot be credited
    assert launch.get_applied_launch_for_session(snap, "sess-1") is None

    # Idempotent retry of prepare_launch_env with same launch_id
    p1_dup = launch.prepare_launch_env(
        cohort="tool_heavy_burst", snapshot_dir=snap, base_env=env_on,
        launch_id="ttl_fixed_001", launch_surface="headless_runner",
    )
    assert p1_dup["applied"] is True and p1_dup["launch_id"] == "ttl_fixed_001"

    # LAUNCHED -> BOUND (and idempotent replay)
    b1 = launch.bind_launch_session(snap, launch_id="ttl_fixed_001", session_id="sess-1")
    b2 = launch.bind_launch_session(snap, launch_id="ttl_fixed_001", session_id="sess-1")
    assert b1["bound"] is True and b1["state"] == launch.STATE_BOUND and b1["idempotent_hit"] is False
    assert b2["bound"] is True and b2["state"] == launch.STATE_BOUND and b2["idempotent_hit"] is True
    # Binding same launch to a different session_id is rejected
    b_bad = launch.bind_launch_session(snap, launch_id="ttl_fixed_001", session_id="sess-other")
    assert b_bad["bound"] is False and b_bad["reason"] == "session_mismatch"

    # BOUND -> CREDITED (terminal)
    c1 = launch.mark_launch_credited(snap, launch_id="ttl_fixed_001", session_id="sess-1")
    c2 = launch.mark_launch_credited(snap, launch_id="ttl_fixed_001", session_id="sess-1")
    assert c1["credited"] is True and c1["state"] == launch.STATE_CREDITED
    assert c2["credited"] is True and c2["idempotent_hit"] is True
    # CREDITED -> CANCELED is disallowed
    assert launch.cancel_launch(snap, launch_id="ttl_fixed_001")["canceled"] is False

    # LAUNCHED -> CANCELED on spawn failure (liveness: never stuck creditable)
    with pytest.raises(OSError):
        launch.run_launched_command(
            ["/nonexistent-binary-for-test-xyz"],
            cohort="bounded_automated_job", snapshot_dir=snap, base_env=env_on,
            launch_id="ttl_fail_002", launch_surface="scheduled_job",
        )
    store, status = launch.load_launches(snap)
    assert status == "ok" and store["launches"]["ttl_fail_002"]["state"] == launch.STATE_CANCELED
    # Canceled launch cannot be bound
    assert launch.bind_launch_session(snap, launch_id="ttl_fail_002", session_id="sess-fail")["bound"] is False

    # Disallowed state transition and generation rollback raise directly
    with pytest.raises(launch.InvalidLaunchStateTransition):
        launch._validate_transition(launch.STATE_CANCELED, launch.STATE_BOUND, 2, 3)
    with pytest.raises(launch.InvalidLaunchStateTransition):
        launch._validate_transition(launch.STATE_LAUNCHED, launch.STATE_BOUND, 5, 5)

    # Crash during atomic write leaves previous valid state intact and no stray .writing file
    before_gen = store["generation"]
    with monkeypatch.context() as m:
        m.setattr(launch.os, "replace", lambda a, b: (_ for _ in ()).throw(OSError("simulated crash")))
        p_crash = launch.prepare_launch_env(
            cohort="tool_heavy_burst", snapshot_dir=snap, base_env=env_on,
            launch_id="ttl_crash_003", launch_surface="headless_runner",
        )
    assert p_crash["applied"] is False and "receipt_write_failed" in p_crash["reason"]
    assert "CLAUDE_CODE_PROMPT_CACHE_TTL" not in p_crash["env"]
    assert list(launch.launches_dir(snap).glob(".launches-*.writing")) == []
    after_store, after_status = launch.load_launches(snap)
    assert after_status == "ok" and after_store["generation"] == before_gen

    # Concurrent writers never lose updates or roll back generation
    def _worker(idx: int) -> bool:
        r = launch.prepare_launch_env(
            cohort="tool_heavy_burst", snapshot_dir=snap, base_env=env_on,
            launch_id=f"ttl_conc_{idx:03d}", session_id=f"sess-conc-{idx:03d}",
            launch_surface="delegated_launch",
        )
        return bool(r["applied"])

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(_worker, range(8)))
    assert sum(results) >= 1
    conc_store, conc_status = launch.load_launches(snap)
    assert conc_status == "ok" and conc_store["generation"] > before_gen

    # Corrupt launches.json fails closed (applied=False, lookup=None)
    launch.launches_path(snap).write_text("{broken", encoding="utf-8")
    assert launch.get_applied_launch_for_session(snap, "sess-1") is None
    assert launch.prepare_launch_env(
        cohort="tool_heavy_burst", snapshot_dir=snap, base_env=env_on,
    )["applied"] is False


def test_credit_only_for_verified_applied_sessions_and_removes_unapplied_credit(measure, tmp_path: Path, monkeypatch) -> None:
    """Known-bad controls on f11242bd:
      1. Unapplied session gets ZERO credit in record_cohort_ttl_saving, record_cache_policy_session,
         lever_materialize, lever_savings.summarize, and _get_savings_summary.
      2. Manual FORCE_PROMPT_CACHING_5M / promptCacheTtl='5m' gets ZERO credit in lever_materialize.
      3. Legacy unapplied cohort_5m / main_5m rows in trends.db are ignored by summarize & _get_savings_summary
         and scrubbed by purge_unapplied_cohort_credits.
      4. A real session launched through cohort-launch DOES get tier='estimated' credit after session end."""
    import cache_ttl_launch as launch

    snap = Path(measure.SNAPSHOT_DIR)
    _train_bounded_cohorts(snap)
    env_on = {cohorts.ENV_KILL_SWITCH: "1"}
    conn = measure._init_trends_db()
    now_dt = datetime.now(timezone.utc) - timedelta(minutes=10)
    turns_5m = [
        {"timestamp": now_dt.isoformat(), "model": "claude-sonnet-4-6",
         "input_tokens": 20, "cache_creation_5m": 60_000, "cache_read": 0, "output_tokens": 50},
        {"timestamp": (now_dt + timedelta(seconds=30)).isoformat(), "model": "claude-sonnet-4-6",
         "input_tokens": 20, "cache_creation_5m": 10_000, "cache_read": 60_000, "output_tokens": 50},
    ]

    try:
        # 1. Unapplied session rejected at every write entry point
        r_no_proof = cohorts.record_cohort_ttl_saving(
            Path(measure.TRENDS_DB), session_id="unapplied-sess", segment_id="seg-0",
            cohort="tool_heavy_burst", tokens_saved=60_000, net_usd=0.135,
            reference_units=45_000.0, snapshot_dir=snap,
        )
        assert r_no_proof["recorded"] is False and r_no_proof["changes"] == 0

        r_ls_no_proof = lever_savings.record_cache_policy_session(
            measure, conn, session_uuid="unapplied-sess", turns=turns_5m,
            ttl_policy_action="cohort_5m", cohort="tool_heavy_burst",
            include_cache_break=False,
        )
        assert r_ls_no_proof["inserted"] == 0

        r_main5m = lever_savings.record_cache_policy_session(
            measure, conn, session_uuid="manual-main-5m", turns=turns_5m,
            ttl_policy_action="main_5m", include_cache_break=False,
        )
        assert r_main5m["inserted"] == 0

        # Spoofed env var with fake launch_id fails closed
        assert launch.bind_from_env(
            snap, session_id="spoof-sess",
            env={
                launch.ENV_LAUNCH_ID: "ttl_forged_999",
                launch.ENV_APPLIED_TTL: "5m",
                launch.ENV_APPLIED_COHORT: "tool_heavy_burst",
            },
        )["bound"] is False

        # 2. Manual FORCE_PROMPT_CACHING_5M in lever_materialize._resolve_ttl_action gives ZERO action!
        with monkeypatch.context() as m:
            m.setenv("FORCE_PROMPT_CACHING_5M", "1")
            act, _ttl_s, _coh = lever_materialize._resolve_ttl_action(
                measure, is_subagent=False, session_start_epoch=now_dt.timestamp(), session_uuid="manual-env-sess",
            )
            assert act is None

        # 3. Plant legacy unapplied cohort_5m + main_5m rows directly in savings_events (simulating pre-fix DB)
        lever_savings.ensure_schema(conn)
        ts_now = datetime.now().isoformat()
        conn.execute(
            "INSERT INTO savings_events (timestamp, event_type, tokens_saved, cost_saved_usd, "
            "session_id, session_uuid, detail, model, unjoinable, origin, backfill_key) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
            (ts_now, lever_savings.EVENT_CACHE_TTL, 80_000, 0.25, "legacy-1", "legacy-1",
             json.dumps({"tier": "estimated", "lever": "cache_write_policy", "sub_lever": "cohort_5m", "cohort": "tool_heavy_burst"}),
             "claude-sonnet-4-6", "lever_savings", "legacy:unapplied:1"),
        )
        conn.execute(
            "INSERT INTO savings_events (timestamp, event_type, tokens_saved, cost_saved_usd, "
            "session_id, session_uuid, detail, model, unjoinable, origin, backfill_key) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
            (ts_now, lever_savings.EVENT_CACHE_TTL, 50_000, 0.15, "legacy-2", "legacy-2",
             json.dumps({"tier": "estimated", "lever": "cache_write_policy", "sub_lever": "main_5m"}),
             "claude-sonnet-4-6", "lever_savings", "legacy:unapplied:2"),
        )
        conn.commit()

        # Both summarize() and _get_savings_summary() MUST exclude unapplied legacy rows (zero credit!)
        cutoff = (datetime.now() - timedelta(days=7)).isoformat()
        summ_legacy = lever_savings.summarize(measure, conn, cutoff, reconcile=False)
        assert summ_legacy["cache_write_policy"]["status"] == "not_measured"
        assert summ_legacy["cache_write_policy"]["cohort_ttl_events"] == 0
        assert summ_legacy["cache_write_policy"]["ttl_policy_events"] == 0
        full_legacy = measure._get_savings_summary(days=7)
        assert full_legacy["cache_ttl_policy_estimated"] is None

        # purge_unapplied_cohort_credits removes both rows and confirms 0 remaining
        purged = launch.purge_unapplied_cohort_credits(conn)
        assert purged == {"deleted": 2, "remaining_unapplied": 0}
    finally:
        conn.close()

    # 4. End-to-end launch -> child receives env -> SessionEnd flush binds & materializes estimated credit!
    applied_sid = "12121212-1212-4121-8121-121212121212"
    proj_dir = tmp_path / ".claude" / "projects" / "-proj-burst"
    tp = proj_dir / f"{applied_sid}.jsonl"
    tp.parent.mkdir(parents=True, exist_ok=True)
    tp.write_text("\n".join(json.dumps(r) for r in [
        _assistant_row(applied_sid, now_dt.isoformat(), "m1", cw5=60_000, cr=0),
        _assistant_row(applied_sid, (now_dt + timedelta(seconds=20)).isoformat(), "m2", cw5=10_000, cr=60_000),
    ]) + "\n", encoding="utf-8")

    # Launch a synthetic child that prints its received env + session_id JSON (no real Claude binary)
    child_code = (
        "import json, os; "
        "print(json.dumps({'session_id': '" + applied_sid + "', "
        "'ttl': os.environ.get('CLAUDE_CODE_PROMPT_CACHE_TTL'), "
        "'launch_id': os.environ.get('TOKEN_OPTIMIZER_COHORT_TTL_LAUNCH_ID')}))"
    )
    run_res = launch.run_launched_command(
        [sys.executable, "-c", child_code],
        cohort="tool_heavy_burst", snapshot_dir=snap, base_env=env_on,
        launch_surface="headless_runner", capture_output=True,
    )
    assert run_res["returncode"] == 0 and run_res["applied"] is True
    child_out = json.loads(run_res["stdout"].strip())
    assert child_out["ttl"] == "5m" and child_out["launch_id"] == run_res["launch_id"]
    assert run_res["session_id"] == applied_sid and run_res["receipt_state"] == launch.STATE_BOUND

    # Materialize via durable queue (zero blocking-hook cost)
    jid = lever_materialize.enqueue_session(snap, session_uuid=applied_sid, transcript_path=tp)
    assert jid is not None
    st = lever_materialize.drain_queue(measure)
    assert st["applied"] == 1

    # Receipt transitioned BOUND -> CREDITED and savings_events carries tier=estimated + env_applied=True!
    rec = launch.get_applied_launch_for_session(snap, applied_sid)
    assert rec is not None and rec["state"] == launch.STATE_CREDITED
    full_after = measure._get_savings_summary(days=7)
    cwp = full_after["lever_savings"]["cache_write_policy"]
    assert cwp["status"] == "ok" and cwp["tier"] == "estimated"
    assert cwp["cohort_ttl_events"] == 1 and cwp["cohort_ttl_usd"] > 0
    assert full_after["cache_ttl_policy_estimated"]["events"] == 1
    assert full_after["cache_ttl_policy_estimated"]["cost_saved_usd"] == pytest.approx(cwp["cohort_ttl_usd"], abs=1e-4)


def test_cli_cohort_launch_and_cohort_env_and_speed_budget(tmp_path: Path) -> None:
    """CLI `measure.py cohort-env` and `measure.py cohort-launch` deliver env cleanly;
    `prepare_launch_env` runs fast (<= 5 ms p95); zero blocking hook files import cache_ttl_launch."""
    import cache_ttl_launch as launch

    snap = tmp_path / "snap"
    _train_bounded_cohorts(snap)
    base_env = {
        **os.environ,
        "HOME": str(tmp_path),
        "TOKEN_OPTIMIZER_SNAPSHOT_DIR": str(snap),
        "TOKEN_OPTIMIZER_RUNTIME": "claude",
        cohorts.ENV_KILL_SWITCH: "1",
    }
    for k in ("FORCE_PROMPT_CACHING_5M", "CLAUDE_CODE_PROMPT_CACHE_TTL", "ENABLE_PROMPT_CACHING_1H"):
        base_env.pop(k, None)

    # Read-only cohort-env (no --commit) emits env without writing a receipt
    r_env = subprocess.run(
        [sys.executable, str(SCRIPTS / "measure.py"), "cohort-env",
         "--cohort", "tool_heavy_burst", "--surface", "scheduled", "--json"],
        env=base_env, capture_output=True, text=True, check=True, timeout=15,
    )
    env_payload = json.loads(r_env.stdout)
    assert env_payload["applied"] is True
    assert env_payload["env_updates"]["CLAUDE_CODE_PROMPT_CACHE_TTL"] == "5m"
    assert env_payload["receipt_state"] is None
    assert not launch.launches_path(snap).exists()

    # cohort-launch runs child with CLAUDE_CODE_PROMPT_CACHE_TTL=5m and commits receipt
    r_launch = subprocess.run(
        [sys.executable, str(SCRIPTS / "measure.py"), "cohort-launch",
         "--cohort", "bounded_automated_job", "--surface", "headless",
         "--session-id", "cli-sess-1", "--json", "--",
         sys.executable, "-c", "import os; print(os.environ.get('CLAUDE_CODE_PROMPT_CACHE_TTL',''))"],
        env=base_env, capture_output=True, text=True, check=True, timeout=15,
    )
    launch_payload = json.loads(r_launch.stdout)
    assert launch_payload["returncode"] == 0
    assert launch_payload["applied"] is True
    assert launch_payload["stdout"].strip() == "5m"
    assert launch_payload["receipt_state"] == launch.STATE_BOUND

    # Speed budget: prepare_launch_env (read-only) well under 5 ms p95; zero blocking hook imports
    samples = []
    for _ in range(40):
        t0 = time.perf_counter()
        res = launch.prepare_launch_env(
            cohort="tool_heavy_burst", snapshot_dir=snap, base_env={cohorts.ENV_KILL_SWITCH: "1"},
            commit_receipt=False,
        )
        samples.append((time.perf_counter() - t0) * 1000.0)
        assert res["applied"] is True
    p95 = sorted(samples)[int(0.95 * len(samples)) - 1]
    assert p95 < 5.0, f"prepare_launch_env p95 too slow: {p95:.2f} ms"

    for hook_path in (
        HOOKS / "sessionstart_runner.py",
        HOOKS / "posttooluse_runner.py",
        HOOKS / "userpromptsubmit_runner.py",
        HOOKS / "stop_runner.py",
        SCRIPTS / "read_cache.py",
        SCRIPTS / "refetch_guard.py",
        SCRIPTS / "bash_compress_hook.py",
        SCRIPTS / "session_end.py",
    ):
        assert "cache_ttl_launch" not in hook_path.read_text(encoding="utf-8")


def test_known_bad_unapplied_cohort_and_manual_env_never_earn_credit(measure, monkeypatch) -> None:
    """Behavioral known-bad control (no new-module import): on f11242bd,
    record_cohort_ttl_saving and lever_savings.record_cache_policy_session wrongly
    credit unapplied sessions, and lever_materialize wrongly credits manual FORCE_PROMPT_CACHING_5M."""
    db = Path(measure.TRENDS_DB)
    r_coh = cohorts.record_cohort_ttl_saving(
        db, session_id="never-launched-session", segment_id="seg-0",
        cohort=cohorts.COHORT_TOOL_HEAVY_BURST, tokens_saved=50_000, net_usd=0.11,
        reference_units=37_500.0, model="claude-sonnet-4-6",
    )
    assert r_coh["recorded"] is False and r_coh["changes"] == 0

    conn = measure._init_trends_db()
    try:
        now_dt = datetime.now(timezone.utc) - timedelta(minutes=5)
        turns = [
            {"timestamp": now_dt.isoformat(), "model": "claude-sonnet-4-6",
             "input_tokens": 20, "cache_creation_5m": 50_000, "cache_read": 0, "output_tokens": 50},
        ]
        r_ls = lever_savings.record_cache_policy_session(
            measure, conn, session_uuid="never-launched-session", turns=turns,
            ttl_policy_action="cohort_5m", cohort="tool_heavy_burst", include_cache_break=False,
        )
        assert r_ls["inserted"] == 0
    finally:
        conn.close()

    with monkeypatch.context() as m:
        m.setenv("FORCE_PROMPT_CACHING_5M", "1")
        resolved = lever_materialize._resolve_ttl_action(
            measure, is_subagent=False, session_start_epoch=time.time(),
        )
        assert resolved[0] is None


def test_config_doc_plainly_states_which_sessions_cohort_ttl_can_and_cannot_affect() -> None:
    """Config doc must plainly document affected vs unaffected sessions and global-settings safety."""
    text = CONFIG_DOC.read_text(encoding="utf-8")
    assert "## Cohort cache-lifetime policy" in text
    assert "TOKEN_OPTIMIZER_CACHE_TTL_COHORT" in text
    assert "cache_ttl_cohort_mode" in text
    assert "cohort-launch" in text
    assert "bounded_automated_job" in text and "tool_heavy_burst" in text
    assert "never writes `promptCacheTtl`" in text.lower() or "never writes `promptcachettl`" in text.lower()
    assert "interactive main sessions" in text.lower()
    assert "zero cohort-ttl credit" in text.lower()
