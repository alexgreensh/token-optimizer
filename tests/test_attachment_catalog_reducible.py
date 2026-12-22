"""Tests for reviewed attachment allowlist, zero-credit unknowns, and automatic reducibility.

Every test here targets capabilities added for Part A and fails on the previous
implementation (which hid types, redistributed unknowns into known classes,
credited `other_attachment` repeats, and lacked disjoint auto-reducible pricing).

Strictly synthetic fixtures only. Never reads real transcripts or /private/tmp.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "skills" / "token-optimizer" / "scripts"
ASSETS = REPO_ROOT / "skills" / "token-optimizer" / "assets"
for p in (REPO_ROOT, SCRIPTS):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from scripts import oracle_attachments_catalog as oac  # noqa: E402
from scripts import oracle_attachments_other as oao  # noqa: E402
from scripts import oracle_workload_format as fmt  # noqa: E402
import attachment_guard as ag  # noqa: E402


def _ts(epoch_s: float) -> str:
    return datetime.fromtimestamp(epoch_s, timezone.utc).isoformat().replace("+00:00", "Z")


def _write_jsonl(path: Path, rows: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return path


def _asst(req_id: str, ts: float, *, cr: int, w1: int = 0, text: str = "Ok.") -> dict:
    return {
        "type": "assistant",
        "requestId": req_id,
        "timestamp": _ts(ts),
        "cwd": "/work/synthetic/project_x",
        "message": {
            "id": f"msg_{req_id}",
            "role": "assistant",
            "model": "claude-sonnet-4-6",
            "content": [{"type": "text", "text": text}],
            "usage": {
                "input_tokens": 40,
                "output_tokens": 80,
                "cache_read_input_tokens": cr,
                "cache_creation_input_tokens": w1,
                "cache_creation": {"ephemeral_1h_input_tokens": w1, "ephemeral_5m_input_tokens": 0},
            },
        },
    }


def _att(ts: float, payload: dict) -> dict:
    return {"type": "attachment", "timestamp": _ts(ts), "attachment": payload}


def _user(ts: float, text: str) -> dict:
    return {
        "type": "user",
        "timestamp": _ts(ts),
        "cwd": "/work/synthetic/project_x",
        "message": {"role": "user", "content": text},
    }


def test_reviewed_allowlist_names_expanded_types_and_gives_unknowns_zero_credit(tmp_path: Path) -> None:
    """Expanded reviewed types are named directly; unknowns stay in other_attachment with 0 credit."""
    base = 1_761_000_000.0
    # 8 types that previously fell into `unrecognized_type` / heuristic redistribution
    named_types = [
        ("deferred_tools_reminder", "Reminder: deferred tools available alpha_tool_1 " * 12),
        ("agent_listing", "Available subagents: code_reviewer_agent, test_runner_agent " * 12),
        ("mcp_tools_delta", "Added mcp__fixture__search_records(query) " * 12),
        ("at_mentioned_files", "Attached file src/alpha_module.py contents " * 12),
        ("memory_files", "Loaded project memory rules_v3_guideline " * 12),
        ("git_status", "On branch main, modified src/core_engine.py " * 12),
        ("plan_mode_reminder", "Still in plan mode, verify step_plan_123 " * 12),
        ("background_shell_status", "Background shell exited with code 0 " * 12),
    ]
    rows: list[dict] = []
    t = base
    for atype, body in named_types:
        rows.append(_att(t, {"type": atype, "content": body}))
        t += 1.0
    # Two repeated unknown types (including one whose name contains 'deferred' to test NO redistribution!)
    unk_a_body = "Opaque unknown vendor widget payload " * 15
    unk_b_body = "Opaque unknown deferred custom payload " * 15
    rows.append(_att(t, {"type": "opaque_custom_widget", "content": unk_a_body}))
    rows.append(_att(t + 1, {"type": "custom_deferred_mystery", "content": unk_b_body}))
    rows.append(_user(t + 2, "Start work."))
    rows.append(_asst("r1", t + 3, cr=2000, w1=12000))
    # Byte-identical resends of BOTH unknown types in turn 2 -> MUST STILL GET ZERO SAVINGS CREDIT!
    rows.append(_att(t + 10, {"type": "opaque_custom_widget", "content": unk_a_body}))
    rows.append(_att(t + 11, {"type": "custom_deferred_mystery", "content": unk_b_body}))
    rows.append(_user(t + 12, "Continue."))
    rows.append(_asst("r2", t + 13, cr=15000, w1=2000))
    _write_jsonl(tmp_path / "sess_allowlist.jsonl", rows)

    report, paths = oao.analyze_attachments_and_other(tmp_path)
    s1 = report["section_1_attachments_breakdown"]
    by_type = s1["by_known_attachment_type"]
    ars = s1["auto_reducible_summary"]

    # Every expanded reviewed type is explicitly named with counts, token share, and bill share.
    for atype, _ in named_types:
        assert atype in by_type, f"expected reviewed type {atype} to be named"
        assert by_type[atype]["events"] == 1
        assert by_type[atype]["token_share_pct"] > 0.0
        assert by_type[atype]["pct_of_bill"] > 0.0

    # Unknown types are NOT redistributed into deferred_tools_listing (only 3 named types there!).
    assert s1["by_class"]["deferred_tools_listing"]["events"] == 3
    assert s1["by_class"]["other_attachment"]["events"] == 4
    # Unknown types receive STRICTLY ZERO savings credit even with byte-identical repeats!
    assert s1["by_class"]["other_attachment"]["zero_loss_ceiling_units"] == 0.0
    assert by_type["unrecognized_type"]["exact_hash_repeat_events"] == 2
    assert by_type["unrecognized_type"]["auto_reducible"] is False
    assert by_type["unrecognized_type"]["auto_reducible_units"] == 0.0
    assert ars["unrecognized_type_count"] == 2
    assert ars["unknown_savings_credit_units"] == 0.0
    assert ars["unknown_units"] > 0.0

    # Default mode privacy check passes strictly closed-set (no raw unknown names leaked).
    rendered = json.dumps(report, indent=2, sort_keys=True)
    fmt.privacy_self_check(rendered, report, paths, allowed_strings=oao.ALLOWED_REPORT_STRINGS, check_short=True)
    assert "opaque_custom_widget" not in rendered
    assert "custom_deferred_mystery" not in rendered


def test_disjoint_auto_reducible_mechanisms_and_security_exclusions(tmp_path: Path) -> None:
    """Prices byte-identical resends, exact-hash repeats, and stale reminders without double-counting,
    while strictly excluding security/error/command/permission attachments."""
    base = 1_761_100_000.0
    style_body = "Output style: concise technical engineering voice with clear bullet points. " * 12
    edit_body = "def compute_invoice_total(items):\n    return sum(i.price for i in items)\n" * 10
    reminder_1 = "Todo reminder (turn 1): 2 tasks remaining in backlog_tracker_v1. " * 10
    reminder_2 = "Todo reminder (turn 2): 2 tasks remaining in backlog_tracker_v1. " * 10
    sec_body = "CRITICAL SECURITY REMINDER: never leak secret_policy_key_1. " * 10
    err_body = "Hook blocking error: lint_gate_failed_v1 on line 10. " * 10

    rows = [
        # Turn 1 initial deliveries (none should be marked auto-reducible!)
        _att(base + 0, {"type": "output_style", "content": style_body}),
        _att(base + 1, {"type": "edited_text_file", "filename": "a.py", "content": edit_body}),
        _att(base + 2, {"type": "todo_reminder", "content": reminder_1}),
        _att(base + 3, {"type": "critical_system_reminder", "content": sec_body}),
        _att(base + 4, {"type": "hook_blocking_error", "content": err_body}),
        _user(base + 5, "Turn 1"),
        _asst("r1", base + 6, cr=1000, w1=8000),
        # Turn 2:
        # 1. byte_identical_resend of output_style
        _att(base + 10, {"type": "output_style", "content": style_body}),
        # 2. exact_hash_repeat (different metadata field, same normalized text) of edited_text_file
        _att(base + 11, {"type": "edited_text_file", "filename": "a.py", "rev": 2, "content": edit_body + "  \n"}),
        # 3. stale_reminder (2nd reminder in same epoch, slightly different text, never referenced)
        _att(base + 12, {"type": "todo_reminder", "content": reminder_2}),
        # 4. repeated security + blocking error -> MUST NEVER be auto-reduced!
        _att(base + 13, {"type": "critical_system_reminder", "content": sec_body}),
        _att(base + 14, {"type": "hook_blocking_error", "content": err_body}),
        _user(base + 15, "Turn 2"),
        _asst("r2", base + 16, cr=9500, w1=4000),
        # Turn 3 carries everything forward
        _user(base + 20, "Turn 3"),
        _asst("r3", base + 21, cr=13500, w1=500),
    ]
    _write_jsonl(tmp_path / "sess_reducible.jsonl", rows)

    report, _ = oao.analyze_attachments_and_other(tmp_path)
    s1 = report["section_1_attachments_breakdown"]
    by_type = s1["by_known_attachment_type"]
    ars = s1["auto_reducible_summary"]

    # Non-vacuous check on all 3 distinct mechanisms!
    assert by_type["output_style"]["byte_identical_resend_events"] == 1
    assert by_type["output_style"]["auto_reducible_events"] == 1
    assert by_type["edited_text_file"]["exact_hash_repeat_events"] == 1
    assert by_type["edited_text_file"]["byte_identical_resend_events"] == 0
    assert by_type["edited_text_file"]["auto_reducible_events"] == 1
    assert by_type["todo_reminder"]["stale_reminder_events"] == 1
    assert by_type["todo_reminder"]["auto_reducible_events"] == 1

    # Security & blocking error attachments NEVER get auto-reduced.
    assert by_type["critical_system_reminder"]["auto_reducible"] is False
    assert by_type["critical_system_reminder"]["auto_reducible_units"] == 0.0
    assert by_type["hook_blocking_error"]["auto_reducible"] is False
    assert by_type["hook_blocking_error"]["auto_reducible_units"] == 0.0

    # Exact disjoint reconciliation across all 3 mechanisms.
    assert ars["byte_identical_resend_units"] > 0.0
    assert ars["exact_hash_repeat_only_units"] > 0.0
    assert ars["stale_reminder_only_units"] > 0.0
    assert ars["reconciliation_exact"] is True
    assert ars["total_auto_reducible_events"] == 3
    assert ars["total_auto_reducible_units"] == pytest.approx(
        ars["byte_identical_resend_units"] + ars["exact_hash_repeat_only_units"] + ars["stale_reminder_only_units"],
        abs=0.05,
    )


def test_name_all_types_flag_and_custom_allowlist_privacy_controls(tmp_path: Path) -> None:
    """--name-all-types reveals safe schema names (0 credit) while blocking secret/path/ID strings."""
    base = 1_761_200_000.0
    rows = [
        _att(base, {"type": "new_host_schema_delta", "content": "PrivateBody_XYZ " * 15}),
        _att(base + 1, {"type": "secret_vendor_internal_widget_9911", "content": "SecretBody_ABC " * 15}),
        _att(base + 2, {"type": "/etc/passwd", "content": "PathBody " * 15}),
        _user(base + 3, "Hi"),
        _asst("r1", base + 4, cr=1000, w1=4000),
    ]
    tdir = tmp_path / "corpus"
    _write_jsonl(tdir / "sess1.jsonl", rows)

    proc = subprocess.run(
        [sys.executable, "-I", "-S", "-B", str(REPO_ROOT / "scripts" / "oracle_attachments_other.py"),
         str(tdir), "--aggregates-only", "--name-all-types", "--json"],
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    parsed = json.loads(proc.stdout)
    inv = parsed["section_1_attachments_breakdown"]["unreviewed_type_inventory"]
    assert "new_host_schema_delta" in inv
    assert inv["new_host_schema_delta"]["auto_reducible"] is False
    assert inv["new_host_schema_delta"]["auto_reducible_units"] == 0.0
    # Unsafe strings MUST NEVER appear even under --name-all-types!
    assert "secret_vendor_internal_widget_9911" not in proc.stdout
    assert "/etc/passwd" not in proc.stdout
    assert "PrivateBody_XYZ" not in proc.stdout

    # Promoting `new_host_schema_delta` via --allowlist works and fails closed on symlinks.
    allow_file = tmp_path / "allowlist.json"
    allow_file.write_text(json.dumps({
        "new_host_schema_delta": {"category": "deferred_tools_listing", "policy": "byte_identical_resend"},
    }), encoding="utf-8")
    proc2 = subprocess.run(
        [sys.executable, "-I", "-S", "-B", str(REPO_ROOT / "scripts" / "oracle_attachments_other.py"),
         str(tdir), "--aggregates-only", "--allowlist", str(allow_file), "--json"],
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert proc2.returncode == 0, proc2.stderr
    parsed2 = json.loads(proc2.stdout)
    assert "new_host_schema_delta" in parsed2["section_1_attachments_breakdown"]["by_known_attachment_type"]

    sym = tmp_path / "sym_allow.json"
    sym.symlink_to(allow_file)
    with pytest.raises(ValueError):
        oac.load_reviewed_allowlist(sym, frozenset({"other_attachment"}))


def test_attachment_guard_keeps_observed_and_estimated_tiers_separate_and_renders_js(tmp_path: Path) -> None:
    """Exact-epoch TO dedup records tier='observed'; hygiene drop records tier='estimated';
    lever_savings.js renders both lines with separate tier badges."""
    snap = tmp_path / "snap"
    proj = tmp_path / "projects"
    db = tmp_path / "trends.db"
    sid = "sess-tier-split-1"

    # 1. Observed tier: exact-epoch dedup of TO additionalContext
    body = "[Token Optimizer] Stable read cache context block " * 30
    _, sup1 = ag.dedup_additional_context(body, session_id=sid, epoch_id="ep1", snapshot_dir=snap, model="claude-sonnet-4-6")
    _, sup2 = ag.dedup_additional_context(body, session_id=sid, epoch_id="ep1", snapshot_dir=snap, model="claude-sonnet-4-6")
    assert sup1 is False and sup2 is True

    # 2. Estimated tier: user hygiene action drops output_style repeats after action timestamp
    pdir = proj / "demo"
    base_ts = 1_761_300_000.0
    style_text = "Output style block " * 40
    _write_jsonl(pdir / f"{sid}.jsonl", [
        _user(base_ts + 10, "after 1"),
        _asst("a1", base_ts + 15, cr=5000, w1=500),
        _user(base_ts + 25, "after 2"),
        _asst("a2", base_ts + 30, cr=5500, w1=500),
    ])
    ag.record_action(
        snapshot_dir=snap, session_id=sid, att_class="memory_and_instructions",
        baseline_per_turn_tokens=800.0, project_name="demo", model="claude-sonnet-4-6",
        now=base_ts,
    )
    stats = ag.resolve(snapshot_dir=snap, projects_dir=proj, trends_db=db, now=base_ts + 600.0)
    assert stats["dedup_inserted"] == 1
    assert stats["resolved_saved"] == 1

    conn = sqlite3.connect(str(db))
    try:
        rows = conn.execute("SELECT detail, cost_saved_usd FROM savings_events WHERE event_type = ?", (ag.EVENT_TYPE,)).fetchall()
    finally:
        conn.close()
    tiers = {json.loads(d)["tier"] for d, _ in rows}
    assert tiers == {"observed", "estimated"}

    node = shutil.which("node")
    if node:
        esc = "const esc = x => String(x == null ? '' : x).replace(/[&<>\"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','\"':'&quot;',\"'\":'&#39;'}[c]));\n"
        js = esc + (ASSETS / "lever_savings.js").read_text(encoding="utf-8") + "\nprocess.stdout.write(leverSavingsHtml(JSON.parse(process.argv[2])));\n"
        payload = {
            "savings": {
                "lever_savings": {
                    "carry_result_shrink": {"status": "not_measured"},
                    "unused_setup": {"status": "not_measured"},
                    "cache_write_policy": {"status": "ok", "tier": "estimated", "events": 2, "tokens_saved": 40000, "cost_saved_usd": 0.45, "cohort_ttl_events": 2, "cohort_ttl_usd": 0.45},
                    "keepwarm": {"status": "not_measured"},
                },
                "attachment_waste_observed": {"status": "ok", "tier": "observed", "events": 1, "tokens_saved": 1200, "cost_saved_usd": 0.08},
                "attachment_waste_estimated": {"status": "ok", "tier": "estimated", "events": 1, "tokens_saved": 1600, "cost_saved_usd": 0.12},
            }
        }
        res = subprocess.run([node, "-", json.dumps(payload)], input=js, capture_output=True, text=True, check=True)
        html = res.stdout
        assert 'data-lever="attachment_waste_observed"' in html and "[observed]" in html
        assert 'data-lever="attachment_waste_estimated"' in html and "[estimated]" in html
        assert "cohort TTL $0.45 [estimated]" in html
