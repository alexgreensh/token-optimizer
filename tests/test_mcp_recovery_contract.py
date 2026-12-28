"""MCP replacements must resolve to the exact result even after later calls."""
import io
import itertools
import json
import os
import shlex
import sqlite3
import subprocess
import sys
from contextlib import redirect_stdout
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import archive_result as archive
import refetch_fingerprint as fingerprint
import refetch_guard as guard

TOOL = "mcp__docs__version"
SESSION = "3c43ab11-12bb-41c3-8ad1-3e39d22bb920"
BODY = "line of output\n" * 700 + "FINAL"


@pytest.fixture
def hooks(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TOKEN_OPTIMIZER_RUNTIME", "claude")
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(tmp_path))
    monkeypatch.setattr(archive, "SNAPSHOT_DIR", tmp_path)
    monkeypatch.setattr(archive, "TRENDS_DB", tmp_path / "trends.db")
    monkeypatch.setattr(guard, "resolve_snapshot_dir", lambda: tmp_path)
    monkeypatch.setattr(guard, "context_reset_at", lambda sid: 0)

    def run(response=BODY, tid="call", sid=SESSION, pre=False, **extra):
        event = dict(tool_name=TOOL, tool_input={}, tool_use_id=tid, session_id=sid, tool_response=response)
        event.update(extra)
        module = guard if pre else archive
        monkeypatch.setattr(module, "read_stdin_hook_input", lambda size: event)
        out = io.StringIO()
        with redirect_stdout(out):
            if pre:
                guard.refetch_guard()
            else:
                archive.archive_result(quiet=True)
        return json.loads(out.getvalue() or "{}").get("hookSpecificOutput", {})

    return run


@pytest.mark.parametrize("response", [
    {"content": [{"type": "text", "text": BODY}], "isError": True},
    {"content": [{"type": "text", "text": BODY}], "nextCursor": "more"},
    {"content": [{"type": "text", "text": BODY}], "structuredContent": {"status": 1}},
    [{"type": "text", "text": BODY}, {"type": "resource", "resource": {"blob": "AA=="}}],
    {"type": "text", "text": BODY, "annotations": {"priority": 1}},
    {"content": [{"type": "text", "text": BODY}], "cursor": "more"},
    [{"type": "text", "text": BODY}, {"type": "text", "text": "second"}],
    {"error": BODY},
    {"blob": BODY},
    BODY + "\x00",
])
def test_no_lossy_replacement(hooks, response):
    assert "updatedMCPToolOutput" not in hooks(response)


def test_search_checks_the_full_pinned_snapshot(hooks, tmp_path):
    import hashlib
    from visibility_rule import index_matches

    key = command(hooks(BODY))[5]
    roots = [tmp_path / "tool-archive"]
    row = dict(tool_use_id=key, output_hash=hashlib.sha256(BODY.encode()).hexdigest()[:16])
    assert index_matches(roots, SESSION, row)
    prefix = hashlib.sha256(BODY[:10000].encode()).hexdigest()[:16]
    assert not index_matches(roots, SESSION, dict(row, output_hash=prefix))
    path = roots[0] / SESSION / (key + ".json")
    data = json.loads(path.read_text())
    data["host_key"] = "another-call"
    path.write_text(json.dumps(data))
    assert not index_matches(roots, SESSION, row)


def test_new_exemption_overrides_old_pair(hooks, monkeypatch):
    for tid in ("first", "second"):
        assert "updatedMCPToolOutput" in hooks(tid=tid)
    assert repeated(hooks)
    monkeypatch.setenv("TOKEN_OPTIMIZER_ARCHIVE_EXEMPT_TOOLS", "mcp__docs__*")
    assert not repeated(hooks)


def test_reset_invalidates_pair_for_punctuated_session(hooks, tmp_path, monkeypatch):
    import session_store
    sid = "thread:123"
    monkeypatch.setattr(guard, "context_reset_at", lambda s: session_store.context_reset_at(s, tmp_path))
    for tid in ("first", "second"):
        command(hooks(sid=sid, tid=tid))
    assert repeated(hooks, sid=sid)
    session_store.mark_context_reset(sid, tmp_path)
    assert not repeated(hooks, sid=sid)


