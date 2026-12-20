"""Matched synthetic attempts, including losses invisible to per-call metrics."""
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "skills/token-optimizer/scripts"
sys.path.insert(0, str(SCRIPTS))
import holdout
from _measure import holdout_report, pilot_report


def _pair(index, dropped=False):
    common = dict(pair_id=str(index), expanded=0, required=1, status="success",
                  elapsed_ms=1000, tokens=10000, calls=10)
    return [dict(common, arm="control"),
            dict(common, arm="treatment", tokens=11700, calls=13,
                 elapsed_ms=1500, status="dropped" if dropped else "success")]


def test_augury_drops_cannot_hide_behind_cheaper_calls():
    attempts = [row for i in range(10) for row in _pair(i, dropped=i < 7)]
    result = holdout_report.compare_pairs(attempts)
    assert result["pairs"] == 10
    assert result["net_tokens"] == -17000
    assert result["median_token_change_pct"] == pytest.approx(17)
    assert result["median_elapsed_change_pct"] == pytest.approx(50)
    assert result["treatment"]["dropped"] == 7
    assert result["control"]["dropped"] == 0
    assert result["treatment"]["success"] == 3
    assert result["verdict"] == "harm"
    warning = holdout_report.format_pairs(result)
    for clue in ("7/10", "+17%", "slower", "-17,000"):
        assert clue in warning


def test_zero_call_failure_and_unpaired_attempts_survive():
    rows = _pair(1) + _pair(2)[:1]
    rows[1].update(status="abandoned", tokens=0, calls=0)
    result = holdout_report.compare_pairs(rows)
    assert result["pairs"] == 1
    assert result["unpaired"] == 1
    assert result["treatment"]["abandoned"] == 1
    assert result["verdict"] == "harm"


TOOL = "mcp__fixture__reading"
JOB = dict(project="private project", family="private family", feature="mcp", tool=TOOL,
           model="test-model", effort="high", context="same start")


@pytest.fixture
def local(tmp_path, monkeypatch):
    (tmp_path / ".claude").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / ".claude"))
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(tmp_path / "snap"))
    monkeypatch.setenv("TOKEN_OPTIMIZER_RUNTIME", "claude")
    monkeypatch.delenv(holdout.ENV, raising=False)
    monkeypatch.delenv(holdout.JOB_ENV, raising=False)
    monkeypatch.setattr(holdout, "_dispatch_arm", None)
    return tmp_path


def _payload(sid, event="PostToolUse", tool=TOOL):
    return dict(session_id=sid, hook_event_name=event, tool_name=tool,
                tool_input={"sensitive": "private args"}, tool_response="private body")


@pytest.mark.parametrize("module,event", [
    ("sessionstart_runner", "SessionStart"), ("userpromptsubmit_runner", "UserPromptSubmit"),
    ("codemap_hint", "SubagentStart"), ("refetch_guard", "PreToolUse"),
    ("read_cache", "PreToolUse"), ("posttooluse_runner", "PostToolUse"),
    ("measure", "PreCompact"), ("stop_runner", "Stop"), ("stop_runner", "SessionEnd"),
    ("codex_hook_bridge", "SubagentStart")])
def test_dispatch_control_exits_before_any_handler(local, module, event):
    # A sentinel catches even a silent handler mutating a cache or starting a ping.
    (local / (module + ".py")).write_text(
        "from pathlib import Path\nPath('ran').touch()\nprint('injected')\n")
    payload = _payload("anonymous-stable-id", event)
    proc = subprocess.run([sys.executable, str(SCRIPTS.parents[2] / "hooks/module_runner.py"),
                           str(local), module], cwd=local, text=True, input=json.dumps(payload),
                          env=dict(os.environ, TOKEN_OPTIMIZER_HOLDOUT="1"),
                          capture_output=True, timeout=10)
    assert (proc.returncode, proc.stdout, proc.stderr) == (0, "", "")
    assert not (local / "ran").exists()
    with closing(sqlite3.connect(local / "snap/trends.db")) as db:
        assert db.execute("SELECT arm FROM holdout_sessions").fetchall() == [("control",)]


