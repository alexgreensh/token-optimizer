#!/usr/bin/env python3
"""Fixture generators, effect verifiers and strict p95 gate for scripts/bench_hooks.py."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import time

SID = "c7d694cd-6364-4d28-bb7c-83918419b018"
PRIOR_SID = "a1b2c3d4-1111-4222-8333-000000000001"
FIXTURE_NAME = "fixture.txt"
DECISION_TEXT = "Preserve strict nearest-rank p95 latency gate for fixture.txt"
MCP_BODY = "".join(f"line {i:04d}: mcp lookup record for fixture module value={i * 7}\n" for i in range(220))
BASH_FIND_OUTPUT = "\n".join(f"./src/pkg{i % 9}/module_{i:04d}.py" for i in range(700)) + "\n"
FIXTURE_CODE = "".join(
    f"def fixture_handler_{i}(request, retries={i}):\n"
    f"    \"\"\"Handle fixture request {i}.\"\"\"\n"
    f"    return request.get('id', {i}) + retries\n\n"
    for i in range(40)
)

# Independent pinned registration inventory across all 4 benchmarked runtimes
# (49 total cases: 47 blocking + 2 async-only Claude PreToolUse Agent/Task).
# Never derived from bench_hooks.registrations(), so a broken or truncated
# enumeration cannot pass coverage vacuously.
EXPECTED_BENCHMARK_CASES: tuple[tuple[str, str, str], ...] = (
    # Claude Code (26: 24 blocking + 2 async-only)
    ("claude", "PreToolUse", "Agent"),
    ("claude", "PreToolUse", "Read"),
    ("claude", "PreToolUse", "Task"),
    ("claude", "PreToolUse", "mcp__fixture__lookup"),
    ("claude", "PreCompact", ""),
    ("claude", "SessionStart", ""),
    ("claude", "SubagentStart", ""),
    ("claude", "Stop", ""),
    ("claude", "SessionEnd", ""),
    ("claude", "StopFailure", ""),
    ("claude", "UserPromptSubmit", ""),
    ("claude", "PostToolUse", "Agent"),
    ("claude", "PostToolUse", "Bash"),
    ("claude", "PostToolUse", "Edit"),
    ("claude", "PostToolUse", "Glob"),
    ("claude", "PostToolUse", "Grep"),
    ("claude", "PostToolUse", "MultiEdit"),
    ("claude", "PostToolUse", "NotebookEdit"),
    ("claude", "PostToolUse", "PowerShell"),
    ("claude", "PostToolUse", "Read"),
    ("claude", "PostToolUse", "Write"),
    ("claude", "PostToolUse", "mcp__fixture__lookup"),
    ("claude", "PostToolUseFailure", "Bash"),
    ("claude", "PostToolUseFailure", "PowerShell"),
    ("claude", "PostCompact", ""),
    ("claude", "CwdChanged", ""),
    # Codex (7)
    ("codex", "Stop", ""),
    ("codex", "SessionStart", ""),
    ("codex", "UserPromptSubmit", ""),
    ("codex", "SubagentStart", ""),
    ("codex", "SubagentStop", ""),
    ("codex", "PostToolUse", "Bash"),
    ("codex", "PreToolUse", "Bash"),
    # Cursor (12)
    ("cursor", "sessionStart", ""),
    ("cursor", "preToolUse", "Read"),
    ("cursor", "preToolUse", "Shell"),
    ("cursor", "postToolUse", ""),
    ("cursor", "preCompact", ""),
    ("cursor", "stop", ""),
    ("cursor", "sessionEnd", ""),
    ("cursor", "afterAgentResponse", ""),
    ("cursor", "postToolUseFailure", ""),
    ("cursor", "afterShellExecution", ""),
    ("cursor", "subagentStart", ""),
    ("cursor", "subagentStop", ""),
    # Antigravity (4)
    ("antigravity", "PreToolUse", "run_command"),
    ("antigravity", "SessionStart", ""),
    ("antigravity", "PreInvocation", ""),
    ("antigravity", "Stop", ""),
)

_TIMING_FIELDS = (
    "p50_ms", "p95_ms", "max_ms",
    "async_p50_ms", "async_p95_ms", "async_max_ms",
)


def _ensure_scripts_on_path(root: Path | None = None) -> None:
    repo = root or Path(__file__).resolve().parents[1]
    scripts = str(repo / "skills" / "token-optimizer" / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)


def nearest_rank_p95(samples) -> float:
    """Strict nearest-rank 95th percentile: sorted[ceil(0.95 * n) - 1]."""
    raw = list(samples)
    if not raw:
        raise ValueError("cannot compute nearest-rank p95 of empty sample set")
    values: list[float] = []
    for x in raw:
        v = float(x)
        if not math.isfinite(v) or v < 0.0:
            raise ValueError(f"invalid non-finite or negative timing sample: {x!r}")
        values.append(v)
    values.sort()
    index = math.ceil(0.95 * len(values)) - 1
    return values[max(0, min(index, len(values) - 1))]


def write_transcript(path: Path, large: bool, runtime: str = "claude") -> None:
    """Write a realistic mixed transcript in the runtime's native JSONL schema."""
    stamp = "2026-12-20T10:00:00Z"
    pad = "fixture " * 64
    if runtime == "codex":
        meta = json.dumps({"type": "session_meta", "timestamp": stamp,
                           "payload": {"id": SID, "cwd": "/work/fixture", "originator": "codex_cli_rs"}})
        turns = [
            json.dumps({"type": "response_item", "timestamp": stamp,
                        "payload": {"type": "message", "role": "user", "content": [
                            {"type": "input_text", "text": f"Fix latency bug in {FIXTURE_NAME}. {pad}"}]}}),
            json.dumps({"type": "response_item", "timestamp": stamp,
                        "payload": {"type": "function_call", "name": "exec_command", "call_id": "call_1",
                                    "arguments": json.dumps({"cmd": f"cat {FIXTURE_NAME}"})}}),
            json.dumps({"type": "response_item", "timestamp": stamp,
                        "payload": {"type": "function_call_output", "call_id": "call_1",
                                    "output": "def fixture_handler_0(): return 0"}}),
            json.dumps({"type": "response_item", "timestamp": stamp,
                        "payload": {"type": "custom_tool_call", "name": "apply_patch", "call_id": "patch_1",
                                    "input": f"*** Begin Patch\n*** Update File: {FIXTURE_NAME}\n@@\n-a\n+b\n*** End Patch"}}),
            json.dumps({"type": "response_item", "timestamp": stamp,
                        "payload": {"type": "message", "role": "assistant", "content": [
                            {"type": "output_text", "text": f"Updated {FIXTURE_NAME}. Next: run tests?"}]}}),
            json.dumps({"type": "event_msg", "timestamp": stamp,
                        "payload": {"type": "user_message", "message": f"Verify {FIXTURE_NAME} {pad}"}}),
        ]
        target = 13000 if large else len(turns)
        with path.open("w", encoding="utf-8") as out:
            out.write(meta + "\n")
            for i in range(target):
                out.write(turns[i % len(turns)] + "\n")
        return

    if runtime == "cursor":
        # Native Cursor TranscriptStore JSONL: top-level `role`, `message.content`
        # blocks (`text` / `tool_use`), and terminal `turn_ended` record.
        turns = [
            json.dumps({"role": "user", "message": {"content": [
                {"type": "text", "text": f"Inspect {FIXTURE_NAME} and fix latency regression. {pad}"}]}}),
            json.dumps({"role": "assistant", "message": {"content": [
                {"type": "text", "text": f"Reading {FIXTURE_NAME} and updating the handler. TODO: verify gate?"},
                {"type": "tool_use", "name": "Read", "input": {"file_path": FIXTURE_NAME}}]}}),
            json.dumps({"type": "turn_ended", "status": "success"}),
        ]
        target = 4200 if large else len(turns)
        with path.open("w", encoding="utf-8") as out:
            for i in range(target - 1):
                out.write(turns[i % 2] + "\n")
            out.write(turns[2] + "\n")
        return

    # Mixed Claude Code JSONL: user prompts, assistant text + tool_use + usage, tool_result.
    turns = [
        json.dumps({"type": "user", "sessionId": SID, "cwd": "/work/fixture", "timestamp": stamp,
                    "message": {"role": "user", "content": f"Fix latency bug in {FIXTURE_NAME}. {pad}"}}),
        json.dumps({"type": "assistant", "sessionId": SID, "cwd": "/work/fixture", "timestamp": stamp,
                    "message": {
                        "role": "assistant", "model": "claude-sonnet-4-20250514",
                        "content": [
                            {"type": "text", "text": f"Inspecting {FIXTURE_NAME} now. TODO: verify?"},
                            {"type": "tool_use", "id": "toolu_fix_1", "name": "Read",
                             "input": {"file_path": FIXTURE_NAME}},
                        ],
                        "usage": {"input_tokens": 1200, "output_tokens": 250,
                                  "cache_read_input_tokens": 32000, "cache_creation_input_tokens": 1800},
                    }}),
        json.dumps({"type": "user", "sessionId": SID, "cwd": "/work/fixture", "timestamp": stamp,
                    "message": {"role": "user", "content": [
                        {"type": "tool_result", "tool_use_id": "toolu_fix_1",
                         "content": "def fixture_handler_0(): return 0"}]}}),
    ]
    target = 13000 if large else 6
    with path.open("w", encoding="utf-8") as out:
        for i in range(target):
            out.write(turns[i % len(turns)] + "\n")