@pytest.mark.parametrize("failure", ["unavailable", "locked", "transcript"])
def test_clear_invalidates_refetch_even_if_store_fails(hooks, tmp_path, monkeypatch, failure):
    import read_cache
    import session_store

    sid = "thread:123"
    monkeypatch.setattr(guard, "context_reset_at", lambda s: session_store.context_reset_at(s, tmp_path))
    for tid in ("first", "second"):
        command(hooks(sid=sid, tid=tid))
    assert repeated(hooks, sid=sid)

    store = session_store.SessionStore(sid, tmp_path, busy_timeout_ms=0)
    store._connect()
    monkeypatch.setattr(read_cache, "SNAPSHOT_DIR", tmp_path)
    monkeypatch.setattr(read_cache, "_make_store", lambda s: None if failure == "unavailable" else store)
    monkeypatch.setenv("TOKEN_OPTIMIZER_CLEAR_COMPACTED_BUSY_TIMEOUT", "0")
    during_failure = []
    defer = store.defer_context_reset

    def queue(strict):
        during_failure.append(hooks(sid=sid, pre=True))
        defer(strict)

    monkeypatch.setattr(store, "defer_context_reset", queue)
    with sqlite3.connect(store.db_path) as writer:
        writer.execute("BEGIN IMMEDIATE")
        if failure == "transcript":
            transcript = tmp_path / "session.jsonl"
            transcript.write_text(json.dumps({"type": "system", "subtype": "compact_boundary"}) + "\n")
            source = tmp_path / "file.txt"
            source.write_text("read me")
            read_cache.handle_read(dict(session_id=sid, transcript_path=str(transcript),
                                        tool_input={"file_path": str(source)}), "warn", quiet=True)
        else:
            read_cache.handle_clear_compacted({"session_id": sid}, quiet=True)
        if failure == "locked":
            assert during_failure == [{"hookEventName": "PreToolUse"}]
        assert not repeated(hooks, sid=sid)
    store.close()


def _legacy_pair(root, response):
    from datetime import datetime, timedelta, timezone
    directory = root / "tool-archive" / SESSION
    directory.mkdir(parents=True)
    with (directory / "manifest.jsonl").open("w") as manifest:
        for tid in ("old_prior", "old"):
            (directory / (tid + ".json")).write_text(json.dumps({"response": response}))
            manifest.write(json.dumps(dict(
                tool_name=TOOL, tool_use_id=tid, tokens_est=2400,
                args_hash=fingerprint.tool_fingerprint(TOOL, {}), agent="",
                timestamp=(datetime.now(timezone.utc) - timedelta(seconds=2)).isoformat(),
            )) + "\n")


def test_changed_first_observation_invalidates_legacy_refetch(hooks, tmp_path):
    _legacy_pair(tmp_path, "a" * 8192)
    assert repeated(hooks, response="a" * 8192)
    assert not hooks("changed")
    assert not repeated(hooks, response="a" * 8192)


def test_legacy_refetch_checks_only_matching_observations(hooks, tmp_path):
    body = "a" * 8192
    _legacy_pair(tmp_path, body)
    assert not hooks("different query", tool_input={"q": 2})
    assert repeated(hooks, response=body)
    assert not fingerprint.observe(tmp_path, TOOL, fingerprint.tool_fingerprint(TOOL, {}), body)
    assert repeated(hooks, response=body)


def test_legacy_refetch_requires_current_savings(hooks, tmp_path):
    _legacy_pair(tmp_path, "漢" * 8192)
    assert not repeated(hooks, response="漢" * 8192)


def test_changed_result_under_lock_invalidates_pair(hooks, tmp_path):
    for tid in ("first", "second"):
        command(hooks(tid=tid))
    assert repeated(hooks)
    with sqlite3.connect(tmp_path / "mcp-live.sqlite3") as writer:
        writer.execute("BEGIN IMMEDIATE")
        assert not hooks("changed")
    assert not repeated(hooks)
    assert fingerprint.learned(tmp_path, TOOL)
    assert not hooks(tid="after-release")
    with sqlite3.connect(tmp_path / "mcp-live.sqlite3") as reader:
        assert reader.execute("SELECT tool FROM live").fetchall() == [(TOOL,)]


