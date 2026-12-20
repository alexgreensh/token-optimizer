"""Read regressions with competing hooks and interrupted delivery."""
import json
import sqlite3
import time
from contextlib import nullcontext
from datetime import datetime, timezone
from pathlib import Path

import pytest

from read_delivery_fixture import success
from test_mcp_recovery_contract import hooks as mcp_hooks
from test_read_cache_integrity import baseline, hook


def test_interrupted_codex_delta_never_covers_new_bytes(hook, monkeypatch, capsys):
    import runtime_env
    cache, store, path, payload = hook
    monkeypatch.setenv("TOKEN_OPTIMIZER_RUNTIME", "codex")
    runtime_env.detect_runtime.cache_clear()
    monkeypatch.setattr(runtime_env, "is_cowork", lambda: False)
    assert not cache.delta_serve.host_requires_successful_read()
    monkeypatch.setenv("TOKEN_OPTIMIZER_READ_CACHE_DELTA", "1")
    baseline(hook)
    source = Path(path)
    source.write_text(source.read_text().replace("value_25 =", "value_25 = 42 +"))
    attempted, during = [], []

    def broken(decision, reason, diff):
        attempted.append(diff)
        during.append(store.get_file_entry(path)["ranges_seen"])
        raise BrokenPipeError

    with monkeypatch.context() as patch:
        patch.setattr(cache, "_emit_pretool_response", broken)
        cache.handle_read(dict(payload, tool_use_id="delta"), "block", True)
    assert len(attempted) == 1 and "42 +" in attempted[0]
    assert during == [[]]
    cache.handle_read(dict(payload, tool_use_id="again"), "block", True)
    assert not capsys.readouterr().out
    assert not store.get_file_entry(path)["ranges_seen"]
    assert not cache.TRENDS_DB.exists() or not _events(cache)


def test_reset_queued_during_guarded_insert(hook, tmp_path, monkeypatch, capsys):
    cache, store, path, payload = hook
    baseline(hook)
    insert = store._insert_file_entry
    markers = []

    def race(conn, *args):
        insert(conn, *args)
        assert conn.in_transaction
        with monkeypatch.context() as patch:
            patch.setattr(cache, "_make_store",
                          lambda sid: cache.SessionStore(sid, snapshot_dir=tmp_path, busy_timeout_ms=0))
            cache.handle_clear_compacted(payload, True)
        markers.extend(store.db_path.with_suffix(".resets").glob("*.pending"))

    with monkeypatch.context() as patch:
        patch.setattr(store, "_insert_file_entry", race)
        cache.handle_read(dict(payload, tool_use_id="racing"), "block", True)
    assert markers
    assert not capsys.readouterr().out
    assert not cache.TRENDS_DB.exists() or not _events(cache)
    cache.handle_read(dict(payload, tool_use_id="fresh"), "block", True)
    assert not capsys.readouterr().out
    assert store.get_reset_epoch() >= 1


def test_interrupted_gated_delta_never_charges_retry(hook, monkeypatch, capsys):
    from read_delivery import confirm_read
    cache, store, path, payload = hook
    monkeypatch.setenv("TOKEN_OPTIMIZER_READ_CACHE_DELTA", "1")
    baseline(hook)
    source = Path(path)
    source.write_text(source.read_text().replace("value_25 =", "value_25 = 42 +"))
    attempted = []

    def broken(decision, reason, diff):
        attempted.append(diff)
        raise BrokenPipeError

    with monkeypatch.context() as patch:
        patch.setattr(cache, "_emit_pretool_response", broken)
        cache.handle_read(dict(payload, tool_use_id="delta"), "block", True)
    assert len(attempted) == 1 and "42 +" in attempted[0]
    retry = dict(payload, tool_use_id="again")
    cache.handle_read(retry, "block", True)
    assert not capsys.readouterr().out
    confirm_read(success(retry), store)
    assert not cache.TRENDS_DB.exists() or not _events(cache)