def write_legacy_broken_cursor_transcript(path: Path) -> None:
    """The old broken bench_hooks fixture (role nested inside message, missing top-level role)."""
    stamp = "2026-12-20T10:00:00Z"
    row = {"type": "user", "sessionId": SID, "timestamp": stamp,
           "message": {"role": "user", "content": "fixture " * 64}}
    line = json.dumps(row) + "\n"
    path.write_text(line + line, encoding="utf-8")


def build_populated_store_template(root: Path, dest_db: Path) -> Path:
    """Create one populated SessionStore SQLite DB in scratch to copy into homes."""
    _ensure_scripts_on_path(root)
    import delta_diff
    import session_store
    import token_estimate

    snap = dest_db.parent / "_seed_snap"
    store = session_store.SessionStore(SID, snapshot_dir=snap)
    try:
        seed_path = str((dest_db.parent / FIXTURE_NAME).resolve())
        entry = {
            "mtime_ns": 1700000000_000_000_000,
            "size_bytes": len(FIXTURE_CODE.encode("utf-8")),
            "ranges_seen": [[0, 0]],
            "content_hash": delta_diff.content_hash(FIXTURE_CODE),
            "tokens_est": token_estimate.estimate_tokens(FIXTURE_CODE),
            "read_count": 2,
            "last_access": time.time(),
            "pending_read": "",
        }
        store.upsert_file_entry(seed_path, entry)
        store.insert_intel_event("Bash", "seed_intel_1", f"Decision: {DECISION_TEXT}", len(DECISION_TEXT))
        store.insert_tool_output(
            tool_use_id="seed_out_1", tool_name="Bash", tool_type="bash",
            command_or_path="pytest tests/", output_hash="0123456789abcdef",
            output_chars=4000, output_tokens_est=1000,
            compressed_preview="10 passed", output_text="10 passed\n" * 100,
        )
        store.set_meta("current_mode", "debugging")
    finally:
        store.close()
    dest_db.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(snap / "session-store" / f"{SID}.db", dest_db)
    shutil.rmtree(snap, ignore_errors=True)
    return dest_db


