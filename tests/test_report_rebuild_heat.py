"""Exercise history readers in fresh interpreters with a synthetic HOME only."""
import contextlib
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import uuid


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills/token-optimizer/scripts"


def make_history(root, count=12, padding=0):
    project = root / ".claude/projects/synthetic"
    project.mkdir(parents=True)
    now = datetime.now(timezone.utc) - timedelta(hours=4)
    paths = []
    for i in range(count):
        path = project / (str(uuid.UUID(int=i + 1)) + ".jsonl")
        day = now - timedelta(days=i * 29 // max(count - 1, 1))
        rows = []
        for j in range(12):
            ts = (day + timedelta(minutes=j * 8)).isoformat()
            rows.append(dict(type="user", timestamp=ts, message={"role": "user", "content": "hello"}))
            rows.append(dict(type="assistant", timestamp=ts, requestId=f"req-{i}-{j}",
                             message=dict(id=f"msg-{i}-{j}", role="assistant", model="claude-sonnet-4-5",
                                          usage=dict(input_tokens=10, output_tokens=20+j,
                                                     cache_read_input_tokens=1000, cache_creation_input_tokens=500),
                                          content=[dict(type="text", text="a" * padding)])))
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))
        os.utime(path, (day.timestamp(), day.timestamp()))
        paths.append(path)
    codex = root / ".codex/sessions"
    codex.mkdir(parents=True)
    sid = str(uuid.UUID(int=count + 1))
    rollout = codex / f"rollout-fixture-{sid}.jsonl"
    usage = {"input_tokens": 100, "cached_input_tokens": 50, "output_tokens": 25}
    rows = [dict(type="session_meta", payload={"id": sid, "cwd": "/synthetic"}),
            dict(type="event_msg", payload=dict(type="user_message", message="hello")),
            dict(type="turn_context", payload=dict(model="gpt-5")),
            dict(type="event_msg", payload=dict(type="token_count",
                 info=dict(last_token_usage=usage, total_token_usage=usage)))]
    rollout.write_text("".join(json.dumps(dict(row, timestamp=now.isoformat())) + "\n" for row in rows))
    return paths


def run_reader(home, stage, scripts=SCRIPTS):
    env = {"PATH": os.environ["PATH"], "HOME": str(home), "TMPDIR": str(home),
           "TOKEN_OPTIMIZER_RUNTIME": "claude", "TOKEN_OPTIMIZER_INTERACTIVE": "1",
           "TOKEN_OPTIMIZER_SNAPSHOT_DIR": str(home / "snap"), "PYTHONDONTWRITEBYTECODE": "1",
           "PYTEST_CURRENT_TEST": "synthetic_rebuild"}
    for name in ("SystemRoot", "USERPROFILE"):
        if name in os.environ:
            env[name] = str(home) if name == "USERPROFILE" else os.environ[name]
    child = subprocess.run([sys.executable, str(Path(__file__).resolve()), str(scripts), stage],
                           cwd=home, env=env, text=True, capture_output=True, check=False)
    assert child.returncode == 0, child.stderr
    return json.loads(child.stdout)


