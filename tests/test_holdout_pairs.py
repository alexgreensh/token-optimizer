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
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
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


def test_holdout_observed_usd_loss_survives_unpriced_pair():
    rows = [r for i in range(30) for r in _pair(i)]
    for control, treatment in zip(rows[::2], rows[1::2]):
        control.update(usd=1)
        treatment.update(usd=2, tokens=9900, elapsed_ms=1000)
    rows[-1]["usd"] = None
    report = holdout_report.compare_pairs(rows, resamples=100)
    assert report["net_usd"] is None and report["observed_net_usd"] == -29
    assert report["verdict"] == "harm"
    assert "-29" in holdout_report.format_pairs(report)


def test_holdout_standalone_control_never_clears_all(local):
    # Keep the actual stdin / CLI boundary, stub only the destructive operation.
    script = """
import sys
sys.path.insert(0, sys.argv[1])
import read_cache
read_cache.handle_clear = lambda *args: print(args)
sys.argv = ['read_cache.py', '--clear', '--quiet']
read_cache.main()
"""
    proc = subprocess.run([sys.executable, "-c", script, str(SCRIPTS)], cwd=local,
                          input=json.dumps(_payload("first", "PreCompact")), text=True,
                          capture_output=True, env=dict(os.environ, TOKEN_OPTIMIZER_HOLDOUT="1"),
                          timeout=10)
    assert (proc.returncode, proc.stdout, proc.stderr) == (0, "", "")
    with closing(sqlite3.connect(local / "snap/trends.db")) as db:
        assert db.execute("SELECT arm FROM holdout_sessions").fetchall() == [("control",)]