def seed_file_read_row(proj: Path, snap: Path, *, confirmed: bool = True,
                       pending_ticket: str = "") -> tuple[str, int]:
    """Seed a valid absolute-path file_reads row in SessionStore, assert it exists,
    and return (abs_fixture_path, current_reset_epoch)."""
    _ensure_scripts_on_path()
    import delta_diff
    import session_store
    import token_estimate

    fixture = (proj / FIXTURE_NAME).resolve()
    abs_fixture = str(fixture)
    st = os.stat(abs_fixture)
    digest = delta_diff.content_hash(FIXTURE_CODE)
    tokens = token_estimate.estimate_tokens(FIXTURE_CODE)
    entry = {
        "mtime_ns": st.st_mtime_ns,
        "size_bytes": st.st_size,
        "ranges_seen": [[0, 0]] if confirmed else [],
        "content_hash": digest if confirmed else None,
        "tokens_est": tokens,
        "read_count": 2 if confirmed else 1,
        "last_access": time.time(),
        "pending_read": "" if confirmed else pending_ticket,
    }
    store = session_store.SessionStore(SID, snapshot_dir=snap)
    try:
        store.upsert_file_entry(abs_fixture, entry)
        check = store.get_file_entry(abs_fixture)
        assert check is not None, f"Failed to seed file_reads row for {abs_fixture}"
        assert check["mtime_ns"] == st.st_mtime_ns and check["mtime_ns"] > 0
        assert check["size_bytes"] == st.st_size and check["size_bytes"] > 0
        if confirmed:
            assert check["ranges_seen"] == [[0, 0]]
            assert check["content_hash"] == digest
        else:
            assert check["pending_read"] == pending_ticket
        return abs_fixture, store.get_reset_epoch()
    finally:
        store.close()


def seed_read_cache(proj: Path, snap: Path) -> Path:
    """Seed a legacy JSON read-cache entry for fixture.txt so clear/reset effects are verifiable."""
    cache_dir = snap / "read-cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file = cache_dir / f"{SID}.json"
    fixture_path = str((proj / FIXTURE_NAME).resolve())
    cache_file.write_text(json.dumps({
        fixture_path: {"hash": "seedhash", "mtime": 1700000000.0, "size": len(FIXTURE_CODE),
                       "tokens_est": 200, "read_count": 1, "delivered": True}
    }), encoding="utf-8")
    return cache_file


def seed_prior_checkpoint(home: Path, proj: Path, runtime: str) -> None:
    """Seed a prior session checkpoint + sidecar so SessionStart restore has real state."""
    body = (
        f"# Session Checkpoint ({PRIOR_SID})\n"
        f"_Captured 2026-12-20 09:59:00_\n\n"
        f"## Active Work\n"
        f"- Project: {proj}\n"
        f"- Active file: {proj / FIXTURE_NAME}\n\n"
        f"## Decisions\n"
        f"- {DECISION_TEXT}\n"
    )
    if runtime in ("claude", "codex"):
        cp_dir = home / ("." + runtime) / "token-optimizer" / "checkpoints"
        cp_dir.mkdir(parents=True, exist_ok=True)
        stem = f"{PRIOR_SID}-20261220-095900-stop"
        (cp_dir / f"{stem}.md").write_text(body, encoding="utf-8")
        sidecar = {
            "session_id": PRIOR_SID,
            "project_cwd": str(proj),
            "files_modified": [str(proj / FIXTURE_NAME)],
            "files_read": [str(proj / FIXTURE_NAME)],
            "recent_prompts": [f"Fix latency bug in {FIXTURE_NAME}"],
            "summary": DECISION_TEXT,
        }
        (cp_dir / f"{stem}.json").write_text(json.dumps(sidecar), encoding="utf-8")
    elif runtime == "cursor":
        import hashlib
        rdir = home / ".cursor" / "token-optimizer" / "restore-context"
        rdir.mkdir(parents=True, exist_ok=True)
        norm = os.path.normcase(os.path.realpath(os.path.normpath(str(proj))))
        digest = hashlib.sha1(norm.encode("utf-8", "replace")).hexdigest()
        stamp = f"<!-- source-end: {time.time() - 60:.3f} -->\n"
        (rdir / f"{digest}.md").write_text(stamp + body, encoding="utf-8")
    elif runtime == "antigravity":
        import hashlib
        ag_dir = home / ".gemini" / "token-optimizer"
        ag_dir.mkdir(parents=True, exist_ok=True)
        norm = os.path.normcase(str(proj.resolve(strict=False)))
        wid = hashlib.sha256(("antigravity-workspace\0" + norm).encode("utf-8", "surrogatepass")).hexdigest()
        restore_md = (
            f"# Antigravity Restore\n"
            f"- Workspace id: {wid}\n"
            f"- NOTE: that session ended without a clean shutdown (crash/kill).\n"
        )
        (ag_dir / "restore-context.md").write_text(restore_md, encoding="utf-8")


def _checkpoint_names(home: Path, runtime: str) -> set[str]:
    cp_dir = home / ("." + runtime) / "token-optimizer" / "checkpoints"
    return {p.name for p in cp_dir.glob(f"{SID}-*.md")} if cp_dir.is_dir() else set()


def _codex_subagent_lines(home: Path) -> list[str]:
    f = home / ".codex" / "token-optimizer" / f"codex-subagents-{SID}.jsonl"
    return [ln for ln in f.read_text(encoding="utf-8").splitlines() if ln.strip()] if f.is_file() else []


def _pending_activity_ids(spool: Path) -> set[str]:
    ids: set[str] = set()
    if spool.is_dir():
        for p in spool.iterdir():
            if p.suffix == ".pending":
                try:
                    rec = json.loads(p.read_text(encoding="utf-8"))
                    if rec.get("kind") == "activity":
                        ids.add(str(rec.get("id") or p.stem))
                except (OSError, ValueError):
                    pass
    return ids


def _session_activity_count(snap: Path) -> int:
    """Race-free count of committed + un-committed activity records for SID."""
    db, spool = snap / "session-store" / f"{SID}.db", snap / "session-store" / f"{SID}.spool"
    db_count, receipts, p1 = 0, set(), set()
    for _ in range(20):
        p1, db_count, receipts = _pending_activity_ids(spool), 0, set()
        if db.is_file():
            try:
                with sqlite3.connect(str(db), timeout=5) as conn:
                    row = conn.execute("SELECT count(*) FROM activity_log").fetchone()
                    db_count = int(row[0]) if row else 0
                    try:
                        receipts = {r[0] for r in conn.execute("SELECT id FROM spool_receipts").fetchall()}
                    except sqlite3.Error:
                        receipts = set()
            except sqlite3.Error:
                pass
        if _pending_activity_ids(spool) == p1:
            return db_count + len(p1 - receipts)
        time.sleep(0.01)
    return db_count + len(p1 - receipts)