def test_contention_alone_does_not_permanently_disable_a_static_tool(hooks, tmp_path):
    command(hooks(tid="one"))
    with sqlite3.connect(tmp_path / "mcp-live.sqlite3") as writer:
        writer.execute("BEGIN IMMEDIATE")
        assert not hooks(tid="missed")
    command(hooks(tid="two"))
    assert repeated(hooks)


@pytest.mark.parametrize("bounded", [True, False])
def test_expand_rejects_same_length_corruption(hooks, tmp_path, bounded):
    argv = command(hooks())
    path = tmp_path / "tool-archive" / SESSION / (argv[5] + ".json")
    path.write_text(path.read_text().replace("FINAL", "OTHER"))
    proc = subprocess.run(argv if bounded else argv[:-2], text=True, capture_output=True, timeout=60)
    assert proc.returncode != 0
    assert "line of output" not in proc.stdout


@pytest.mark.parametrize("length,expected", [(5400, False), (8191, False), (8192, True)])
def test_legacy_pair_must_meet_current_minimum(tmp_path, length, expected):
    from test_media_and_live_state_guards import _archive_dir, _repeat, _seed_manifest
    _seed_manifest(tmp_path, TOOL, {}, "old", age_seconds=2)
    for name in ("old", "old_prior"):
        (_archive_dir(tmp_path) / (name + ".json")).write_text(json.dumps({"response": "a" * length}))
    assert _repeat(tmp_path, TOOL, {}, response="a" * length) is expected


def test_three_identical_windows_charge_all_rendered_output(hooks, tmp_path):
    import time
    from _measure import mcp_archive_tripwire as tripwire
    from token_estimate import estimate_tokens
    argv = command(hooks("a" * 8192))
    outputs = [expand(argv) for _ in range(3)]
    db = tmp_path / "trends.db"
    # Complete a sample with 19 other small gains. Only this result is expanded.
    for i in range(tripwire.SAMPLE_SIZE - 1):
        tripwire.record(db, TOOL, SESSION, str(i), 1)
    assert tripwire.decide(db, TOOL, now=time.time() + tripwire.WINDOW + 1)
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT reexpanded FROM mcp_archive_net_demotions WHERE tool=?",
                            (TOOL,)).fetchone() == (sum(map(estimate_tokens, outputs)),)
        assert conn.execute("SELECT count(*) FROM savings_events WHERE event_type='tool_archive_reexpand'").fetchone() == (1,)


def test_writer_lock_cannot_reenable_demoted_tool(hooks, tmp_path):
    from _measure import mcp_archive_tripwire as tripwire
    db = tmp_path / "trends.db"
    tripwire.record(db, TOOL, SESSION, "old", 1)
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO mcp_archive_net_demotions VALUES (?,1,20,1,1,1)", (TOOL,))
        conn.commit()
        assert tripwire.decide(db, TOOL)
        conn.execute("BEGIN IMMEDIATE")
        assert tripwire.decide(db, TOOL)
        assert not tripwire.decide(db, TOOL, active=False)
        assert not hooks()
    assert tripwire.decide(db, TOOL)


