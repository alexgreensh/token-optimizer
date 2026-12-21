"""Effect verifiers, known-bad controls, retention protection, and latency tests
for skills/token-optimizer/scripts/carry_result_shrink.py (PostToolUse).
"""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import re
import sqlite3
import statistics
import subprocess
import sys
import time

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import archive_result  # noqa: E402
import archive_retention  # noqa: E402
import bash_compress_hook as bch  # noqa: E402
import carry_result_shrink as crs  # noqa: E402
import emit_safety_gate as esg  # noqa: E402
import visibility_rule as vr  # noqa: E402

EXPAND_RE = re.compile(r'measure\.py["\']?\s+(?:--runtime\s+\S+\s+)?expand\s+([A-Za-z0-9_-]{8,})')


def _make_source_file(n_lines: int = 120, *, changed: dict[int, str] | None = None, numbered: bool = False) -> str:
    changed = changed or {}
    lines: list[str] = []
    for i in range(1, n_lines + 1):
        body = changed.get(
            i,
            f"def process_record_item_{i:03d}(ctx, payload): return ctx.compute(payload, weight={i})",
        )
        lines.append(f"{i:6d}\t{body}" if numbered else body)
    return "\n".join(lines) + "\n"


def _run_hook_inproc(
    monkeypatch,
    tmp_path: Path,
    command: str,
    stdout: str,
    *,
    session_id: str = "11111111-2222-3333-4444-555555555555",
    agent_id: str = "",
    cwd: str = "/repo",
    transcript_path: str = "",
    exit_code: int = 0,
    stderr: str = "",
    tool_use_id: str = "tu_carry_1",
) -> str | None:
    snap = tmp_path / "snap"
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(snap))
    monkeypatch.setenv("CLAUDE_SESSION_ID", session_id)
    monkeypatch.delenv("TOKEN_OPTIMIZER_NO_UPDATED_TOOL_OUTPUT", raising=False)
    monkeypatch.delenv("TOKEN_OPTIMIZER_HOLDOUT", raising=False)
    monkeypatch.setattr(archive_result, "SNAPSHOT_DIR", snap)
    monkeypatch.setattr(archive_result, "TRENDS_DB", snap / "trends.db")
    import compression_log
    monkeypatch.setattr(compression_log, "SNAPSHOT_DIR", snap)
    monkeypatch.setattr(compression_log, "TRENDS_DB", snap / "trends.db")

    payload = {
        "session_id": session_id,
        "agent_id": agent_id,
        "cwd": cwd,
        "transcript_path": transcript_path,
        "hook_event_name": "PostToolUse",
        "tool_name": "Bash",
        "tool_use_id": tool_use_id,
        "tool_input": {"command": command},
        "tool_response": {
            "stdout": stdout,
            "stderr": stderr,
            "exit_code": exit_code,
            "interrupted": False,
            "isImage": False,
        },
    }
    buf = io.StringIO()
    monkeypatch.setattr(sys, "stdout", buf)
    # Match main() agent env scoping.
    agent_ctx = agent_id if agent_id.strip() else bch._MAIN_AGENT_SENTINEL
    monkeypatch.setenv(bch._DEDUP_AGENT_ENV, agent_ctx)
    bch._run(payload)
    raw = buf.getvalue().strip()
    if not raw:
        return None
    data = json.loads(raw)
    return data.get("hookSpecificOutput", {}).get("updatedToolOutput", {}).get("stdout")


def _extract_archive_entry(snap: Path, session_id: str, delivered: str) -> tuple[Path, dict]:
    m = EXPAND_RE.search(delivered)
    assert m is not None, f"missing expand pointer in:\n{delivered}"
    key = m.group(1)
    entry_path = snap / "tool-archive" / session_id / f"{key}.json"
    assert entry_path.is_file(), f"archive file missing: {entry_path}"
    data = vr.read_entry(entry_path)
    return entry_path, data


# ---------------------------------------------------------------------------
# Class 1: carry_file_read_shrink effect verifiers
# ---------------------------------------------------------------------------