def exercise(scripts, stage):
    from collections import Counter

    home = Path.cwd()
    assert home == Path.home() and (home / ".claude/projects/synthetic").is_dir()
    sys.path.insert(0, scripts)
    import measure as m
    from _measure import run_memo
    assert m.CLAUDE_DIR == home / ".claude" and m.SNAPSHOT_DIR == home / "snap"
    m._spawn_upgrade_drain = lambda: False
    m._ensure_dashboard_daemon = lambda **kw: None
    m._spawn_detached_dashboard_selfheal = lambda **kw: None
    # A synthetic HOME cannot isolate the host's process table.
    m._collect_posix_claude_sessions = lambda **kw: []
    m._collect_windows_claude_sessions = lambda **kw: []
    paths = sorted((home / ".claude/projects/synthetic").glob("*.jsonl"))
    # Both copies share the same report cutoff and ledger computation time.
    cutoff = paths[0].stat().st_mtime + 4 * 3600

    class AsOf(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(cutoff, tz)

    m.datetime = AsOf
    opened = Counter()

    def track(event, args):
        if (event == "open" and str(args[0]).endswith(".jsonl")
                and str(args[0]).startswith((str(home / ".claude/projects"), str(home / ".codex/sessions")))):
            frame = sys._getframe(1)
            while frame and frame.f_code.co_name in ("open", "open_transcript", "helper", "__enter__", "__init__"):
                frame = frame.f_back
            opened[frame.f_code.co_name] += 1

    sys.addaudithook(track)
    conn = m._init_trends_db()
    if stage == "full":
        for path in paths:
            stamp = datetime.fromtimestamp(path.stat().st_mtime - 1).isoformat()
            conn.execute("INSERT INTO savings_events(timestamp,event_type,tokens_saved,cost_saved_usd,session_id,session_uuid)"
                         " VALUES (?,'tool_archive',1000,0,?,?)", (stamp, path.stem, path.stem))
        conn.commit()
        assert conn.execute("SELECT count(*) FROM savings_events").fetchone()[0] == len(paths)
    if stage in ("daily", "metrics"):
        column = "daily_usage_json=NULL" if stage == "daily" else "cache_ttl_scanned=0"
        conn.execute("UPDATE session_log SET " + column)
        conn.commit()
    start = time.process_time()
    out = io.StringIO()
    if stage in ("dashboard", "savings"):
        run_memo.begin([stage])
    with contextlib.redirect_stdout(out):
        if stage in ("full", "open", "rebuild"):
            for runtime in ("claude", "codex"):
                m.detect_runtime = lambda: runtime
                m.collect_sessions(days=30, quiet=True, rebuild=stage != "open")
            m.detect_runtime = lambda: "claude"
            m._counted_backfill_all(conn, quiet=True)
            run_memo.begin(["dashboard"])
            assert m.generate_standalone_dashboard(days=30, quiet=True, force=True)
        elif stage == "interrupt":
            from _measure import history_rebuild
            original = history_rebuild.scan
            completed = []

            def stop_after_one(*args):
                if completed:
                    raise InterruptedError
                completed.append(original(*args))
                return completed[0]

            history_rebuild.scan = stop_after_one
            try:
                m.collect_sessions(days=30, quiet=True, rebuild=True)
            except InterruptedError:
                assert len(completed) == 1
            else:
                raise AssertionError("Expected an interrupted scan")
        elif stage == "resume":
            assert m.collect_sessions(days=30, quiet=True, rebuild=True) == len(paths)
        elif stage == "daily":
            assert m._backfill_daily_usage(conn, days=30) > 0
        elif stage == "metrics":
            assert m._backfill_session_metrics(conn, days=30) > 0
        elif stage == "drain":
            m._run_upgrade_drain(days=30, quiet=True)
        elif stage == "counted":
            m._counted_backfill_all(conn, quiet=True)
        elif stage == "collect":
            m.collect_sessions(days=30, quiet=True)
        elif stage == "dashboard":
            assert m.generate_standalone_dashboard(days=30, quiet=True, force=True)
        elif stage == "savings":
            m.savings_report(days=30, as_json=True)
        elif stage == "live":
            assert m._live_savings_payload(days=30)["ok"]
        elif stage == "report":
            m.full_report()
        elif stage == "keepwarm":
            assert m.keepwarm_backfill(days=30)["period_days"] == 30
        elif stage == "quality":
            assert m.quality_cache(session_jsonl=str(paths[0]), quiet=True, force=True) is not None
        elif stage in ("sessionstart", "bootstrap"):
            sys.path.insert(0, str(Path(scripts).parents[2] / "hooks"))
            import sessionstart_runner
            import stop_runner
            os.environ.pop("TOKEN_OPTIMIZER_INTERACTIVE")
            os.environ["TOKEN_OPTIMIZER_HOOK"] = "1"
            m._daemon_midsession_pulse = lambda: None
            sessionstart_runner._quality_cache_self_heal = lambda: None
            runner, path = ((sessionstart_runner, paths[1]) if stage == "sessionstart"
                            else (stop_runner, paths[2]))
            runner._sub_quality_cache_force({"session_id": path.stem, "transcript_path": str(path)})
            assert m._quality_cache_path_for(path).is_file()
        elif stage == "worker":
            m._flush_capture_checkpoint = lambda args: None
            m.reclaim_orphaned_plugin_data_dirs = lambda: None
            m._run_post_flush_extensions = lambda **kw: None
            m._run_session_end_flush_worker(["--trigger", "stop"])
            assert (m.SNAPSHOT_DIR / ".initial-backfill-done").exists()
        elif stage == "stop":
            m._defer_session_end_flush = lambda args: None
            assert m._dispatch_session_end_flush(["session-end-flush"]) == "deferred"
        elif stage in ("blocked", "hook"):
            if stage == "hook":
                os.environ.pop("TOKEN_OPTIMIZER_INTERACTIVE")
                os.environ["TOKEN_OPTIMIZER_HOOK"] = "1"
            assert m.collect_sessions(days=30, quiet=True, rebuild=True) == 0
            assert m._live_savings_payload(days=30)["refresh_pending"]
            assert m._counted_backfill_all(conn)["pending_sessions"] > 0
            captures = []
            m._flush_capture_checkpoint = lambda args: captures.append(args)
            m._run_session_end_flush_worker(["--trigger", "end"])
            assert captures == [["--trigger", "end"]]
            assert not (m.SNAPSHOT_DIR / ".initial-backfill-done").exists()
        else:
            raise AssertionError(stage)
    run_memo.end()
    elapsed = time.process_time() - start
    try:
        import resource
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1048576 if sys.platform == "darwin" else 1024)
    except ImportError:
        rss = 0
    rows = conn.execute("SELECT platform,count(*),sum(input_tokens),sum(output_tokens) FROM session_log "
                        "GROUP BY platform ORDER BY platform").fetchall()
    counted = conn.execute("SELECT count(*),sum(tokens),sum(reread_tokens) FROM counted_reread").fetchone()
    conn.close()
    report = json.loads(out.getvalue()) if stage == "savings" else None
    print(json.dumps(dict(cpu=round(elapsed, 5), rss=round(rss, 2), opens=opened, rows=rows,
                          counted=counted, report=report)))


