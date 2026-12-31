"""Regression tests for Read delivery across resets and concurrent hooks."""
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from read_delivery_fixture import success
from test_delta_negative_savings_guard import SCRIPTS
from test_delta_reread_after_external_change import SESSION, _make
from no_wait import NO_WAIT_S


@pytest.fixture
def hook(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(tmp_path))
    monkeypatch.setenv("TOKEN_OPTIMIZER_RUNTIME", "claude")
    import read_cache
    from session_store import SessionStore

    monkeypatch.setattr(read_cache, "SNAPSHOT_DIR", tmp_path)
    monkeypatch.setattr(read_cache, "CACHE_DIR", tmp_path / "read-cache")
    monkeypatch.setattr(read_cache, "TRENDS_DB", tmp_path / "trends.db")
    monkeypatch.setitem(sys.modules, "measure", None)
    store = SessionStore(SESSION, snapshot_dir=tmp_path)
    monkeypatch.setattr(read_cache, "_make_store", lambda sid: store)
    path, _ = _make(tmp_path)
    payload = {"tool_name": "Read", "tool_use_id": "first", "session_id": SESSION,
               "tool_input": {"file_path": str(path)}}
    yield read_cache, store, str(path), payload
    store.close()


def baseline(hook):
    cache, store, path, payload = hook
    from read_delivery import confirm_read
    cache.handle_read(payload, "block", True)
    confirm_read(success(payload), store)
    assert store.get_file_entry(path)["ranges_seen"] == [[0, 0]]


@pytest.mark.parametrize("flag", ["interrupted", "isTruncated"])
def test_outer_failure_blocks_confirmation(hook, flag):
    cache, store, path, payload = hook
    from read_delivery import confirm_read
    cache.handle_read(payload, "block", True)
    confirm_read(dict(success(payload), **{flag: True}), store)
    assert store.get_file_entry(path)["ranges_seen"] == []


def test_partial_read_never_inherits_legacy_coverage(hook, capsys):
    cache, store, path, payload = hook
    from read_delivery import confirm_read
    baseline(hook)
    entry = store.get_file_entry(path)
    entry["pending_read"] = "legacy"
    store.upsert_file_entry(path, entry)
    part = dict(payload, tool_use_id="part", tool_input={"file_path": path, "limit": 1})
    cache.handle_read(part, "block", True)
    confirm_read(success(part), store)
    assert store.get_file_entry(path)["ranges_seen"] == [[0, 1]]
    cache.handle_read(dict(payload, tool_use_id="full"), "block", True)
    assert not capsys.readouterr().out


def test_idless_late_result_across_reset(hook, capsys):
    cache, store, path, payload = hook
    from read_delivery import confirm_read
    payload.pop("tool_use_id")
    cache.handle_read(payload, "block", True)
    late = success(payload)
    store.reset_context_state()
    cache.handle_read(payload, "block", True)
    confirm_read(late, store)
    confirm_read(dict(success(payload), is_error=True), store)
    cache.handle_read(dict(payload, tool_use_id="retry"), "block", True)
    assert not capsys.readouterr().out
    assert store.get_file_entry(path)["ranges_seen"] == []


@pytest.mark.parametrize("agent", [False, True])
def test_failed_reset_does_not_consume_boundary(hook, monkeypatch, tmp_path, capsys, agent):
    cache, store, path, payload = hook
    baseline(hook)
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text('{"type":"system","subtype":"compact_boundary","uuid":"reset-1"}\n')
    request = dict(payload, transcript_path=str(transcript), tool_use_id="after")
    if agent:
        request["agent_id"] = SESSION

    def busy():
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patch:
        patch.setattr(store, "clear_file_entries" if agent else "reset_context_state", busy)
        cache.handle_read(request, "block", True)
    assert not capsys.readouterr().out
    assert store.get_meta(cache._COMPACT_SCAN_META_KEY) is None
    cache.handle_read(dict(request, tool_use_id="next"), "block", True)
    assert not capsys.readouterr().out
    assert store.get_reset_epoch() == 1
    assert store.get_file_entry(path)["ranges_seen"] == []
    assert not cache._scan_for_compaction(store, str(transcript))


