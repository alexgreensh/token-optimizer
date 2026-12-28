"""Known-bad control suite for compression P0: safe recovery pointers and
proof-backed cat evidence.

Every control in this file is designed to FAIL on base commit b9e579fe and PASS
after the P0 retention and cat-evidence fixes. Uses synthetic fixtures only.
"""

from __future__ import annotations

import io
import json
import os
import re
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import archive_result  # noqa: E402
import bash_compress  # noqa: E402
import measure  # noqa: E402
import pipe_file_compress as pfc  # noqa: E402
import refetch_fingerprint  # noqa: E402
import session_store as ss  # noqa: E402
import visibility_rule  # noqa: E402
from _refusals import Refusals  # noqa: E402


def _make_search_output(tag: str, rows: int = 90) -> str:
    return "".join(
        f"src/pkg_{tag}/mod_{i % 3}.py:{i + 1}:    value_{tag}_{i} = {i} # synthetic line {i}\n"
        for i in range(rows)
    )


def _make_grep_payload(tag: str, session_id: str, tool_use_id: str) -> tuple[dict, str]:
    lines = [
        f"src/services/platform/components/{tag}/handlers/handler_{f:02d}.py:{10 + line * 12}:    result = validate_item(payload, tag='{tag}', strict=True)  # check {line}"
        for f in range(14)
        for line in range(6)
    ]
    content = "\n".join(lines)
    filenames = [f"src/services/platform/components/{tag}/handlers/handler_{f:02d}.py" for f in range(14)]
    payload = {
        "tool_name": "Grep",
        "tool_use_id": tool_use_id,
        "session_id": session_id,
        "tool_input": {"pattern": f"record_{tag}"},
        "tool_response": {
            "mode": "content",
            "numFiles": len(filenames),
            "numMatches": len(lines),
            "filenames": filenames,
            "content": content,
        },
    }
    return payload, content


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
    monkeypatch.setattr(archive_result, "SNAPSHOT_DIR", snap)
    monkeypatch.setattr(archive_result, "TRENDS_DB", snap / "trends.db")
    monkeypatch.setattr(archive_result, "snapshot_dir_candidates", lambda: [snap])
    monkeypatch.setattr(measure, "SNAPSHOT_DIR", snap)
    monkeypatch.setattr(measure, "TRENDS_DB", snap / "trends.db")
    monkeypatch.setattr(measure, "snapshot_dir_candidates", lambda: [snap])
    # The product imports session_store on each call. It has to get the copy these tests write to.
    monkeypatch.setitem(sys.modules, "session_store", ss)
    monkeypatch.setattr(ss, "SNAPSHOT_DIR", snap)
    monkeypatch.setattr(ss, "SESSION_STORE_DIR", snap / "session-store")
    import plugin_env
    monkeypatch.setattr(plugin_env, "snapshot_dir_candidates", lambda: [snap])
    return snap


# ---------------------------------------------------------------------------
# Control 1a: Bash pointer A + later calls past tiny file/byte caps + forced
# cleanup + expand A. Unreferenced silent archives remain reclaimable; new
# over-cap pointer attempts deliver raw instead of evicting A.
# ---------------------------------------------------------------------------