def test_version_cache_reuses_inventory_and_expires_misses(tmp_path, monkeypatch):
    from types import SimpleNamespace
    monkeypatch.syspath_prepend(str(SCRIPTS))
    from _measure import report_work

    calls = []
    now = [0]
    monkeypatch.setattr(report_work.time, "time", lambda: now[0])

    def lookup(pid):
        calls.append((pid, report_work.inventory_start(pid)))
        assert report_work.inventory_start(-1) is None
        return "2.1.0" if pid == 1 else None

    def read(started):
        # A separate facade and DB connection per open, as in the CLI.
        m = SimpleNamespace(SNAPSHOT_DIR=tmp_path, CLAUDE_DIR=tmp_path / ".claude",
                            _find_session_version_for_pid=lookup, _PROJECT_JSONL_STAT_TTL=30)
        sessions = [dict(pid=1, started=started), dict(pid=2, started="b")]
        work = report_work.Pass(m)
        work.connect()
        token = report_work._active.set(work)
        try:
            report_work.session_versions(m, sessions)
            assert [s["version"] for s in sessions] == ["2.1.0", None]
            assert report_work.inventory_start(2) is None
        finally:
            report_work._active.reset(token)
            work.db.close()

    read("a")
    read("a")
    assert calls == [(1, "a"), (2, "b")]
    now[0] = 30
    read("a")
    read("c")
    assert calls == [(1, "a"), (2, "b"), (2, "b"), (1, "c")]


def test_report_rebuild_incremental_matches_fresh_history(tmp_path):
    incremental, clean = tmp_path / "incremental", tmp_path / "clean"
    paths = make_history(incremental, count=3)
    cold = run_reader(incremental, "full")
    assert cold["rows"] == [["claude", 3, 54360, 918], ["codex", 1, 100, 25]]
    assert cold["counted"] == [3, 3000, 33000]
    # Complete the independent event backfill which --rebuild must leave alone.
    run_reader(incremental, "open")
    warm = run_reader(incremental, "open")
    assert not warm["opens"]
    assert warm["rows"] == cold["rows"] and warm["counted"] == cold["counted"]
    assert not run_reader(incremental, "rebuild")["opens"]
    path = paths[0]
    before = path.stat()
    record = json.loads(path.read_text().splitlines()[-1])
    record["requestId"] = record["message"]["id"] = "new-id"
    with path.open("a") as stream:
        stream.write(json.dumps(record) + "\n")
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    for directory in (".claude/projects", ".codex/sessions"):
        shutil.copytree(incremental / directory, clean / directory)
    changed = run_reader(incremental, "open")
    fresh = run_reader(clean, "full")
    assert changed["opens"]["_parse_session_jsonl"] == 1
    assert changed["rows"] == fresh["rows"] != cold["rows"]
    assert changed["counted"] == fresh["counted"] != cold["counted"]
    assert run_reader(incremental, "savings")["report"] == run_reader(clean, "savings")["report"]


