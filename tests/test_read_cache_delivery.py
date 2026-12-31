"""A Read may only reuse bytes already delivered to this session."""
import json
import os
import sqlite3
import sys
import time

import pytest

from test_delta_reread_after_external_change import SESSION, _make, _read
from test_delta_negative_savings_guard import SCRIPTS, _get_file_entry, _run_read_cache
from no_wait import NO_WAIT_S


def test_empty_coverage_stays_empty_while_legacy_offsets_survive(monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    import read_cache
    for row, expected in [
        ({"ranges_seen": [], "offset": 0, "limit": 0}, []),
        ({"offset": 10, "limit": 4}, [[10, 4]]),
        ({"offset": 0, "limit": 0}, [[0, 0]]),
        ({}, []),
    ]:
        read_cache._ensure_entry_defaults(row)
        assert row["ranges_seen"] == expected


def test_restored_mtime_is_not_proof_of_delivery(tmp_path):
    path, lines = _make(tmp_path)
    _read(tmp_path, path, 1)
    stat = path.stat()
    path.write_text("".join(lines).replace("func_20", "func_XX"))
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    assert path.stat().st_size == stat.st_size
    assert _read(tmp_path, path, 2).get("permissionDecision") != "deny"


def test_partial_then_edit_does_not_cover_full_file(tmp_path):
    path, lines = _make(tmp_path)
    _read(tmp_path, path, 1, offset=1, limit=10)
    path.write_text("".join(lines) + "# edited\n")
    edit = {
        "hookEventName": "PostToolUse", "tool_name": "Edit",
        "tool_input": {"file_path": str(path)}, "session_id": SESSION,
    }
    result = _run_read_cache(tmp_path, ["--quiet", "--invalidate"], edit)
    assert result.returncode == 0, result.stderr
    assert _get_file_entry(tmp_path, SESSION, str(path))["ranges_seen"] == []
    assert _read(tmp_path, path, 2).get("permissionDecision") != "deny"


def test_range_does_not_discharge_delta_debt(tmp_path):
    path, lines = _make(tmp_path)
    env = {"TOKEN_OPTIMIZER_RUNTIME": "claude"}
    _read(tmp_path, path, 1, extra_env=env)
    lines[101] = "    value_25 = 'external change'\n"
    path.write_text("".join(lines))
    assert _read(tmp_path, path, 2, extra_env=env)["permissionDecision"] == "deny"
    assert _read(tmp_path, path, 3, extra_env=env, offset=1, limit=5).get("permissionDecision") != "deny"
    assert _read(tmp_path, path, 4, extra_env=env).get("permissionDecision") != "deny"
    with sqlite3.connect(tmp_path / "trends.db") as conn:
        rows = conn.execute(
            "SELECT event_type, tokens_saved FROM savings_events WHERE event_type LIKE 'delta_read%' ORDER BY id"
        ).fetchall()
    assert [kind for kind, _ in rows] == ["delta_read", "delta_read_reread"]
    assert rows[0][1] == rows[1][1] > 0


@pytest.mark.parametrize("response", [None, {"is_error": True}, {"file": {"content": "partial"}}])
def test_only_a_matching_success_commits_coverage(tmp_path, response):
    path, _ = _make(tmp_path)
    payload = {"tool_name": "Read", "hookEventName": "PreToolUse", "tool_use_id": "miss",
               "session_id": SESSION, "tool_input": {"file_path": str(path)}}
    assert _run_read_cache(tmp_path, ["--quiet"], payload).returncode == 0
    if response is not None:
        post = dict(payload, hookEventName="PostToolUse", tool_response=response)
        assert _run_read_cache(tmp_path, ["--quiet"], post).returncode == 0
    assert _get_file_entry(tmp_path, SESSION, str(path))["ranges_seen"] == []
    assert _read(tmp_path, path, 2).get("permissionDecision") != "deny"
    assert _get_file_entry(tmp_path, SESSION, str(path))["ranges_seen"] == [[0, 0]]


def test_range_then_full_replaces_delta_base_including_reversions(tmp_path):
    path, lines = _make(tmp_path)
    _read(tmp_path, path, 1)
    original = lines[101]
    lines[101] = "    value_25 = 'temporary'\n"
    path.write_text("".join(lines))
    _read(tmp_path, path, 2, offset=100, limit=6)
    assert _read(tmp_path, path, 3).get("permissionDecision") != "deny"
    lines[101] = original
    lines[201] = "    value_50 = 'newest'\n"
    path.write_text("".join(lines))
    delta = _read(tmp_path, path, 4)["additionalContext"]
    assert "temporary" in delta and original.strip() in delta and "newest" in delta


def test_second_change_cannot_replace_required_full_retry(tmp_path):
    path, lines = _make(tmp_path)
    env = {"TOKEN_OPTIMIZER_RUNTIME": "claude"}
    _read(tmp_path, path, 1, extra_env=env)
    lines[5] = "    value_1 = 'other'\n"
    path.write_text("".join(lines))
    delta = _read(tmp_path, path, 2, extra_env=env)
    assert delta["permissionDecision"] == "deny"
    assert _get_file_entry(tmp_path, SESSION, str(path))["consecutive_denials"] == 1
    lines[5] = "    value_1 = 'changed again'\n"
    path.write_text("".join(lines))
    assert _read(tmp_path, path, 3, extra_env=env).get("permissionDecision") != "deny"
    with sqlite3.connect(tmp_path / "trends.db") as db:
        rows = dict(db.execute("SELECT event_type, tokens_saved FROM savings_events"))
    assert rows["delta_read"] == rows["delta_read_reread"]
    assert rows["read_retry_cost"] < 0


@pytest.mark.parametrize("mode", ["warn", "shadow"])
def test_observation_never_substitutes_changed_content(tmp_path, mode):
    path, lines = _make(tmp_path)
    env = {"TOKEN_OPTIMIZER_READ_CACHE_MODE": mode}
    _read(tmp_path, path, 1, extra_env=env)
    lines[5] = "    value_1 = 'other'\n"
    path.write_text("".join(lines))
    for n in (2, 3):
        assert _read(tmp_path, path, n, extra_env=env).get("permissionDecision") != "deny"
    assert not (tmp_path / "trends.db").exists()


def test_busy_read_savings_replay_once(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    import read_cache
    import read_savings
    database = tmp_path / "trends.db"
    monkeypatch.setattr(read_cache, "SNAPSHOT_DIR", tmp_path)
    monkeypatch.setattr(read_cache, "TRENDS_DB", database)
    monkeypatch.setitem(sys.modules, "measure", None)
    with sqlite3.connect(database) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("BEGIN IMMEDIATE")
        waits, connect = [], sqlite3.connect
        with monkeypatch.context() as patch:
            def opened(*args, **kwargs):
                waits.append(kwargs.get("timeout"))
                return connect(*args, **kwargs)
            patch.setattr(sqlite3, "connect", opened)
            started = time.monotonic()
            assert not read_cache._log_savings_event("delta_read", 75, SESSION, "file", compression=(100, 25, "Read:file"))
            assert time.monotonic() - started < NO_WAIT_S
        # The clock allows more on Windows, so the code must also ask for no wait at all.
        assert waits and set(waits) == {0}
        ticket, = (tmp_path / "read-savings-pending").glob("*.json")
        writer.rollback()
        # Simulate interruption after commit but before unlink.
        with monkeypatch.context() as patch:
            def interrupted(*args, **kwargs):
                raise OSError("interrupted")
            patch.setattr(type(ticket), "unlink", interrupted)
            assert read_savings.publish(database, read_cache._SAVINGS_SCHEMA, read_cache._ensure_savings_columns)
        assert ticket.exists()
        assert read_savings.publish(database, read_cache._SAVINGS_SCHEMA, read_cache._ensure_savings_columns)
        assert not ticket.exists()
        assert writer.execute("SELECT tokens_saved FROM savings_events").fetchall() == [(75,)]
        assert writer.execute("SELECT original_tokens, compressed_tokens FROM compression_events").fetchall() == [(100, 25)]


def test_contended_hook_emits_decision_and_replays_on_plain_allow(tmp_path, monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    import read_cache
    from read_delivery import confirm_read
    from read_delivery_fixture import success
    from session_store import SessionStore
    from token_estimate import estimate_tokens

    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(tmp_path))
    monkeypatch.setenv("TOKEN_OPTIMIZER_RUNTIME", "claude")
    monkeypatch.setattr(read_cache, "SNAPSHOT_DIR", tmp_path)
    monkeypatch.setattr(read_cache, "CACHE_DIR", tmp_path / "read-cache")
    monkeypatch.setattr(read_cache, "TRENDS_DB", tmp_path / "trends.db")
    store = SessionStore(SESSION, snapshot_dir=tmp_path)
    monkeypatch.setattr(read_cache, "_make_store", lambda sid: store)
    path, lines = _make(tmp_path)
    payload = {"tool_name": "Read", "tool_use_id": "a", "session_id": SESSION,
               "tool_input": {"file_path": str(path)}}
    read_cache.handle_read(payload, "block", True)
    confirm_read(success(payload), store)
    assert store.get_file_entry(str(path))["ranges_seen"] == [[0, 0]]
    lines[101] = "    value_25 = 'locked writer'\n"
    path.write_text("".join(lines))
    with sqlite3.connect(read_cache.TRENDS_DB) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("BEGIN IMMEDIATE")
        started = time.monotonic()
        read_cache.handle_read(dict(payload, tool_use_id="b"), "block", True)
        elapsed = time.monotonic() - started
        result = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
        assert elapsed < NO_WAIT_S
        assert result["permissionDecision"] == "deny"
        assert "locked writer" in result["additionalContext"]
        writer.rollback()
        retry = dict(payload, tool_use_id="c")
        read_cache.handle_read(retry, "block", True)
        assert not capsys.readouterr().out
        overhead = estimate_tokens(result["permissionDecisionReason"]) + estimate_tokens(result["additionalContext"])
        rows = writer.execute("SELECT event_type,tokens_saved FROM savings_events").fetchall()
        assert rows == [("delta_read", estimate_tokens(path.read_text()) - overhead)]
        confirm_read(dict(success(retry), tool_use_id="a"), store)
        confirm_read(dict(success(retry), is_error=True), store)
        assert store.get_file_entry(str(path))["recovery"]
        confirm_read(success(retry), store)
        confirm_read(success(retry), store)
        assert not store.get_file_entry(str(path))["recovery"]
        rows = writer.execute("SELECT event_type,tokens_saved FROM savings_events ORDER BY id").fetchall()
        assert rows[1:] == [("delta_read_reread", rows[0][1]), ("read_retry_cost", -overhead)]
    store.close()


def test_tiny_and_ranged_reads_cannot_claim_whole_file_savings(tmp_path):
    path, _ = _make(tmp_path)
    env = {"TOKEN_OPTIMIZER_READ_CACHE_MODE": "block"}
    for n in (1, 2):
        assert not _read(tmp_path, path, n, extra_env=env, offset=1, limit=1)
    tiny = tmp_path / "tiny.json"
    tiny.write_text('{"ok":true}')
    for n in (3, 4):
        assert not _read(tmp_path, tiny, n, extra_env=env)
    assert not (tmp_path / "trends.db").exists()