def test_tripwire_counts_ledger_debits_after_locked_expands(tmp_path):
    from datetime import datetime
    from _measure import mcp_archive_tripwire as tripwire

    db = tmp_path / "trends.db"
    keys = [f"item{i}" for i in range(tripwire.SAMPLE_SIZE)]
    for key in keys:
        tripwire.record(db, TOOL, SESSION, key, 1200, now=1000)
    with sqlite3.connect(db) as writer:
        writer.execute("BEGIN IMMEDIATE")
        for key in keys:
            tripwire.record_expand(db, SESSION, key, now=1100, rendered="a" * 8192)
        assert writer.execute("SELECT count(*) FROM mcp_archive_expand_calls").fetchone() == (0,)
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE savings_events(timestamp TEXT, event_type TEXT, session_id TEXT, "
                     "detail TEXT, tokens_saved INTEGER)")
        for sid, stamp, key in ([(SESSION, 1101, k) for k in keys] +
                                [("other", 1101, keys[0]), (SESSION, 999, keys[0]), (SESSION, 1101, "item100")]):
            conn.execute("INSERT INTO savings_events VALUES (?, 'tool_archive_reexpand', ?, ?, 2483)",
                         (datetime.fromtimestamp(stamp).isoformat(), sid, f"{key} ({TOOL})"))
    assert tripwire.decide(db, TOOL, now=1400)
    with sqlite3.connect(db) as conn:
        overhead = sum(tripwire.expand_call_overhead(k, SESSION) for k in keys)
        assert conn.execute("SELECT archived, reexpanded, overhead FROM mcp_archive_net_demotions "
                            "WHERE tool=?", (TOOL,)).fetchone() == (24000, 49660, overhead)


