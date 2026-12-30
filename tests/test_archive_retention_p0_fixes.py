"""Regression suite for Astra's round-1 checker findings on recovery pointers.

Each test is a known-bad control designed to FAIL on commit bed2d540 and PASS
after the fix round:
  1. P0: Unreadable protected archive becomes reclaimable / overwritable.
  2. P0: Concurrent reservations exceed cap across a grant-to-publish barrier.
  3. P0: Existing MCP entry with wrong chars passes writer as identical_protected
         but fails consumer expansion (read_archive / matches_archive).
  4. P1: Verified cat erases outstanding Read pending_read/recovery/debit and
         bypasses revision guard.
  5. P1: Capacity consumed without a delivered pointer (rejected previews mark
         entries protected before final savings/delivery checks; silent archive
         writes bypass reservation).
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import sys
import threading
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import archive_result  # noqa: E402
import archive_retention  # noqa: E402
import bash_compress  # noqa: E402
import bash_compress_hook  # noqa: E402
import big_noncode_read  # noqa: E402
import measure  # noqa: E402
import pipe_file_compress as pfc  # noqa: E402
import read_delivery  # noqa: E402
import refetch_fingerprint  # noqa: E402
import session_store as ss  # noqa: E402
import visibility_rule  # noqa: E402
from _measure import first_read_revive  # noqa: E402


def _make_search_output(tag: str, rows: int = 90) -> str:
    return "".join(
        f"src/pkg_{tag}/mod_{i % 3}.py:{i + 1}:    value_{tag}_{i} = {i} # synthetic line {i}\n"
        for i in range(rows)
    )


def _make_source_file(tag: str, lines: int = 60) -> str:
    return "".join(
        f"def fn_{tag}_{i:03d}(x): return x + {i:03d}  # synthetic_{tag}_{i:03d}\n"
        for i in range(lines)
    )


def _extract_expand_key(text: str) -> str:
    matches = re.findall(r"\bexpand ([A-Za-z0-9_][A-Za-z0-9_-]*)", text)
    assert matches, f"No expand pointer found in: {text[:200]!r}"
    return matches[-1]


def _expand_text(capsys: pytest.CaptureFixture[str], key: str, session_id: str | None = None) -> str:
    capsys.readouterr()
    measure.expand_archived(key, session_id=session_id)
    return capsys.readouterr().out


def _run_archive_hook(monkeypatch: pytest.MonkeyPatch, payload: dict) -> str:
    monkeypatch.setattr(archive_result, "read_stdin_hook_input", lambda _cap: payload)
    buf = io.StringIO()
    with monkeypatch.context() as m:
        m.setattr(sys, "stdout", buf)
        archive_result.archive_result(quiet=True)
    return buf.getvalue()


@pytest.fixture
def isolated_archive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    snap = tmp_path / "snap"
    snap.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(snap))
    monkeypatch.setenv("TOKEN_OPTIMIZER_ARCHIVE_RETENTION_HOURS", "24")
    monkeypatch.setenv("TOKEN_OPTIMIZER_ARCHIVE_RETENTION_MAX_FILES", "1000")
    monkeypatch.setenv("TOKEN_OPTIMIZER_ARCHIVE_RETENTION_MAX_BYTES", "104857600")
    monkeypatch.setenv("TOKEN_OPTIMIZER_ARCHIVE_ACTIVE_GRACE_SECONDS", "86400")
    monkeypatch.setenv("TOKEN_OPTIMIZER_ARCHIVE_CLEANUP_INTERVAL_SECONDS", "60")
    monkeypatch.delenv("TOKEN_OPTIMIZER_NO_UPDATED_TOOL_OUTPUT", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_VERSION", raising=False)
    # Other tests reload these modules. The code under test imports them again
    # when called, so make that import find the same objects patched here.
    for module in (archive_result, archive_retention, measure, read_delivery, ss):
        monkeypatch.setitem(sys.modules, module.__name__, module)
    monkeypatch.setattr(archive_result, "SNAPSHOT_DIR", snap)
    monkeypatch.setattr(archive_result, "TRENDS_DB", snap / "trends.db")
    monkeypatch.setattr(archive_result, "snapshot_dir_candidates", lambda: [snap])
    monkeypatch.setattr(measure, "SNAPSHOT_DIR", snap)
    monkeypatch.setattr(measure, "TRENDS_DB", snap / "trends.db")
    monkeypatch.setattr(measure, "snapshot_dir_candidates", lambda: [snap])
    monkeypatch.setattr(ss, "SNAPSHOT_DIR", snap)
    monkeypatch.setattr(ss, "SESSION_STORE_DIR", snap / "session-store")
    import plugin_env
    monkeypatch.setattr(plugin_env, "snapshot_dir_candidates", lambda: [snap])
    return snap


# ---------------------------------------------------------------------------
# Finding 1 (P0): Transient open failure on a protected archive must classify
# as unknown (never unreferenced), preserving it against overwrite & pruning.
# ---------------------------------------------------------------------------

def test_p0_unreadable_protected_entry_stays_preserved_and_declines_overwrite(
    isolated_archive: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    sid = "session-p0-unreadable"
    key = "protected_transient_01"
    body_orig = "PROTECTED-ORIGINAL-BODY\n" + ("keep-me\n" * 400)
    body_new = "OVERWRITE-ATTEMPT-BODY\n" + ("clobber\n" * 400)

    assert archive_result.archive_original(body_orig, sid, key, "Bash") == key
    session_dir = isolated_archive / "tool-archive" / sid
    entry_path = session_dir / f"{key}.json"
    orig_bytes = entry_path.read_bytes()

    real_open = os.open

    def fail_entry_open(path, flags, *args, **kwargs):
        if str(path) == str(entry_path) and (flags & os.O_ACCMODE) == os.O_RDONLY:
            raise PermissionError("simulated transient EACCES on protected archive")
        return real_open(path, flags, *args, **kwargs)

    # 1. Under a transient open failure, classification must NOT become unreferenced.
    with monkeypatch.context() as m:
        m.setattr(os, "open", fail_entry_open)
        status = archive_retention.entry_conflict_status(
            entry_path, body_new, tool_name="Bash", truncated=False
        )
        assert status != "unreferenced", f"Unreadable protected entry misclassified as {status!r}"
        assert status in ("unknown", "conflict_protected")

        # 2. New pointer with same key must be declined (deliver raw), preserving original.
        assert archive_result.archive_original(body_new, sid, key, "Bash") is None
        assert entry_path.read_bytes() == orig_bytes

        # 3. Silent PostToolUse archive with same key must NOT overwrite it.
        _run_archive_hook(m, {
            "tool_name": "Bash",
            "tool_use_id": key,
            "session_id": sid,
            "tool_input": {"command": "echo silent"},
            "tool_response": body_new,
        })
        assert entry_path.read_bytes() == orig_bytes

        # 4. Pruning (by age AND by pressure) must preserve the unreadable entry.
        aged = time.time() - (72 * 3600)
        os.utime(entry_path, (aged, aged))
        archive_retention.prune_session_entries(
            session_dir, cutoff=time.time(), files_needed=5, bytes_needed=10_000_000
        )
        assert entry_path.exists(), "Unreadable protected entry was pruned!"
        assert entry_path.read_bytes() == orig_bytes

    # 5. Once the transient failure clears, the original pointer expands verbatim.
    assert _expand_text(capsys, key, session_id=sid) == body_orig


# ---------------------------------------------------------------------------
# Finding 2 (P0): Concurrent reservations across a deterministic barrier
# between grant and publication must never exceed file or byte caps.
# ---------------------------------------------------------------------------

def test_p0_concurrent_reservations_respect_cap_across_grant_publish_barrier(
    isolated_archive: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    sid_a = "session-race-A"
    sid_b = "session-race-B"
    body_a = _make_search_output("racea", 90)
    body_b = _make_search_output("raceb", 90)

    # Strict 3-file cap (fits ONE session's entry + manifest + .active = 3 files)
    # and byte cap that fits ONE entry (+ manifest) but NOT two.
    max_files = 3
    max_bytes = len(body_a) + 2048
    monkeypatch.setenv("TOKEN_OPTIMIZER_ARCHIVE_RETENTION_MAX_FILES", str(max_files))
    monkeypatch.setenv("TOKEN_OPTIMIZER_ARCHIVE_RETENTION_MAX_BYTES", str(max_bytes))

    a_at_barrier = threading.Event()
    release_a = threading.Event()
    barrier_fired = False
    barrier_lock = threading.Lock()

    orig_mark_active = archive_retention.mark_session_active
    orig_atomic_write = archive_result._atomic_write_json

    def pause_a_once(target: Path) -> None:
        nonlocal barrier_fired
        if sid_a not in str(target):
            return
        with barrier_lock:
            if barrier_fired:
                return
            barrier_fired = True
        a_at_barrier.set()
        assert release_a.wait(timeout=5.0), "Barrier timed out waiting for Writer B"

    def wrapped_mark_active(session_dir: Path) -> None:
        pause_a_once(session_dir)
        orig_mark_active(session_dir)

    def wrapped_atomic_write(path: Path, data) -> None:
        if path.suffix == ".json":
            pause_a_once(path)
        orig_atomic_write(path, data)

    monkeypatch.setattr(archive_retention, "mark_session_active", wrapped_mark_active)
    monkeypatch.setattr(archive_result, "_atomic_write_json", wrapped_atomic_write)

    result_a: dict[str, object] = {}

    def run_writer_a() -> None:
        result_a["key"] = archive_result.archive_original(body_a, sid_a, "key_race_a", "Bash")

    t_a = threading.Thread(target=run_writer_a, daemon=True)
    t_a.start()
    assert a_at_barrier.wait(timeout=5.0), "Writer A never reached publication barrier"

    # Writer B arrives AFTER Writer A was granted its 3-file reservation and
    # BEFORE Writer A has published any file to disk.
    key_b = archive_result.archive_original(body_b, sid_b, "key_race_b", "Bash")

    release_a.set()
    t_a.join(timeout=5.0)
    assert not t_a.is_alive()

    assert result_a.get("key") == "key_race_a", "Writer A should publish its pointer"
    assert key_b is None, "Second concurrent writer must receive raw output (None) under 3-file cap"

    # Verify final aggregate disk totals are strictly within file and byte limits.
    archive_root = isolated_archive / "tool-archive"
    total_files = 0
    total_bytes = 0
    for child in archive_root.iterdir():
        if child.name.startswith(".") or not child.is_dir():
            continue
        f_cnt, b_cnt = archive_retention.archive_tree_usage(child)
        total_files += f_cnt
        total_bytes += b_cnt

    assert total_files <= max_files, f"Final file count {total_files} exceeded cap {max_files}"
    assert total_bytes <= max_bytes, f"Final byte total {total_bytes} exceeded cap {max_bytes}"
    assert _expand_text(capsys, "key_race_a", session_id=sid_a) == body_a


# ---------------------------------------------------------------------------
# Finding 3 (P0): Existing MCP entry with bad metadata (wrong chars) must NOT
# classify as identical_protected or pass the writer; correcting chars makes
# both writer and consumer verifier accept it.
# ---------------------------------------------------------------------------

def test_p0_existing_mcp_entry_reuses_consumer_full_validation(
    isolated_archive: Path, monkeypatch: pytest.MonkeyPatch
):
    sid = "session-p0-mcp-chars"
    runtime = "claude"
    tool_name = "mcp__docs__search"
    host_key = "toolu_mcp_chars_01"
    args_hash = "deadbeef12345678"
    body = "MCP-PAYLOAD-LINE\n" * 300
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    key = refetch_fingerprint.archive_key(runtime, sid, tool_name, host_key, args_hash, digest)
    assert refetch_fingerprint.pinned_key(key)

    archive_dir = isolated_archive / "tool-archive" / sid
    archive_dir.mkdir(parents=True, exist_ok=True)
    entry_path = archive_dir / f"{key}.json"

    bad_entry = {
        "tool_name": tool_name,
        "tool_use_id": key,
        "host_key": host_key,
        "runtime": runtime,
        "session": sid,
        refetch_fingerprint.ARGS_HASH_KEY: args_hash,
        "chars": len(body) - 1,  # Incorrect length!
        "truncated": False,
        "redacted": False,
        "response": body,
    }
    entry_path.write_text(json.dumps(bad_entry), encoding="utf-8")

    # Consumer verifier rejects the corrupted chars field.
    assert not refetch_fingerprint.matches_archive(bad_entry, key, sid, runtime)
    with pytest.raises(OSError):
        refetch_fingerprint.read_archive(entry_path, key)

    # Writer classification MUST also reject it (never identical_protected).
    status_bad = archive_retention.entry_conflict_status(
        entry_path, body, tool_name=tool_name, truncated=False
    )
    assert status_bad == "conflict_protected", (
        f"Corrupt MCP entry misclassified as {status_bad!r} instead of 'conflict_protected'"
    )

    meta = {k: v for k, v in bad_entry.items() if k != "response"}
    meta["chars"] = len(body)
    ok_bad = archive_retention.write_protected_entry(
        archive_dir=archive_dir,
        session_id=sid,
        key=key,
        meta=meta,
        safe_response=body,
        is_mcp=True,
        snapshot_dir=isolated_archive,
        ensure_dir_fn=archive_result._ensure_private_archive_dir,
        lock_path_fn=archive_result._session_lock_path,
        reserve_fn=archive_result._cleanup_archives_if_due,
        atomic_write_fn=archive_result._atomic_write_json,
        append_manifest_fn=archive_result._append_manifest_line,
        lock_cls=archive_result.LeaseLock,
        require_snapshot_parent=True,
    )
    assert not ok_bad, "Writer accepted an existing MCP entry that fails consumer expansion"

    # Correcting chars makes both consumer verifier and writer accept it.
    good_entry = dict(bad_entry, chars=len(body))
    entry_path.write_text(json.dumps(good_entry), encoding="utf-8")
    assert refetch_fingerprint.matches_archive(good_entry, key, sid, runtime)
    assert refetch_fingerprint.read_archive(entry_path, key)["response"] == body
    status_good = archive_retention.entry_conflict_status(
        entry_path, body, tool_name=tool_name, truncated=False
    )
    assert status_good == "identical_protected"
    ok_good = archive_retention.write_protected_entry(
        archive_dir=archive_dir,
        session_id=sid,
        key=key,
        meta=meta,
        safe_response=body,
        is_mcp=True,
        snapshot_dir=isolated_archive,
        ensure_dir_fn=archive_result._ensure_private_archive_dir,
        lock_path_fn=archive_result._session_lock_path,
        reserve_fn=archive_result._cleanup_archives_if_due,
        atomic_write_fn=archive_result._atomic_write_json,
        append_manifest_fn=archive_result._append_manifest_line,
        lock_cls=archive_result.LeaseLock,
        require_snapshot_parent=True,
    )
    assert ok_good


# ---------------------------------------------------------------------------
# Finding 4 (P1): Verified `cat` must never erase an outstanding Read pending
# ticket, recovery receipt, or delta debit, and must use revision-guarded writes.
# ---------------------------------------------------------------------------

def test_p1_verified_cat_preserves_outstanding_read_recovery_and_debit(
    isolated_archive: Path, tmp_path: Path
):
    sid = "22222222-3333-4444-5555-666666666666"
    target = tmp_path / "pending_read_target.py"
    body = _make_source_file("pending", 50)
    target.write_text(body, encoding="utf-8")
    st = os.stat(target)
    real_path = str(target.resolve())

    transcript = tmp_path / "session.jsonl"
    transcript.write_text('{"type":"user","message":{"role":"user","content":"go"}}\n', encoding="utf-8")

    pending_ticket = read_delivery.pending("tu_read_pending_1", 0, 0, st)
    recovery_payload = json.dumps(["delta_read", 123, 45])

    store = ss.SessionStore(sid)
    try:
        seed = {
            "mtime_ns": st.st_mtime_ns,
            "size_bytes": st.st_size,
            "ranges_seen": [],
            "content_hash": None,
            "pending_read": pending_ticket,
            "recovery": recovery_payload,
            "recovery_id": "rcpt-outstanding-123",
            "delta_debit_tokens": 123,
            "tokens_est": 500,
            "read_count": 1,
            "last_access": time.time(),
            "last_replacement_type": "delta_served",
            "last_tool_use_id": "tu_read_pending_1",
        }
        assert store.upsert_file_entry(real_path, seed)
        before = store.get_file_entry(real_path)
        assert before is not None
        assert before["pending_read"] == pending_ticket
        assert before["recovery"] == recovery_payload
        assert before["recovery_id"] == "rcpt-outstanding-123"
        assert before["delta_debit_tokens"] == 123
        orig_revision = before["revision"]
    finally:
        store.close()

    # Run verified bare `cat` on the same file while Read recovery is outstanding.
    res = pfc.try_bash_reread_unchanged(
        f"cat '{target}'",
        body,
        session_id=sid,
        store_id=sid,
        transcript_path=str(transcript),
        tool_use_id="tu_cat_concurrent_1",
    )
    assert res is None

    # Outstanding Read pending ticket, recovery receipt, 123-token debit, and
    # revision MUST remain completely intact!
    store = ss.SessionStore(sid)
    try:
        after = store.get_file_entry(real_path)
        assert after is not None
        assert after["pending_read"] == pending_ticket, "cat erased pending_read"
        assert after["recovery"] == recovery_payload, "cat erased recovery payload"
        assert after["recovery_id"] == "rcpt-outstanding-123", "cat erased recovery_id"
        assert after["delta_debit_tokens"] == 123, "cat zeroed delta_debit_tokens"
        assert after["revision"] == orig_revision, "cat mutated revision underneath pending Read"
    finally:
        store.close()


def test_p1_verified_cat_uses_revision_guard_against_concurrent_read_insert(
    isolated_archive: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Even when file_reads starts empty, a concurrent Read writing a pending
    recovery row between get_file_entry and upsert_file_entry must NOT be
    overwritten by cat."""
    sid = "33333333-4444-5555-6666-777777777777"
    target = tmp_path / "raced_read_target.py"
    body = _make_source_file("raced", 50)
    target.write_text(body, encoding="utf-8")
    st = os.stat(target)
    real_path = str(target.resolve())

    transcript = tmp_path / "session.jsonl"
    transcript.write_text('{"type":"user","message":{"role":"user","content":"go"}}\n', encoding="utf-8")

    pending_ticket = read_delivery.pending("tu_read_raced_1", 0, 0, st)
    recovery_payload = json.dumps(["delta_read", 123, 40])

    orig_upsert = ss.SessionStore.upsert_file_entry
    raced = False

    def racing_upsert(self, file_path, entry, expected_reset_epoch=None, **kwargs):
        nonlocal raced
        if not raced and file_path == real_path:
            raced = True
            # Simulate a concurrent Read landing a pending recovery row right before cat writes.
            other = ss.SessionStore(sid)
            try:
                orig_upsert(other, real_path, {
                    "mtime_ns": st.st_mtime_ns,
                    "size_bytes": st.st_size,
                    "ranges_seen": [],
                    "content_hash": None,
                    "pending_read": pending_ticket,
                    "recovery": recovery_payload,
                    "recovery_id": "rcpt-raced-123",
                    "delta_debit_tokens": 123,
                    "tokens_est": 500,
                    "read_count": 1,
                    "last_access": time.time(),
                    "last_replacement_type": "delta_served",
                    "last_tool_use_id": "tu_read_raced_1",
                })
            finally:
                other.close()
        return orig_upsert(self, file_path, entry, expected_reset_epoch=expected_reset_epoch, **kwargs)

    monkeypatch.setattr(ss.SessionStore, "upsert_file_entry", racing_upsert)

    res = pfc.try_bash_reread_unchanged(
        f"cat '{target}'",
        body,
        session_id=sid,
        store_id=sid,
        transcript_path=str(transcript),
        tool_use_id="tu_cat_raced_1",
    )
    assert res is None
    assert raced

    store = ss.SessionStore(sid)
    try:
        after = store.get_file_entry(real_path)
        assert after is not None
        assert after["pending_read"] == pending_ticket
        assert after["recovery"] == recovery_payload
        assert after["recovery_id"] == "rcpt-raced-123"
        assert after["delta_debit_tokens"] == 123
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Finding 5 (P1): Full active session with rejected previews, silent archives,
# and one published pointer. Rejected previews must NOT accumulate protected
# entries; silent archives must NOT bypass capacity reservation; the published
# pointer must succeed and expand verbatim.
# ---------------------------------------------------------------------------