def test_file_read_first_verbatim_then_post_edit_reread_shrinks_reversibly(monkeypatch, tmp_path):
    """Effect verifier: first sed -n read passes verbatim; post-edit re-read shrinks
    unchanged blocks, preserves changed lines + context verbatim, protects archive,
    recovers full raw output byte-for-byte, and logs a measured compression event."""
    snap = tmp_path / "snap"
    sid = "aaaaaaaa-1111-2222-3333-444444444444"
    transcript = tmp_path / "session.jsonl"
    transcript.write_text('{"type":"user","message":{"role":"user","content":"go"}}\n', encoding="utf-8")

    raw1 = _make_source_file(120, numbered=True)
    # Edit lines 60-62 out of 120 lines.
    raw2 = _make_source_file(
        120,
        changed={
            60: "def process_record_item_060(ctx, payload): return ctx.compute_v2(payload, weight=600)",
            61: "def process_record_item_061(ctx, payload): return ctx.compute_v2(payload, weight=610)",
            62: "def process_record_item_062(ctx, payload): return ctx.compute_v2(payload, weight=620)",
        },
        numbered=True,
    )
    cmd = "nl -ba src/worker.py | sed -n '1,120p'"

    # Call 1 (first read): MUST pass through bit-for-bit untouched.
    out1 = _run_hook_inproc(monkeypatch, tmp_path, cmd, raw1, session_id=sid, transcript_path=str(transcript), tool_use_id="tu_1")
    assert out1 is None

    # Call 2 (post-edit re-read): MUST shrink unchanged blocks and preserve edits + context!
    out2 = _run_hook_inproc(monkeypatch, tmp_path, cmd, raw2, session_id=sid, transcript_path=str(transcript), tool_use_id="tu_2")
    assert out2 is not None
    assert len(out2) < len(raw2) * 0.35
    # Changed lines and 2-line context around them MUST be visible verbatim.
    for ln_no in (58, 59, 60, 61, 62, 63, 64):
        assert f"process_record_item_{ln_no:03d}" in out2
    assert "compute_v2(payload, weight=600)" in out2
    assert "lines omitted" in out2
    assert "unchanged in worker.py" in out2

    # Archive MUST be protected by archive_retention and recover raw2 byte-for-byte!
    entry_path, archived = _extract_archive_entry(snap, sid, out2)
    assert archived["response"] == raw2
    assert archive_retention.classify_entry_protection(entry_path) == "protected"

    # Emit safety gate MUST accept delivered output with require_expand=True.
    ok, reasons = esg.verify_before_emit(raw2, out2, feature=crs.FEATURE_FILE_READ, tool_name="Bash", command=cmd, require_expand=True)
    assert ok, reasons

    # Measured compression event logged to trends.db.
    with sqlite3.connect(str(snap / "trends.db")) as conn:
        rows = conn.execute(
            "SELECT feature, tier, verified, original_tokens, compressed_tokens FROM compression_events"
        ).fetchall()
    assert len(rows) == 1
    assert rows[0][:3] == (crs.FEATURE_FILE_READ, "measured", 1)
    assert rows[0][4] < rows[0][3]


def test_file_read_different_files_and_different_agents_never_cross_match(monkeypatch, tmp_path):
    """Two distinct files with identical text and two distinct agents never cross-dedup."""
    raw = _make_source_file(80)
    sid = "bbbbbbbb-1111-2222-3333-444444444444"

    assert _run_hook_inproc(monkeypatch, tmp_path, "sed -n '1,80p' src/alpha.py", raw, session_id=sid) is None
    # Different file -> MUST NOT shrink!
    assert _run_hook_inproc(monkeypatch, tmp_path, "sed -n '1,80p' src/beta.py", raw, session_id=sid) is None
    # Different agent_id on same file -> MUST NOT shrink on agent's first read!
    assert _run_hook_inproc(monkeypatch, tmp_path, "sed -n '1,80p' src/alpha.py", raw, session_id=sid, agent_id="subagent-1") is None
    # Same main agent, same file -> shrinks!
    shrunk = _run_hook_inproc(monkeypatch, tmp_path, "sed -n '1,80p' src/alpha.py", raw, session_id=sid)
    assert shrunk is not None and len(shrunk) < len(raw) * 0.4