def test_holdout_paused_ordinary_hook_bypasses_busy_ledger(local, monkeypatch):
    monkeypatch.setattr("secrets.choice", lambda seq: holdout.TREATMENT)
    job = holdout.start_job("one", **JOB)
    assert not _observe(monkeypatch, job, "sid", "PreToolUse")
    holdout.end_run(job, 15)
    assert holdout.finish_job("one", "blocked", denied=1) == "required tool blocked"
    assert holdout.bypass_hook(_payload("future"))

    def locked(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(holdout, "_connect", locked)
    assert holdout.bypass_hook(_payload("future"))


def test_holdout_codex_rollout_uses_canonical_session(local, monkeypatch):
    sid = "01933598-aa00-7000-9988-aabbccddeeff"
    stem = "rollout-2026-12-20T12-00-00-" + sid
    monkeypatch.setenv("TOKEN_OPTIMIZER_RUNTIME", "codex")
    monkeypatch.setenv(holdout.ENV, str((holdout.bucket(sid) + holdout.bucket(stem)) / 2))
    first = holdout.bypass_hook(_payload(stem))
    assert first == holdout.bypass_hook(_payload(sid))
    path = local / "snap/trends.db"
    with closing(sqlite3.connect(path)) as db, db:
        assert db.execute("SELECT session_uuid FROM holdout_sessions").fetchall() == [(sid,)]
        db.execute("CREATE TABLE session_log(session_uuid TEXT, input_tokens INTEGER, "
                   "output_tokens INTEGER, api_calls INTEGER, is_sidechain INTEGER)")
        db.execute("INSERT INTO session_log VALUES (?, 900, 100, 10, 0)", (sid,))
    assigned = holdout_report.collect(path)["assigned"]
    assert assigned["control" if first else "treatment"]["tokens"] == 1000


def test_holdout_timeout_without_exposure_never_pauses(local, monkeypatch):
    monkeypatch.setattr("secrets.choice", lambda seq: holdout.CONTROL)
    for name, status in (("first", "success"), ("second", "timeout")):
        job = holdout.start_job(name, **JOB)
        holdout.end_run(job, 15)
        assert not holdout.finish_job(name, status)
    assert not holdout.bypass_hook(_payload("future"))
    report, = holdout_report.trials()
    assert report["paused"] is None
    assert report["partial"] == 2 and report["verdict"] == "harm"
    assert report["treatment"]["timeout"] == 1


def test_holdout_exposed_timeout_still_pauses(local, monkeypatch):
    monkeypatch.setattr("secrets.choice", lambda seq: holdout.CONTROL)
    for name, status in (("off", "success"), ("on", "timeout")):
        job = holdout.start_job(name, **JOB)
        _observe(monkeypatch, job, name)
        holdout.end_run(job, 15)
        path = _transcript(local / (name + ".jsonl"), _record(name, name, 100))
        reason = holdout.finish_job(name, status, [path], accepted=1)
    assert reason == "lost completion"
    report, = holdout_report.trials()
    assert report["partial"] == 0 and report["paused"] == reason


@pytest.mark.parametrize("busy_db", [False, True])
def test_holdout_busy_fallback_keeps_first_arm(local, monkeypatch, busy_db):
    sid = "first-treatment"
    share = "0.000001"
    assert holdout.decide(sid, float(share)) == holdout.TREATMENT
    monkeypatch.setenv(holdout.ENV, share)
    with monkeypatch.context() as locked:
        locked.setattr(holdout.holdout_fallback, "claim", lambda *args, **kwargs: None)
        if busy_db:
            def busy(*args, **kwargs):
                raise sqlite3.OperationalError("busy")
            locked.setattr(sqlite3, "connect", busy)
        assert not holdout.bypass_hook(_payload(sid))
    assert not holdout.bypass_hook(_payload(sid))
    with closing(sqlite3.connect(local / "snap/trends.db")) as db:
        assert db.execute("SELECT arm FROM holdout_sessions").fetchall() == [("treatment",)]


def test_holdout_prefetch_budget_skips_silent_host(local, monkeypatch):
    import hook_io
    import select

    waits = []
    monkeypatch.setattr(hook_io, "_prefetched", None)
    monkeypatch.setattr(hook_io, "_dispatched", False)
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(select, "select", lambda r, w, e, timeout: (waits.append(timeout) or [], [], []))
    # A restored trial can leave the dispatcher hint behind.
    path = holdout.trial_path()
    path.parent.mkdir()
    path.with_suffix(".paused").touch()
    assert hook_io.prepare_holdout("read_cache")
    assert 0 < max(waits) <= 0.015


def test_holdout_prefetch_deadline_covers_later_chunks(local, monkeypatch):
    import hook_io
    import select
    import time

    job = holdout.start_job("silent", **JOB)
    monkeypatch.setenv(holdout.JOB_ENV, job)
    monkeypatch.setattr(hook_io, "_prefetched", None)
    monkeypatch.setattr(hook_io, "_dispatched", False)
    waits = []

    def ready(r, w, e, timeout):
        waits.append(timeout)
        return (r if len(waits) < 3 else []), [], []

    # Simulate a partial write with only 1ms left to receive the rest.
    ticks = iter((0, .001, .009))
    with monkeypatch.context() as clock:
        clock.setattr(sys, "platform", "darwin")
        clock.setattr(sys, "stdin", type("Pipe", (), {"fileno": lambda self: 123})())
        clock.setattr(select, "select", ready)
        clock.setattr(os, "read", lambda fd, n: b'{"partial":')
        clock.setattr(time, "monotonic", lambda: next(ticks))
        skipped = hook_io.prepare_holdout("posttooluse_runner")
    assert skipped and waits == pytest.approx([.010, .009, .001])
    assert holdout.trial_path().with_name(job + ".partial").is_file()


def test_holdout_savings_requires_complete_pricing():
    rows = [r for i in range(30) for r in _pair(i)]
    for row in rows[1::2]:
        row.update(tokens=8000, elapsed_ms=900)
    assert holdout_report.compare_pairs(rows, resamples=100)["verdict"] == "inconclusive"
    for row in rows[:-1]:
        row["usd"] = 1
    assert holdout_report.compare_pairs(rows, resamples=100)["verdict"] == "inconclusive"


@pytest.mark.parametrize("reverse", [False, True])
def test_holdout_mixed_request_ids_count_once(local, reverse):
    first = _record("sid", "req", 10)
    first["message"]["id"] = "shared"
    second = dict(first)
    del second["requestId"]
    rows = [second, first] if reverse else [first, second]
    path = _transcript(local / "usage.jsonl", *rows)
    totals, ids, _ = holdout_report.read_usage([path], None)
    assert totals["calls"] == 1 and totals["tokens"] == 110
    assert ids == {holdout._digest("req")}


def test_holdout_alias_links_child_usage_and_prevents_cross_job_replay(local, monkeypatch):
    message = _record("first", "unused", 20)
    del message["requestId"]
    message["message"]["id"] = "shared"
    path = _transcript(local / "root.jsonl", message, _record("first", "req", 10))
    children = local / "root/subagents"
    children.mkdir(parents=True)
    _transcript(children / "child.jsonl", dict(message, requestId="req"))
    totals, ids, _ = holdout_report.read_usage([path], None)
    assert len(ids) == totals["calls"] == 1
    assert totals["child_tokens"] == totals["tokens"] == 120

    for name in ("first", "second"):
        job = holdout.start_job(name, **JOB)
        _observe(monkeypatch, job, name)
        holdout.end_run(job, 10)
        if name == "first":
            holdout.finish_job(name, "success", [path], accepted=1)
    replay = _transcript(local / "replay.jsonl", dict(message, sessionId="second"))
    with pytest.raises(ValueError, match="already counted"):
        holdout.finish_job("second", "success", [replay], accepted=1)


def test_holdout_distinct_request_retries_are_never_merged(local):
    first = _record("sid", "first", 10)
    first["message"]["id"] = "shared"
    retry = dict(first, requestId="retry")
    path = _transcript(local / "retries.jsonl", first, retry)
    totals, ids, _ = holdout_report.read_usage([path], None)
    assert totals["tokens"] == 220 and len(ids) == totals["calls"] == 2
    missing = dict(first)
    del missing["requestId"]
    with pytest.raises(ValueError, match="Ambiguous"):
        holdout_report.read_usage([_transcript(path, first, missing, retry)], None)


def test_holdout_identical_spend_order_never_pauses(local, monkeypatch):
    class Card:
        @staticmethod
        def _is_priced_model(model):
            return True

        @staticmethod
        def _get_model_cost(model, fresh, output, read, write, **kw):
            return (fresh + output + read + write) * 3 / 1_000_000

    monkeypatch.setattr("secrets.choice", lambda seq: holdout.CONTROL)
    for name, inputs in (("off", [0, 0, 9900]), ("on", [9900, 0, 0])):
        job = holdout.start_job(name, **JOB)
        _observe(monkeypatch, job, name)
        holdout.end_run(job, 15)
        path = _transcript(local / (name + ".jsonl"),
                           *[_record(name, name + str(i), n) for i, n in enumerate(inputs)])
        assert not holdout.finish_job(name, "success", [path], facade=Card, accepted=1)
    report, = holdout_report.trials()
    assert report["control"]["tokens"] == report["treatment"]["tokens"] == 10200
    assert report["net_usd"] == 0 and report["verdict"] != "harm"
    assert report["paused"] is None


def test_holdout_legacy_price_noise_and_real_subcent_loss():
    off, on = _pair(1)
    off.update(usd=0.0306, partial=False)
    on.update(usd=0.030600000000000002, partial=False, tokens=off["tokens"])
    assert holdout._pause_reason(on, off) is None
    assert holdout_report.compare_pairs([off, on])["net_usd"] == 0
    on["usd"] += 0.000003
    assert holdout._pause_reason(on, off) == "higher paired usd"
    assert holdout_report.compare_pairs([off, on])["verdict"] == "harm"
    assert "-3e-06 API USD" in holdout_report.format_pairs(holdout_report.compare_pairs([off, on]))


def test_pilot_whole_workload_loss_precedes_positive_credits(local, monkeypatch):
    data = {"before_after": {"transformation_state": "net_negative", "actual_monthly_usd": 150,
                             "counterfactual_monthly_usd": 100, "net_shortfall_usd": -50},
            "since_install": {"measured_usd": 10, "spend_usd": 100, "total_usd": 10},
            "action_savings": {"logged_usd": 5}}
    monkeypatch.setattr(pilot_report, "_dashboard", lambda f, days: data)
    report = pilot_report.collect(object())
    assert report["saved_since_install_usd"] == 10 and report["saved_7d_usd"] == 5
    text = "\n".join(pilot_report.render(report))
    assert "No whole-workload savings to report" in text and "$50.00" not in text  # the size stays in the JSON
    assert text.index("No whole-workload savings") < text.index("Action credits")
    assert "Saved " not in text and "Capacity since install: not measured yet" not in text
    assert report["net_shortfall_usd"] == -50


@pytest.mark.parametrize("actual,expected", [(150, -50), (100, 0)])
def test_pilot_baseline_without_explicit_delta(local, monkeypatch, actual, expected):
    data = {"before_after": {"transformation_state": "net_negative", "actual_monthly_usd": actual,
                             "counterfactual_monthly_usd": 100}}
    monkeypatch.setattr(pilot_report, "_dashboard", lambda f, days: data)
    monkeypatch.setattr(holdout_report, "trials",
                        lambda: [holdout_report.compare_pairs(_pair(1, dropped=True))])
    report = pilot_report.collect(object())
    assert report["net_shortfall_usd"] == expected
    text = "\n".join(pilot_report.render(report))
    assert "1/1 dropped" in text
    assert "No whole-workload savings to report" in text and "above baseline" not in text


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
    for row in rows:
        row["usd"] = 1  # Isolate token and quality gates with complete, equal pricing.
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


def _ledger(said):
    """Everything that decides a pause: a mark, a mixed run or a missing observation prevents it."""
    with closing(sqlite3.connect(holdout.trial_path())) as db:
        jobs = db.execute("SELECT substr(job,1,8),arm,partial,crossover,eligible,executed,running,status,evidence "
                          "FROM jobs ORDER BY rowid").fetchall()
        return "\n".join(map(str, [
            sys.version, sqlite3.sqlite_version, said, *jobs, db.execute("SELECT * FROM paused").fetchall(),
            db.execute("SELECT substr(sid,1,8),substr(job,1,8) FROM sessions").fetchall(),
            sorted(p.name for p in holdout.trial_path().parent.iterdir())]))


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

    said = []
    for sid in ("alpha", "beta"):
        result = pilot("--run", sid, "--family", "calibration", "--model", "sonnet", "--effort",
                       "high", "--context", "clean", "--feature", "mcp", "--tool", TOOL,
                       "--", sys.executable, str(runner), str(local), "posttooluse_runner",
                       payload=_payload(sid))
        assert result in ("", "intervened")
        record = _record(sid, sid, 11600 if result else 9900)
        record["message"]["model"] = "claude-sonnet-4-20250514"
        path = _transcript(local / (sid + ".jsonl"), record)
        said.append((result, pilot("--finish", sid, "--outcome", "success", "--transcript", str(path),
                                   "--accepted", "1", "--required", "1")))
    trial, = json.loads(pilot("--pairs", "--json"))
    assert trial["net_tokens"] == -1700 and trial["net_usd"] < 0
    assert trial["verdict"] == "harm"
    assert trial["paused"] == "higher paired tokens", _ledger(said)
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


def test_the_host_gets_our_input_and_output_on_windows(local, monkeypatch, tmp_path):
    import measure  # noqa: F401  the command line always has it loaded
    from _measure import pilot_report
    seen = {}

    def run(argv, **kwargs):
        seen.update(kwargs)
        return subprocess.CompletedProcess(argv, 0)

    with open(tmp_path / "in", "w+") as given, open(tmp_path / "out", "w+") as shown:
        for name, stream in (("stdin", given), ("stdout", shown), ("stderr", shown)):
            monkeypatch.setattr(sys, name, stream)
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(subprocess, "run", run)
        code = pilot_report.main(["--run", "job", "--family", "f", "--model", "m", "--effort", "high",
                                  "--context", "clean", "--feature", "bash", "--", "host"])
        monkeypatch.undo()
        assert code == 0
        assert [seen.get(k) for k in ("stdin", "stdout", "stderr")] == [given, shown, shown]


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
    text = "\n".join(pilot_report.render(report))
    assert "Action credits since install total $0.00" in text and "$6.00" not in text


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


@pytest.mark.parametrize("trigger", ["share", "job", "paused"])
def test_a_copy_without_the_trial_module_runs_its_hooks_as_usual(local, monkeypatch, trigger):
    import hook_io

    monkeypatch.setattr(hook_io, "_prefetched", None)
    monkeypatch.setattr(hook_io, "_dispatched", False)
    if trigger == "share":
        monkeypatch.setenv(holdout.ENV, "1")
    elif trigger == "job":
        monkeypatch.setenv(holdout.JOB_ENV, "somejob")
    else:
        path = holdout.trial_path()
        path.parent.mkdir(exist_ok=True)
        path.with_suffix(".paused").touch()
    monkeypatch.setitem(sys.modules, "holdout", None)  # importing it now raises ImportError
    monkeypatch.setattr(sys, "argv", ["read_cache.py"])
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(hook_io, "_read_payload", lambda *a, **k: {"session_id": "s", "tool_name": "Read"})
    assert hook_io.read_stdin_hook_input() == {"session_id": "s", "tool_name": "Read"}
    assert hook_io.prepare_holdout("read_cache") is False
    assert hook_io._prefetched is None
