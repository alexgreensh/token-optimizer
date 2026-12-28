#!/usr/bin/env python3
"""Self-contained R7 fixture generators, cohort builders and effect verifiers.

Provides an independent pinned registration inventory, small/large/unique-large
native transcript fixtures, five-cohort state setup (install, upgrade, reboot,
clear, warm), and strict per-case effect verification across Claude Code,
Codex, Cursor, and Antigravity. Python 3.9 compatible, stdlib only.
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import time

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from bench_hook_seeds_r7 import (  # noqa: E402,F401
    BASH_FIND_OUTPUT,
    DECISION_TEXT,
    FIXTURE_CODE,
    FIXTURE_NAME,
    MCP_BODY,
    PRIOR_SID,
    SID,
    build_populated_store_template,
    ensure_scripts_on_path,
    seed_cohort_state,
    seed_file_read_row,
    seed_prior_checkpoint,
    seed_read_cache,
    write_transcript,
)

# Independent pinned registration inventory across all 4 benchmarked runtimes
# (49 total cases: 47 blocking + 2 async-only Claude PreToolUse Agent/Task).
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

ASYNC_ONLY_CASES = frozenset({
    ("claude", "PreToolUse", "Agent"),
    ("claude", "PreToolUse", "Task"),
})
MIXED_ASYNC_CASES = frozenset({
    ("claude", "PreCompact", ""),
})


def nearest_rank_percentile(samples, pct: float) -> float:
    """Strict nearest-rank percentile: sorted[ceil(pct * n) - 1]."""
    raw = list(samples)
    if not raw:
        raise ValueError("cannot compute nearest-rank percentile of empty sample set")
    if not (0.0 < pct <= 1.0):
        raise ValueError(f"invalid percentile: {pct!r}")
    values: list[float] = []
    for x in raw:
        v = float(x)
        if not math.isfinite(v) or v < 0.0:
            raise ValueError(f"invalid non-finite or negative timing sample: {x!r}")
        values.append(v)
    values.sort()
    index = math.ceil(pct * len(values)) - 1
    return values[max(0, min(index, len(values) - 1))]


def nearest_rank_p95(samples) -> float:
    return nearest_rank_percentile(samples, 0.95)


def nearest_rank_p99(samples) -> float:
    return nearest_rank_percentile(samples, 0.99)


def _checkpoint_names(home: Path, runtime: str) -> set[str]:
    cp_dir = home / ("." + runtime) / "token-optimizer" / "checkpoints"
    return {p.name for p in cp_dir.glob(f"{SID}-*.md")} if cp_dir.is_dir() else set()


def _milestone_history_entries(home: Path, runtime: str) -> list[dict]:
    cp_dir = home / ("." + runtime) / "token-optimizer" / "checkpoints"
    hist = cp_dir / f"milestones-{SID}.json"
    if hist.is_file():
        try:
            data = json.loads(hist.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return data
            if isinstance(data, dict):
                return [data]
        except (OSError, ValueError):
            pass
    # Also check legacy checkpoint-trigger state files under token-optimizer/
    to_dir = home / ("." + runtime) / "token-optimizer"
    out: list[dict] = []
    for p in sorted(to_dir.glob(f"*{SID}*milestone*.json")):
        try:
            out.append(json.loads(p.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            pass
    return out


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
                row = conn.execute(
                    "SELECT COALESCE(SUM(streak), 0), COALESCE(SUM(fail_streak), 0) FROM command_run_streaks"
                ).fetchone()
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


def savings_event_count(trends_db: Path, event_type: str | None = None) -> int:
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


def prepare_case_state(home: Path, proj: Path, snap: Path, runtime: str, event: str,
                       store_template: Path | None, name: str = "", *,
                       clear_milestone_cooldown: bool = True) -> dict:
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
        elif event == "PreToolUse" and name in ("Agent", "Task"):
            if clear_milestone_cooldown:
                # Clear per-session checkpoint-trigger cooldown so warm samples also
                # exercise real pre-fanout capture rather than trivially short-circuiting.
                for p in (
                    home / ".claude" / "token-optimizer" / "checkpoints" / ".trigger-cooldown.json",
                    home / ".claude" / "token-optimizer" / "checkpoints" / f".trigger-{SID}.json",
                    snap / "checkpoint-trigger-cooldown.json",
                ):
                    try:
                        p.unlink()
                    except OSError:
                        pass
            before["checkpoints"] = _checkpoint_names(home, "claude")
            before["milestone_entries"] = len(_milestone_history_entries(home, "claude"))
        elif event == "SubagentStart":
            ensure_scripts_on_path()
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
            before["qcache_existed"] = qc.is_file()
            before["qcache_ts"] = qc.stat().st_mtime_ns if qc.is_file() else 0
            if qc.is_file():
                try:
                    before["qcache_data"] = json.loads(qc.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    before["qcache_data"] = {}
        elif event == "PostToolUse" and name.startswith("mcp__"):
            before["savings_tool_archive"] = savings_event_count(snap / "trends.db", "tool_archive")
        elif event == "PostToolUse" and name == "Bash":
            before["compression_events"] = compression_event_count(snap / "trends.db")
        elif event == "PostToolUse" and name == "Agent":
            before["archive_files"] = _archive_file_count(snap)
        elif event == "PostToolUse" and name == "Read":
            ensure_scripts_on_path()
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
                  *, tool_use_id: str | None = None, source: str = "startup") -> dict:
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
        "source": source,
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
    if runtime == "claude" and event == "SubagentStart":
        payload["agent_id"] = payload["tool_use_id"]
    return payload


def _assert_new_checkpoint(home: Path, runtime: str, event: str,
                           before_names: set[str] | None, *,
                           require_substring: str = FIXTURE_NAME) -> Path:
    cp_dir = home / ("." + runtime) / "token-optimizer" / "checkpoints"
    after_names = _checkpoint_names(home, runtime)
    new_names = sorted(after_names - (before_names or set()))
    assert new_names, (
        f"{runtime.capitalize() if runtime == 'cursor' else runtime} {event} "
        f"did not capture a checkpoint for this sample"
    )
    newest = cp_dir / new_names[-1]
    body = newest.read_text(encoding="utf-8")
    assert require_substring in body, f"{runtime} {event} checkpoint missing {require_substring!r}: {body[:300]}"
    return newest


def _assert_store_reset(snap: Path, event: str, before: dict) -> None:
    ensure_scripts_on_path()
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
                        before_state: dict | None = None,
                        expect_cooldown_suppressed: bool = False) -> None:
    """Assert per-sample completed effects for ALL 49 benchmark cases.

    R7 strengthening over R6:
      - PreToolUse Agent/Task requires real pre-fanout checkpoint capture and
        milestone history (or proven suppression when expect_cooldown_suppressed=True).
      - PostCompact requires genuine refresh (mtime advance or verified canonical
        deduplication) rather than a pre-existing cache file or lease.
    """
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
            ensure_scripts_on_path()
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
            cp_dir = home / ".claude" / "token-optimizer" / "checkpoints"
            after_names = _checkpoint_names(home, "claude")
            new_names = sorted(after_names - set(before.get("checkpoints") or ()))
            if expect_cooldown_suppressed:
                assert not new_names, f"PreToolUse {name} ignored cooldown and wrote {new_names}"
                return
            if not is_cold and not new_names:
                # Warm repetition may hit checkpoint_trigger's canonical 5-minute cooldown;
                # prove a real pre-fanout milestone checkpoint exists from this session.
                pre_fanout = [n for n in after_names if "pre-fanout" in n or "milestone" in n]
                assert pre_fanout, (
                    f"PreToolUse {name} warm run has no pre-fanout checkpoint and captured none: {after_names}"
                )
                body = (cp_dir / sorted(pre_fanout)[-1]).read_text(encoding="utf-8")
                assert FIXTURE_NAME in body, f"PreToolUse {name} pre-fanout checkpoint missing fixture work"
                return
            newest = _assert_new_checkpoint(home, "claude", f"PreToolUse {name}", before.get("checkpoints"))
            assert ("pre-fanout" in newest.name) or ("milestone" in newest.name) or (
                "pre-fanout" in newest.read_text(encoding="utf-8").lower()
            ), f"PreToolUse {name} checkpoint missing pre-fanout milestone tag: {newest.name}"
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
            ensure_scripts_on_path()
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
            before_ts = int(before.get("qcache_ts", 0))
            after_ts = qc.stat().st_mtime_ns
            if before.get("qcache_existed"):
                # Require genuine write/refresh (newer mtime or timestamp advance)
                # rather than passing on a stale pre-existing cache file.
                prev_data = before.get("qcache_data") or {}
                prev_updated = float(prev_data.get("updated_at") or prev_data.get("ts") or 0.0)
                after_updated = float(data.get("updated_at") or data.get("ts") or 0.0)
                assert after_ts > before_ts or after_updated > prev_updated, (
                    f"PostCompact did not perform a genuine refresh/dedup write "
                    f"(mtime {before_ts} -> {after_ts}, ts {prev_updated} -> {after_updated})"
                )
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
            ensure_scripts_on_path()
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
                f"PostToolUseFailure {name} did not advance command_run_streaks"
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
            assert len(lines) > prior, f"Codex {event} did not append subagent log entry"
            expected_kind = "start" if event == "SubagentStart" else "stop"
            rec = json.loads(lines[-1])
            assert rec.get("event") == expected_kind, f"Codex {event} wrote unexpected record: {rec}"
            return
        if event == "PostToolUse" and name == "Bash":
            after_total = _session_activity_count(snap)
            prior_total = int(before.get("codex_activity_total", 0))
            assert after_total > prior_total, f"Codex PostToolUse Bash did not record activity"
            return
    elif runtime == "cursor":
        lines = _cursor_observed_lines(home)
        prior_obs = int(before.get("cursor_observed", 0))
        assert len(lines) > prior_obs, f"Cursor {event} did not append observed-events.jsonl"
        tally = _cursor_tally(home)
        prev_tally = before.get("cursor_tally") or {}
        if event == "preCompact":
            _assert_new_checkpoint(home, "cursor", "preCompact", before.get("checkpoints"))
            msg = json.loads(combined.decode("utf-8", errors="replace").strip() or "{}")
            assert "checkpoint captured" in str(msg.get("user_message", "")), f"Cursor preCompact missing user_message"
            return
        if event == "preToolUse" and name == "Shell":
            parsed = json.loads(combined.decode("utf-8", errors="replace").strip() or "{}")
            assert parsed.get("permission") == "allow" and (parsed.get("updated_input") or {}).get("command"), parsed
            return
        if event == "preToolUse" and name == "Read":
            last = json.loads(lines[-1])
            assert last.get("event") in ("preToolUse", "readCache"), last
            return
        if event == "sessionStart":
            assert tally.get("conversation_id") == SID, tally
            if is_cold:
                parsed = json.loads(combined.decode("utf-8", errors="replace").strip() or "{}")
                assert PRIOR_SID[:8] in str(parsed.get("additional_context", "")), parsed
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
            assert parsed.get("decision") == "ask" and (parsed.get("overwrite") or {}).get("CommandLine"), parsed
            return
        if event == "SessionStart":
            steps = parsed.get("injectSteps") or []
            assert steps and "clean shutdown" in str(steps), parsed
            return
        if event == "PreInvocation":
            nudge_file = home / ".gemini" / "token-optimizer" / "nudge-state" / f"{SID}.json"
            assert nudge_file.is_file(), "Antigravity PreInvocation did not persist nudge-state"
            if is_cold:
                steps = parsed.get("injectSteps") or []
                assert steps and "clean shutdown" in str(steps), parsed
            else:
                assert parsed == {}, parsed
            return
        if event == "Stop":
            lease = home / ".gemini" / "token-optimizer" / "rollup.lease"
            assert lease.is_file(), "Antigravity Stop did not write rollup.lease"
            return
    raise AssertionError(f"Missing explicit effect verifier for {(runtime, event, name)}")