def test_carry_index_stores_only_digests_never_raw_code_or_paths(monkeypatch, tmp_path):
    """Privacy known-bad control: carry-index on disk contains ZERO raw code, secrets, or paths."""
    secret_marker = "TOP_SECRET_LINE_CONTENT_918273"
    secret_file = "private_client_dir/secret_billing_algo.py"
    raw = _make_source_file(60, changed={10: f"TOKEN = '{secret_marker}'"})
    sid = "cccccccc-1111-2222-3333-444444444444"

    _run_hook_inproc(monkeypatch, tmp_path, f"sed -n '1,60p' {secret_file}", raw, session_id=sid)
    idx_files = list((tmp_path / "snap" / "carry-index").glob("*.json"))
    assert len(idx_files) == 1
    disk_text = idx_files[0].read_text(encoding="utf-8")
    assert secret_marker not in disk_text
    assert "secret_billing_algo" not in disk_text
    assert "private_client_dir" not in disk_text
    assert "process_record_item" not in disk_text


# ---------------------------------------------------------------------------
# Class 2: carry_search_shrink effect verifiers
# ---------------------------------------------------------------------------

def test_compound_search_shrinks_reversibly_and_preserves_strict_critical_hits(monkeypatch, tmp_path):
    """Effect verifier: compound wrapped search (`cd && grep ... || true`) shrinks via
    path-prefix factoring + per-file cap, keeps strict-critical FATAL/Traceback hit verbatim,
    protects archive, recovers byte-for-byte, and logs carry_search_shrink."""
    snap = tmp_path / "snap"
    sid = "dddddddd-1111-2222-3333-444444444444"
    lines = [
        f"packages/billing/engine/handlers/invoice_processor_{i % 4}.py:{10 + i}:    total += apply_tax_rule_{i:03d}(invoice)"
        for i in range(1, 81)
    ]
    fatal_hit = "packages/billing/engine/handlers/invoice_processor_2.py:555:    FATAL database timeout exit code 137 Traceback (most recent call last)"
    lines.insert(40, fatal_hit)
    raw = "\n".join(lines) + "\n"
    cmd = "cd /repo && grep -rn apply_tax_rule packages/ || true"

    out = _run_hook_inproc(monkeypatch, tmp_path, cmd, raw, session_id=sid)
    assert out is not None
    assert len(out) < len(raw) * 0.55
    assert fatal_hit in out
    assert "[Search results:" in out

    entry_path, archived = _extract_archive_entry(snap, sid, out)
    assert archived["response"] == raw
    assert archive_retention.classify_entry_protection(entry_path) == "protected"

    ok, reasons = esg.verify_before_emit(raw, out, feature=crs.FEATURE_SEARCH, tool_name="Bash", command=cmd, require_expand=True)
    assert ok, reasons

    with sqlite3.connect(str(snap / "trends.db")) as conn:
        rows = conn.execute("SELECT feature, tier, verified FROM compression_events").fetchall()
    assert rows == [(crs.FEATURE_SEARCH, "measured", 1)]