def test_tripwire_slow_ledger_never_commits_partial_decision(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from _measure import mcp_archive_tripwire as tripwire

    db = tmp_path / "trends.db"
    for i in range(tripwire.SAMPLE_SIZE):
        tripwire.record(db, TOOL, SESSION, str(i), 1000, now=1000)
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE savings_events(timestamp TEXT, event_type TEXT, session_id TEXT, "
                     "detail TEXT, tokens_saved INTEGER)")
        conn.executemany("INSERT INTO savings_events(session_id) VALUES (?)", [("other",)] * 1000)
    with monkeypatch.context() as patch:
        import itertools
        patch.setattr(tripwire, "time", SimpleNamespace(monotonic=itertools.count().__next__))
        assert tripwire.decide(db, TOOL, now=1400)
        assert not tripwire.decide(db, TOOL, active=False, now=1400)
    assert not tripwire.decide(db, TOOL, now=1400)
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM mcp_archive_net_demotions").fetchone() == (0,)


def test_zero_timeout_archive_lease_skips_sharing_retry(tmp_path, monkeypatch):
    import hook_runtime
    path = tmp_path / "session.qlease"
    owner = hook_runtime.LeaseLock(path, acquire_timeout=0, durable=False)
    assert owner.acquire()
    owner.release()
    attempts, sleeps = [], []

    def sharing_violation(source, target):
        attempts.append(source)
        raise PermissionError("sharing violation")

    monkeypatch.setattr(hook_runtime.os, "rename", sharing_violation)
    monkeypatch.setattr(hook_runtime.time, "sleep", sleeps.append)
    contender = hook_runtime.LeaseLock(path, acquire_timeout=0, durable=False)
    assert not contender.acquire()
    assert not sleeps
    assert attempts == [str(path)]


def _full_delivery(tid):
    return json.dumps({"message": {"content": [
        {"type": "tool_result", "tool_use_id": tid, "content": BODY}]}}) + "\n"


def test_repeat_credit_is_the_preview_less_the_pointer(hooks, tmp_path):
    """A byte-identical repeat stays one tool_archive event: the preview's own saving
    plus the preview it did not show, less the pointer. The verifier records the
    pointer that was actually delivered, and no denial credit or debit is booked."""
    import math
    transcript = tmp_path / "session.jsonl"
    transcript.write_text("")
    first, second = (hooks(tid=t, transcript_path=str(transcript))["updatedMCPToolOutput"]
                     for t in ("call1", "call2"))
    assert not first.startswith(REPEAT) and second.startswith(REPEAT)
    with sqlite3.connect(tmp_path / "trends.db") as conn:
        rows = conn.execute("SELECT event_type, tokens_saved FROM savings_events ORDER BY id").fetchall()
        pointers = dict(conn.execute("SELECT tool_use_id, pointer_chars FROM archive_verifications"))
    assert [kind for kind, _ in rows] == ["tool_archive", "tool_archive"]
    assert rows[1][1] - rows[0][1] == math.ceil(len(first) / 3.3) - math.ceil(len(second) / 3.3)
    assert pointers == {"call1": len(first), "call2": len(second)}
    assert expand(command({"updatedMCPToolOutput": second})[:-2]) == BODY


@pytest.mark.parametrize("worker", [True, False])
@pytest.mark.parametrize("stale_first", [True, False])
def test_stale_transcript_cannot_starve_new_verification(hooks, tmp_path, worker, stale_first):
    import archive_verify

    current = tmp_path / "current.jsonl"
    stale = tmp_path / "stale.jsonl"
    for path in ((stale, current) if stale_first else (current, stale)):
        path.write_text("")
        command(hooks(tid="first" if path == current else "stale", transcript_path=str(path)))
    current.write_text(_full_delivery("first"))
    db = tmp_path / "trends.db"
    if worker:
        assert archive_verify.verify(db, SESSION) == 1
    else:
        command(hooks(tid="next", transcript_path=str(current)))
    with sqlite3.connect(db) as conn:
        verdicts = dict(conn.execute("SELECT tool_use_id, verdict FROM archive_verifications"))
        assert verdicts["first"] == "full"
        assert verdicts["stale"] is None


def test_mcp_verification_shares_inline_limit_across_transcripts(hooks, tmp_path, monkeypatch):
    import archive_verify
    paths = [tmp_path / f"{i}.jsonl" for i in range(3)]
    for path in paths:
        path.write_text("")
        command(hooks(tid=path.stem, transcript_path=str(path)))
    for path in paths:
        path.write_text(_full_delivery(path.stem))
    assert all(path.stat().st_size < archive_verify.INLINE_BYTES for path in paths)
    assert sum(path.stat().st_size for path in paths) > archive_verify.INLINE_BYTES
    jobs = []
    monkeypatch.setattr(archive_verify, "defer", lambda db, sid: jobs.append(sid))
    command(hooks(tid="next", transcript_path=str(paths[-1])))
    assert jobs == [SESSION]
    with sqlite3.connect(tmp_path / "trends.db") as conn:
        rows = dict(conn.execute("SELECT tool_use_id, verdict FROM archive_verifications"))
        assert rows == {"0": None, "1": "full", "2": "full", "next": None}


def test_repeat_pointer_recovers_exactly_for_qualified_session(hooks):
    sid = "thread:123"
    command(hooks(tid="first", sid=sid))
    second = hooks(tid="host:second", sid=sid)["updatedMCPToolOutput"]
    assert second.startswith(REPEAT)
    argv = command({"updatedMCPToolOutput": second})
    assert argv[argv.index("--session") + 1] == fingerprint.archive_session(sid, "claude")
    assert expand(argv[:-2]) == BODY


def test_verification_never_scans_large_transcript_or_waits_on_hooks(hooks, tmp_path, monkeypatch):
    import archive_verify
    import spawn_utils
    transcript = tmp_path / "large.jsonl"
    transcript.write_text(" " * 1000000 + "\n" + json.dumps({"message": {"content": [
        {"type": "tool_result", "tool_use_id": "first", "content": BODY}]}}) + "\n")
    command(hooks(tid="first", transcript_path=str(transcript)))
    scans, waits = [], []
    jobs = []
    connect = sqlite3.connect

    def checked_connect(db, *args, **kw):
        waits.append(kw.get("timeout"))
        return connect(db, *args, **kw)

    monkeypatch.setattr(sqlite3, "connect", checked_connect)
    monkeypatch.setattr(spawn_utils, "spawn_detached", lambda argv, **opts: jobs.append((argv, opts)))
    monkeypatch.setattr(archive_verify, "_tail_results", lambda *args: scans.append(args) or {})
    command(hooks(tid="second", transcript_path=str(transcript)))
    assert repeated(hooks)
    assert not scans
    assert waits and all(wait == 0 for wait in waits)
    (argv, handles), = jobs
    assert all(handles[name] == subprocess.DEVNULL for name in ("stdin", "stdout", "stderr"))
    subprocess.run(argv, check=True, timeout=60)
    with connect(tmp_path / "trends.db") as conn:
        assert conn.execute("SELECT verdict FROM archive_verifications WHERE tool_use_id='first'").fetchone() == ("full",)


def test_upgrade_prices_old_and_new_expands_once(tmp_path):
    from datetime import datetime
    from _measure import mcp_archive_tripwire as tripwire
    from token_estimate import estimate_tokens
    db = tmp_path / "trends.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE mcp_archive_expand_calls(session TEXT, archive_id TEXT, created REAL)")
        conn.execute("CREATE TABLE savings_events(timestamp TEXT, event_type TEXT, session_id TEXT, detail TEXT, tokens_saved INTEGER)")
        conn.execute("INSERT INTO mcp_archive_expand_calls VALUES (?, 'old', 1100)", (SESSION,))
        for stamp in (1101, 1201):
            conn.execute("INSERT INTO savings_events VALUES (?, 'tool_archive_reexpand', ?, 'old', 50)",
                         (datetime.fromtimestamp(stamp).isoformat(), SESSION))
    for key in ["old"] + [str(i) for i in range(tripwire.SAMPLE_SIZE - 1)]:
        tripwire.record(db, TOOL, SESSION, key, 5, now=1000)
    tripwire.record_expand(db, SESSION, "old", now=1200, rendered=BODY)
    assert tripwire.decide(db, TOOL, now=1400)
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT reexpanded FROM mcp_archive_net_demotions").fetchone() == (50 + estimate_tokens(BODY),)