def test_simultaneous_duplicate_cannot_credit_twice(hook, monkeypatch, capsys):
    cache, store, path, payload = hook
    baseline(hook)
    duplicate = dict(payload, tool_use_id="duplicate")
    write = store.upsert_file_entry

    def race(*a, **kw):
        monkeypatch.setattr(store, "upsert_file_entry", write)
        cache.handle_read(duplicate, "block", True)
        return write(*a, **kw)

    monkeypatch.setattr(store, "upsert_file_entry", race)
    cache.handle_read(duplicate, "block", True)
    assert len(capsys.readouterr().out.splitlines()) == 1
    with sqlite3.connect(cache.TRENDS_DB) as conn:
        assert conn.execute("SELECT count(*) FROM savings_events WHERE tokens_saved>0").fetchone() == (1,)


def test_pre_cannot_restore_already_debited_recovery(hook, monkeypatch, capsys):
    cache, store, path, payload = hook
    from read_delivery import confirm_read
    baseline(hook)
    cache.handle_read(dict(payload, tool_use_id="deny"), "block", True)
    assert json.loads(capsys.readouterr().out)["hookSpecificOutput"]["permissionDecision"] == "deny"
    first = dict(payload, tool_use_id="retry")
    second = dict(payload, tool_use_id="overlap")
    cache.handle_read(first, "block", True)
    write = store.upsert_file_entry

    def race(*a, **kw):
        monkeypatch.setattr(store, "upsert_file_entry", write)
        confirm_read(success(first), store)
        return write(*a, **kw)

    monkeypatch.setattr(store, "upsert_file_entry", race)
    cache.handle_read(second, "block", True)
    confirm_read(success(second), store)
    assert not store.get_file_entry(path)["recovery"]
    with sqlite3.connect(cache.TRENDS_DB) as conn:
        assert conn.execute("SELECT count(*) FROM savings_events WHERE tokens_saved<0").fetchone() == (1,)


def test_bad_ticket_cannot_stall_current_or_replayed_savings(hook, tmp_path):
    cache, _, _, _ = hook
    import read_savings
    directory = tmp_path / "read-savings-pending"
    event = {"timestamp": "2026-12-20", "session": SESSION, "uuid": SESSION, "origin": "local",
             "model": "unknown", "unjoinable": 0, "rows": [["structure_map", 77, "ok"]]}
    for bad in ("bad\udcff", {}, ["wrong"]):
        read_savings._enqueue(directory, dict(event, rows=[["structure_map", 4, bad]]))
    read_savings._enqueue(directory, dict(event, rows=[["structure_map", 2**64, "bad integer"]]))
    read_savings._enqueue(directory, event)
    assert cache._log_savings_event("structure_map", 88, SESSION, "current")
    with sqlite3.connect(cache.TRENDS_DB) as conn:
        assert conn.execute("SELECT tokens_saved FROM savings_events ORDER BY id").fetchall() == [(88,), (77,)]
    assert not list(directory.glob("*.json"))


def test_read_retry_cost_is_counted_once(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(tmp_path))
    import measure
    import read_cache
    import delta_serve
    db = tmp_path / "trends.db"
    monkeypatch.setattr(read_cache, "TRENDS_DB", db)
    assert read_cache._log_savings_event("codemap_outline", 800, SESSION, "file")
    delta_serve.reconcile('["codemap_outline",800,200]', "file", SESSION, read_cache._log_savings_event)
    with sqlite3.connect(db) as conn:
        assert sorted(row[3] for row in measure._counted_candidate_events(conn)) == [-1000, 800]


def test_preview_full_retry_above_snapshot_cap(hook, tmp_path):
    cache, store, _, payload = hook
    from read_delivery import confirm_read, pending, MAX_SNAPSHOT
    path = tmp_path / "huge.txt"
    path.write_bytes(b"x" * (MAX_SNAPSHOT + 1))
    payload["tool_input"]["file_path"] = str(path)
    entry = {"recovery": '["big_read_preview",2000,120]',
             "pending_read": pending("first", 0, 0, path.stat())}
    store.upsert_file_entry(str(path), entry)
    post = success(payload)
    confirm_read(dict(post, tool_response="x"), store)
    assert store.get_file_entry(str(path))["recovery"]
    confirm_read(post, store)
    confirm_read(post, store)
    assert not store.get_file_entry(str(path))["recovery"]
    with sqlite3.connect(cache.TRENDS_DB) as conn:
        assert conn.execute("SELECT tokens_saved FROM savings_events").fetchall() == [(-2120,)]