def test_codex_delta_commits_coverage_in_two_transactions(hook, monkeypatch, capsys):
    import runtime_env
    cache, store, path, payload = hook
    monkeypatch.setenv("TOKEN_OPTIMIZER_RUNTIME", "codex")
    runtime_env.detect_runtime.cache_clear()
    monkeypatch.setattr(runtime_env, "is_cowork", lambda: False)
    monkeypatch.setenv("TOKEN_OPTIMIZER_READ_CACHE_DELTA", "1")
    baseline(hook)
    source = Path(path)
    source.write_text(source.read_text().replace("value_25 =", "value_25 = 42 +"))
    sql = []
    store._connect().set_trace_callback(sql.append)
    cache.handle_read(dict(payload, tool_use_id="delta"), "block", True)
    store._connect().set_trace_callback(None)
    assert "42 +" in json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
    assert store.get_file_entry(path)["ranges_seen"] == [[0, 0]]
    assert sum(stmt.startswith("BEGIN") for stmt in sql) <= 2


def test_contended_marker_excludes_old_archive(hook, tmp_path, monkeypatch):
    import session_store
    from _measure import context_reset_marker
    from refetch_guard import _within_window
    cache, store, path, payload = hook
    baseline(hook)
    sid = payload["session_id"]
    when = datetime.now(timezone.utc)
    stamp = when.isoformat()
    assert _within_window(stamp, when.timestamp(), session_store.context_reset_at(sid))
    with monkeypatch.context() as patch:
        patch.setattr(context_reset_marker, "_exclusive", lambda *a, **k: nullcontext(False))
        cache.handle_clear_compacted(payload, True)
    assert store.get_file_entry(path) is None
    boundary = session_store.context_reset_at(sid)
    assert not _within_window(stamp, when.timestamp() + 1, boundary)
    session_store.mark_context_reset(sid, tmp_path, wait=False)
    assert session_store.context_reset_at(sid) >= boundary


def test_archive_pair_is_invalid_immediately_on_contended_clear(mcp_hooks, hook, tmp_path, monkeypatch):
    import refetch_guard
    import session_store
    from _measure import context_reset_marker
    cache, _, _, payload = hook
    sid = payload["session_id"]
    monkeypatch.setattr(refetch_guard, "context_reset_at", lambda s: session_store.context_reset_at(s, tmp_path))
    repeat = "[Same result as the previous identical call"
    assert not mcp_hooks(sid=sid, tid="first")["updatedMCPToolOutput"].startswith(repeat)
    assert mcp_hooks(sid=sid, tid="second")["updatedMCPToolOutput"].startswith(repeat)
    assert "permissionDecision" not in mcp_hooks(sid=sid, pre=True)
    with monkeypatch.context() as patch:
        patch.setattr(context_reset_marker, "_exclusive", lambda *a, **k: nullcontext(False))
        cache.handle_clear_compacted(payload, True)
        assert not mcp_hooks(sid=sid, tid="third")["updatedMCPToolOutput"].startswith(repeat)
    assert "permissionDecision" not in mcp_hooks(sid=sid, pre=True)


