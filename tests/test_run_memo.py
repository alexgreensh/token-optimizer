"""The per-command memo: off unless a report command opened it, and never stale."""
import os
import sqlite3
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"
sys.path.insert(0, str(SCRIPTS))

from _measure import compaction_survival, connector_cache, lean_resume_threshold, run_memo, transcript_product  # noqa: E402


@pytest.fixture(autouse=True)
def closed():
    run_memo.end()
    yield
    run_memo.end()


def counter():
    calls = []

    def compute():
        calls.append(1)
        return len(calls)

    return calls, compute


@pytest.mark.parametrize("args", [[], ["dashboard", "--serve"], ["session-end-flush"], ["keepwarm-tick"]])
def test_other_commands_never_remember(args):
    run_memo.begin(args)
    calls, compute = counter()
    run_memo.memo("t", "k", compute)
    run_memo.memo("t", "k", compute)
    assert len(calls) == 2


@pytest.mark.parametrize("command", run_memo.COMMANDS)
def test_report_command_remembers_until_told_to_forget(command):
    assert run_memo.begin([command, "--json"]) == [command, "--json"]
    calls, compute = counter()
    assert run_memo.memo("t", "k", compute) == run_memo.memo("t", "k", compute) == 1
    run_memo.forget()
    assert run_memo.memo("t", "k", compute) == 2
    assert run_memo.memo("t", ["unhashable"], compute) == 3
    assert len(calls) == 3


def test_another_thread_computes_for_itself():
    import threading

    run_memo.begin(["savings"])
    calls, compute = counter()
    run_memo.memo("t", "k", compute)
    worker = threading.Thread(target=lambda: run_memo.memo("t", "k", compute))
    worker.start()
    worker.join()
    assert len(calls) == 2


def test_changed_transcript_is_read_again(tmp_path):
    path = tmp_path / "a.jsonl"
    path.write_text("1\n")
    run_memo.begin(["savings"])
    calls, compute = counter()
    assert run_memo.file_memo("t", path, None, compute) == run_memo.file_memo("t", path, None, compute) == 1
    path.write_text("1\n2\n")
    assert run_memo.file_memo("t", path, None, compute) == 2
    # One that changes while being read is not kept.
    run_memo.file_memo("t", path, "moving", lambda: (compute(), path.write_text("1\n2\n3\n")))
    before = len(calls)
    run_memo.file_memo("t", path, "moving", compute)
    assert len(calls) == before + 1


def test_commit_from_any_connection_invalidates(tmp_path):
    db = tmp_path / "trends.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE t(x)")
    conn.commit()
    run_memo.begin(["pilot-report"])

    def total():
        return conn.execute("SELECT COUNT(*) FROM t").fetchone()[0]

    assert run_memo.conn_memo("n", conn, None, total) == 0
    conn.execute("INSERT INTO t VALUES (1)")
    # Uncommitted work of this connection is computed, never remembered.
    assert run_memo.conn_memo("n", conn, None, total) == 1
    conn.rollback()
    assert run_memo.conn_memo("n", conn, None, total) == 0
    conn.execute("INSERT INTO t VALUES (1)")
    conn.commit()
    assert run_memo.conn_memo("n", conn, None, total) == 1
    other = sqlite3.connect(db)
    other.execute("INSERT INTO t VALUES (2)")
    other.commit()
    other.close()
    assert run_memo.conn_memo("n", conn, None, total) == 2
    conn.close()


def test_migrations_skipped_only_on_an_unchanged_database(tmp_path, monkeypatch):
    import measure

    monkeypatch.setattr(measure, "SNAPSHOT_DIR", tmp_path)
    monkeypatch.setattr(measure, "TRENDS_DB", tmp_path / "trends.db")

    def shape(conn):
        # Text of SQLite's own catalogs, temp session view included.
        rows = conn.execute("SELECT type,name,sql FROM sqlite_master UNION ALL "
                            "SELECT type,name,sql FROM sqlite_temp_master ORDER BY 1,2").fetchall()
        conn.close()
        return [tuple(row) for row in rows]

    shape(measure._init_trends_db())
    plain = shape(measure._init_trends_db())
    run_memo.begin(["savings"])
    for _ in range(3):
        shape(measure._init_trends_db())
    conn = run_memo.ready(measure)
    assert conn is not None
    assert shape(conn) == plain
    writer = sqlite3.connect(measure.TRENDS_DB)
    writer.execute("CREATE TABLE somebody_else(x)")
    writer.commit()
    writer.close()
    assert run_memo.ready(measure) is None


