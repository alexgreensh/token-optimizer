#!/usr/bin/env python3
"""Fixture transcript and state seeders for R7 hook benchmarks.

Supports small, large, and unique-large native transcripts (Claude Code, Codex,
Cursor), populated SessionStore templates, prior checkpoints, and cohort state
seeding (install, upgrade, reboot, clear, warm). Python 3.9 compatible.
"""
from __future__ import annotations

import hashlib
import json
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
MCP_BODY = "".join(
    f"line {i:04d}: mcp lookup record for fixture module value={i * 7}\n"
    for i in range(220)
)
BASH_FIND_OUTPUT = "\n".join(
    f"./src/pkg{i % 9}/module_{i:04d}.py" for i in range(700)
) + "\n"
FIXTURE_CODE = "".join(
    f"def fixture_handler_{i}(request, retries={i}):\n"
    f"    \"\"\"Handle fixture request {i}.\"\"\"\n"
    f"    return request.get('id', {i}) + retries\n\n"
    for i in range(40)
)


def ensure_scripts_on_path(root: Path | None = None) -> None:
    repo = root or Path(__file__).resolve().parents[1]
    scripts = str(repo / "skills" / "token-optimizer" / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)


def write_transcript(path: Path, size: bool | str, runtime: str = "claude", *, cwd: str = "/work/fixture") -> None:
    """Write a native JSONL transcript in small, large, or unique-large shape."""
    if isinstance(size, bool):
        mode = "large" if size else "small"
    else:
        mode = str(size).strip().lower()
    if mode not in ("small", "large", "unique-large"):
        raise ValueError(f"unknown fixture size: {size!r}")

    stamp = "2026-12-20T10:00:00Z"
    pad = "fixture " * 64
    path.parent.mkdir(parents=True, exist_ok=True)

    if mode == "unique-large":
        _write_unique_large_transcript(path, runtime)
        return

    large = (mode == "large")
    if runtime == "codex":
        meta = json.dumps({
            "type": "session_meta", "timestamp": stamp,
            "payload": {"id": SID, "cwd": cwd, "originator": "codex_cli_rs"},
        })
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


