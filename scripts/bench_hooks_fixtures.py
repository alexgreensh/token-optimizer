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


def nearest_rank_p95(samples) -> float:
    """Strict nearest-rank 95th percentile: sorted[ceil(0.95 * n) - 1]."""
    values = sorted(float(x) for x in samples)
    if not values:
        raise ValueError("cannot compute nearest-rank p95 of empty sample set")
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
    scripts = str(root / "skills" / "token-optimizer" / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import session_store
    snap = dest_db.parent / "_seed_snap"
    store = session_store.SessionStore(SID, snapshot_dir=snap)
    try:
        entry = {"hash": "abc123", "mtime": 1700000000.0, "size": len(FIXTURE_CODE),
                 "tokens_est": 200, "read_count": 2, "delivered": True}
        store.upsert_file_entry(FIXTURE_NAME, entry)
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


def seed_read_cache(proj: Path, snap: Path) -> Path:
    """Seed a read-cache entry for fixture.txt so clear/reset effects are verifiable."""
    cache_dir = snap / "read-cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file = cache_dir / f"{SID}.json"
    fixture_path = str(proj / FIXTURE_NAME)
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
    elif runtime in ("cursor", "antigravity"):
        import hashlib
        base = ".gemini" if runtime == "antigravity" else ".cursor"
        rdir = home / base / "token-optimizer" / "restore-context"
        rdir.mkdir(parents=True, exist_ok=True)
        norm = os.path.normcase(os.path.realpath(os.path.normpath(str(proj))))
        digest = hashlib.sha1(norm.encode("utf-8", "replace")).hexdigest()
        stamp = f"<!-- source-end: {time.time() - 60:.3f} -->\n"
        (rdir / f"{digest}.md").write_text(stamp + body, encoding="utf-8")


def prepare_case_state(home: Path, proj: Path, snap: Path, runtime: str, event: str,
                       store_template: Path | None) -> None:
    """Ensure populated session state exists before running clear/compact/restore cases."""
    if runtime == "claude" and event in ("PreCompact", "CwdChanged"):
        seed_read_cache(proj, snap)
        if store_template and store_template.is_file():
            sdir = snap / "session-store"
            sdir.mkdir(parents=True, exist_ok=True)
            target = sdir / f"{SID}.db"
            if not target.exists() or event == "PreCompact":
                shutil.copy2(store_template, target)


def build_payload(home: Path, proj: Path, local: Path, runtime: str, event: str, name: str) -> dict:
    """Build a realistic runtime-native payload exercising real decision and savings paths."""
    fixture_file = str(proj / FIXTURE_NAME)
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
    else:
        tool_response = {"stdout": "hello\n", "content": "hello\n", "exit_code": 0}
    payload = {
        "session_id": SID,
        "conversation_id": SID,
        "workspace_roots": [str(proj)],
        "cwd": str(proj),
        "hook_event_name": event,
        "tool_use_id": f"fixture-{time.time_ns()}",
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
    if event in ("PostToolUseFailure", "StopFailure", "postToolUseFailure"):
        payload["error"] = "Exit code 1\nfixture failure"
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


def verify_case_effects(home: Path, snap: Path, runtime: str, event: str, name: str,
                        outputs: list[tuple[dict, bytes]], *, is_cold: bool = True) -> None:
    """Assert completed effects (guidance, checkpoints, resets, rewrites, ledger rows)."""
    combined = b"\n".join(out for _, out in outputs)
    if runtime == "claude":
        if event == "PreToolUse" and name.startswith("mcp__"):
            assert outputs and outputs[0][1].strip(), f"MCP preflight emitted empty stdout: {outputs!r}"
            assert json.loads(outputs[0][1]) == {
                "hookSpecificOutput": {"hookEventName": "PreToolUse"}
            }, f"MCP preflight lost neutral envelope: {outputs!r}"
        elif event == "PreCompact":
            assert b"COMPACTION GUIDANCE" in combined and b"session-specific" in combined, (
                f"PreCompact missing populated guidance: {combined!r}"
            )
            assert not (snap / "read-cache" / f"{SID}.json").exists(), "PreCompact did not clear read cache"
            cps = list((home / ".claude" / "token-optimizer" / "checkpoints").glob(f"{SID}-*.md"))
            assert cps, "PreCompact did not write checkpoint"
            assert FIXTURE_NAME in cps[-1].read_text(encoding="utf-8"), "PreCompact checkpoint lost fixture work"
        elif event == "CwdChanged":
            assert not (snap / "read-cache" / f"{SID}.json").exists(), "CwdChanged did not clear read cache"
        elif event in ("Stop", "StopFailure"):
            cps = list((home / ".claude" / "token-optimizer" / "checkpoints").glob(f"{SID}-*.md"))
            assert cps, f"{event} did not write checkpoint"
            assert FIXTURE_NAME in cps[-1].read_text(encoding="utf-8"), f"{event} checkpoint lost fixture work"
        elif event == "SessionStart" and is_cold:
            text = combined.decode("utf-8", errors="replace").strip()
            assert text, "SessionStart emitted no restore envelope on seeded home"
            parsed = json.loads(text)
            hso = parsed.get("hookSpecificOutput") or {}
            if hso:
                assert hso.get("hookEventName") == "SessionStart", parsed
            restored = (hso.get("additionalContext") or "") + (parsed.get("systemMessage") or "")
            assert PRIOR_SID[:8] in restored, f"SessionStart missing restored checkpoint reference: {parsed}"
        elif event == "PostToolUse" and name.startswith("mcp__"):
            parsed = json.loads(combined.decode("utf-8", errors="replace").strip() or "{}")
            hso = parsed.get("hookSpecificOutput") or {}
            assert hso.get("updatedMCPToolOutput"), f"PostToolUse MCP did not replace archive-eligible output: {parsed}"
            assert savings_event_count(snap / "trends.db", "tool_archive") > 0, (
                "PostToolUse MCP dropped durable tool_archive savings event"
            )
        elif event == "PostToolUse" and name == "Bash":
            parsed = json.loads(combined.decode("utf-8", errors="replace").strip() or "{}")
            hso = parsed.get("hookSpecificOutput") or {}
            assert hso.get("updatedToolOutput"), f"PostToolUse Bash did not compress output: {parsed}"
            assert compression_event_count(snap / "trends.db") > 0, (
                "PostToolUse Bash dropped durable compression_events row"
            )
    elif runtime == "cursor":
        if event == "preCompact":
            cps = list((home / ".cursor" / "token-optimizer" / "checkpoints").glob(f"{SID}-*.md"))
            assert cps, "Cursor preCompact did not capture a checkpoint"
            body = cps[-1].read_text(encoding="utf-8")
            assert FIXTURE_NAME in body, f"Cursor checkpoint missing fixture work: {body[:300]}"
            msg = json.loads(combined.decode("utf-8", errors="replace").strip() or "{}")
            assert "checkpoint captured" in str(msg.get("user_message", "")), f"Cursor preCompact missing user_message: {msg}"
        elif event == "preToolUse" and name == "Shell":
            parsed = json.loads(combined.decode("utf-8", errors="replace").strip() or "{}")
            assert parsed.get("permission") == "allow" and (parsed.get("updated_input") or {}).get("command"), (
                f"Cursor preToolUse Shell did not emit rewrite: {parsed}"
            )
    elif runtime == "antigravity":
        if event == "PreToolUse":
            parsed = json.loads(combined.decode("utf-8", errors="replace").strip() or "{}")
            assert parsed.get("decision") == "ask", f"Antigravity PreToolUse missing decision=ask: {parsed}"
            assert (parsed.get("overwrite") or {}).get("CommandLine"), f"Antigravity PreToolUse missing rewrite: {parsed}"


def validate_benchmark_rows(rows: list[dict], expected_cases: list[tuple[str, str, str]],
                            sizes=("small", "large"), states=("cold", "warm"),
                            budget_ms: float | None = None) -> tuple[bool, list[str]]:
    """Verify exact 1x coverage per (case, size, state) and optional strict p95 gate."""
    failures: list[str] = []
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
        if budget_ms is not None and float(row["p95_ms"]) >= budget_ms:
            failures.append(
                f"over budget ({budget_ms:.1f}ms): {key} p95={float(row['p95_ms']):.3f}ms"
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