def test_project_transcripts_is_the_glob(tmp_path):
    for name in ("p1/abc.jsonl", "p2/abc.jsonl", "p2/other.jsonl", "p2/abc.txt", "top.jsonl", "p3/sub/abc.jsonl", ".hid/abc.jsonl"):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}\n")
    names = ["abc", "other", "missing", "ABC", "a*", "../p1/abc", "top"]
    want = {name: list(tmp_path.glob("*/" + name + ".jsonl")) for name in names}
    run_memo.begin(["savings"])
    for name in names:
        assert run_memo.project_transcripts(tmp_path, name) == want[name], name


def _product_lines(raw):
    import io

    stream = io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8", errors="replace")
    return [line.rstrip("\n") for line in stream if any(tag in line for tag in transcript_product._TAGS)]


def test_tagged_lines_equal_text_mode():
    tag = transcript_product._TAGS[0].encode("ascii")
    for raw in (b"", b"x\n" + tag + b"\n", tag, b"a" + tag + b"\r\nb\r" + tag + b"c\rd\n",
                b"\xff\xfe" + tag + b"\xe2\x82\n" + tag + b"\xe2\x80\xa8z\n", b"\r" + tag + b"\r\r\n"):
        import io

        got = [line.rstrip("\n") for line in transcript_product._tagged(io.BytesIO(raw))]
        assert got == _product_lines(raw), raw


def test_scan_reads_the_records_that_count_and_parses_nothing_else(tmp_path, monkeypatch):
    import json

    compact = {"type": "system", "subtype": "compact_boundary", "compactMetadata": {"trigger": "auto", "preTokens": 7000}}
    rows = [{"type": "user", "message": {"content": "hello"}}, compact,
            {"type": "assistant", "message": {"model": "m1", "usage": {"input_tokens": 10}}},
            {"type": "assistant", "isSidechain": True, "message": {"model": "m2", "usage": {"input_tokens": 99}}},
            {"type": "assistant", "message": {"model": "m3", "usage": {"input_tokens": 12}}}]
    path = tmp_path / "s.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in rows) + "not json\n")
    real, parsed = json.loads, []
    monkeypatch.setattr(lean_resume_threshold.json, "loads", lambda line: parsed.append(line) or real(line))
    # One auto compaction at 7000; largest main-thread prompt is max(10, 12) = 12; last model m3.
    assert lean_resume_threshold._scan(path, lambda usage: usage["input_tokens"]) == ([7000], 12, "m3")
    # The compaction and the three assistant rows; not the user row, not the broken line.
    assert len(parsed) == 4


def _transcript(path, size):
    import json

    path.write_text(json.dumps({"type": "attachment", "timestamp": "2026-11-30T10:00:00Z", "attachment": {
        "type": "skill_listing", "isInitial": True, "skillCount": 3, "content": "x" * size}}, separators=(",", ":")) + "\n")
    os.utime(path, (1_700_000_000, 1_700_000_000))


def _records(tmp_path, path):
    cache = connector_cache.Cache(tmp_path, transcript_product.__file__)
    stat = path.stat()
    key = (path, stat.st_mtime_ns, stat.st_size)
    found = cache.get(*key)
    if found is None:
        fresh = transcript_product._read_events(path)
        cache.put(*key, fresh)
    cache.finish(True)
    return found


def test_connector_cache_returns_what_was_read(tmp_path):
    path = tmp_path / "s.jsonl"
    _transcript(path, 40)
    assert _records(tmp_path, path) is None
    assert _records(tmp_path, path) == transcript_product._read_events(path)
    assert transcript_product._read_events(path)["listings"][0][1:] == (40, 3)
    _transcript(path, 41)
    assert _records(tmp_path, path) is None