def _write_unique_large_transcript(path: Path, runtime: str) -> None:
    """Write varied non-repeating native records with unique IDs, edits and compactions."""
    if runtime == "codex":
        with path.open("w", encoding="utf-8") as out:
            out.write(json.dumps({
                "type": "session_meta", "timestamp": "2026-12-20T10:00:00Z",
                "payload": {"id": SID, "cwd": "/work/fixture", "originator": "codex_cli_rs"},
            }) + "\n")
            for i in range(13000):
                sec = i % 60
                mn = (i // 60) % 60
                ts = f"2026-12-20T10:{mn:02d}:{sec:02d}Z"
                mod = i % 5
                if mod == 0:
                    rec = {"type": "response_item", "timestamp": ts, "payload": {
                        "type": "message", "role": "user",
                        "content": [{"type": "input_text", "text": f"Turn {i}: update {FIXTURE_NAME} step {i}"}]}}
                elif mod == 1:
                    rec = {"type": "response_item", "timestamp": ts, "payload": {
                        "type": "function_call", "name": "exec_command", "call_id": f"call_{i}",
                        "arguments": json.dumps({"cmd": f"pytest -k test_{i % 50}"})}}
                elif mod == 2:
                    rec = {"type": "response_item", "timestamp": ts, "payload": {
                        "type": "function_call_output", "call_id": f"call_{i - 1}",
                        "output": f"passed step {i}"}}
                elif mod == 3:
                    rec = {"type": "response_item", "timestamp": ts, "payload": {
                        "type": "custom_tool_call", "name": "apply_patch", "call_id": f"patch_{i}",
                        "input": f"*** Begin Patch\n*** Update File: {FIXTURE_NAME}\n@@\n-v{i}\n+v{i + 1}\n*** End Patch"}}
                else:
                    rec = {"type": "response_item", "timestamp": ts, "payload": {
                        "type": "message", "role": "assistant",
                        "content": [{"type": "output_text", "text": f"Completed step {i} on {FIXTURE_NAME}."}]}}
                out.write(json.dumps(rec) + "\n")
        return

    if runtime == "cursor":
        with path.open("w", encoding="utf-8") as out:
            for i in range(4199):
                if i % 2 == 0:
                    rec = {"role": "user", "message": {"content": [
                        {"type": "text", "text": f"Step {i}: inspect {FIXTURE_NAME} case {i}"}]}}
                else:
                    rec = {"role": "assistant", "message": {"content": [
                        {"type": "text", "text": f"Updated {FIXTURE_NAME} item {i}."},
                        {"type": "tool_use", "name": "Read" if i % 4 == 1 else "Edit",
                         "input": {"file_path": FIXTURE_NAME, "seq": i}}]}}
                out.write(json.dumps(rec) + "\n")
            out.write(json.dumps({"type": "turn_ended", "status": "success"}) + "\n")
        return

    with path.open("w", encoding="utf-8") as out:
        for i in range(13000):
            sec = i % 60
            mn = (i // 60) % 60
            ts = f"2026-12-20T10:{mn:02d}:{sec:02d}Z"
            if i == 6500:
                rec = {"type": "system", "subtype": "compact_boundary", "sessionId": SID,
                       "timestamp": ts, "content": "Conversation compacted"}
            elif i % 3 == 0:
                rec = {"type": "user", "sessionId": SID, "cwd": "/work/fixture", "timestamp": ts,
                       "message": {"role": "user", "content": f"Step {i}: refine {FIXTURE_NAME} handler_{i % 40}"}}
            elif i % 3 == 1:
                tool_name = "Edit" if i % 9 == 1 else "Read"
                rec = {"type": "assistant", "sessionId": SID, "cwd": "/work/fixture", "timestamp": ts,
                       "message": {
                           "role": "assistant", "model": "claude-sonnet-4-20250514",
                           "content": [
                               {"type": "text", "text": f"Step {i}: processing {FIXTURE_NAME}."},
                               {"type": "tool_use", "id": f"toolu_u_{i}", "name": tool_name,
                                "input": {"file_path": FIXTURE_NAME}},
                           ],
                           "usage": {"input_tokens": 1000 + (i % 400), "output_tokens": 180 + (i % 90),
                                     "cache_read_input_tokens": 28000 + (i % 5000),
                                     "cache_creation_input_tokens": 1200 + (i % 300)},
                       }}
            else:
                rec = {"type": "user", "sessionId": SID, "cwd": "/work/fixture", "timestamp": ts,
                       "message": {"role": "user", "content": [
                           {"type": "tool_result", "tool_use_id": f"toolu_u_{i - 1}",
                            "is_error": (i % 30 == 2),
                            "content": f"result for step {i}"}]}}
            out.write(json.dumps(rec) + "\n")


def build_populated_store_template(root: Path, dest_db: Path) -> Path:
    ensure_scripts_on_path(root)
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
                       pending_ticket: str = "", root: Path | None = None) -> tuple[str, int]:
    ensure_scripts_on_path(root)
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
        return abs_fixture, store.get_reset_epoch()
    finally:
        store.close()


def seed_read_cache(proj: Path, snap: Path) -> Path:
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
        rdir = home / ".cursor" / "token-optimizer" / "restore-context"
        rdir.mkdir(parents=True, exist_ok=True)
        norm = os.path.normcase(os.path.realpath(os.path.normpath(str(proj))))
        digest = hashlib.sha1(norm.encode("utf-8", "replace")).hexdigest()
        stamp = f"<!-- source-end: {time.time() - 60:.3f} -->\n"
        (rdir / f"{digest}.md").write_text(stamp + body, encoding="utf-8")
    elif runtime == "antigravity":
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


def seed_cohort_state(home: Path, proj: Path, snap: Path, runtime: str, cohort: str) -> None:
    """Seed state representing upgrade, reboot, or clear cohorts."""
    to_dir = home / (".gemini" if runtime == "antigravity" else "." + runtime) / "token-optimizer"
    to_dir.mkdir(parents=True, exist_ok=True)
    if cohort == "upgrade":
        (to_dir / "installed-version.txt").write_text("5.13.60\n", encoding="utf-8")
        (to_dir / f"quality-cache-{SID}.json").write_text(
            json.dumps({"score": 82, "measured": True, "schema_version": 0, "ts": time.time() - 3600}),
            encoding="utf-8",
        )
        (snap / "upgrade-marker.json").write_text(
            json.dumps({"previous_version": "5.13.60", "ts": time.time() - 600}),
            encoding="utf-8",
        )
    elif cohort == "clear":
        seed_read_cache(proj, snap)
        seed_file_read_row(proj, snap, confirmed=True)
        db = snap / "session-store" / f"{SID}.db"
        if db.is_file():
            try:
                with sqlite3.connect(str(db), timeout=5) as conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO command_run_streaks "
                        "(command_hash, command_text, output_hash, streak, fail_streak, last_ts) "
                        "VALUES ('seedcmd', 'pytest', 'seedout', 3, 2, ?)",
                        (time.time(),),
                    )
                    conn.commit()
            except sqlite3.Error:
                pass
    elif cohort == "reboot":
        (to_dir / "installed-version.txt").write_text("5.13.70\n", encoding="utf-8")