def _cursor_observed_lines(home: Path) -> list[str]:
    f = home / ".cursor" / "token-optimizer" / "observed-events.jsonl"
    return [ln for ln in f.read_text(encoding="utf-8").splitlines() if ln.strip()] if f.is_file() else []


def _cursor_tally(home: Path) -> dict:
    p = home / ".cursor" / "token-optimizer" / "sessions" / f"{SID}.json"
    try:
        data = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _streak_totals(snap: Path) -> tuple[int, int]:
    db = snap / "session-store" / f"{SID}.db"
    if db.is_file():
        try:
            with sqlite3.connect(str(db), timeout=5) as conn:
                row = conn.execute("SELECT COALESCE(SUM(streak), 0), COALESCE(SUM(fail_streak), 0) FROM command_run_streaks").fetchone()
                return (int(row[0]), int(row[1])) if row else (0, 0)
        except sqlite3.Error:
            pass
    return 0, 0


def _edit_marker_gen(snap: Path) -> int:
    p = snap / "session-store" / f"{SID}.markers" / "edit.gen"
    try:
        return int(json.loads(p.read_text(encoding="utf-8")).get("gen", 0)) if p.is_file() else 0
    except (OSError, ValueError, TypeError):
        return 0


def _archive_file_count(snap: Path) -> int:
    adir = snap / "tool-archive" / SID
    return sum(1 for p in adir.iterdir() if p.is_file() and p.name != "manifest.jsonl") if adir.is_dir() else 0


def prepare_case_state(home: Path, proj: Path, snap: Path, runtime: str, event: str,
                       store_template: Path | None, name: str = "") -> dict:
    """Seed required pre-sample state and capture baseline snapshot for delta checks."""
    tool_use_id = f"fixture-{time.time_ns()}"
    before: dict = {"tool_use_id": tool_use_id}

    if runtime == "claude":
        if event in ("PreCompact", "CwdChanged"):
            seed_read_cache(proj, snap)
            sdir = snap / "session-store"
            sdir.mkdir(parents=True, exist_ok=True)
            target = sdir / f"{SID}.db"
            if not target.exists() and store_template and store_template.is_file():
                shutil.copy2(store_template, target)
            abs_fixture, reset_epoch = seed_file_read_row(proj, snap, confirmed=True)
            before["abs_fixture"] = abs_fixture
            before["reset_epoch"] = reset_epoch
            if event == "PreCompact":
                before["checkpoints"] = _checkpoint_names(home, "claude")
        elif event == "PreToolUse" and name == "Read":
            before["abs_fixture"] = str((proj / FIXTURE_NAME).resolve())
        elif event == "SubagentStart":
            _ensure_scripts_on_path()
            import codemap_index as ci
            (proj / ".git").mkdir(exist_ok=True)
            old_snap = os.environ.get("TOKEN_OPTIMIZER_SNAPSHOT_DIR")
            os.environ["TOKEN_OPTIMIZER_SNAPSHOT_DIR"] = str(snap)
            try:
                db = ci.index_path(ci.find_project_root(proj.resolve()))
                db.parent.mkdir(parents=True, exist_ok=True)
                if not db.is_file():
                    with sqlite3.connect(str(db)) as conn:
                        conn.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")
                        conn.execute("CREATE TABLE IF NOT EXISTS files (path TEXT PRIMARY KEY)")
                        conn.execute("INSERT OR REPLACE INTO meta (k, v) VALUES ('complete', '1')")
                        conn.execute("INSERT OR REPLACE INTO meta (k, v) VALUES ('schema', ?)", (str(ci.SCHEMA_VERSION),))
                        conn.execute("INSERT OR REPLACE INTO files (path) VALUES ('fixture_module.py')")
                        conn.commit()
            finally:
                if old_snap is None:
                    os.environ.pop("TOKEN_OPTIMIZER_SNAPSHOT_DIR", None)
                else:
                    os.environ["TOKEN_OPTIMIZER_SNAPSHOT_DIR"] = old_snap
        elif event in ("Stop", "StopFailure"):
            before["checkpoints"] = _checkpoint_names(home, "claude")
        elif event == "SessionEnd":
            before["armed_at"] = time.time() - 1.0
        elif event == "PostCompact":
            qc = home / ".claude" / "token-optimizer" / f"quality-cache-{SID}.json"
            before["qcache_ts"] = qc.stat().st_mtime_ns if qc.is_file() else 0
        elif event == "PostToolUse" and name.startswith("mcp__"):
            before["savings_tool_archive"] = savings_event_count(snap / "trends.db", "tool_archive")
        elif event == "PostToolUse" and name == "Bash":
            before["compression_events"] = compression_event_count(snap / "trends.db")
        elif event == "PostToolUse" and name == "Agent":
            before["archive_files"] = _archive_file_count(snap)
        elif event == "PostToolUse" and name == "Read":
            _ensure_scripts_on_path()
            import read_delivery
            st = os.stat(proj / FIXTURE_NAME)
            ticket = read_delivery.pending(tool_use_id, 0, 0, st)
            abs_fixture, _ = seed_file_read_row(proj, snap, confirmed=False, pending_ticket=ticket)
            before["abs_fixture"] = abs_fixture
            before["pending_ticket"] = ticket
            before["activity_total"] = _session_activity_count(snap)
        elif event == "PostToolUse" and name in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
            before["activity_total"] = _session_activity_count(snap)
            before["edit_gen"] = _edit_marker_gen(snap)
        elif event == "PostToolUse" and name in ("Glob", "Grep", "PowerShell"):
            before["activity_total"] = _session_activity_count(snap)
        elif event == "PostToolUseFailure" and name in ("Bash", "PowerShell"):
            before["streak_totals"] = _streak_totals(snap)
    elif runtime == "codex":
        if event == "Stop":
            before["checkpoints"] = _checkpoint_names(home, "codex")
        elif event in ("SubagentStart", "SubagentStop"):
            before["codex_subagent_lines"] = len(_codex_subagent_lines(home))
        elif event == "PostToolUse" and name == "Bash":
            before["codex_activity_total"] = _session_activity_count(snap)
    elif runtime == "cursor":
        before["cursor_observed"] = len(_cursor_observed_lines(home))
        before["cursor_tally"] = _cursor_tally(home)
        if event == "preCompact":
            before["checkpoints"] = _checkpoint_names(home, "cursor")
    elif runtime == "antigravity":
        lease = home / ".gemini" / "token-optimizer" / "rollup.lease"
        before["ag_lease_exists"] = lease.is_file()

    return before