def test_mcp_publication_never_forces_temporary_files_to_disk(hooks, monkeypatch):
    syncs = []
    monkeypatch.setattr(os, "fsync", syncs.append)
    command(hooks())
    assert not syncs


def test_recovery_hint_starts_bounded(hooks):
    hint = hooks()["updatedMCPToolOutput"]
    assert "expand " in hint and "--lines" in hint
    assert hint.count("measure.py") == 1


def test_exemption_applies_to_legacy_manifest_without_learning_history(tmp_path, monkeypatch):
    from test_media_and_live_state_guards import _repeat, _seed_manifest
    tool = "mcp__github__get_file_contents"
    _seed_manifest(tmp_path, tool, {}, "bare", age_seconds=2)
    assert not _repeat(tmp_path, tool, {}, tool_use_id="t1")
    assert _repeat(tmp_path, tool, {}, tool_use_id="t2", TOKEN_OPTIMIZER_ARCHIVE_EXEMPT_DEFAULTS="off")
    assert not _repeat(tmp_path, tool, {}, tool_use_id="t3", TOKEN_OPTIMIZER_ARCHIVE_EXEMPT_DEFAULTS="off",
                       TOKEN_OPTIMIZER_ARCHIVE_EXEMPT_TOOLS="mcp__github__*")


def test_a_new_session_cannot_spend_capacity_reserved_by_another(hooks, tmp_path, monkeypatch):
    monkeypatch.setenv("TOKEN_OPTIMIZER_ARCHIVE_RETENTION_MAX_FILES", "5")
    argv = command(hooks())
    assert not hooks(sid="other-session")
    assert not (tmp_path / "tool-archive" / "other-session" / "manifest.jsonl").exists()
    archive.cleanup_old_archives()
    assert expand(argv[:-2]) == BODY


def test_ambiguous_plugin_roots_disable_refetch(hooks, tmp_path, monkeypatch):
    import plugin_env
    command(hooks(tid="first"))
    argv = command(hooks(tid="second"))
    sibling = tmp_path / "other-identity"
    directory = sibling / "tool-archive" / SESSION
    directory.mkdir(parents=True)
    (directory / (argv[5] + ".json")).write_text('{"response":"wrong"}')
    monkeypatch.setattr(plugin_env, "snapshot_dir_candidates", lambda: [sibling, tmp_path])
    assert not hooks(tid="second")
    assert not repeated(hooks)


def test_long_recovery_path_can_erase_savings(monkeypatch):
    from _measure.mcp_archive_tripwire import replacement_for
    monkeypatch.setattr(fingerprint, "recovery_command", lambda *args: "x" * 4000)
    assert replacement_for("x" * 8192, "call", SESSION, "claude", False, None) is None


