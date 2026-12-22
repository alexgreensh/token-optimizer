"""Tests for per-file instruction audit and zero-loss apply-safe levers (dedupe + skill listing)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import sys
import time

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import instruction_audit as ia  # noqa: E402
import measure  # noqa: E402
import prefix_instruction_levers as pil  # noqa: E402
from _measure import apply_safe, change_list, cold_guard, keepwarm_auto, poc_commands, subscription_audits  # noqa: E402

pytestmark = pytest.mark.usefixtures("aged_by_mtime")

_DUP_PARA_1 = (
    "Always verify command exit codes and read back every mutated file before reporting completion. "
    "Never claim a test passed without inspecting actual stdout and exit status from the test runner."
)
_DUP_PARA_2 = (
    "Store coordination notes, benchmark outputs, and architectural decisions inside the project tree "
    "rather than ephemeral temp directories so provenance remains auditable across sessions."
)


def _setup_mac_shaped_instruction_profile(tmp_path: Path, monkeypatch, *, at_cap=True, listed_skills=None, observed_baseline_days=31):
    """Build a Mac-shaped Claude profile with stacked instruction layers, rules, imports, memory, and skills."""
    home = tmp_path / "home"
    claude_dir = home / ".claude"
    snap_dir = claude_dir / "data"
    ancestor = tmp_path / "workspace"
    project_cwd = ancestor / "app"
    for d in (
        claude_dir / "rules",
        claude_dir / "skills" / "dormant-skill",
        claude_dir / "skills" / "active-skill",
        claude_dir / "skills" / "recent-skill",
        claude_dir / "skills" / "already-hidden",
        claude_dir / "skills" / "token-optimizer",
        snap_dir,
        project_cwd / ".claude" / "rules",
        project_cwd / "docs",
    ):
        d.mkdir(parents=True, exist_ok=True)

    # Global CLAUDE.md (canonical layer 1)
    global_md = claude_dir / "CLAUDE.md"
    global_md.write_text(
        "# Global Rules\n\n"
        + _DUP_PARA_1 + "\n\n"
        "Global-only rule: keep commits focused and well tested.\n",
        encoding="utf-8",
    )

    # Global rules: one always-loaded, one path-scoped
    (claude_dir / "rules" / "always.md").write_text(
        "Always-loaded global rule covering deterministic formatting across repositories.\n",
        encoding="utf-8",
    )
    (claude_dir / "rules" / "python_only.md").write_text(
        "---\npaths:\n  - '**/*.py'\n---\nPath-scoped Python rule that stays at zero always-loaded tokens.\n",
        encoding="utf-8",
    )

    # Ancestor CLAUDE.md (canonical for _DUP_PARA_2)
    ancestor_md = ancestor / "CLAUDE.md"
    ancestor_md.write_text(
        "# Monorepo Root\n\n"
        + _DUP_PARA_2 + "\n\n"
        "Monorepo-only convention: run workspace checks before merge.\n",
        encoding="utf-8",
    )

    # Project CLAUDE.md (duplicates BOTH global and ancestor + has @import + protected code fence)
    project_md = project_cwd / "CLAUDE.md"
    project_md.write_text(
        "# App Instructions\n\n"
        + _DUP_PARA_1 + "\n\n"
        + _DUP_PARA_2 + "\n\n"
        "App-only rule: validate webhook signatures on every inbound request.\n\n"
        "```python\n"
        "# Fenced example stays intact\n"
        "print('hello')\n"
        "```\n\n"
        "@docs/guide.md\n",
        encoding="utf-8",
    )
    (project_cwd / "docs" / "guide.md").write_text(
        "# Imported Guide\n\nImported architecture notes loaded via @docs/guide.md.\n",
        encoding="utf-8",
    )

    # CLAUDE.local.md with CRLF line endings and duplicate paragraph
    local_md = project_cwd / "CLAUDE.local.md"
    local_md.write_bytes(
        ("# Local Notes\r\n\r\n" + _DUP_PARA_1 + "\r\n\r\nLocal-only port override: 8787.\r\n").encode("utf-8")
    )

    # MEMORY.md (>200 lines so always-loaded caps at 200 lines)
    mem_dir = claude_dir / "projects" / measure._encode_project_dir_name(str(home)) / "memory"
    mem_dir.mkdir(parents=True, exist_ok=True)
    mem_md = mem_dir / "MEMORY.md"
    mem_md.write_text("\n".join(f"- Memory line {i} with persistent context details." for i in range(240)) + "\n", encoding="utf-8")

    # Skills
    old_ts = time.time() - 45 * 86400
    (claude_dir / "skills" / "dormant-skill" / "SKILL.md").write_text(
        "---\nname: dormant-skill\ndescription: Dormant workflow that is never invoked in 30 days.\n---\n\n# Dormant\nBody text.\n",
        encoding="utf-8",
    )
    os.utime(claude_dir / "skills" / "dormant-skill", (old_ts, old_ts))

    (claude_dir / "skills" / "active-skill" / "SKILL.md").write_text(
        "---\nname: active-skill\ndescription: Actively used workflow.\n---\n\nBody.\n",
        encoding="utf-8",
    )
    os.utime(claude_dir / "skills" / "active-skill", (old_ts, old_ts))

    (claude_dir / "skills" / "recent-skill" / "SKILL.md").write_text(
        "---\nname: recent-skill\ndescription: Newly installed workflow.\n---\n\nBody.\n",
        encoding="utf-8",
    )

    (claude_dir / "skills" / "already-hidden" / "SKILL.md").write_text(
        "---\nname: already-hidden\ndisable-model-invocation: true\ndescription: Already hidden.\n---\n\nBody.\n",
        encoding="utf-8",
    )
    os.utime(claude_dir / "skills" / "already-hidden", (old_ts, old_ts))

    (claude_dir / "skills" / "token-optimizer" / "SKILL.md").write_text(
        "---\nname: token-optimizer\ndescription: Own skill must never be modified.\n---\n\nBody.\n",
        encoding="utf-8",
    )
    os.utime(claude_dir / "skills" / "token-optimizer", (old_ts, old_ts))

    # Settings
    settings_path = claude_dir / "settings.json"
    settings_path.write_text(json.dumps({"unrelated": True}, indent=2) + "\n", encoding="utf-8")
    os.utime(settings_path, (old_ts, old_ts))

    # Trends DB (4 sessions, 50 reqs/session)
    today = datetime.now().date().isoformat()
    db_path = snap_dir / "activity.db"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "CREATE TABLE session_log (session_id TEXT, parent_daily_usage_json TEXT, "
            "daily_calls_json TEXT, last_activity_day TEXT, date TEXT, daily_metrics_json TEXT)"
        )
        conn.execute("CREATE TABLE skill_daily (date TEXT, skill TEXT, invocations INTEGER)")
        conn.execute("INSERT INTO skill_daily VALUES (?, ?, 3)", (today, "active-skill"))
        if observed_baseline_days > 0:
            baseline_day = (datetime.now() - timedelta(days=observed_baseline_days)).date().isoformat()
            conn.execute(
                "INSERT INTO session_log VALUES (?, ?, ?, ?, ?, ?)",
                (
                    "sess-baseline",
                    json.dumps({baseline_day: {"claude-sonnet-4-20250514": {"requests": 1}}}),
                    json.dumps({baseline_day: 1}),
                    baseline_day,
                    baseline_day,
                    json.dumps({baseline_day: {"tool_calls": {}}}),
                ),
            )
        for idx in range(4):
            usage = {
                today: {
                    "claude-sonnet-4-20250514": {
                        "fresh_input": 500,
                        "output": 2000,
                        "cache_read": 500_000,
                        "cache_create_1h": 20_000,
                        "cache_create": 20_000,
                        "requests": 50,
                    }
                }
            }
            conn.execute(
                "INSERT INTO session_log VALUES (?, ?, ?, ?, ?, ?)",
                (f"sess-{idx}", json.dumps(usage), json.dumps({today: 50}), today, today, json.dumps({today: {"tool_calls": {}}})),
            )

    monkeypatch.chdir(project_cwd)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setattr(measure, "HOME", home)
    monkeypatch.setattr(measure, "CLAUDE_DIR", claude_dir)
    monkeypatch.setattr(measure, "SETTINGS_PATH", settings_path)
    monkeypatch.setattr(measure, "SNAPSHOT_DIR", snap_dir)
    monkeypatch.setattr(measure, "detect_runtime", lambda: "claude")
    monkeypatch.setattr(measure, "_is_foreign_runtime", lambda: False)
    monkeypatch.setattr(measure, "_open_trends_db_readonly", lambda **kw: sqlite3.connect(db_path))
    monkeypatch.setattr(measure, "_use_codex_session_adapter", lambda: False)
    monkeypatch.setattr(measure, "_find_all_jsonl_files", lambda **kw: [("dummy.jsonl", 0, "")])
    monkeypatch.setattr(measure, "_find_subagent_jsonl_files", lambda p: [])
    monkeypatch.setattr(
        measure, "_parse_session_jsonl",
        lambda p: {"daily_metrics": {today: {"skills": {"active-skill": 1}, "tool_calls": {}}}},
    )
    obs = {
        "listing": {"at_cap": at_cap, "median_chars": 30000, "budget_chars": 30000 if at_cap else None},
        "listed_skills": listed_skills if listed_skills is not None else [
            "dormant-skill", "active-skill", "recent-skill", "already-hidden", "token-optimizer",
        ],
        "unused_connectors": [],
        "incomplete": False,
        "schema_costs": {},
        "unmatched_lookups": {"calls": 0, "bytes": 0, "tokens": 0},
        "project_connectors": [],
    }
    monkeypatch.setattr(apply_safe.transcript_product, "from_facade", lambda *a, **kw: obs)
    monkeypatch.setattr(apply_safe.autocompact_advice, "recommend", lambda f: None)
    monkeypatch.setattr(cold_guard, "plan_item", lambda f: None)
    monkeypatch.setattr(keepwarm_auto, "plan_item", lambda f: None)

    return {
        "home": home, "claude_dir": claude_dir, "project_cwd": project_cwd,
        "global_md": global_md, "ancestor_md": ancestor_md,
        "project_md": project_md, "local_md": local_md, "mem_md": mem_md,
        "dormant_skill_md": claude_dir / "skills" / "dormant-skill" / "SKILL.md",
    }


def test_per_file_instruction_report_and_cli(tmp_path, monkeypatch, capsys):
    """Per-file report prices every always-loaded layer, excludes path-scoped rules, and flags duplicates."""
    env = _setup_mac_shaped_instruction_profile(tmp_path, monkeypatch)
    report = ia.build_instruction_report(measure, days=30, cwd=env["project_cwd"])

    assert report["advisory"] is True and report["auto_applied"] is False
    layers = {r["layer"] for r in report["files"]}
    assert {"global", "global_rules", "ancestor_project", "project", "project_local", "imported", "memory"} <= layers
    # Path-scoped rule stays out of always-loaded files and is listed separately with 0 always-loaded tokens.
    assert len(report["path_scoped_rules"]) == 1
    assert report["path_scoped_rules"][0]["tokens"] == 0
    # MEMORY.md capped at 200 loaded lines (not all 240).
    mem_row = next(r for r in report["files"] if r["layer"] == "memory")
    assert mem_row["lines"] == 240 and mem_row["loaded_lines"] == 200
    # Priced units must be > 0 for every always-loaded file.
    for row in report["files"]:
        assert row["tokens"] > 0
        assert row["expected_units_per_session"] is not None and row["expected_units_per_session"] > 0
        assert row["limit_units"] > 0
    # Exact cross-layer duplicates: 2 in project CLAUDE.md + 1 in CLAUDE.local.md = 3 redundant paragraphs.
    assert report["total_duplicate_paragraphs"] == 3
    assert report["actionable_duplicate_tokens_per_request"] > 60
    assert report["actionable_duplicate_expected_units_per_session"] > 0

    # CLI dispatch via poc_commands (`measure.py instruction-audit --json` and text).
    assert poc_commands.run(measure, ["instruction-audit", "--json"]) == 0
    cli_json = json.loads(capsys.readouterr().out)
    assert cli_json["total_duplicate_paragraphs"] == 3
    assert poc_commands.run(measure, ["instruction-audit"]) == 0
    cli_txt = capsys.readouterr().out
    assert "Instruction Files Riding Every Request" in cli_txt
    assert "Exact Cross-Layer Duplicates (zero-loss)" in cli_txt


def test_dedupe_instructions_apply_idempotency_and_undo_roundtrip(tmp_path, monkeypatch, capsys):
    """Exact-duplicate removal applies safely, preserves fences/CRLF, is idempotent, and undoes bit-for-bit."""
    env = _setup_mac_shaped_instruction_profile(tmp_path, monkeypatch)
    orig_proj = env["project_md"].read_bytes()
    orig_local = env["local_md"].read_bytes()
    orig_global = env["global_md"].read_bytes()
    orig_ancestor = env["ancestor_md"].read_bytes()

    # Preview never writes any file or leaks sha256 hashes.
    assert apply_safe.main(measure, ["--json"]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert env["project_md"].read_bytes() == orig_proj
    assert env["local_md"].read_bytes() == orig_local
    assert "sha256" not in json.dumps(preview)

    dedupe_items = [i for i in preview["items"] if i["kind"] == "dedupe_instructions"]
    assert len(dedupe_items) == 2
    for it in dedupe_items:
        assert it["tokens_per_request"] > 0
        assert it["expected_units_per_session"] is not None and it["expected_units_per_session"] > 0

    # Apply ONLY the dedupe items with their fresh token.
    sel_ids = [i["id"] for i in dedupe_items]
    full_plan = apply_safe.build_plan(measure)
    sel_full = [i for i in full_plan["items"] if i["id"] in sel_ids]
    tok = apply_safe.plan_token(sel_full)
    applied = apply_safe.apply(measure, full_plan, sel_ids, tok)
    assert applied["ok"], applied

    # Canonical higher-precedence files are 100% untouched.
    assert env["global_md"].read_bytes() == orig_global
    assert env["ancestor_md"].read_bytes() == orig_ancestor

    # Redundant paragraphs removed; unique lines, code fences, @import, and CRLF preserved.
    new_proj = env["project_md"].read_text(encoding="utf-8")
    assert _DUP_PARA_1 not in new_proj and _DUP_PARA_2 not in new_proj
    assert "App-only rule:" in new_proj and "print('hello')" in new_proj and "@docs/guide.md" in new_proj
    new_local_bytes = env["local_md"].read_bytes()
    assert b"\r\n" in new_local_bytes
    assert _DUP_PARA_1.encode("utf-8") not in new_local_bytes
    assert b"Local-only port override: 8787." in new_local_bytes

    # Idempotency: re-running build_plan finds 0 dedupe items.
    after_plan = apply_safe.build_plan(measure)
    assert [i for i in after_plan["items"] if i["kind"] == "dedupe_instructions"] == []

    # Undo restores exact original bytes bit-for-bit.
    rid = applied["receipt"]["receipt_id"]
    undone = apply_safe.undo(measure, rid)
    assert undone["ok"], undone
    assert env["project_md"].read_bytes() == orig_proj
    assert env["local_md"].read_bytes() == orig_local


def test_dedupe_zero_loss_canonical_change_and_fail_closed_undo(tmp_path, monkeypatch):
    """Fail-closed guards: canonical edit blocks apply; later user edit blocks undo."""
    env = _setup_mac_shaped_instruction_profile(tmp_path, monkeypatch)
    plan = apply_safe.build_plan(measure)
    proj_item = next(i for i in plan["items"] if i["kind"] == "dedupe_instructions" and i["target_scope"]["path"] == str(env["project_md"]))
    tok = apply_safe.plan_token([proj_item])
    orig_proj = env["project_md"].read_bytes()

    # 1. If canonical file changes after preview, apply MUST fail closed and touch nothing.
    env["global_md"].write_text("# Global Rules\n\nCanonical paragraph was deleted by user.\n", encoding="utf-8")
    res = apply_safe.apply(measure, plan, [proj_item["id"]], tok)
    assert not res["ok"]
    assert env["project_md"].read_bytes() == orig_proj

    # 2. Restore global, re-preview, apply cleanly, then simulate user edit -> undo MUST fail closed.
    env["global_md"].write_text("# Global Rules\n\n" + _DUP_PARA_1 + "\n", encoding="utf-8")
    plan2 = apply_safe.build_plan(measure)
    proj_item2 = next(i for i in plan2["items"] if i["kind"] == "dedupe_instructions" and i["target_scope"]["path"] == str(env["project_md"]))
    res2 = apply_safe.apply(measure, plan2, [proj_item2["id"]], apply_safe.plan_token([proj_item2]))
    assert res2["ok"]
    edited = env["project_md"].read_text(encoding="utf-8") + "\nUser added a new rule.\n"
    env["project_md"].write_text(edited, encoding="utf-8")
    undone = apply_safe.undo(measure, res2["receipt"]["receipt_id"])
    assert not undone["ok"]
    assert env["project_md"].read_text(encoding="utf-8") == edited


def test_dedupe_crash_recovery_after_replace_before_applied_receipt(tmp_path, monkeypatch):
    """State-machine crash consistency: crash after os.replace before 'applied' receipt is recovered by undo."""
    env = _setup_mac_shaped_instruction_profile(tmp_path, monkeypatch)
    orig_proj = env["project_md"].read_bytes()
    plan = apply_safe.build_plan(measure)
    proj_item = next(i for i in plan["items"] if i["kind"] == "dedupe_instructions" and i["target_scope"]["path"] == str(env["project_md"]))
    tok = apply_safe.plan_token([proj_item])

    real_append = apply_safe._append_receipt
    def crash_on_applied(facade, row):
        if row.get("status") == "applied":
            raise KeyboardInterrupt()
        real_append(facade, row)

    monkeypatch.setattr(apply_safe, "_append_receipt", crash_on_applied)
    with pytest.raises(KeyboardInterrupt):
        apply_safe.apply(measure, plan, [proj_item["id"]], tok)
    # File was already replaced on disk, but receipt is still pending.
    assert env["project_md"].read_bytes() != orig_proj
    pending = apply_safe._receipts(measure)[0]
    assert pending["status"] == "pending"

    # Undo recovers cleanly from the pending receipt using intent's backup_file + after_sha256.
    monkeypatch.setattr(apply_safe, "_append_receipt", real_append)
    recovered = apply_safe.undo(measure, pending["receipt_id"])
    assert recovered["ok"], recovered
    assert env["project_md"].read_bytes() == orig_proj


def test_trim_skill_listing_zero_loss_apply_undo_and_guards(tmp_path, monkeypatch):
    """When listing is at_cap=True, trim_skill_listing hides only eligible never-used skills and keeps /<name> intact."""
    env = _setup_mac_shaped_instruction_profile(tmp_path, monkeypatch, at_cap=True)
    orig_skill = env["dormant_skill_md"].read_bytes()

    plan = apply_safe.build_plan(measure)
    trim_items = [i for i in plan["items"] if i["kind"] == "trim_skill_listing"]
    # ONLY dormant-skill qualifies: active-skill (used), recent-skill (<30d), already-hidden, token-optimizer (own) excluded.
    assert [i["id"] for i in trim_items] == ["trim_skill_listing:dormant-skill"]
    item = trim_items[0]
    assert item["tokens_per_request"] > 0
    assert item["expected_units_per_session"] is not None and item["expected_units_per_session"] > 0
    assert item["listing_at_cap"] is True
    assert "stays callable" in item["basis"]

    # Apply adds disable-model-invocation: true in frontmatter while keeping skill directory and body intact.
    applied = apply_safe.apply(measure, plan, [item["id"]], apply_safe.plan_token([item]))
    assert applied["ok"], applied
    assert env["dormant_skill_md"].is_file()
    updated = env["dormant_skill_md"].read_text(encoding="utf-8")
    assert ia.has_disable_model_invocation(updated) is True
    assert "# Dormant\nBody text.\n" in updated

    # Idempotency: re-planning emits 0 trim_skill_listing items.
    assert [i for i in apply_safe.build_plan(measure)["items"] if i["kind"] == "trim_skill_listing"] == []

    # Undo restores exact original bytes.
    undone = apply_safe.undo(measure, applied["receipt"]["receipt_id"])
    assert undone["ok"], undone
    assert env["dormant_skill_md"].read_bytes() == orig_skill


def test_add_disable_model_invocation_frontmatter_variants():
    """Handles existing frontmatter, false->true flip, missing frontmatter, and CRLF."""
    # Existing frontmatter without key
    out1 = ia.add_disable_model_invocation(b"---\nname: s1\n---\nBody\n")
    assert out1 == b"---\nname: s1\ndisable-model-invocation: true\n---\nBody\n"
    # Existing false -> true
    out2 = ia.add_disable_model_invocation(b"---\nname: s2\ndisable-model-invocation: false\n---\nBody\n")
    assert out2 == b"---\nname: s2\ndisable-model-invocation: true\n---\nBody\n"
    # No frontmatter -> prepended
    out3 = ia.add_disable_model_invocation(b"# Just Markdown\nBody\n")
    assert out3 == b"---\ndisable-model-invocation: true\n---\n\n# Just Markdown\nBody\n"
    # CRLF preserved
    out4 = ia.add_disable_model_invocation(b"---\r\nname: s4\r\n---\r\nBody\r\n")
    assert out4 == b"---\r\nname: s4\r\ndisable-model-invocation: true\r\n---\r\nBody\r\n"
    # Already true -> None (idempotent)
    assert ia.add_disable_model_invocation(out1) is None


def test_subscription_audits_and_change_list_integration(tmp_path, monkeypatch):
    """subscription_audits surfaces cross-layer duplicates and change_list recognizes both new kinds."""
    env = _setup_mac_shaped_instruction_profile(tmp_path, monkeypatch)
    components = measure.measure_components()
    findings = subscription_audits.audit_instruction_duplicates(components, measure)
    assert len(findings) == 1
    assert findings[0]["kind"] == "instruction_layer_duplicates"
    assert findings[0]["duplicate_paragraphs"] == 3
    assert "instruction-audit" in findings[0]["markdown"]

    assert change_list.KIND_POOL["dedupe_instructions"] == "instructions"
    assert change_list.KIND_POOL["trim_skill_listing"] == "skills"
    assert frozenset(("instructions", "window")) in change_list.OVERLAPS


def test_trim_skill_listing_crash_recovery_and_fail_closed_undo(tmp_path, monkeypatch):
    """Crash after os.replace on SKILL.md recovers via pending receipt; later user edit blocks undo."""
    env = _setup_mac_shaped_instruction_profile(tmp_path, monkeypatch, at_cap=True)
    orig_skill = env["dormant_skill_md"].read_bytes()
    plan = apply_safe.build_plan(measure)
    item = next(i for i in plan["items"] if i["id"] == "trim_skill_listing:dormant-skill")
    tok = apply_safe.plan_token([item])

    real_append = apply_safe._append_receipt
    def crash_on_applied(facade, row):
        if row.get("status") == "applied":
            raise KeyboardInterrupt()
        real_append(facade, row)

    monkeypatch.setattr(apply_safe, "_append_receipt", crash_on_applied)
    with pytest.raises(KeyboardInterrupt):
        apply_safe.apply(measure, plan, [item["id"]], tok)
    assert ia.has_disable_model_invocation(env["dormant_skill_md"].read_text(encoding="utf-8")) is True
    pending = apply_safe._receipts(measure)[0]

    # Recover cleanly from pending receipt.
    monkeypatch.setattr(apply_safe, "_append_receipt", real_append)
    assert apply_safe.undo(measure, pending["receipt_id"])["ok"]
    assert env["dormant_skill_md"].read_bytes() == orig_skill

    # Re-apply cleanly, then user edits SKILL.md -> undo must fail closed.
    plan2 = apply_safe.build_plan(measure)
    item2 = next(i for i in plan2["items"] if i["id"] == "trim_skill_listing:dormant-skill")
    res2 = apply_safe.apply(measure, plan2, [item2["id"]], apply_safe.plan_token([item2]))
    assert res2["ok"]
    edited = env["dormant_skill_md"].read_text(encoding="utf-8") + "\nExtra user note.\n"
    env["dormant_skill_md"].write_text(edited, encoding="utf-8")
    assert not apply_safe.undo(measure, res2["receipt"]["receipt_id"])["ok"]
    assert env["dormant_skill_md"].read_text(encoding="utf-8") == edited


def test_symlink_instruction_file_is_never_mutated(tmp_path, monkeypatch):
    """Symlinked instruction file is never proposed for mutation by dedupe_instructions."""
    env = _setup_mac_shaped_instruction_profile(tmp_path, monkeypatch)
    real_ext = tmp_path / "external_shared.md"
    real_ext.write_text("# Shared\n\n" + _DUP_PARA_1 + "\n", encoding="utf-8")
    env["local_md"].unlink()
    env["local_md"].symlink_to(real_ext)

    plan = apply_safe.build_plan(measure)
    dedupe_paths = [i["target_scope"]["path"] for i in plan["items"] if i["kind"] == "dedupe_instructions"]
    assert str(env["local_md"]) not in dedupe_paths
    assert str(real_ext) not in dedupe_paths


def test_short_observation_window_blocks_trim_skill_listing_but_keeps_dedupe(tmp_path, monkeypatch):
    """<30d history must block usage-based trim_skill_listing while still allowing exact-duplicate dedupe."""
    _setup_mac_shaped_instruction_profile(tmp_path, monkeypatch, at_cap=True, observed_baseline_days=0)
    plan = apply_safe.build_plan(measure)
    assert [i for i in plan["items"] if i["kind"] == "trim_skill_listing"] == []
    assert len([i for i in plan["items"] if i["kind"] == "dedupe_instructions"]) == 2