def build_payload(home: Path, proj: Path, local: Path, runtime: str, event: str, name: str,
                  *, tool_use_id: str | None = None) -> dict:
    """Build a realistic runtime-native payload exercising real decision and savings paths."""
    fixture_file = str((proj / FIXTURE_NAME).resolve())
    if runtime == "antigravity":
        return {
            "conversationId": SID,
            "invocationNum": 1,
            "workspacePaths": [str(proj)],
            "transcriptPath": str(local),
            "toolCall": {"name": name or "run_command", "args": {"CommandLine": "git status"}},
        }
    tool_name = name or ("Shell" if runtime == "cursor" else "Bash")
    args = {
        "file_path": fixture_file,
        "command": "git status" if (runtime in ("cursor", "codex") and event in ("preToolUse", "PreToolUse"))
                   else ("find . -name '*.py'" if event == "PostToolUse" else "pytest tests/test_fixture.py"),
        "pattern": "fixture_handler",
        "prompt": f"Continue work on {FIXTURE_NAME}",
        "description": "fixture",
        "subagent_type": "Explore",
        "query": "fixture_lookup",
    }
    if runtime == "claude" and event == "PostToolUse" and tool_name.startswith("mcp__"):
        tool_response = MCP_BODY
    elif runtime == "claude" and event == "PostToolUse" and tool_name == "Bash":
        tool_response = {"stdout": BASH_FIND_OUTPUT, "stderr": "", "exit_code": 0, "interrupted": False}
    elif runtime == "claude" and event == "PostToolUse" and tool_name == "Agent":
        tool_response = ("agent sub-report line for fixture analysis value=42\n" * 100)[:4200]
    elif event in ("PostToolUse", "postToolUse") and tool_name == "Read":
        tool_response = {"stdout": FIXTURE_CODE, "content": FIXTURE_CODE, "exit_code": 0}
    else:
        tool_response = {"stdout": "hello\n", "content": "hello\n", "exit_code": 0}
    payload = {
        "session_id": SID,
        "conversation_id": SID,
        "workspace_roots": [str(proj)],
        "cwd": str(proj),
        "hook_event_name": event,
        "tool_use_id": tool_use_id or f"fixture-{time.time_ns()}",
        "transcript_path": str(local),
        "source": "startup",
        "trigger": "auto",
        "prompt": f"Continue work on {FIXTURE_NAME}",
        "tool_name": tool_name,
        "tool_input": args,
        "tool_response": tool_response,
        "reason": "exit",
        "old_cwd": str(home),
        "new_cwd": str(proj),
        "context_usage_percent": 75,
        "context_tokens": 150000,
        "context_window_size": 200000,
    }
    # Populate error exclusively for failure events (never on success payloads).
    if event in ("PostToolUseFailure", "StopFailure", "postToolUseFailure"):
        payload["error"] = "Exit code 1\nfixture failure"
    if runtime == "claude" and event == "SubagentStart":
        payload["agent_id"] = payload["tool_use_id"]
    return payload