def command(result):
    return shlex.split(result["updatedMCPToolOutput"].splitlines()[-2])


REPEAT = "[Same result as the previous identical call"
_REPEATS = itertools.count()


def repeated(hooks, **kw):
    """Run the identical call once more. The pre-call guard never denies; True when the
    model gets the short repeat pointer instead of a second copy of the result."""
    assert "permissionDecision" not in hooks(pre=True, **{k: v for k, v in kw.items() if k == "sid"})
    out = hooks(tid=f"repeat{next(_REPEATS)}", **kw).get("updatedMCPToolOutput", "")
    return out.startswith(REPEAT)


def expand(argv):
    proc = subprocess.run(argv, text=True, encoding="utf-8", capture_output=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout


def test_duplicate_ids_recover_exact_bodies_across_sessions_and_arguments(hooks):
    bodies = [BODY + "A", BODY + "B", BODY + "C"]
    commands = [command(hooks(body, tid="-sensor", sid=sid, tool_input={"q": i}))
                for i, (sid, body) in enumerate(zip(("abc", SESSION, SESSION), bodies))]
    assert len({c[c.index("expand") + 1] for c in commands}) == 3
    for argv, body in zip(commands, bodies):
        assert argv[2:5] == ["--runtime", "claude", "expand"]
        assert "--session" in argv and not argv[5].startswith("-")
        assert argv[-2] == "--lines"
        assert expand(argv[:-2]) == body
    window = expand(commands[0])
    assert "line of output" in window and "FINAL" not in window and len(window) < len(BODY)


def test_single_line_is_really_bounded(hooks):
    body = "x" * 2000 + "MIDDLE" + "y" * 9000
    argv = command(hooks({"content": [{"type": "text", "text": body}], "isError": False}))
    assert argv[-4:] == ["--start", "1536", "--chars", "1200"]
    window = expand(argv)
    assert "MIDDLE" in window and len(window) < len(body)
    assert expand(argv[:-4]) == body


@pytest.mark.parametrize("action", ["corrupt", "missing", "same-length", "live", "demote", "live-env"])
def test_invalid_latest_evidence_never_revives_older_pair(hooks, tmp_path, monkeypatch, action):
    for key in ("first", "second", "latest"):
        result = hooks(tid=key)
    assert result["updatedMCPToolOutput"].startswith(REPEAT)
    argv = command(result)
    path = tmp_path / "tool-archive" / SESSION / (argv[5] + ".json")
    if action == "live":
        assert not hooks("changed")
    elif action == "live-env":
        monkeypatch.setenv("TOKEN_OPTIMIZER_LIVE_STATE_TOOLS", TOOL)
    elif action == "demote":
        from _measure import mcp_archive_tripwire
        mcp_archive_tripwire._connect(tmp_path / "trends.db").close()  # it makes its tables when first needed
        with sqlite3.connect(tmp_path / "trends.db") as db:
            db.execute("INSERT INTO mcp_archive_net_demotions VALUES (?,1,20,1,1,1)", (TOOL,))
            assert db.execute("SELECT tool FROM mcp_archive_net_demotions").fetchone() == (TOOL,)
    elif action == "same-length":
        path.write_text(path.read_text().replace("FINAL", "OTHER"))
    elif action == "corrupt":
        path.write_text("{")
    else:
        path.unlink()
    assert not repeated(hooks)


@pytest.mark.parametrize("fault", ["disk-full", "corrupt", "missing-cli", "redacted", "error"])
def test_no_pointer_or_credit_on_loss(hooks, monkeypatch, tmp_path, fault):
    actual_write = archive._atomic_write_json

    def broken_write(path, data):
        if path.suffix == ".json":
            if fault == "disk-full":
                raise OSError(28, "full")
            data = '{"response":"wrong"}'
        actual_write(path, data)

    if fault == "missing-cli":
        monkeypatch.setattr(fingerprint, "measure_py_path", lambda: str(tmp_path / "measure.py"))
    elif fault == "redacted":
        monkeypatch.setattr(archive, "_redact_credentials", lambda value, **kw: value.replace("FINAL", "*****"))
    elif fault != "error":
        monkeypatch.setattr(archive, "_atomic_write_json", broken_write)
    monkeypatch.setattr(archive, "_log_savings_event", lambda *a, **kw: pytest.fail("unearned credit"))
    assert not hooks(is_error=fault == "error")
    assert "permissionDecision" not in hooks(pre=True)


def test_cursor_bridge_uses_installed_measure_locator(hooks, monkeypatch, tmp_path):
    bridge = tmp_path / "plugin"
    bridge.mkdir()
    monkeypatch.setattr(fingerprint, "__file__", str(bridge / "refetch_fingerprint.py"))
    monkeypatch.setenv("TOKEN_OPTIMIZER_RUNTIME", "cursor")
    assert not hooks()
    (bridge / "measure-path").write_text(str(SCRIPTS / "measure.py") + "\n")
    argv = command(hooks())
    assert argv[1:4] == [(SCRIPTS / "measure.py").as_posix(), "--runtime", "cursor"]
    assert expand(argv[:-2]) == BODY


def test_cursor_payload_alone_can_replace_and_recover(tmp_path):
    import cursor_install
    import shutil
    bridge = tmp_path / "plugin"
    for name in cursor_install._PAYLOAD_MODULES:
        dest = bridge / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(SCRIPTS / name, dest)
    env = dict(os.environ, HOME=str(tmp_path), TOKEN_OPTIMIZER_RUNTIME="cursor",
               TOKEN_OPTIMIZER_SNAPSHOT_DIR=str(tmp_path / "snap"))

    def run():
        event = dict(tool_name=TOOL, tool_input={}, tool_use_id="host", session_id=SESSION, tool_response=BODY)
        proc = subprocess.run([sys.executable, "-I", "-S", "-c",
                               "import sys; sys.path.insert(0, sys.argv[1]); import archive_result; "
                               "archive_result.archive_result(quiet=True)", str(bridge)], cwd=bridge,
                              input=json.dumps(event), text=True, env=env, capture_output=True, timeout=60)
        assert proc.returncode == 0, proc.stderr
        return json.loads(proc.stdout or "{}").get("hookSpecificOutput", {})

    assert not run()
    (bridge / cursor_install._MEASURE_LOCATOR_NAME).write_text(str(SCRIPTS / "measure.py") + "\n")
    argv = command(run())
    assert argv[1:4] == [(SCRIPTS / "measure.py").as_posix(), "--runtime", "cursor"]
    proc = subprocess.run(argv[:-2], text=True, env=env, capture_output=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == BODY


def test_capacity_reserves_active_recovery_and_prunes_stale_search(hooks, monkeypatch, tmp_path):
    monkeypatch.setenv("TOKEN_OPTIMIZER_ARCHIVE_RETENTION_MAX_BYTES", "15000")
    argv = command(hooks(tid="kept"))
    assert not hooks(tid="too-big")
    assert not hooks(tool_name="Read", tid="read")
    directory = tmp_path / "tool-archive" / SESSION
    os.utime(directory / (argv[5] + ".json"), (1, 1))
    archive.cleanup_old_archives()
    assert expand(argv[:-2]) == BODY
    assert not (directory / "read.json").exists()
    assert [json.loads(s)["tool_use_id"] for s in (directory / "manifest.jsonl").read_text().splitlines()] == [argv[5]]
    with sqlite3.connect(tmp_path / "session-store" / (SESSION + ".db")) as db:
        assert db.execute("SELECT tool_use_id FROM tool_outputs").fetchall() == [(argv[5],)]
    os.utime(directory / ".active", (1, 1))
    os.utime(directory, (1, 1))
    assert archive.cleanup_old_archives() == 1
    with sqlite3.connect(tmp_path / "session-store" / (SESSION + ".db")) as db:
        assert db.execute("SELECT tool_use_id FROM tool_outputs").fetchall() == []