def test_kbc_bash_pointer_survives_tiny_file_and_byte_caps(
    isolated_archive: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    sid = "session-kbc-caps"
    monkeypatch.setenv("CLAUDE_SESSION_ID", sid)
    raw_a = _make_search_output("alpha", 95)
    cmd_a = "rg value_alpha src/"
    preview_a = bash_compress.compress(cmd_a, raw_a)
    assert preview_a != raw_a

    # Room for pointer A (+ manifest + .active = 3 files), NOT for extra entries.
    monkeypatch.setenv("TOKEN_OPTIMIZER_ARCHIVE_RETENTION_MAX_FILES", "4")
    monkeypatch.setenv("TOKEN_OPTIMIZER_ARCHIVE_RETENTION_MAX_BYTES", str(len(raw_a) + 4096))

    delivered_a = visibility_rule.archived_preview(
        cmd_a, raw_a, preview_a, feature="bash_compress_pipeline", exit_code=0
    )
    assert delivered_a is not None
    key_a = _extract_expand_key(delivered_a)
    assert not refetch_fingerprint.pinned_key(key_a), "Bash must not reuse MCP key format"

    # Perform later silent PostToolUse archive calls past the tiny file & byte caps.
    for idx in range(4):
        _run_archive_hook(monkeypatch, {
            "tool_name": "Bash",
            "tool_use_id": f"silent_bash_{idx}",
            "session_id": sid,
            "tool_input": {"command": f"echo silent {idx}"},
            "tool_response": f"silent-churn-{idx}-" + ("z" * 6000),
        })

    # Force cleanup and verify pointer A still expands to the exact original bytes.
    archive_result.cleanup_old_archives()
    assert _expand_text(capsys, key_a, session_id=sid) == raw_a

    # Unreferenced silent archives were reclaimed under the tiny cap.
    session_dir = isolated_archive / "tool-archive" / sid
    remaining_silent = [p for p in session_dir.glob("silent_bash_*.json")]
    assert len(remaining_silent) < 4, "Unreferenced silent archives must stay reclaimable"

    # Under tight byte pressure, a NEW Bash pointer must deliver raw (None) rather than evict A.
    raw_b = _make_search_output("beta", 95)
    cmd_b = "rg value_beta src/"
    preview_b = bash_compress.compress(cmd_b, raw_b)
    delivered_b = visibility_rule.archived_preview(
        cmd_b, raw_b, preview_b, feature="bash_compress_pipeline", exit_code=0
    )
    assert delivered_b is None, "Over-cap new Bash pointer must deliver raw"
    archive_result.cleanup_old_archives()
    assert _expand_text(capsys, key_a, session_id=sid) == raw_a


# ---------------------------------------------------------------------------
# Control 1b: Read and built-in Grep pointers survive tiny caps, never reuse
# MCP key format, and deliver new over-cap pointers raw.
# ---------------------------------------------------------------------------

def test_kbc_read_and_builtin_pointers_survive_tiny_caps(
    isolated_archive: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    sid = "session-kbc-read-builtin"
    monkeypatch.setenv("CLAUDE_SESSION_ID", sid)

    raw_read = _make_source_file("readorig", 120)
    read_key = archive_result.derive_archive_key(sid, "/repo/readorig.py", 123456789)
    assert not refetch_fingerprint.pinned_key(read_key)

    grep_payload, raw_grep = _make_grep_payload("grp1", sid, "tu_grep_1")
    # Tight cap: fits Read entry + Grep entry + manifest + .active (= 4 files) and both bodies.
    monkeypatch.setenv("TOKEN_OPTIMIZER_ARCHIVE_RETENTION_MAX_FILES", "4")
    monkeypatch.setenv(
        "TOKEN_OPTIMIZER_ARCHIVE_RETENTION_MAX_BYTES",
        str(len(raw_read) + len(raw_grep) + 8192),
    )

    assert archive_result.archive_original(raw_read, sid, read_key, "Read", file_path="/repo/readorig.py") == read_key
    grep_out = _run_archive_hook(monkeypatch, grep_payload)
    assert "updatedToolOutput" in grep_out
    grep_key = _extract_expand_key(json.loads(grep_out)["hookSpecificOutput"]["updatedToolOutput"]["content"])
    assert not refetch_fingerprint.pinned_key(grep_key), "Built-in Grep must not reuse MCP key format"

    # Later silent calls push past tiny caps.
    for idx in range(3):
        _run_archive_hook(monkeypatch, {
            "tool_name": "Read",
            "tool_use_id": f"silent_read_{idx}",
            "session_id": sid,
            "tool_input": {"file_path": f"/repo/s{idx}.py"},
            "tool_response": f"silent-read-{idx}-" + ("q" * 7000),
        })

    archive_result.cleanup_old_archives()
    assert _expand_text(capsys, read_key, session_id=sid) == raw_read
    assert _expand_text(capsys, grep_key, session_id=sid) == raw_grep

    # A NEW built-in Grep pointer exceeding the cap must deliver raw (no updatedToolOutput).
    grep_payload_2, _ = _make_grep_payload("grp2", sid, "tu_grep_2")
    grep_out_2 = _run_archive_hook(monkeypatch, grep_payload_2)
    assert grep_out_2 == "", "Over-cap new built-in Grep pointer must deliver raw"

    # Both earlier pointers remain intact.
    archive_result.cleanup_old_archives()
    assert _expand_text(capsys, read_key, session_id=sid) == raw_read
    assert _expand_text(capsys, grep_key, session_id=sid) == raw_grep


# ---------------------------------------------------------------------------
# Control 2: Expiry while the session is active.
# ---------------------------------------------------------------------------

def test_kbc_pointer_survives_expiry_while_session_active(
    isolated_archive: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    sid = "session-kbc-expiry"
    monkeypatch.setenv("CLAUDE_SESSION_ID", sid)

    raw_bash = _make_search_output("expbash", 90)
    cmd = "rg value_expbash src/"
    preview = bash_compress.compress(cmd, raw_bash)
    delivered = visibility_rule.archived_preview(
        cmd, raw_bash, preview, feature="bash_compress_pipeline", exit_code=0
    )
    assert delivered is not None
    bash_key = _extract_expand_key(delivered)

    raw_read = _make_source_file("expread", 100)
    read_key = archive_result.derive_archive_key(sid, "/repo/expread.py", 987654321)
    assert archive_result.archive_original(raw_read, sid, read_key, "Read") == read_key

    grep_payload, raw_grep = _make_grep_payload("expgrep", sid, "tu_exp_grep")
    grep_out = _run_archive_hook(monkeypatch, grep_payload)
    assert "updatedToolOutput" in grep_out
    grep_key = _extract_expand_key(json.loads(grep_out)["hookSpecificOutput"]["updatedToolOutput"]["content"])

    # Also write an unreferenced silent entry in the same active session.
    _run_archive_hook(monkeypatch, {
        "tool_name": "Bash",
        "tool_use_id": "silent_aged",
        "session_id": sid,
        "tool_input": {"command": "echo aged"},
        "tool_response": "aged-unreferenced-" + ("m" * 5000),
    })

    session_dir = isolated_archive / "tool-archive" / sid
    aged = time.time() - (48 * 3600)  # Older than 24h retention cutoff
    for name in (f"{bash_key}.json", f"{read_key}.json", f"{grep_key}.json", "silent_aged.json"):
        os.utime(session_dir / name, (aged, aged))
    # Keep session active (.active is fresh).
    now = time.time()
    os.utime(session_dir / ".active", (now, now))

    archive_result.cleanup_old_archives(skip_session_id=sid)

    # Unreferenced aged entry is reclaimed; all delivered pointers survive!
    assert not (session_dir / "silent_aged.json").exists(), "Aged unreferenced archive should be reclaimed"
    assert _expand_text(capsys, bash_key, session_id=sid) == raw_bash
    assert _expand_text(capsys, read_key, session_id=sid) == raw_read
    assert _expand_text(capsys, grep_key, session_id=sid) == raw_grep


# ---------------------------------------------------------------------------
# Control 3: Identifier reuse (same-ID overwrite attempts must not clobber A).
# ---------------------------------------------------------------------------

def test_kbc_identifier_reuse_never_overwrites_delivered_pointer(
    isolated_archive: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    sid = "session-kbc-idreuse"
    monkeypatch.setenv("CLAUDE_SESSION_ID", sid)

    body_a = "ORIGINAL-POINTER-A\n" + ("alpha-line\n" * 500)
    body_b = "DIFFERENT-PAYLOAD-B\n" + ("beta-line\n" * 500)
    key = "reused_key_001"

    assert archive_result.archive_original(body_a, sid, key, "Bash") == key

    # 1. A later archive_original call reusing the same key with different content must return None.
    assert archive_result.archive_original(body_b, sid, key, "Bash") is None
    assert _expand_text(capsys, key, session_id=sid) == body_a

    # 2. A silent PostToolUse archive reusing the same tool_use_id must not clobber key.
    _run_archive_hook(monkeypatch, {
        "tool_name": "Bash",
        "tool_use_id": key,
        "session_id": sid,
        "tool_input": {"command": "echo clobber"},
        "tool_response": body_b,
    })
    assert _expand_text(capsys, key, session_id=sid) == body_a

    # 3. A built-in Grep call reusing the same tool_use_id must deliver raw and leave key intact.
    grep_payload, _ = _make_grep_payload("clobber", sid, key)
    assert _run_archive_hook(monkeypatch, grep_payload) == ""
    assert _expand_text(capsys, key, session_id=sid) == body_a


# ---------------------------------------------------------------------------
# Control 4: Interleaved active sessions under tiny aggregate caps.
# ---------------------------------------------------------------------------

def test_kbc_interleaved_sessions_preserve_earlier_session_pointer(
    isolated_archive: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    sid_a = "session-interleave-A"
    sid_b = "session-interleave-B"

    raw_a = _make_search_output("sessa", 90)
    cmd_a = "rg value_sessa src/"
    preview_a = bash_compress.compress(cmd_a, raw_a)

    # Cap large enough for Session A's pointer (+ manifest + .active = 3 files),
    # tight enough that Session B's interleaved churn exceeds both file and byte caps.
    monkeypatch.setenv("TOKEN_OPTIMIZER_ARCHIVE_RETENTION_MAX_FILES", "4")
    monkeypatch.setenv("TOKEN_OPTIMIZER_ARCHIVE_RETENTION_MAX_BYTES", str(len(raw_a) + 4096))

    monkeypatch.setenv("CLAUDE_SESSION_ID", sid_a)
    with Refusals() as refused:
        delivered_a = visibility_rule.archived_preview(
            cmd_a, raw_a, preview_a, feature="bash_compress_pipeline", exit_code=0
        )
    assert delivered_a is not None, str(refused)
    key_a = _extract_expand_key(delivered_a)

    # Session B interleaves with silent archives and pointer attempts, then runs cleanup
    # with skip_session_id=sid_b (NOT sid_a!).
    monkeypatch.setenv("CLAUDE_SESSION_ID", sid_b)
    for idx in range(4):
        _run_archive_hook(monkeypatch, {
            "tool_name": "Bash",
            "tool_use_id": f"sessb_silent_{idx}",
            "session_id": sid_b,
            "tool_input": {"command": f"echo b {idx}"},
            "tool_response": f"sessb-churn-{idx}-" + ("w" * 6000),
        })

    raw_b = _make_search_output("sessb", 90)
    cmd_b = "rg value_sessb src/"
    preview_b = bash_compress.compress(cmd_b, raw_b)
    delivered_b = visibility_rule.archived_preview(
        cmd_b, raw_b, preview_b, feature="bash_compress_pipeline", exit_code=0
    )
    assert delivered_b is None, "Interleaved session B must deliver raw when aggregate cap is full"

    archive_result.cleanup_old_archives(skip_session_id=sid_b)
    assert _expand_text(capsys, key_a, session_id=sid_a) == raw_a


@pytest.mark.parametrize("planted,step", [
    ("open file", "_atomic_write_json: PermissionError"), ("held lease", "acquire: False")])
def test_a_refused_save_names_its_step(isolated_archive: Path, monkeypatch, planted, step):
    import hook_runtime

    monkeypatch.setenv("CLAUDE_SESSION_ID", "session-refused")
    raw = _make_search_output("refused", 90)
    command = "rg value_refused src/"
    if planted == "open file":
        def refuse(*_a, **_k):
            raise PermissionError(13, "the file is open")
        monkeypatch.setattr(os, "replace", refuse)
    else:
        monkeypatch.setattr(hook_runtime.LeaseLock, "_try_create", lambda self: False)
    with Refusals() as refused:
        shown = visibility_rule.archived_preview(
            command, raw, bash_compress.compress(command, raw), feature="bash_compress_pipeline", exit_code=0
        )
    assert shown is None
    assert step in str(refused)


# ---------------------------------------------------------------------------
# Control 5: Simulated lock contention fails open (delivers raw, zero wait)
# and never invalidates earlier pointers.
# ---------------------------------------------------------------------------

def test_kbc_lock_contention_fails_open_and_preserves_existing_pointer(
    isolated_archive: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    import hook_runtime

    sid = "session-kbc-locks"
    monkeypatch.setenv("CLAUDE_SESSION_ID", sid)

    raw_a = _make_search_output("locka", 90)
    cmd_a = "rg value_locka src/"
    preview_a = bash_compress.compress(cmd_a, raw_a)
    delivered_a = visibility_rule.archived_preview(
        cmd_a, raw_a, preview_a, feature="bash_compress_pipeline", exit_code=0
    )
    assert delivered_a is not None
    key_a = _extract_expand_key(delivered_a)

    sleeps: list[float] = []
    monkeypatch.setattr(hook_runtime.time, "sleep", sleeps.append)

    # 1. Hold the cleanup/reservation lease: new pointers cannot reserve capacity
    # and must deliver raw with zero wait.
    cleanup_holder = hook_runtime.LeaseLock(
        isolated_archive / ".archive-cleanup.lease",
        acquire_timeout=0, cohort_throttle=False, durable=False,
    )
    assert cleanup_holder.acquire()
    try:
        raw_b = _make_search_output("lockb", 90)
        cmd_b = "rg value_lockb src/"
        preview_b = bash_compress.compress(cmd_b, raw_b)
        assert visibility_rule.archived_preview(
            cmd_b, raw_b, preview_b, feature="bash_compress_pipeline", exit_code=0
        ) is None, "Contended reservation lease must deliver Bash pointer raw"

        grep_payload, _ = _make_grep_payload("lockgrep", sid, "tu_lock_grep")
        assert _run_archive_hook(monkeypatch, grep_payload) == "", (
            "Contended reservation lease must deliver built-in Grep raw"
        )
    finally:
        cleanup_holder.release()

    # 2. Hold the session lease: new writes must fail open with zero wait.
    session_holder = hook_runtime.LeaseLock(
        archive_result._session_lock_path(isolated_archive / "tool-archive", sid),
        acquire_timeout=0, cohort_throttle=False, durable=False,
    )
    assert session_holder.acquire()
    try:
        assert archive_result.archive_original("content\n" * 600, sid, "blocked_read", "Read") is None
    finally:
        session_holder.release()

    assert sleeps == [], f"Lock contention must never wait, slept: {sleeps}"
    archive_result.cleanup_old_archives()
    assert _expand_text(capsys, key_a, session_id=sid) == raw_a


# ---------------------------------------------------------------------------
# Control 6: Cat evidence rejects same-size edit with restored mtime and
# metadata-only entries missing content_hash.
# ---------------------------------------------------------------------------

def test_kbc_cat_rejects_same_size_edit_with_restored_mtime(
    isolated_archive: Path, tmp_path: Path
):
    sid = "11111111-2222-3333-4444-555555555555"
    target = tmp_path / "same_size.py"
    body_v1 = _make_source_file("ver1", 40)
    body_v2 = _make_source_file("ver2", 40)
    assert len(body_v1.encode("utf-8")) == len(body_v2.encode("utf-8"))
    assert body_v1 != body_v2

    target.write_text(body_v1, encoding="utf-8")
    st1 = os.stat(target)
    transcript = tmp_path / "session.jsonl"
    transcript.write_text('{"type":"user","message":{"role":"user","content":"go"}}\n', encoding="utf-8")
    cmd = f"cat '{target}'"

    # First cat: full verbatim delivery -> returns None and records verified hash.
    assert pfc.try_bash_reread_unchanged(
        cmd, body_v1, session_id=sid, store_id=sid,
        transcript_path=str(transcript), tool_use_id="tu_cat_1",
    ) is None

    # Edit file to DIFFERENT bytes of the EXACT SAME SIZE and restore original mtime_ns!
    target.write_text(body_v2, encoding="utf-8")
    os.utime(target, ns=(st1.st_atime_ns, st1.st_mtime_ns))
    st2 = os.stat(target)
    assert st2.st_size == st1.st_size
    assert st2.st_mtime_ns == st1.st_mtime_ns

    # Second cat MUST NOT return a false unchanged notice!
    res = pfc.try_bash_reread_unchanged(
        cmd, body_v2, session_id=sid, store_id=sid,
        transcript_path=str(transcript), tool_use_id="tu_cat_2",
    )
    assert res is None, f"Same-size edit with restored mtime yielded false unchanged notice: {res!r}"

    # Metadata-only entry (missing content_hash) must ALSO be rejected.
    store = ss.SessionStore(sid)
    try:
        store.upsert_file_entry(str(target.resolve()), {
            "mtime_ns": st2.st_mtime_ns,
            "size_bytes": st2.st_size,
            "ranges_seen": [[0, 0]],
            "content_hash": None,
            "pending_read": "",
            "tokens_est": 400,
            "read_count": 1,
            "last_access": time.time(),
            "last_replacement_type": "",
            "last_tool_use_id": "tu_meta_only",
        })
        rows = store.get_all_file_entries()
        assert [row["content_hash"] for row in rows.values()] == [None], f"not the only row: {list(rows)}"
    finally:
        store.close()
    res_meta = pfc.try_bash_reread_unchanged(
        cmd, body_v2, session_id=sid, store_id=sid,
        transcript_path=str(transcript), tool_use_id="tu_cat_3",
    )
    assert res_meta is None, f"Metadata-only entry without content_hash was accepted: {res_meta!r}"


# ---------------------------------------------------------------------------
# Control 7: Cat evidence rejects truncated first response (never records
# [0, 0] from command alone, never emits false unchanged notice on second cat).
# ---------------------------------------------------------------------------

def test_kbc_cat_rejects_truncated_first_response(
    isolated_archive: Path, tmp_path: Path
):
    sid = "66666666-7777-8888-9999-aaaaaaaaaaaa"
    target = tmp_path / "truncated_cat.py"
    body_full = _make_source_file("full", 60)
    # Truncated response still satisfies >= 500 chars and >= 15 lines, but omits the tail.
    body_trunc = "".join(body_full.splitlines(keepends=True)[:20])
    assert len(body_trunc) >= pfc.MIN_CAT_BYTES
    assert len(body_trunc.splitlines()) >= pfc.MIN_LINES
    assert len(body_trunc) < len(body_full)

    target.write_text(body_full, encoding="utf-8")
    transcript = tmp_path / "session.jsonl"
    transcript.write_text('{"type":"user","message":{"role":"user","content":"go"}}\n', encoding="utf-8")
    cmd = f"cat '{target}'"

    # Call 1: truncated first response -> must return None AND must NOT record [0, 0].
    assert pfc.try_bash_reread_unchanged(
        cmd, body_trunc, session_id=sid, store_id=sid,
        transcript_path=str(transcript), tool_use_id="tu_trunc_1",
    ) is None

    store = ss.SessionStore(sid)
    try:
        recorded = store.get_file_entry(str(target.resolve())) or store.get_file_entry(str(target))
    finally:
        store.close()
    assert not (recorded and [0, 0] in (recorded.get("ranges_seen") or [])), (
        "Truncated first cat response must never record [0, 0] full-read evidence"
    )

    # Call 2: full cat after truncated Call 1 -> must stay verbatim (None), NOT unchanged!
    second = pfc.try_bash_reread_unchanged(
        cmd, body_full, session_id=sid, store_id=sid,
        transcript_path=str(transcript), tool_use_id="tu_trunc_2",
    )
    assert second is None, f"Truncated first cat certified a false unchanged notice: {second!r}"

    # Call 3: full cat AFTER verified Call 2 -> now legitimately collapses to unchanged note.
    third = pfc.try_bash_reread_unchanged(
        cmd, body_full, session_id=sid, store_id=sid,
        transcript_path=str(transcript), tool_use_id="tu_trunc_3",
    )
    assert third is not None and "unchanged" in third.lower()