@pytest.mark.parametrize("post", [False, True])
def test_archive_busy_has_zero_wait(hook, monkeypatch, tmp_path, capsys, post):
    import archive_result as archive
    _, _, _, payload = hook
    timeouts = []

    class Busy:
        def __init__(self, path, **options):
            timeouts.append(options["acquire_timeout"])

        def acquire(self):
            return False

    monkeypatch.setattr(archive, "LeaseLock", Busy)
    monkeypatch.setattr(archive, "_archive_dir_for_session", lambda sid: tmp_path / "tool-archive" / sid)
    content = "row\n" * (archive._ARCHIVE_THRESHOLD // 4 + 1)
    if post:
        monkeypatch.setattr(archive, "read_stdin_hook_input", lambda n: dict(payload, tool_response=content))
        archive.archive_result(quiet=True)
    else:
        assert archive.archive_original(content, payload["session_id"], "first", "Read") is None
    assert not capsys.readouterr().out
    assert timeouts == [0]


def test_compaction_without_newline(hook, tmp_path, capsys):
    cache, store, path, payload = hook
    baseline(hook)
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text('{"type":"system","subtype":"compact_boundary","uuid":"last"}')
    request = dict(payload, transcript_path=str(transcript), tool_use_id="after")
    cache.handle_read(request, "block", True)
    assert not capsys.readouterr().out
    assert store.get_reset_epoch() == 1
    assert store.get_file_entry(path)["ranges_seen"] == []
    with transcript.open("a") as stream:
        stream.write("\n")
    assert not cache._scan_for_compaction(store, str(transcript))


def _full_retry(hook, capsys):
    cache, store, path, payload = hook
    baseline(hook)
    cache.handle_read(dict(payload, tool_use_id="deny"), "block", True)
    assert json.loads(capsys.readouterr().out)["hookSpecificOutput"]["permissionDecision"] == "deny"
    _, credit, overhead = json.loads(store.get_file_entry(path)["recovery"])
    retry = dict(payload, tool_use_id="retry")
    cache.handle_read(retry, "block", True)
    assert not capsys.readouterr().out
    return success(retry), [credit, -(credit + overhead)]


def _events(cache):
    with sqlite3.connect(cache.TRENDS_DB) as db:
        return [r[0] for r in db.execute("SELECT tokens_saved FROM savings_events ORDER BY id")]


@pytest.mark.parametrize("slice_first", [True, False])
def test_slice_does_not_erase_full_retry(hook, capsys, slice_first):
    from read_delivery import confirm_read
    cache, store, path, payload = hook
    full, expected = _full_retry(hook, capsys)
    part = dict(payload, tool_use_id="slice", tool_input={"file_path": path, "limit": 1})
    cache.handle_read(part, "block", True)
    assert not capsys.readouterr().out
    results = [success(part), full]
    for result in results if slice_first else reversed(results):
        confirm_read(result, store)
    confirm_read(full, store)
    store.reset_context_state()
    assert _events(cache) == expected


def test_busy_post_replays_retry_before_reset(hook, monkeypatch, tmp_path, capsys):
    import context_intel
    cache, store, path, payload = hook
    full, expected = _full_retry(hook, capsys)
    monkeypatch.setattr(context_intel, "read_stdin_hook_input", lambda *a, **k: full)
    monkeypatch.setattr(context_intel, "SessionStore",
                        lambda sid, **kw: cache.SessionStore(sid, snapshot_dir=tmp_path, **kw))
    with sqlite3.connect(store.db_path) as writer:
        writer.execute("BEGIN IMMEDIATE")
        context_intel.handle_post_tool_use()
        context_intel.handle_post_tool_use()
        writer.rollback()
    assert store.get_file_entry(path)["recovery"]
    store.reset_context_state()
    assert store.get_file_entry(path) is None
    assert _events(cache) == expected
    context_intel.handle_post_tool_use()
    assert _events(cache) == expected


def test_overlapping_full_retries_debit_even_if_newest_fails(hook, capsys):
    from read_delivery import confirm_read
    cache, store, path, payload = hook
    full, expected = _full_retry(hook, capsys)
    another = dict(payload, tool_use_id="another")
    cache.handle_read(another, "block", True)
    confirm_read(dict(success(another), interrupted=True), store)
    assert _events(cache) == expected[:1]
    confirm_read(full, store)
    assert _events(cache) == expected
    assert not store.get_file_entry(path)["recovery"]


def test_busy_both_databases_debit_once_across_attempts(hook, tmp_path, capsys):
    from read_delivery import confirm_read
    cache, store, path, payload = hook
    full, expected = _full_retry(hook, capsys)
    post = cache.SessionStore(payload["session_id"], snapshot_dir=tmp_path, busy_timeout_ms=0)
    try:
        with sqlite3.connect(store.db_path) as session, sqlite3.connect(cache.TRENDS_DB) as trends:
            session.execute("BEGIN IMMEDIATE")
            trends.execute("BEGIN IMMEDIATE")
            confirm_read(full, post)
            confirm_read(full, post)
            session.rollback()
            trends.rollback()
    finally:
        post.close()
    again = dict(payload, tool_use_id="next")
    cache.handle_read(again, "block", True)
    assert _events(cache) == expected
    assert not capsys.readouterr().out
    confirm_read(success(again), store)
    assert not store.get_file_entry(path)["recovery"]
    assert _events(cache) == expected


def test_normalized_preview_debits_only_complete_response(hook, tmp_path):
    from read_delivery import MAX_SNAPSHOT, confirm_read, pending
    cache, store, _, payload = hook
    source = tmp_path / "big.log"
    source.write_bytes((b"x" * 1024 + b"\r\n") * 1024)
    assert source.stat().st_size > MAX_SNAPSHOT
    payload["tool_input"]["file_path"] = str(source)
    store.upsert_file_entry(str(source), {"recovery": '["big_read_preview",2000,120]',
                                         "pending_read": pending("first", 0, 0, source.stat())})
    text = source.read_text()
    confirm_read(dict(payload, tool_response=text[:-2]), store)
    assert store.get_file_entry(str(source))["recovery"]
    confirm_read(dict(payload, tool_response=text), store)
    assert not store.get_file_entry(str(source))["recovery"]
    assert _events(cache) == [-2120]


def test_busy_delta_receipt_survives_edit(hook, tmp_path, capsys, monkeypatch):
    from read_delivery import confirm_read
    cache, store, path, payload = hook
    monkeypatch.setenv("TOKEN_OPTIMIZER_READ_CACHE_DELTA", "1")
    baseline(hook)
    source = Path(path)
    source.write_text(source.read_text().replace("value_25 =", "value_25 = 42 +"))
    cache.handle_read(dict(payload, tool_use_id="delta"), "block", True)
    assert "42 +" in capsys.readouterr().out
    _, credit, cost = json.loads(store.get_file_entry(path)["recovery"])
    retry = dict(payload, tool_use_id="retry")
    cache.handle_read(retry, "block", True)
    post = cache.SessionStore(payload["session_id"], snapshot_dir=tmp_path, busy_timeout_ms=0)
    try:
        with sqlite3.connect(store.db_path) as writer:
            writer.execute("BEGIN IMMEDIATE")
            confirm_read(success(retry), post)
            writer.rollback()
    finally:
        post.close()
    assert _events(cache) == [credit, credit, -cost]
    source.write_text(source.read_text() + "# edited\n")
    cache.handle_invalidate(dict(payload, tool_name="Edit"), True)
    again = dict(payload, tool_use_id="after-edit")
    cache.handle_read(again, "block", True)
    assert not capsys.readouterr().out
    confirm_read(success(again), store)
    assert _events(cache) == [credit, credit, -cost]


@pytest.mark.parametrize("other", [0, 500])
def test_late_codemap_ticket_corrects_its_batch_once(hook, monkeypatch, other):
    import codemap_ledger as ledger
    import read_savings
    cache, _, path, _ = hook
    now = time.time()
    eid = ledger.log_lookup("show", 100, [(path, 2000)], now=now)
    assert eid
    if other:
        assert ledger.log_lookup("show", 100, [("unread.py", other)], now=now)
    held = []
    with monkeypatch.context() as patch:
        patch.setattr(read_savings, "_enqueue", lambda *args: held.append(args))
        assert ledger.note_read(path, now=now + 600)
        first = ledger.resolve_pending(now=now + 601)
    assert first["booked"] == (2300 if other else 1900)
    assert len(held) == 1
    for n in range(2):
        read_savings._enqueue(*held[0])
        ledger.resolve_pending(now=now + 602 + n)
        assert _events(cache) == [first["booked"], -2000 if other else -1900]
    with sqlite3.connect(cache.TRENDS_DB) as db:
        assert db.execute("SELECT reads_after, avoided_tokens FROM codemap_events WHERE id=?",
                          (eid,)).fetchone() == (1, 0)


def test_codemap_correction_failure_preserves_ticket(hook, monkeypatch):
    import codemap_ledger as ledger
    import read_savings
    cache, _, path, _ = hook
    now = time.time()
    eid = ledger.log_lookup("show", 100, [(path, 2000)], now=now)
    assert ledger.resolve_pending(now=now + 601)["booked"] == 1900
    read_savings._enqueue(ledger._pending_path().parent / "followups",
                          {"ids": [eid], "ts": now + 1, "path": path})
    with monkeypatch.context() as patch:
        patch.setattr(ledger, "_book_savings", lambda *args, **kwargs: False)
        assert ledger.resolve_pending(now=now + 602)["booked"] == 0
    assert _events(cache) == [1900]
    assert ledger.resolve_pending(now=now + 603)["booked"] == -1900
    assert _events(cache) == [1900, -1900]