def test_locked_followup_is_accounted_before_resolution(hook):
    cache, store, path, _ = hook
    import codemap_ledger as ledger
    now = time.time()
    eid = ledger.log_lookup("show", 100, [(path, 2000)], now=now)
    assert eid
    with sqlite3.connect(cache.TRENDS_DB) as writer:
        writer.execute("BEGIN IMMEDIATE")
        start = time.monotonic()
        ledger.note_read(path, now=now + 10)
        assert time.monotonic() - start < NO_WAIT_S
        writer.rollback()
        result = ledger.resolve_pending(now=now + 700)
        assert result["resolved"] == 1
        assert result["avoided_tokens"] == result["booked"] == 0
        assert writer.execute("SELECT reads_after FROM codemap_events WHERE id=?", (eid,)).fetchone() == (1,)
        assert writer.execute("SELECT path FROM codemap_reads WHERE event_id=?", (eid,)).fetchall() == [(path,)]


def _outline_fixture(hook, monkeypatch, tmp_path):
    cache, store, path, payload = hook
    import codemap_index as ci
    source = Path(path)
    source.write_text("def currentx():\n    return 1\n" + "# pad this module for outline eligibility\n" * 300)
    baseline(hook)
    monkeypatch.setattr(cache, "_summarize_redundant_read", lambda *a, **kw: (None, "low_confidence"))
    monkeypatch.setattr(ci, "reread_outline_enabled", lambda: True)
    monkeypatch.setattr(ci, "find_project_root", lambda p: tmp_path)
    monkeypatch.setattr(ci, "index_path", lambda root: tmp_path / "index.db")
    return source, ci.CodeIndex.open(tmp_path)


def test_outline_binds_to_confirmed_bytes(hook, monkeypatch, tmp_path, capsys):
    cache, _, _, payload = hook
    source, index = _outline_fixture(hook, monkeypatch, tmp_path)
    try:
        import codemap_index as ci
        stale = ci.parse_file(source, tmp_path, source=source.read_text().replace("currentx", "obsolete"))
        index._store(index.rel(source), source.stat(), stale)
        index.conn.commit()
        assert index.outline(index.rel(source))[0][0] == "obsolete"
        cache.handle_read(dict(payload, tool_use_id="again"), "soft_block", True)
        ctx = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
        assert "def currentx" in ctx and "obsolete" not in ctx
    finally:
        index.close()


def _real_store(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(tmp_path))
    import read_cache
    import session_store
    monkeypatch.setattr(session_store, "SNAPSHOT_DIR", tmp_path)
    monkeypatch.setitem(read_cache.SessionStore.__init__.__globals__, "SNAPSHOT_DIR", tmp_path)
    monkeypatch.setattr(read_cache, "SNAPSHOT_DIR", tmp_path)
    monkeypatch.setattr(read_cache, "CACHE_DIR", tmp_path / "read-cache")
    monkeypatch.setattr(read_cache, "TRENDS_DB", tmp_path / "trends.db")
    return read_cache


def _waited(locked, free):
    """Time a lock added. A Windows disk alone can take longer than the limit, so there the same call without a lock is taken off."""
    print(f"locked {locked:.3f} s, free {free:.3f} s")
    return locked - free if os.name == "nt" else locked


def test_hook_deadline_includes_cold_store_and_locked_index(monkeypatch, tmp_path, capsys):
    cache = _real_store(monkeypatch, tmp_path)
    path, _ = _make(tmp_path)
    took = {}
    # The best of three with a lock: on a busy machine one call can lose time to other programs.
    for number, lock in enumerate((False, True, True, True)):
        session = SESSION[:-1] + str(number)
        store = cache._make_store(session)
        payload = {"tool_name": "Read", "tool_use_id": "first", "session_id": session,
                   "tool_input": {"file_path": str(path)}}
        _, index = _outline_fixture((cache, store, str(path), payload), monkeypatch, tmp_path)
        store.close()
        try:
            if lock:
                index.conn.execute("BEGIN IMMEDIATE")
            start = time.monotonic()
            cache.handle_read(dict(payload, tool_use_id="second"), "soft_block", True)
            took[lock] = min(time.monotonic() - start, took.get(lock, 60))
            result = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
            assert "def currentx" in result["additionalContext"]
        finally:
            index.close()
    assert _waited(took[True], took[False]) < 0.060