def test_rebuild_notices_delegated_growth_without_reparsing_parent(tmp_path):
    paths = make_history(tmp_path, count=2)
    parent = paths[0]
    child = parent.with_suffix("") / "subagents" / "agent-123.jsonl"
    child.parent.mkdir(parents=True)
    record = json.loads(parent.read_text().splitlines()[-1])
    record["isSidechain"] = True
    record["requestId"] = record["message"]["id"] = "child-1"
    child.write_text(json.dumps(record) + "\n")
    cold = run_reader(tmp_path, "full")
    run_reader(tmp_path, "open")
    record["requestId"] = record["message"]["id"] = "child-2"
    with child.open("a") as stream:
        stream.write(json.dumps(record) + "\n")
    changed = run_reader(tmp_path, "open")
    assert changed["opens"]["_parse_session_jsonl"] == 1
    assert changed["rows"][0][2] == cold["rows"][0][2] + 1510
    assert run_reader(tmp_path, "rebuild")["rows"] == changed["rows"]


def test_rebuild_prune_exact_files(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    from _measure import report_work
    now = time.time()
    old = now - 8 * 86400
    markers = ["once-ensure-health", "once-compact-restore-new-session", "once-quality-cache-force",
               "prompt-cache", "resumable", "quality-cache"]
    stale = {tmp_path / f"{prefix}-sess_1.json" for prefix in markers}
    kept = {tmp_path / name for name in ("quality-cache.json", "once-other-a.json",
            "quality-cache-a.json.tmp", "prompt-cache-.json", "other.json")}
    for path in stale | kept:
        path.write_text("{}")
        os.utime(path, (old, old))
    link = tmp_path / "resumable-old.json"
    if os.name != "nt":
        link.symlink_to(tmp_path / "other.json")
        kept.add(link)
    recent = tmp_path / "prompt-cache-active.json"
    recent.touch()
    assert report_work.prune(tmp_path, 0, now) == 0
    assert report_work.prune(tmp_path, 7, now) == len(stale)
    assert set(tmp_path.iterdir()) == kept | {recent}
    (tmp_path / ".DO-NOT-DELETE").touch()
    os.utime(recent, (old, old))
    assert report_work.prune(tmp_path, 7, now) == 0
    assert recent.exists()


def test_rebuild_resumes_without_reopening_staged_input(tmp_path):
    make_history(tmp_path, count=3)
    interrupted = run_reader(tmp_path, "interrupt")
    assert not interrupted["rows"] and interrupted["opens"]["_parse_session_jsonl"] == 1
    resumed = run_reader(tmp_path, "resume")
    assert resumed["opens"]["_parse_session_jsonl"] == 2
    assert resumed["rows"] == [["claude", 3, 54360, 918]]


def test_rebuild_lock_and_hook_do_not_start_scans(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    from _measure import report_work
    with report_work.single_flight(tmp_path / "snap") as held:
        assert held
        with report_work.single_flight(tmp_path / "snap") as second:
            assert not second
        make_history(tmp_path, count=2)
        assert not run_reader(tmp_path, "blocked")["opens"]
    with report_work.single_flight(tmp_path / "snap") as again:
        assert again
    assert not run_reader(tmp_path, "hook")["opens"]


def test_rebuild_drain_handoff_occurs_after_unlock(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    from _measure import report_work as work
    from types import SimpleNamespace
    results = []

    def launch():
        with work.single_flight(tmp_path) as held:
            results.append(held)
        return True

    facade = SimpleNamespace(SNAPSHOT_DIR=tmp_path, _spawn_upgrade_drain=launch)
    monkeypatch.setattr(work._compat, "facade", lambda: facade)
    monkeypatch.setattr(work, "explicit_hook", lambda: False)

    @work.guarded
    def collect():
        assert work.request_drain(facade)
        assert not results

    collect()
    assert results == [True]


def test_rebuild_yields_after_cpu_slice(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    from _measure import report_work as work
    from types import SimpleNamespace
    clock = SimpleNamespace(cpu=0.0)
    rests = []
    monkeypatch.setattr(work, "time", SimpleNamespace(process_time=lambda: clock.cpu, sleep=rests.append))
    state = SimpleNamespace(deadline=work.CPU_SECONDS)
    token = work._active.set(state)
    try:
        work.checkpoint()
        assert not rests
        clock.cpu = work.CPU_SECONDS
        work.checkpoint()
        work.checkpoint()
        assert rests == [work.REST_SECONDS] and state.deadline == clock.cpu + work.CPU_SECONDS
    finally:
        work._active.reset(token)


if __name__ == "__main__":
    exercise(*sys.argv[1:])