def savings_event_count(trends_db: Path, event_type: str | None = None) -> int:
    """Count durable savings_events rows with positive tokens_saved in trends.db."""
    if not trends_db.is_file():
        return 0
    try:
        with sqlite3.connect(str(trends_db), timeout=5) as conn:
            if event_type:
                row = conn.execute(
                    "SELECT count(*) FROM savings_events WHERE event_type = ? AND tokens_saved > 0",
                    (event_type,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT count(*) FROM savings_events WHERE tokens_saved > 0"
                ).fetchone()
            return int(row[0]) if row else 0
    except sqlite3.Error:
        return 0


def compression_event_count(trends_db: Path) -> int:
    """Count durable compression_events rows with positive token savings in trends.db."""
    if not trends_db.is_file():
        return 0
    try:
        with sqlite3.connect(str(trends_db), timeout=5) as conn:
            row = conn.execute(
                "SELECT count(*) FROM compression_events WHERE original_tokens > compressed_tokens"
            ).fetchone()
            return int(row[0]) if row else 0
    except sqlite3.Error:
        return 0


def _assert_new_checkpoint(home: Path, runtime: str, event: str,
                           before_names: set[str] | None) -> None:
    cp_dir = home / ("." + runtime) / "token-optimizer" / "checkpoints"
    after_names = _checkpoint_names(home, runtime)
    new_names = sorted(after_names - (before_names or set()))
    assert new_names, (
        f"{runtime.capitalize() if runtime == 'cursor' else runtime} {event} "
        f"did not capture a checkpoint for this sample"
    )
    newest = cp_dir / new_names[-1]
    body = newest.read_text(encoding="utf-8")
    assert FIXTURE_NAME in body, f"{runtime} {event} checkpoint missing fixture work: {body[:300]}"


def _assert_store_reset(snap: Path, event: str, before: dict) -> None:
    _ensure_scripts_on_path()
    import session_store

    assert not (snap / "read-cache" / f"{SID}.json").exists(), f"{event} did not clear legacy read cache"
    abs_fixture = before.get("abs_fixture")
    before_epoch = before.get("reset_epoch")
    store = session_store.SessionStore(SID, snapshot_dir=snap)
    try:
        if abs_fixture:
            assert store.get_file_entry(abs_fixture) is None, (
                f"{event} did not remove seeded file_reads row for {abs_fixture}"
            )
        assert store.get_all_file_entries() == {}, f"{event} left file_reads rows in SessionStore"
        if before_epoch is not None:
            after_epoch = store.get_reset_epoch()
            assert after_epoch > before_epoch, (
                f"{event} did not advance reset_epoch ({before_epoch} -> {after_epoch})"
            )
    finally:
        store.close()


def verify_case_effects(home: Path, snap: Path, runtime: str, event: str, name: str,
                        outputs: list[tuple[dict, bytes]], *, is_cold: bool = True,
                        before_state: dict | None = None) -> None:
    """Assert per-sample completed effects for ALL 49 benchmark cases (196/196 rows, 188/188 blocking)."""
    before = before_state or {}
    combined = b"\n".join(out for _, out in outputs)
    if runtime == "claude":
        if event == "PreToolUse" and name.startswith("mcp__"):
            assert outputs and outputs[0][1].strip(), f"MCP preflight emitted empty stdout: {outputs!r}"
            assert json.loads(outputs[0][1]) == {
                "hookSpecificOutput": {"hookEventName": "PreToolUse"}
            }, f"MCP preflight lost neutral envelope: {outputs!r}"
            return
        if event == "PreToolUse" and name == "Read":
            _ensure_scripts_on_path()
            import session_store
            store = session_store.SessionStore(SID, snapshot_dir=snap)
            try:
                entry = store.get_file_entry(before["abs_fixture"])
                assert entry is not None, "PreToolUse Read did not record file_reads row"
                assert entry.get("last_tool_use_id") == before["tool_use_id"], (
                    f"PreToolUse Read did not update last_tool_use_id: {entry}"
                )
                assert entry.get("pending_read"), f"PreToolUse Read missing pending_read ticket: {entry}"
            finally:
                store.close()
            return
        if event == "PreToolUse" and name in ("Agent", "Task"):
            assert len(outputs) >= 1, f"PreToolUse {name} executed no async hook"
            return
        if event == "PreCompact":
            assert b"COMPACTION GUIDANCE" in combined and b"session-specific" in combined, (
                f"PreCompact missing populated guidance: {combined!r}"
            )
            _assert_store_reset(snap, "PreCompact", before)
            _assert_new_checkpoint(home, "claude", "PreCompact", before.get("checkpoints"))
            return
        if event == "CwdChanged":
            _assert_store_reset(snap, "CwdChanged", before)
            return
        if event in ("Stop", "StopFailure"):
            _assert_new_checkpoint(home, "claude", event, before.get("checkpoints"))
            return
        if event == "SessionEnd":
            _ensure_scripts_on_path()
            from _measure import keepwarm_safety
            assert keepwarm_safety.session_ended(snap, SID, before.get("armed_at", 0.0)) is True, (
                "SessionEnd did not write canonical keepwarm end marker"
            )
            return
        if event == "SessionStart":
            text = combined.decode("utf-8", errors="replace").strip()
            assert text, "SessionStart emitted no restore envelope on seeded home"
            parsed = json.loads(text)
            hso = parsed.get("hookSpecificOutput") or {}
            if hso:
                assert hso.get("hookEventName") == "SessionStart", parsed
            restored = (hso.get("additionalContext") or "") + (parsed.get("systemMessage") or "")
            assert PRIOR_SID[:8] in restored, f"SessionStart missing restored checkpoint reference: {parsed}"
            marker = home / ".claude" / "token-optimizer" / f"once-ensure-health-{SID}.json"
            assert marker.is_file(), "SessionStart did not write once-ensure-health marker"
            return
        if event == "SubagentStart":
            parsed = json.loads(combined.decode("utf-8", errors="replace").strip() or "{}")
            hso = parsed.get("hookSpecificOutput") or {}
            assert hso.get("hookEventName") == "SubagentStart" and hso.get("additionalContext"), (
                f"SubagentStart did not emit codemap hint: {parsed}"
            )
            return
        if event == "UserPromptSubmit":
            qc = home / ".claude" / "token-optimizer" / f"quality-cache-{SID}.json"
            assert qc.is_file(), "UserPromptSubmit did not produce quality-cache file"
            data = json.loads(qc.read_text(encoding="utf-8"))
            assert data.get("measured") is True and isinstance(data.get("score"), (int, float)), data
            return
        if event == "PostCompact":
            qc = home / ".claude" / "token-optimizer" / f"quality-cache-{SID}.json"
            assert qc.is_file(), "PostCompact did not write quality-cache file"
            data = json.loads(qc.read_text(encoding="utf-8"))
            assert data.get("measured") is True and int(data.get("compactions") or 0) >= 1, data
            assert qc.stat().st_mtime_ns >= int(before.get("qcache_ts", 0)), "PostCompact did not refresh quality-cache"
            return
        if event == "PostToolUse" and name.startswith("mcp__"):
            parsed = json.loads(combined.decode("utf-8", errors="replace").strip() or "{}")
            hso = parsed.get("hookSpecificOutput") or {}
            assert hso.get("updatedMCPToolOutput"), f"PostToolUse MCP did not replace archive-eligible output: {parsed}"
            after_count = savings_event_count(snap / "trends.db", "tool_archive")
            prior_count = int(before.get("savings_tool_archive", 0))
            assert after_count > prior_count, (
                f"PostToolUse MCP dropped durable tool_archive savings event ({prior_count} -> {after_count})"
            )
            return
        if event == "PostToolUse" and name == "Bash":
            parsed = json.loads(combined.decode("utf-8", errors="replace").strip() or "{}")
            hso = parsed.get("hookSpecificOutput") or {}
            assert hso.get("updatedToolOutput"), f"PostToolUse Bash did not compress output: {parsed}"
            after_count = compression_event_count(snap / "trends.db")
            prior_count = int(before.get("compression_events", 0))
            assert after_count > prior_count, (
                f"PostToolUse Bash did not add durable compression_events row ({prior_count} -> {after_count})"
            )
            return
        if event == "PostToolUse" and name == "Agent":
            after_arc = _archive_file_count(snap)
            prior_arc = int(before.get("archive_files", 0))
            assert after_arc > prior_arc, f"PostToolUse Agent did not archive 4200-char output ({prior_arc} -> {after_arc})"
            return
        if event == "PostToolUse" and name == "Read" and before.get("abs_fixture"):
            _ensure_scripts_on_path()
            import delta_diff
            import session_store
            store = session_store.SessionStore(SID, snapshot_dir=snap)
            try:
                entry = store.get_file_entry(before["abs_fixture"])
                assert entry is not None, "PostToolUse Read lost file_reads row"
                assert entry.get("pending_read") == "", f"PostToolUse Read did not confirm pending_read: {entry}"
                assert entry.get("ranges_seen") == [[0, 0]], f"PostToolUse Read missing full range: {entry}"
                assert entry.get("content_hash") == delta_diff.content_hash(FIXTURE_CODE)
            finally:
                store.close()
            return
        if event == "PostToolUse" and name in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
            after_act = _session_activity_count(snap)
            prior_act = int(before.get("activity_total", 0))
            assert after_act > prior_act, f"PostToolUse {name} did not log activity ({prior_act} -> {after_act})"
            assert _edit_marker_gen(snap) > int(before.get("edit_gen", 0)), f"PostToolUse {name} did not publish edit marker"
            return
        if event == "PostToolUse" and name in ("Glob", "Grep", "PowerShell"):
            after_act = _session_activity_count(snap)
            prior_act = int(before.get("activity_total", 0))
            assert after_act > prior_act, f"PostToolUse {name} did not log activity ({prior_act} -> {after_act})"
            return
        if event == "PostToolUseFailure" and name in ("Bash", "PowerShell"):
            after_s, after_f = _streak_totals(snap)
            prior_s, prior_f = before.get("streak_totals", (0, 0))
            assert after_s > prior_s or after_f > prior_f, (
                f"PostToolUseFailure {name} did not advance command_run_streaks "
                f"(({prior_s}, {prior_f}) -> ({after_s}, {after_f}))"
            )
            return
    elif runtime == "codex":
        if event == "Stop":
            _assert_new_checkpoint(home, "codex", "Stop", before.get("checkpoints"))
            return
        if event == "SessionStart":
            text = combined.decode("utf-8", errors="replace").strip()
            assert text, "Codex SessionStart emitted no restore envelope on seeded home"
            parsed = json.loads(text)
            hso = parsed.get("hookSpecificOutput") or {}
            restored = (hso.get("additionalContext") or "") + (parsed.get("systemMessage") or "")
            assert PRIOR_SID[:8] in restored, f"Codex SessionStart missing restored checkpoint: {parsed}"
            return
        if event == "UserPromptSubmit":
            marker = home / ".codex" / "token-optimizer" / f"once-ensure-health-{SID}.json"
            assert marker.is_file(), "Codex UserPromptSubmit did not write once-ensure-health marker"
            if is_cold:
                text = combined.decode("utf-8", errors="replace").strip()
                assert text, "Codex UserPromptSubmit emitted no restore envelope on seeded home"
                parsed = json.loads(text)
                hso = parsed.get("hookSpecificOutput") or {}
                restored = (hso.get("additionalContext") or "") + (parsed.get("systemMessage") or "")
                assert PRIOR_SID[:8] in restored, f"Codex UserPromptSubmit missing restored checkpoint: {parsed}"
            else:
                qcs = list((home / ".codex" / "token-optimizer").glob(f"quality-cache-*{SID}*.json"))
                assert qcs, "Codex warm UserPromptSubmit missing quality-cache"
                data = json.loads(qcs[0].read_text(encoding="utf-8"))
                assert data.get("measured") is True and isinstance(data.get("score"), (int, float)), data
            return
        if event == "PreToolUse" and name == "Bash":
            parsed = json.loads(combined.decode("utf-8", errors="replace").strip() or "{}")
            hso = parsed.get("hookSpecificOutput") or {}
            assert (hso.get("updatedInput") or {}).get("command"), (
                f"Codex PreToolUse Bash did not emit updatedInput rewrite: {parsed}"
            )
            return
        if event in ("SubagentStart", "SubagentStop"):
            lines = _codex_subagent_lines(home)
            prior = int(before.get("codex_subagent_lines", 0))
            assert len(lines) > prior, (
                f"Codex {event} did not append subagent log entry ({prior} -> {len(lines)})"
            )
            expected_kind = "start" if event == "SubagentStart" else "stop"
            rec = json.loads(lines[-1])
            assert rec.get("event") == expected_kind, f"Codex {event} wrote unexpected record: {rec}"
            return
        if event == "PostToolUse" and name == "Bash":
            after_total = _session_activity_count(snap)
            prior_total = int(before.get("codex_activity_total", 0))
            assert after_total > prior_total, (
                f"Codex PostToolUse Bash did not record activity/spool event ({prior_total} -> {after_total})"
            )
            return
    elif runtime == "cursor":
        lines = _cursor_observed_lines(home)
        prior_obs = int(before.get("cursor_observed", 0))
        assert len(lines) > prior_obs, f"Cursor {event} did not append observed-events.jsonl ({prior_obs} -> {len(lines)})"
        tally = _cursor_tally(home)
        prev_tally = before.get("cursor_tally") or {}
        if event == "preCompact":
            _assert_new_checkpoint(home, "cursor", "preCompact", before.get("checkpoints"))
            msg = json.loads(combined.decode("utf-8", errors="replace").strip() or "{}")
            assert "checkpoint captured" in str(msg.get("user_message", "")), f"Cursor preCompact missing user_message: {msg}"
            return
        if event == "preToolUse" and name == "Shell":
            parsed = json.loads(combined.decode("utf-8", errors="replace").strip() or "{}")
            assert parsed.get("permission") == "allow" and (parsed.get("updated_input") or {}).get("command"), (
                f"Cursor preToolUse Shell did not emit rewrite: {parsed}"
            )
            return
        if event == "preToolUse" and name == "Read":
            last = json.loads(lines[-1])
            assert last.get("event") in ("preToolUse", "readCache"), last
            return
        if event == "sessionStart":
            assert tally.get("conversation_id") == SID, f"Cursor sessionStart did not write tally: {tally}"
            if is_cold:
                parsed = json.loads(combined.decode("utf-8", errors="replace").strip() or "{}")
                assert PRIOR_SID[:8] in str(parsed.get("additional_context", "")), (
                    f"Cursor sessionStart missing restored checkpoint: {parsed}"
                )
            return
        if event == "postToolUse":
            assert int(tally.get("tool_calls", 0)) > int(prev_tally.get("tool_calls", 0)), tally
            return
        if event == "stop":
            assert int(tally.get("turns", 0)) > int(prev_tally.get("turns", 0)), tally
            return
        if event == "sessionEnd":
            assert tally.get("final") is True, tally
            return
        if event == "postToolUseFailure":
            assert sum(int(v) for v in (tally.get("failures") or {}).values()) > sum(
                int(v) for v in (prev_tally.get("failures") or {}).values()
            ), tally
            return
        if event == "subagentStart":
            assert int(tally.get("subagents", 0)) > int(prev_tally.get("subagents", 0)), tally
            return
        if event in ("afterAgentResponse", "afterShellExecution", "subagentStop"):
            last = json.loads(lines[-1])
            assert last.get("event") == event, last
            return
    elif runtime == "antigravity":
        parsed = json.loads(combined.decode("utf-8", errors="replace").strip() or "{}")
        if event == "PreToolUse":
            assert parsed.get("decision") == "ask", f"Antigravity PreToolUse missing decision=ask: {parsed}"
            assert (parsed.get("overwrite") or {}).get("CommandLine"), f"Antigravity PreToolUse missing rewrite: {parsed}"
            return
        if event == "SessionStart":
            steps = parsed.get("injectSteps") or []
            assert steps and "clean shutdown" in str(steps), f"Antigravity SessionStart missing restore: {parsed}"
            return
        if event == "PreInvocation":
            nudge_file = home / ".gemini" / "token-optimizer" / "nudge-state" / f"{SID}.json"
            assert nudge_file.is_file(), "Antigravity PreInvocation did not persist nudge-state"
            if is_cold:
                steps = parsed.get("injectSteps") or []
                assert steps and "clean shutdown" in str(steps), f"Antigravity cold PreInvocation missing restore: {parsed}"
            else:
                assert parsed == {}, f"Antigravity warm PreInvocation repeated restore: {parsed}"
            return
        if event == "Stop":
            lease = home / ".gemini" / "token-optimizer" / "rollup.lease"
            assert lease.is_file(), "Antigravity Stop did not write rollup.lease"
            return
    raise AssertionError(f"Missing explicit effect verifier for {(runtime, event, name)}")


def validate_benchmark_rows(rows: list[dict],
                            expected_cases: list[tuple[str, str, str]] | tuple[tuple[str, str, str], ...] = EXPECTED_BENCHMARK_CASES,
                            sizes=("small", "large"), states=("cold", "warm"),
                            budget_ms: float | None = None) -> tuple[bool, list[str]]:
    """Verify exact 1x coverage per (case, size, state), finite non-negative timings, and optional strict p95 gate."""
    failures: list[str] = []
    if budget_ms is not None:
        try:
            bval = float(budget_ms)
        except (TypeError, ValueError):
            return False, [f"invalid budget_ms: {budget_ms!r}"]
        if not math.isfinite(bval) or bval <= 0.0:
            return False, [f"invalid non-finite or non-positive budget_ms: {budget_ms!r}"]
        budget_ms = bval
    if not expected_cases:
        return False, ["expected_cases is empty"]
    if not rows:
        return False, ["benchmark produced zero rows"]
    expected_keys = {
        (rt, ev, tool or "-", sz, st)
        for rt, ev, tool in expected_cases
        for sz in sizes
        for st in states
    }
    counts: dict[tuple[str, str, str, str, str], int] = {}
    for row in rows:
        key = (row["runtime"], row["event"], row["tool"] or "-", row["size"], row["state"])
        counts[key] = counts.get(key, 0) + 1
        vals: dict[str, float] = {}
        row_valid = True
        for field in _TIMING_FIELDS:
            raw = row.get(field)
            try:
                val = float(raw)
            except (TypeError, ValueError):
                failures.append(f"invalid timing {field}={raw!r} for {key}")
                row_valid = False
                continue
            if not math.isfinite(val) or val < 0.0:
                failures.append(f"non-finite or negative timing {field}={val!r} for {key}")
                row_valid = False
                continue
            vals[field] = val
        if row_valid:
            if vals["p50_ms"] > vals["p95_ms"] or vals["p95_ms"] > vals["max_ms"]:
                failures.append(
                    f"inconsistent blocking timings for {key}: "
                    f"p50={vals['p50_ms']} p95={vals['p95_ms']} max={vals['max_ms']}"
                )
            if vals["async_p50_ms"] > vals["async_p95_ms"] or vals["async_p95_ms"] > vals["async_max_ms"]:
                failures.append(
                    f"inconsistent async timings for {key}: "
                    f"p50={vals['async_p50_ms']} p95={vals['async_p95_ms']} max={vals['async_max_ms']}"
                )
            if budget_ms is not None and vals["p95_ms"] >= budget_ms:
                failures.append(
                    f"over budget ({budget_ms:.1f}ms): {key} p95={vals['p95_ms']:.3f}ms"
                )
    for key in sorted(expected_keys):
        seen = counts.get(key, 0)
        if seen == 0:
            failures.append(f"missing expected benchmark case: {key}")
        elif seen > 1:
            failures.append(f"duplicate benchmark case ({seen}x): {key}")
    extra = sorted(set(counts) - expected_keys)
    for key in extra:
        failures.append(f"unexpected benchmark case: {key}")
    return (len(failures) == 0), failures