def test_connector_cache_survives_a_broken_file_and_stores_no_paths(tmp_path):
    path = tmp_path / "secret-project.jsonl"
    _transcript(path, 40)
    _records(tmp_path, path)
    stored = b"".join(p.read_bytes() for p in tmp_path.glob(connector_cache.NAME + "*"))
    assert b"secret-project" not in stored
    for p in tmp_path.glob(connector_cache.NAME + "*"):
        p.unlink()
    (tmp_path / connector_cache.NAME).write_bytes(b"not a database, not a database, not a database" * 40)
    assert _records(tmp_path, path) is None


def test_connector_cache_forgets_files_no_longer_listed(tmp_path):
    for name in ("a", "b"):
        _transcript(tmp_path / (name + ".jsonl"), 40)
    _records(tmp_path, tmp_path / "a.jsonl")
    _records(tmp_path, tmp_path / "b.jsonl")
    conn = sqlite3.connect(tmp_path / connector_cache.NAME)
    assert conn.execute("SELECT COUNT(*) FROM records").fetchone()[0] == 1
    conn.close()


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_connector_cache_is_owner_only(tmp_path):
    path = tmp_path / "s.jsonl"
    _transcript(path, 40)
    cache = connector_cache.Cache(tmp_path, transcript_product.__file__)
    stat = path.stat()
    cache.put(path, stat.st_mtime_ns, stat.st_size, transcript_product._read_events(path))
    cache._write()
    modes = {p.name: oct(p.stat().st_mode & 0o777) for p in tmp_path.glob(connector_cache.NAME + "*")}
    cache.close()
    assert len(modes) >= 1 and set(modes.values()) == {"0o600"}


def test_a_scan_cut_short_keeps_what_it_did_not_reach(tmp_path, monkeypatch):
    class Facade:
        SNAPSHOT_DIR = tmp_path
        CLAUDE_DIR = tmp_path

        @staticmethod
        def detect_runtime():
            return "claude"

        @staticmethod
        def _find_all_jsonl_files(days):
            return []

    closed_with = []
    monkeypatch.setattr(connector_cache.Cache, "finish", lambda self, complete, since_ns=None: closed_with.append(complete))
    for incomplete, forget in ((True, False), (False, True)):
        def scan(paths, cache=None, incomplete=incomplete, **kw):
            cache.used.add("k")
            return {"incomplete": incomplete}
        monkeypatch.setattr(transcript_product, "scan", scan)
        transcript_product.from_facade(Facade)
        assert closed_with.pop() is forget


def test_a_file_still_being_written_is_not_kept(tmp_path):
    import time

    path = tmp_path / "s.jsonl"
    _transcript(path, 40)
    os.utime(path, (time.time(), time.time()))
    assert _records(tmp_path, path) is None
    assert _records(tmp_path, path) is None


def test_lean_score_reruns_when_its_own_window_changes(tmp_path, monkeypatch):
    from datetime import datetime

    import lean_resume_carry

    path = tmp_path / "s.jsonl"
    path.write_text("{}\n")
    scored = []
    monkeypatch.setattr(lean_resume_carry, "_score_paths", lambda row, m: (path,))
    monkeypatch.setattr(lean_resume_carry, "_event_dt", lambda m, ts: datetime(2026, 11, 30))
    monkeypatch.setattr(lean_resume_carry, "_score_verified_event",
                        lambda row, m, tier, compactions: scored.append(list(compactions)) or len(scored))
    tier, row = {}, {"timestamp": "2026-11-30T00:00:00", "session_id": "s"}
    inside, outside = ("2026-11-20T00:00:00", 180000), ("2026-01-01T00:00:00", 150000)
    run_memo.begin(["pilot-report"])
    score = lambda history: lean_resume_carry._run_score(row, None, tier, history)  # noqa: E731
    assert score([inside]) == 1
    # 2026-01-01 is more than WINDOW_DAYS (60) before the event: same inputs.
    assert score([outside, inside]) == 1
    assert score([inside, ("2026-11-21T00:00:00", 190000)]) == 2
    path.write_text("{}\n{}\n")
    assert score([inside]) == 3
    assert len(scored) == 3
    assert compaction_survival.WINDOW_DAYS == 60