def test_locked_session_init_never_waits(monkeypatch, tmp_path, capsys):
    cache = _real_store(monkeypatch, tmp_path)
    store = cache._make_store(SESSION)
    path, _ = _make(tmp_path)
    store.db_path.parent.mkdir(parents=True, exist_ok=True)
    import session_store_guard
    connect = session_store_guard.connect
    waits = []

    def observe(store, timeout):
        waits.append(timeout)
        return connect(store, timeout)

    monkeypatch.setattr(session_store_guard, "connect", observe)
    with sqlite3.connect(store.db_path) as writer:
        writer.execute("BEGIN EXCLUSIVE")
        start = time.monotonic()
        cache.handle_read({"tool_name": "Read", "session_id": SESSION,
                           "tool_input": {"file_path": str(path)}}, "block", True)
        assert time.monotonic() - start < NO_WAIT_S
        assert waits and not any(waits)
        assert not capsys.readouterr().out


def test_locked_session_start_defers_clear(monkeypatch, tmp_path, capsys):
    cache = _real_store(monkeypatch, tmp_path)
    path, _ = _make(tmp_path)

    def clear(session):
        start = time.monotonic()
        cache.handle_clear_compacted({"session_id": session}, True)
        return time.monotonic() - start

    other = SESSION[:-1] + "0"
    for session in (other, SESSION):
        store = cache._make_store(session)
        store.upsert_file_entry(str(path), {"ranges_seen": [[0, 0]]})
        store.close()
    free = clear(other)
    with sqlite3.connect(store.db_path) as writer:
        writer.execute("BEGIN IMMEDIATE")
        # The best of three: on a busy machine one call can lose time to other programs.
        assert _waited(min(clear(SESSION) for _ in range(3)), free) < 0.060
        writer.rollback()
    fresh = cache._make_store(SESSION)
    try:
        assert fresh.get_file_entry(str(path)) is None
        assert fresh.get_reset_epoch() >= 1
    finally:
        fresh.close()


@pytest.mark.parametrize("runner", [False, True])
def test_preview_retry_reaches_post_hook(hook, tmp_path, monkeypatch, runner):
    """The wrapper and the standalone hook must both accept the preview's full result."""
    from read_delivery import pending
    cache, store, _, payload = hook
    path = tmp_path / "large.log"
    path.write_bytes(b"x" * (6 * 1024 * 1024))
    payload["tool_input"]["file_path"] = str(path)
    store.upsert_file_entry(str(path), {"recovery": '["big_read_preview",2000,120]',
                                       "pending_read": pending("first", 0, 0, path.stat())})
    monkeypatch.setenv("TOKEN_OPTIMIZER_BIG_NONCODE_READ", "1")
    command = [sys.executable, str(SCRIPTS / "context_intel.py")]
    if runner:
        command = [sys.executable, "-c", (
            f"import sys; sys.path[:0] = [{str(SCRIPTS.parents[2] / 'hooks')!r}, {str(SCRIPTS)!r}]; "
            "import posttooluse_runner as post; payload = post._read_hook_input(); "
            "post._install_shared_stdin(payload); post._sub_context_intel(payload)"
        )]
    proc = subprocess.run(command, input=json.dumps(success(payload)), text=True, capture_output=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    assert store.get_file_entry(str(path))["recovery"] == "", proc.stderr
    with sqlite3.connect(cache.TRENDS_DB) as db:
        assert db.execute("SELECT tokens_saved FROM savings_events").fetchall() == [(-2120,)]


def test_deferred_reset_fences_an_already_open_writer(hook, monkeypatch, tmp_path, capsys):
    cache, store, path, payload = hook
    baseline(hook)
    stale = store.get_file_entry(path)
    epoch = store.get_reset_epoch()
    with sqlite3.connect(store.db_path) as writer, monkeypatch.context() as patch:
        writer.execute("BEGIN IMMEDIATE")
        patch.setattr(cache, "_make_store",
                      lambda sid: cache.SessionStore(sid, snapshot_dir=tmp_path, busy_timeout_ms=0))
        cache.handle_clear_compacted({"session_id": SESSION}, True)
        writer.rollback()
    assert store.upsert_file_entry(path, stale, expected_reset_epoch=epoch) is False
    assert store.get_file_entry(path) is None
    cache.handle_read(dict(payload, tool_use_id="after"), "block", True)
    assert not capsys.readouterr().out


def test_codemap_non_unicode_filename_cannot_stall_resolution(hook):
    import codemap_ledger as ledger
    now = time.time()
    invalid = "name-\udcff.py"
    assert ledger.log_lookup("show", 100, [(invalid, 2000), ("unread.py", 900)], now=now)
    assert ledger.note_read(invalid, now=now + 10)
    result = ledger.resolve_pending(now=now + 700)
    assert result["resolved"] == 1
    assert result["avoided_tokens"] == 900
    assert result["booked"] == 800