def test_bare_search_under_10pct_gets_lossless_prefix_factoring_and_repeat_dedup(monkeypatch, tmp_path):
    """Bare grep with <= 3 matches per file across 16 files (where bash_search_results
    cannot drop any lines) still shrinks losslessly via path-prefix factoring; repeating
    the same search elides already-shown matches."""
    sid = "eeeeeeee-1111-2222-3333-444444444444"
    lines: list[str] = []
    for f_idx in range(1, 15):
        long_path = f"packages/enterprise/services/orchestration/pipelines/stage_{f_idx:02d}/executor_worker.py"
        for m_idx in range(1, 4):
            lines.append(f"{long_path}:{m_idx * 10}:    res = run_step({m_idx})")
    raw = "\n".join(lines) + "\n"
    cmd = "rg -n run_step packages/"

    # Run 1: lossless path-prefix factoring keeps ALL 42 matches and shrinks > 25%.
    out1 = _run_hook_inproc(monkeypatch, tmp_path, cmd, raw, session_id=sid, tool_use_id="tu_s1")
    assert out1 is not None
    assert len(out1) < len(raw) * 0.80
    for f_idx in range(1, 15):
        assert f"stage_{f_idx:02d}/executor_worker.py:" in out1
    for m_idx in range(1, 4):
        assert f"  {m_idx * 10}:    res = run_step({m_idx})" in out1

    # Run 2 (same session, larger per-file repeat with 8 matches): duplicate runs elided!
    lines_rep = [
        f"packages/enterprise/services/orchestration/pipelines/stage_01/executor_worker.py:{i * 5}:    val = step_{i}"
        for i in range(1, 15)
    ]
    raw_rep = "\n".join(lines_rep) + "\n"
    out_r1 = _run_hook_inproc(monkeypatch, tmp_path, "cd /repo && grep -rn step packages/ || true", raw_rep, session_id=sid, tool_use_id="tu_s2")
    assert out_r1 is not None
    out_r2 = _run_hook_inproc(monkeypatch, tmp_path, "cd /repo && grep -rn step packages/ || true", raw_rep, session_id=sid, tool_use_id="tu_s3")
    assert out_r2 is not None
    assert "already shown earlier" in out_r2


# ---------------------------------------------------------------------------
# Known-bad controls (compaction reset, archive failure, exit!=0, kill-switch)
# ---------------------------------------------------------------------------

def test_known_bad_compaction_resets_carry_index_so_post_compact_reread_stays_full(monkeypatch, tmp_path):
    """Known-bad control: after compact_boundary in transcript, carry index MUST reset
    so the post-compaction re-read is NOT collapsed against evicted context."""
    sid = "ffffffff-1111-2222-3333-444444444444"
    transcript = tmp_path / "session.jsonl"
    transcript.write_text('{"type":"user","message":{"role":"user","content":"start"}}\n', encoding="utf-8")
    raw = _make_source_file(80)
    cmd = "sed -n '1,80p' src/worker.py"

    # Read 1: records epoch c0.
    assert _run_hook_inproc(monkeypatch, tmp_path, cmd, raw, session_id=sid, transcript_path=str(transcript)) is None
    # Read 2 (same epoch): shrinks!
    out_before = _run_hook_inproc(monkeypatch, tmp_path, cmd, raw, session_id=sid, transcript_path=str(transcript))
    assert out_before is not None

    # Append a real compact_boundary to the transcript!
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"type": "system", "subtype": "compact_boundary", "uuid": "cb_new"}) + "\n")

    # Known-bad control: with compaction epoch checking disabled (simulating the bug),
    # the post-compaction re-read WOULD erroneously collapse against evicted context!
    monkeypatch.setattr(crs, "_compaction_epoch", lambda *_a, **_k: "c0")
    buggy_preview = crs.shrink_file_read_output(cmd, raw, store_id=sid, cwd="/repo", transcript_path=str(transcript))
    assert buggy_preview is not None and "lines omitted" in buggy_preview
    monkeypatch.undo()

    # Fixed path: Read 3 (post-compaction) MUST pass through raw verbatim because epoch advanced!
    # (Thrash guard may echo raw tool_response alongside a 3-repeat nudge; never shrunk.)
    out_after = _run_hook_inproc(monkeypatch, tmp_path, cmd, raw, session_id=sid, transcript_path=str(transcript))
    assert out_after is None or out_after == raw
    assert "lines omitted" not in (out_after or "")