def test_a_superseded_database_state_is_released(tmp_path):
    db = tmp_path / "t.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE t(x)")
    conn.commit()
    run_memo.begin(["savings"])
    try:
        run_memo.conn_memo("rows", conn, "a", lambda: ["old"])
        conn.execute("INSERT INTO t VALUES (1)")
        conn.commit()
        assert run_memo.conn_memo("rows", conn, "b", lambda: ["new"]) == ["new"]
        assert list(run_memo._run.tables["rows"].values()) == [["new"]]
    finally:
        run_memo.end()
        conn.close()


def test_only_the_latest_request_window_is_held(tmp_path):
    db = tmp_path / "t.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE usage_request_claims(owner_hash, day, model, calls, cr, cc, cc_1h, cc_5m, inp)")
    conn.executemany("INSERT INTO usage_request_claims VALUES (1,?,'m',1,1,1,1,1,1)",
                     [("2026-01-01",), ("2026-01-02",)])
    conn.commit()
    from _measure import structural_value
    run_memo.begin(["savings"])
    try:
        for start, count in (("2026-01-01", 2), ("2026-01-02", 1), ("2026-01-01", 2)):
            rows = structural_value.load_requests(conn, start, "2026-01-31")
            assert len(rows) == count
            assert structural_value.load_requests(conn, start, "2026-01-31") is rows
            assert len(run_memo._run.tables["requests"]) == 1
    finally:
        run_memo.end()
        conn.close()


@pytest.mark.parametrize("leave", ["return", "exit", "raise"])
def test_a_second_command_and_a_library_call_see_fresh_values(tmp_path, monkeypatch, leave):
    import measure
    from _measure import cli, pricing
    flag = ["anthropic"]
    seen = []

    def savings(*_a, **_k):
        seen.append(pricing._load_pricing_tier())
        if leave == "exit":
            raise SystemExit(0)
        if leave == "raise":
            raise RuntimeError("fixture")

    monkeypatch.setitem(sys.modules, "measure", measure)
    monkeypatch.setattr(measure, "_read_config_flag", lambda *_: flag[0])
    monkeypatch.setattr(measure, "reexec_in_utf8_mode", lambda: None)
    monkeypatch.setattr(measure, "enforce_utf8_io", lambda: None)
    monkeypatch.setattr(measure, "_is_foreign_runtime", lambda: False)
    monkeypatch.setattr(measure, "savings_report", savings)
    monkeypatch.setattr(sys, "argv", ["measure.py", "savings"])
    tiers = list(measure.PRICING_TIERS)[:3]
    for flag[0] in tiers[:2]:
        try:
            cli.main()
        except (SystemExit, RuntimeError):
            pass
    flag[0] = tiers[2]
    assert seen == tiers[:2]
    assert pricing._load_pricing_tier() == tiers[2]
    assert run_memo._run is None


def test_uncommitted_rows_are_counted_by_activity_coverage(tmp_path):
    conn = sqlite3.connect(tmp_path / "t.db")
    conn.execute("CREATE TABLE t(x)")
    conn.commit()

    class Facade:
        TRENDS_DB = tmp_path / "t.db"

        @staticmethod
        def activity_coverage(c):
            return {"rows": c.execute("SELECT COUNT(*) FROM t").fetchone()[0], "nested": []}

    run_memo.begin(["savings"])
    try:
        assert run_memo.activity_coverage(Facade, conn)["rows"] == 0
        conn.execute("INSERT INTO t VALUES (1)")
        assert run_memo.activity_coverage(Facade, conn)["rows"] == 1
        conn.commit()
        run_memo.activity_coverage(Facade, conn)["nested"].append("caller")
        assert run_memo.activity_coverage(Facade, conn)["nested"] == []
    finally:
        run_memo.end()
        conn.close()