def test_unknown_cache_counts_cannot_create_savings(local):
    row = _record("sid", "request", 100)
    del row["message"]["usage"]["cache_read_input_tokens"]
    path = _transcript(local / "usage.jsonl", row)
    totals, _, _ = holdout_report.read_usage([path], None)
    assert totals["tokens"] is None and totals["usd"] is None
    assert totals["calls"] == 1


def test_dispatch_treatment_passes_the_payload_once(local):
    (local / "refetch_guard.py").write_text(
        "import json, hook_io\nprint(json.dumps(hook_io.read_stdin_hook_input()))\n")
    payload = _payload("stable-value", "PreToolUse")
    proc = subprocess.run([sys.executable, str(SCRIPTS.parents[2] / "hooks/module_runner.py"),
                           str(local), "refetch_guard"], cwd=local, text=True, input=json.dumps(payload),
                          env=dict(os.environ, TOKEN_OPTIMIZER_HOLDOUT="0.000001"),
                          capture_output=True, timeout=10)
    assert proc.returncode == 0 and json.loads(proc.stdout) == payload
    assert not proc.stderr


def test_complete_control_stops_an_unidentified_hook(local, monkeypatch):
    monkeypatch.setenv(holdout.ENV, "1")
    assert holdout.bypass_hook({}) is True
    assert not (local / "snap").exists()


def _record(sid, key, tokens, side=False):
    return dict(type="assistant", requestId=key, sessionId=sid, isSidechain=side,
                timestamp="2026-11-02T01:00:00Z",
                message=dict(model="test-model", content="private response",
                             usage=dict(input_tokens=tokens, output_tokens=10,
                                        cache_read_input_tokens=50, cache_creation_input_tokens=40,
                                        cache_creation=dict(ephemeral_5m_input_tokens=30,
                                                            ephemeral_1h_input_tokens=10))))