def test_retention_protects_shrunk_archive_entry_under_cap_pressure(monkeypatch, tmp_path):
    """Protected archive entry created by carry shrink survives cleanup_old_archives under tight cap."""
    snap = tmp_path / "snap"
    sid = "78787878-1111-2222-3333-444444444444"
    lines = [
        f"packages/core/mod_{i % 3}.py:{10 + i}:    val = compute_item_{i:03d}(ctx)"
        for i in range(1, 61)
    ]
    raw = "\n".join(lines) + "\n"
    cmd = "cd /repo && grep -rn compute_item packages/ || true"

    out = _run_hook_inproc(monkeypatch, tmp_path, cmd, raw, session_id=sid, tool_use_id="tu_ret_1")
    assert out is not None
    entry_path, archived = _extract_archive_entry(snap, sid, out)
    assert archived["response"] == raw
    assert archive_retention.classify_entry_protection(entry_path) == "protected"

    # Add an unprotected silent archive entry in the SAME active session, then run cleanup with max_files=1.
    unprot_entry = entry_path.parent / "unprot_silent.json"
    unprot_entry.write_text(json.dumps({
        "tool_name": "Bash", "tool_use_id": "unprot_silent", "session_id": sid,
        "response": "x" * 5000, "chars": 5000, "archived_from": "PostToolUse",
    }), encoding="utf-8")
    old_ts = time.time() - 7200
    os.utime(unprot_entry, (old_ts, old_ts))

    monkeypatch.setenv("TOKEN_OPTIMIZER_ARCHIVE_RETENTION_MAX_FILES", "1")
    monkeypatch.setattr(archive_result, "_archive_roots", lambda: [snap / "tool-archive"])
    archive_result.cleanup_old_archives(max_age_hours=24, skip_session_id=sid)

    assert entry_path.is_file(), "protected carry-shrink archive entry was evicted!"
    assert not unprot_entry.exists(), "unprotected entry should have been evicted under max_files=1"


def test_end_to_end_posttooluse_runner_shrinks_compound_search(tmp_path):
    """End-to-end subprocess check through hooks/posttooluse_runner.py."""
    snap = tmp_path / "snap"
    sid = "90909090-1111-2222-3333-444444444444"
    raw = "\n".join(
        f"packages/service/layer/worker_{i % 4}.py:{10 + i}:    res = dispatch_event_{i:03d}(msg)"
        for i in range(1, 71)
    ) + "\n"
    payload = {
        "session_id": sid,
        "cwd": str(tmp_path),
        "hook_event_name": "PostToolUse",
        "tool_name": "Bash",
        "tool_use_id": "tu_e2e_1",
        "tool_input": {"command": "cd /repo && grep -rn dispatch_event packages/ || true"},
        "tool_response": {"stdout": raw, "stderr": "", "exit_code": 0, "interrupted": False, "isImage": False},
    }
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path),
        "CLAUDE_PLUGIN_ROOT": str(REPO),
        "TOKEN_OPTIMIZER_SNAPSHOT_DIR": str(snap),
    }
    proc = subprocess.run(
        [sys.executable, "-B", str(REPO / "hooks" / "posttooluse_runner.py")],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
    )
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    delivered = data["hookSpecificOutput"]["updatedToolOutput"]["stdout"]
    assert len(delivered) < len(raw) * 0.55
    entry_path, archived = _extract_archive_entry(snap, sid, delivered)
    assert archived["response"] == raw
    assert archive_retention.classify_entry_protection(entry_path) == "protected"


def test_known_bad_archive_failure_fails_open_to_raw(monkeypatch, tmp_path):
    """Known-bad control: if archive write fails, hook emits nothing and raw output stands."""
    sid = "12121212-1111-2222-3333-444444444444"
    raw = _make_source_file(80)
    cmd = "sed -n '1,80p' src/worker.py"

    # Seed first read.
    assert _run_hook_inproc(monkeypatch, tmp_path, cmd, raw, session_id=sid) is None
    # Break archive_original -> second read MUST fail open (return None)!
    monkeypatch.setattr(archive_result, "archive_original", lambda *a, **k: None)
    assert _run_hook_inproc(monkeypatch, tmp_path, cmd, raw, session_id=sid) is None


def test_known_bad_killswitch_nonzero_exit_and_stderr_pass_raw(monkeypatch, tmp_path):
    """Known-bad controls: kill-switch=0, exit_code!=0, and non-empty stderr pass through raw."""
    sid = "34343434-1111-2222-3333-444444444444"
    raw = _make_source_file(80)
    cmd = "sed -n '1,80p' src/worker.py"

    # Seed first read.
    assert _run_hook_inproc(monkeypatch, tmp_path, cmd, raw, session_id=sid) is None
    # Non-zero exit -> raw (never shrunk).
    out_err = _run_hook_inproc(monkeypatch, tmp_path, cmd, raw, session_id=sid, exit_code=1)
    assert out_err is None or out_err == raw
    # Non-empty stderr -> raw (never shrunk).
    out_stderr = _run_hook_inproc(monkeypatch, tmp_path, cmd, raw, session_id=sid, stderr="sed: warning\n")
    assert out_stderr is None or out_stderr == raw
    # Kill-switch -> raw (never shrunk).
    monkeypatch.setenv("TOKEN_OPTIMIZER_CARRY_SHRINK", "0")
    out_off = _run_hook_inproc(monkeypatch, tmp_path, cmd, raw, session_id=sid)
    assert out_off is None or out_off == raw
    assert "lines omitted" not in (out_off or "")