def test_a_caller_cannot_change_what_the_next_caller_gets(tmp_path):
    from _measure import counted_subagents, structural_value

    conn = sqlite3.connect(tmp_path / "t.db")
    conn.execute("CREATE TABLE usage_request_claims(owner_hash, day, model, calls, cr, cc, cc_1h, cc_5m, inp)")
    conn.execute("INSERT INTO usage_request_claims VALUES (1,'2026-01-01','m',1,1,1,1,1,1)")
    conn.commit()
    path = tmp_path / "s.jsonl"
    path.write_text("")

    class Facade:
        @staticmethod
        def _counted_candidate_events(_conn):
            return [["k", "u"]]

    def spoil(value):
        for change in (lambda: value.append("x"), lambda: value[0].append("x"), lambda: value.__setitem__(0, "x")):
            try:
                change()
            except (AttributeError, TypeError, IndexError):
                pass

    run_memo.begin(["savings"])
    try:
        for read in (lambda: structural_value.load_requests(conn, "2026-01-01", "2026-01-31"),
                     lambda: run_memo.candidate_events(Facade, conn),
                     lambda: counted_subagents._run_results(path, False)):
            before = [list(row) for row in read()]
            spoil(read())
            assert [list(row) for row in read()] == before
    finally:
        run_memo.end()
        conn.close()


def test_lean_scores_are_keyed_by_the_rates_not_their_address(monkeypatch):
    import lean_resume_carry

    monkeypatch.setattr(lean_resume_carry, "_score_paths", lambda row, m: ())
    monkeypatch.setattr(lean_resume_carry, "_event_dt", lambda m, ts: 1)
    monkeypatch.setattr(compaction_survival, "for_event", lambda *a: type("S", (), {"sizes": ()})())
    monkeypatch.setattr(lean_resume_carry, "_score_verified_event", lambda row, m, tier, c: {"rate": tier["rate"]})
    tier = {"rate": 1}
    run_memo.begin(["savings"])
    lean_resume_carry._run_score({}, None, tier, None)["rate"] = "changed by a caller"
    assert lean_resume_carry._run_score({}, None, tier, None) == {"rate": 1}
    tier["rate"] = 2  # the same object at the same address
    assert lean_resume_carry._run_score({}, None, tier, None) == {"rate": 2}


def test_a_nested_command_leaves_the_outer_run_intact(tmp_path):
    db = tmp_path / "t.db"
    sqlite3.connect(db).close()
    calls, compute = counter()

    @run_memo.closed_after
    def inner(args):
        run_memo.begin(args)
        return run_memo.memo("t", "k", compute)

    @run_memo.closed_after
    def outer():
        run_memo.begin(["savings"])
        run = run_memo._run
        first = run_memo.memo("t", "k", compute)
        run_memo.db_memo("d", db, None, lambda: 1)
        for args in (["pilot-report"], ["dashboard"], ["collect"], ["dashboard", "--serve"]):
            inner(args)
            assert run_memo._run is run
        assert run_memo.memo("t", "k", compute) == first
        run.watchers[str(db)][1].execute("SELECT 1")  # still open
        return run

    run = outer()
    assert len(calls) == 1
    assert run_memo._run is None
    with pytest.raises(sqlite3.ProgrammingError):
        run.watchers[str(db)][1].execute("SELECT 1")


def test_a_transcript_created_during_a_command_is_seen_by_the_next(tmp_path):
    folder = tmp_path / "-repo"
    folder.mkdir()
    (folder / "a.jsonl").write_text("")
    run_memo.begin(["savings"])
    assert [p.name for p in run_memo.project_transcripts(tmp_path, "a")] == ["a.jsonl"]
    (folder / "b.jsonl").write_text("")
    assert [p.name for p in run_memo.project_transcripts(tmp_path, "b")] == ["b.jsonl"]
    (folder / "a.jsonl").unlink()
    assert run_memo.project_transcripts(tmp_path, "a") == []
    run_memo.end()
    run_memo.begin(["savings"])
    assert [p.name for p in run_memo.project_transcripts(tmp_path, "b")] == ["b.jsonl"]