def _transcript(path, *rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    return path


def test_request_dedupe_across_stream_retries_child_and_cache(local):
    path = _transcript(local / "root.jsonl", _record("sid", "a", 10), _record("sid", "a", 100),
                       _record("sid", "b", 200), _record("sid", "retry", 30))
    children = local / "root/subagents"
    children.mkdir(parents=True)
    _transcript(children / "agent-test.jsonl", _record("sid", "b", 200, True))
    prices = []

    class Facade:
        @staticmethod
        def _is_priced_model(model):
            return model == "test-model"

        @staticmethod
        def _get_model_cost(model, fresh, output, read, write, **kw):
            prices.append((fresh, output, read, write, kw))
            return 0.125

    totals, ids, sessions = holdout_report.read_usage([path, path], Facade)
    assert len(ids) == totals["calls"] == 3
    assert len(sessions) == 1 and totals["usd"] == 0.375
    assert totals["tokens"] == 630
    assert totals["child_tokens"] == 300
    assert totals["cache_read"] == 150 and totals["write_1h"] == 30 and totals["write_5m"] == 90
    assert len(prices) == 3
    assert prices[0] == (100, 10, 50, 40, dict(per_request=True, as_of="2026-11-02",
                                               cache_create_1h=10, cache_create_5m=30))


def _observe(monkeypatch, job, sid, event="PostToolUse"):
    with monkeypatch.context() as env:
        env.setenv(holdout.JOB_ENV, job)
        return holdout.bypass_hook(_payload(sid, event))


def test_balanced_jobs_resume_and_pause_only_the_losing_tool(local, monkeypatch):
    arms = {}
    for i in range(2):
        sid = "private-session-%s" % i
        name = "private job %s" % i
        job = holdout.start_job(name, **JOB)
        off = _observe(monkeypatch, job, sid, "PreToolUse")
        assert _observe(monkeypatch, job, sid) == off
        holdout.end_run(job, 40)
        assert holdout.start_job(name, **JOB) == job
        assert _observe(monkeypatch, job, sid) == off
        holdout.end_run(job, 60)
        path = _transcript(local / (sid + ".jsonl"), _record(sid, name, 9900 if off else 11600))
        arms[off] = job
        reason = holdout.finish_job(name, "success", [path], accepted=1, required=1)
    assert len(arms) == 2 and reason == "higher paired tokens"
    assert holdout.bypass_hook(_payload("future", "PreToolUse"))
    assert holdout.bypass_hook(_payload("future"))
    assert not holdout.bypass_hook(_payload("future", tool="mcp__fixture__other"))
    assert not holdout.bypass_hook(_payload("future", tool="Bash"))
    monkeypatch.setenv("TOKEN_OPTIMIZER_RUNTIME", "codex")
    assert not holdout.bypass_hook(_payload("future"))
    with pytest.raises(ValueError, match="paused"):
        holdout.start_job("next", **JOB)
    with closing(sqlite3.connect(holdout.trial_path())) as db:
        assert db.execute("SELECT COUNT(*) FROM requests").fetchone() == (2,)
        assert db.execute("SELECT COUNT(*) FROM sessions").fetchone() == (2,)
        assert db.execute("SELECT feature,reason FROM paused").fetchall() == [("mcp", reason)]
        assert "private" not in "\n".join(db.iterdump())
    report, = holdout_report.trials()
    assert report["net_tokens"] == -1700 and report["paused"] == reason
    assert report["control"]["elapsed_ms"] == report["treatment"]["elapsed_ms"] == 100
    assert report["treatment"]["requested"] == 1 and report["treatment"]["executed"] == 2
    assert "private" not in json.dumps(report)


def test_required_block_pauses_immediately_without_expansion_or_pair(local, monkeypatch):
    monkeypatch.setattr("secrets.choice", lambda seq: holdout.TREATMENT)
    job = holdout.start_job("one", **JOB)
    assert not _observe(monkeypatch, job, "sid", "PreToolUse")
    holdout.end_run(job, 15)
    assert holdout.finish_job("one", "blocked", denied=1, required=1, expanded=0)
    assert holdout.bypass_hook(_payload("future"))
    report, = holdout_report.trials()
    assert report["verdict"] == "harm"
    assert report["unmatched"]["treatment"]["blocked"] == 1
    assert report["net_tokens"] is None


def test_fixed_window_requires_quality_coverage_and_positive_lower_bound():
    rows = [r for i in range(30) for r in _pair(i)]
    for row in rows[1::2]:
        row.update(tokens=8000, elapsed_ms=900)
    compare = lambda: holdout_report.compare_pairs(rows, resamples=100)
    assert compare()["verdict"] == "savings"
    assert compare()["token_mean_savings_95"] == (2000, 2000)
    assert holdout_report.compare_pairs(rows[:-2], resamples=50)["verdict"] == "inconclusive"
    for flag in ("partial", "crossover"):
        rows[0][flag] = True
        assert compare()["verdict"] == "inconclusive"
        rows[0].pop(flag)
    rows[1].update(tokens=None)
    assert compare()["net_tokens"] is None and compare()["verdict"] == "inconclusive"
    rows[1].update(tokens=8000, elapsed_ms=5000)
    assert compare()["verdict"] == "inconclusive"
    rows[1].update(elapsed_ms=900, status="unknown")
    assert compare()["verdict"] == "inconclusive"
    rows[1].update(status="success", tokens=50000)
    assert compare()["net_tokens"] > 0 and compare()["verdict"] == "inconclusive"


def test_partial_trials_never_pause_on_spend_alone(local, monkeypatch):
    for i in range(2):
        name = "job%s" % i
        job = holdout.start_job(name, partial=True, **JOB)
        off = _observe(monkeypatch, job, name)
        holdout.end_run(job, 1)
        path = _transcript(local / (name + ".jsonl"), _record(name, name, 5 if off else 9000))
        assert not holdout.finish_job(name, "success", [path], accepted=1)
    assert not holdout.bypass_hook(_payload("future"))


def test_real_pilot_commands_run_once_score_pause_and_restore(local):
    # A fake host starts a real dispatcher with a visible test-only handler.
    (local / "posttooluse_runner.py").write_text("print('intervened')\n")
    runner = SCRIPTS.parents[2] / "hooks/module_runner.py"
    command = [sys.executable, str(SCRIPTS / "measure.py"), "pilot-report"]

    def pilot(*args, payload=None):
        proc = subprocess.run([*command, *args], cwd=local, input=json.dumps(payload),
                              text=True, capture_output=True, timeout=30)
        assert proc.returncode == 0, (proc.stdout, proc.stderr)
        return proc.stdout.strip()

    for sid in ("alpha", "beta"):
        result = pilot("--run", sid, "--family", "calibration", "--model", "sonnet", "--effort",
                       "high", "--context", "clean", "--feature", "mcp", "--tool", TOOL,
                       "--", sys.executable, str(runner), str(local), "posttooluse_runner",
                       payload=_payload(sid))
        assert result in ("", "intervened")
        record = _record(sid, sid, 11600 if result else 9900)
        record["message"]["model"] = "claude-sonnet-4-20250514"
        path = _transcript(local / (sid + ".jsonl"), record)
        pilot("--finish", sid, "--outcome", "success", "--transcript", str(path),
              "--accepted", "1", "--required", "1")
    trial, = json.loads(pilot("--pairs", "--json"))
    assert trial["net_tokens"] == -1700 and trial["net_usd"] < 0
    assert trial["verdict"] == "harm" and trial["paused"] == "higher paired tokens"
    assert "paused" in pilot("--pairs")

    def ordinary_hook():
        proc = subprocess.run([sys.executable, str(runner), str(local), "posttooluse_runner"],
                              cwd=local, input=json.dumps(_payload("ordinary")), text=True,
                              capture_output=True, timeout=10)
        assert proc.returncode == 0 and not proc.stderr
        return proc.stdout.strip()

    assert ordinary_hook() == ""
    assert "restored" in pilot("--restore", trial["cohort"])
    assert ordinary_hook() == "intervened"
    restored, = json.loads(pilot("--pairs", "--json"))
    assert restored["net_tokens"] == -1700 and restored["paused"] is None


def test_scoring_requires_the_right_complete_job_once(local, monkeypatch):
    job = holdout.start_job("job", **JOB)
    _observe(monkeypatch, job, "one")
    _observe(monkeypatch, job, "retry")
    holdout.end_run(job, 10)
    wrong = _transcript(local / "wrong.jsonl", _record("foreign", "a", 10))
    first = _transcript(local / "first.jsonl", _record("one", "a", 10))
    second = _transcript(local / "second.jsonl", _record("retry", "b", 10))
    with pytest.raises(ValueError, match="belong"):
        holdout.finish_job("job", "success", [wrong])
    with pytest.raises(ValueError, match="retries"):
        holdout.finish_job("job", "success", [first])
    holdout.finish_job("job", "success", [first, second], accepted=2)
    with pytest.raises(ValueError, match="already scored"):
        holdout.finish_job("job", "success", [first, second])
    for name in ("other", "third"):
        job = holdout.start_job(name, **dict(JOB, family=name))
        _observe(monkeypatch, job, name)
        holdout.end_run(job, 10)
        path = _transcript(local / (name + ".jsonl"), _record(name, "a", 20))
        with pytest.raises(ValueError, match="already counted"):
            holdout.finish_job(name, "success", [path])
    reports = holdout_report.trials()
    assert len(reports) == 3
    assert all(t["pairs"] == 0 and t["unpaired"] == 1 for t in reports)


def test_contended_recorder_bypasses_and_marks_incomplete(local, monkeypatch):
    monkeypatch.setattr("secrets.choice", lambda seq: holdout.TREATMENT)
    job = holdout.start_job("one", **JOB)
    with closing(sqlite3.connect(holdout.trial_path())) as locked:
        locked.execute("BEGIN IMMEDIATE")
        assert _observe(monkeypatch, job, "sid")
    assert not _observe(monkeypatch, job, "sid")
    holdout.end_run(job, 1)
    path = _transcript(local / "root.jsonl", _record("sid", "a", 20))
    holdout.finish_job("one", "success", [path], accepted=1)
    trial, = holdout_report.trials()
    assert trial["partial"] == 1


def test_harm_precedes_pilot_capacity_and_credits(local, monkeypatch):
    result = holdout_report.compare_pairs(_pair(1, dropped=True))
    result.update(paused="required tool dropped")
    monkeypatch.setattr(holdout_report, "trials", lambda: [result])
    data = {"before_after": {"transformation_state": "ok", "actual_monthly_usd": 50,
                             "counterfactual_monthly_usd": 100},
            "since_install": {"measured_usd": 10, "spend_usd": 100, "total_usd": 10}}
    monkeypatch.setattr(pilot_report, "_dashboard", lambda f, days: data)
    report = pilot_report.collect(object())
    assert report["capacity_pct"] is report["weekly_limit"] is report["capacity_alt"] is None
    text = "\n".join(pilot_report.render(report))
    assert "1/1 dropped" in text and "paused" in text
    assert "more work" not in text and "Saved" not in text


def test_pilot_keeps_signed_losses_in_both_headlines(local, monkeypatch):
    data = {"before_after": {"transformation_state": "net_negative", "actual_monthly_usd": 100},
            "since_install": {"all_in": {"measured_usd": 2, "estimated_usd": -12, "routing_usd": 4}},
            "action_savings": {"logged_usd": 2, "estimated_usd": -12},
            "model_routing": {"realized_cost_usd": 4}}
    monkeypatch.setattr(pilot_report, "_dashboard", lambda f, days: data)
    report = pilot_report.collect(object())
    assert report["saved_7d_usd"] == report["saved_since_install_usd"] == -6
    assert report["capacity_alt"] is None
    assert sum(report["split"].values()) == -6
    assert "Extra cost since install: $6.00" in "\n".join(pilot_report.render(report))


def test_legacy_report_keeps_short_and_missing_attempts_separate(local):
    path = local / "trends.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(holdout._SCHEMA + """
            CREATE TABLE session_log(session_uuid TEXT, input_tokens INTEGER,
                output_tokens INTEGER, api_calls INTEGER, is_sidechain INTEGER);
            CREATE TABLE savings_events(session_id TEXT, event_type TEXT);
            INSERT INTO holdout_sessions VALUES ('alpha','control',0.5,'today'),
                ('beta','treatment',0.5,'today'), ('short','treatment',0.5,'today'),
                ('missing','control',0.5,'today');
            INSERT INTO session_log VALUES ('alpha',900,100,10,0), ('beta',700,100,10,0),
                ('short',1100,100,2,0);
            INSERT INTO savings_events VALUES ('beta','tool_archive_reexpand');
        """)
    result = holdout_report.collect(path, min_sessions=1, resamples=10)
    assert result["assigned"]["treatment"]["tokens"] == 2000
    assert result["assigned"]["control"]["attempts"] == 2
    assert result["assigned"]["control"]["tokens"] is None
    assert result["metrics"]["reexpand_rate"]["treatment"]["mean"] == 1


def test_consent_opt_out_applies_before_trial_registration(local):
    folder = local / ".claude/token-optimizer"
    folder.mkdir()
    (folder / "config.json").write_text('{"enterprise_consent_shown":false}')
    env = {k: v for k, v in os.environ.items() if k not in
           ("CLAUDE_PLUGIN_DATA", "TOKEN_OPTIMIZER_PLUGIN_DATA", "CODEX_HOME")}
    root = SCRIPTS.parents[2]
    env.update(TOKEN_OPTIMIZER_HOLDOUT="1", CLAUDE_PLUGIN_ROOT=str(root))
    proc = subprocess.run([sys.executable, str(root / "hooks/run.py"), "hooks/sessionstart_runner.py"],
                          env=env, cwd=local, text=True, input=json.dumps(_payload("sid", "SessionStart")),
                          capture_output=True, timeout=10)
    assert (proc.returncode, proc.stdout) == (0, "")
    assert not (local / "snap/trends.db").exists()


def test_standalone_mcp_control_never_archives_or_denies(local):
    payload = _payload("anonymous-id")
    payload["tool_response"] = "independent measurement\n" * 1000
    for script in ("archive_result", "archive_result", "refetch_guard"):
        if script == "refetch_guard":
            payload["hook_event_name"] = "PreToolUse"
        proc = subprocess.run([sys.executable, str(SCRIPTS / (script + ".py")), "--quiet"],
                              input=json.dumps(payload), cwd=local, text=True, capture_output=True,
                              env=dict(os.environ, TOKEN_OPTIMIZER_HOLDOUT="1"), timeout=10)
        assert proc.returncode == 0
        assert "permissionDecision" not in proc.stdout and "updatedMCPToolOutput" not in proc.stdout
    assert not (local / "snap/tool-archive").exists()
    with closing(sqlite3.connect(local / "snap/trends.db")) as db:
        assert db.execute("SELECT arm FROM holdout_sessions").fetchall() == [("control",)]