def test_hot_path_zero_import_on_short_bash_and_python39_compat(tmp_path):
    """Hot-path latency & Python 3.9 parity:
    1. Short Bash output never imports carry_result_shrink.
    2. Full PostToolUse shrink on 120-line re-read stays well below 60ms in-process budget.
    3. Direct module import and execution succeed under /usr/bin/python3 (Python 3.9.6).
    """
    py_bin = "/usr/bin/python3" if Path("/usr/bin/python3").is_file() else sys.executable
    snap = tmp_path / "snap"
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(tmp_path),
        "TOKEN_OPTIMIZER_SNAPSHOT_DIR": str(snap),
        "CLAUDE_SESSION_ID": "56565656-1111-2222-3333-444444444444",
    }
    # 1. Verify short Bash call NEVER imports carry_result_shrink.
    short_payload = json.dumps({
        "session_id": env["CLAUDE_SESSION_ID"],
        "tool_name": "Bash",
        "tool_use_id": "tu_short",
        "tool_input": {"command": "echo hi"},
        "tool_response": {"stdout": "hi\n", "stderr": "", "exit_code": 0},
    })
    probe = (
        f"import io, json, sys; sys.path.insert(0, {str(SCRIPTS)!r}); "
        "import bash_compress_hook as bch; "
        f"bch._run(json.loads({short_payload!r})); "
        "print('IMPORTED' if 'carry_result_shrink' in sys.modules else 'CLEAN')"
    )
    res = subprocess.run([py_bin, "-I", "-S", "-B", "-c", probe], env=env, capture_output=True, text=True, timeout=15)
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == "CLEAN"

    # 2. Verify Python 3.9.6 in-process latency on both classes is < 25ms median (well under 60ms ceiling).
    raw = _make_source_file(120)
    search_raw = "\n".join(
        f"packages/core/services/mod_{i % 6:02d}/worker.py:{10 + i}:    val = process_{i:03d}(ctx)"
        for i in range(1, 61)
    ) + "\n"
    bench_code = "\n".join([
        "import json, sys, time",
        f"sys.path.insert(0, {str(SCRIPTS)!r})",
        "import carry_result_shrink as crs",
        f"raw = {raw!r}",
        f"sraw = {search_raw!r}",
        "crs.shrink_file_read_output(\"sed -n '1,120p' src/w.py\", raw, store_id='bench')",
        "t_fr = []",
        "t_sr = []",
        "for _ in range(10):",
        "    t0 = time.perf_counter_ns()",
        "    out1 = crs.shrink_file_read_output(\"sed -n '1,120p' src/w.py\", raw, store_id='bench')",
        "    t_fr.append((time.perf_counter_ns() - t0) / 1e6)",
        "    assert out1 is not None",
        "    t0 = time.perf_counter_ns()",
        "    out2 = crs.shrink_search_output('cd /repo && grep -rn process packages/ || true', sraw, store_id='bench', allow_cap=True)",
        "    t_sr.append((time.perf_counter_ns() - t0) / 1e6)",
        "    assert out2 is not None",
        "print(json.dumps({'fr': t_fr, 'sr': t_sr}))",
    ])
    bres = subprocess.run([py_bin, "-I", "-S", "-B", "-c", bench_code], env=env, capture_output=True, text=True, timeout=20)
    assert bres.returncode == 0, bres.stderr
    timings = json.loads(bres.stdout)
    assert statistics.median(timings["fr"]) < 25.0, timings["fr"]
    assert statistics.median(timings["sr"]) < 25.0, timings["sr"]