def test_p1_full_session_rejected_previews_silent_archives_and_one_published_pointer(
    isolated_archive: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    sid = "session-p1-capacity"
    monkeypatch.setenv("CLAUDE_SESSION_ID", sid)

    raw_pub = _make_search_output("published", 95)
    cmd_pub = "rg value_published src/"
    preview_pub = bash_compress.compress(cmd_pub, raw_pub)
    assert preview_pub != raw_pub

    # Cap large enough for ONE published pointer (+ manifest + .active = 3 files)
    # plus 1 silent file (total 4 files), and bytes for ~1 published + 1 silent (~15 KB).
    max_files = 4
    max_bytes = max(len(raw_pub) + 7000, 15_000)
    monkeypatch.setenv("TOKEN_OPTIMIZER_ARCHIVE_RETENTION_MAX_FILES", str(max_files))
    monkeypatch.setenv("TOKEN_OPTIMIZER_ARCHIVE_RETENTION_MAX_BYTES", str(max_bytes))

    session_dir = isolated_archive / "tool-archive" / sid

    # 1. Rejected previews (Bash archived_preview failing savings/nudge check,
    #    pipe_compress failing emit safety gate, big_noncode_read failing emit_fn=None,
    #    first_read_revive failing allow_context).
    for idx in range(3):
        raw_rej = _make_search_output(f"rej{idx}", 90)
        cmd_rej = f"rg value_rej{idx} src/"
        prev_rej = bash_compress.compress(cmd_rej, raw_rej)
        # Huge nudge makes rendered + nudge >= baseline -> rejected!
        huge_nudge = "nudge-padding " * 2000
        assert visibility_rule.archived_preview(
            cmd_rej, raw_rej, prev_rej,
            feature="bash_compress_pipeline", exit_code=0, nudge=huge_nudge,
        ) is None

    # Rejected big_noncode_read (emit_fn=None -> rejected after preview build).
    big_json = tmp_path / "big_rejected.json"
    big_json.write_text(json.dumps([{"id": i, "payload": "x" * 160} for i in range(250)]), encoding="utf-8")
    st_json = os.stat(big_json)
    assert st_json.st_size >= big_noncode_read.MIN_BYTES
    assert not big_noncode_read.try_big_noncode_read(
        file_path=str(big_json),
        stat=st_json,
        offset=0,
        limit=0,
        session_id=sid,
        store=None,
        mode="block",
        entry={"mtime_ns": st_json.st_mtime_ns, "size_bytes": st_json.st_size},
        emit_fn=None,
    )

    # Rejected first_read_revive (allow_context returns False).
    src_file = tmp_path / "revive_rejected.py"
    src_text = _make_source_file("revrej", 120)
    src_file.write_text(src_text, encoding="utf-8")
    st_src = os.stat(src_file)

    class _FakeOutline:
        replacement_text = "def fn_revrej_000(x): ..."

    assert not first_read_revive.serve(
        str(src_file), st_src, "python", "10k-20k", sid, src_text,
        _FakeOutline(), 2000, lambda s: max(1, len(s) // 4),
        lambda *_a: (_ for _ in ()).throw(AssertionError("should not emit")),
        allow_context=lambda _ctx, _strict: False,
    )

    # After all rejected previews, ZERO protected entries may exist!
    existing_jsons = list(session_dir.glob("*.json")) if session_dir.exists() else []
    protected_after_rejects = [
        p for p in existing_jsons
        if archive_retention.classify_entry_protection(p) == "protected"
        if hasattr(archive_retention, "classify_entry_protection")
    ] if hasattr(archive_retention, "classify_entry_protection") else [
        p for p in existing_jsons if archive_retention.is_protected_entry(p)
    ]
    assert protected_after_rejects == [], (
        f"Rejected previews leaked protected entries: {[p.name for p in protected_after_rejects]}"
    )

    # 2. Silent PostToolUse archives (>= 4096 chars threshold): must respect
    #    reservation (never blow past max_files or max_bytes even without a
    #    manual cleanup call!).
    saw_silent = False
    for idx in range(6):
        _run_archive_hook(monkeypatch, {
            "tool_name": "Bash",
            "tool_use_id": f"silent_active_{idx}",
            "session_id": sid,
            "tool_input": {"command": f"echo silent {idx}"},
            "tool_response": f"silent-body-{idx}-" + ("s" * 5000),
        })
        if session_dir.exists():
            if list(session_dir.glob("silent_active_*.json")):
                saw_silent = True
            f_cnt, b_cnt = archive_retention.archive_tree_usage(session_dir)
            assert f_cnt <= max_files, f"Silent write #{idx} bypassed file cap: {f_cnt} > {max_files}"
            assert b_cnt <= max_bytes, f"Silent write #{idx} bypassed byte cap: {b_cnt} > {max_bytes}"
    assert saw_silent, "Expected at least one silent archive to be written under the cap"

    # 3. Now publish ONE real pointer: must succeed (reclaiming silent archives
    #    as needed) and expand verbatim!
    delivered = visibility_rule.archived_preview(
        cmd_pub, raw_pub, preview_pub, feature="bash_compress_pipeline", exit_code=0
    )
    assert delivered is not None, "Published pointer was starved by rejected previews or silent archives"
    pub_key = _extract_expand_key(delivered)

    # 4. More silent writes + another rejected preview after publication must
    #    stay within caps and keep the published pointer intact.
    for idx in range(4):
        _run_archive_hook(monkeypatch, {
            "tool_name": "Bash",
            "tool_use_id": f"silent_after_{idx}",
            "session_id": sid,
            "tool_input": {"command": f"echo after {idx}"},
            "tool_response": f"silent-after-{idx}-" + ("a" * 5000),
        })

    f_cnt, b_cnt = archive_retention.archive_tree_usage(session_dir)
    assert f_cnt <= max_files, f"Post-publish file total {f_cnt} > {max_files}"
    assert b_cnt <= max_bytes, f"Post-publish byte total {b_cnt} > {max_bytes}"

    archive_result.cleanup_old_archives()
    assert _expand_text(capsys, pub_key, session_id=sid) == raw_pub


def test_p1_silent_archive_writes_respect_capacity_reservation(
    isolated_archive: Path, monkeypatch: pytest.MonkeyPatch
):
    """Silent PostToolUse archive writes must reserve capacity instead of
    bypassing max_files / max_bytes caps between scheduled cleanups."""
    sid = "session-p1-silent-cap"
    max_files = 4
    max_bytes = 14_000
    monkeypatch.setenv("TOKEN_OPTIMIZER_ARCHIVE_RETENTION_MAX_FILES", str(max_files))
    monkeypatch.setenv("TOKEN_OPTIMIZER_ARCHIVE_RETENTION_MAX_BYTES", str(max_bytes))

    session_dir = isolated_archive / "tool-archive" / sid
    saw_written = False
    for idx in range(6):
        _run_archive_hook(monkeypatch, {
            "tool_name": "Bash",
            "tool_use_id": f"silent_only_{idx}",
            "session_id": sid,
            "tool_input": {"command": f"echo silent {idx}"},
            "tool_response": f"silent-payload-{idx}-" + ("v" * 5000),
        })
        if session_dir.exists():
            if list(session_dir.glob("silent_only_*.json")):
                saw_written = True
            f_cnt, b_cnt = archive_retention.archive_tree_usage(session_dir)
            assert f_cnt <= max_files, f"Silent write #{idx} exceeded file cap: {f_cnt} > {max_files}"
            assert b_cnt <= max_bytes, f"Silent write #{idx} exceeded byte cap: {b_cnt} > {max_bytes}"
    assert saw_written, "Expected at least one silent archive to be written under cap"

