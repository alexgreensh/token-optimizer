"""Synthetic-fixture tests for scripts/oracle_attachments_other.py.

Verifies:
  1. Disjoint attachment class/source breakdown across all major attachment kinds
     (edited file snapshots, IDE context, @-mentions, post-compact files, todo/task,
     deferred tools, skill listings, MCP resources, TO vs third-party hooks,
     diagnostics, plan mode, nested memory/instructions, images, telemetry).
  2. Exact-hash repeat tracking (within-epoch AND cross-epoch) and later-turn
     usage vs unused classification.
  3. Base64 image payloads inside attachments are priced with vision tokens
     (never base64 text length) and telemetry attachments are excluded (0 cost).
  4. Exact reconciliation of remaining "other" into 8 disjoint named causes
     matching scripts/oracle_savings_hunt.py bit-for-bit (`reconciliation_exact=True`).
  5. Strict privacy self-check (including known-bad leak test) and isolated
     `python3 -I -S -B` CLI execution in both text and JSON modes.
"""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import oracle_attachments_other as oao  # noqa: E402
from scripts import oracle_attachments_other_parts as oao_parts  # noqa: E402
from scripts import oracle_savings_hunt as osh  # noqa: E402
from scripts import oracle_workload_format as fmt  # noqa: E402


def _ts(epoch_s: float) -> str:
    return datetime.fromtimestamp(epoch_s, timezone.utc).isoformat().replace("+00:00", "Z")


def _write_jsonl(path: Path, rows: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return path


def _asst_usage(
    req_id: str,
    ts: float,
    *,
    cr: int,
    w1: int = 0,
    w5: int = 0,
    fresh: int = 50,
    out: int = 100,
    text: str = "Acknowledged.",
    extra_blocks: list[dict] | None = None,
) -> dict:
    blocks: list[dict] = [{"type": "text", "text": text}]
    if extra_blocks:
        blocks.extend(extra_blocks)
    return {
        "type": "assistant",
        "requestId": req_id,
        "timestamp": _ts(ts),
        "cwd": "/work/user/secret_project_alpha",
        "message": {
            "id": f"msg_{req_id}",
            "role": "assistant",
            "model": "claude-sonnet-4-6",
            "content": blocks,
            "usage": {
                "input_tokens": fresh,
                "output_tokens": out,
                "cache_read_input_tokens": cr,
                "cache_creation_input_tokens": w1 + w5,
                "cache_creation": {
                    "ephemeral_1h_input_tokens": w1,
                    "ephemeral_5m_input_tokens": w5,
                },
            },
        },
    }


def _att(ts: float, payload: dict) -> dict:
    return {"type": "attachment", "timestamp": _ts(ts), "attachment": payload}


def _user(ts: float, text: str) -> dict:
    return {
        "type": "user",
        "timestamp": _ts(ts),
        "cwd": "/work/user/secret_project_alpha",
        "message": {"role": "user", "content": text},
    }


def test_attachment_classes_repeats_usage_and_base64_telemetry_hygiene(tmp_path: Path) -> None:
    """All major attachment classes split accurately with exact-hash repeats, later-turn usage,
    base64 vision pricing, and non-context telemetry exclusion."""
    base = 1_760_000_000.0
    edited_blob = "def handle_payment_reconciliation_v9(order_id):\n    return order_id * 2\n" * 20
    ide_blob = "const UnrelatedDashboardWidget_XYZ = () => 42;\n" * 25
    todo_blob = "[x] OldTask_001\n[x] OldTask_002\n[ ] ActiveTask_003\n" * 18
    to_hook_blob = "[Token Optimizer] Read cache already loaded src/payment_engine.py"
    ext_hook_blob = "CustomPluginReminder: always run lint_checker_999 before commit." * 8
    mem_blob = "Nested CLAUDE.md rule: use strict_schema_validator_v2 for configs.\n" * 15
    diag_blob = "LSP warning in unused_module_777.ts line 12: unused import.\n" * 15
    plan_blob = "Plan mode: step 1 refactor billing_ledger_v4, step 2 run tests.\n" * 15
    mcp_res_blob = "MCP resource payload for catalog_snapshot_888.\n" * 15
    huge_b64 = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"A" * 18_000).decode("ascii")

    rows = [
        # Schema + skill + telemetry attachments before req 1
        _att(base, {"type": "deferred_tools_delta", "addedLines": ["mcp__alpha__query(sql)"]}),
        _att(base + 1, {"type": "skill_listing", "content": "skill_alpha: does alpha work\n" * 10}),
        _att(base + 2, {"type": "hook_system_message", "content": "UI only banner"}),
        _att(base + 3, {"type": "token_usage", "content": "x" * 2000}),
        # Edited file snapshot (attached twice identically -> 1 exact repeat, referenced in turn 2!)
        _att(base + 4, {"type": "edited_text_file", "filename": "src/pay.py", "content": edited_blob}),
        # IDE context (attached twice identically -> 1 exact repeat, NEVER referenced!)
        _att(base + 5, {"type": "opened_file_in_ide", "content": ide_blob}),
        # Todo list (attached twice identically -> 1 exact repeat, NEVER referenced!)
        _att(base + 6, {"type": "todo_reminder", "content": todo_blob}),
        # TO hook + 3rd party hook
        _att(base + 7, {"type": "hook_additional_context", "hookEvent": "UserPromptSubmit", "content": to_hook_blob}),
        _att(base + 8, {"type": "hook_additional_context", "hookEvent": "UserPromptSubmit", "content": ext_hook_blob}),
        # Memory, diagnostics, plan mode, MCP resource, and base64 image inside `file` attachment
        _att(base + 9, {"type": "nested_memory", "content": mem_blob}),
        _att(base + 10, {"type": "diagnostics", "diagnostics": diag_blob}),
        _att(base + 11, {"type": "plan_mode", "content": plan_blob}),
        _att(base + 12, {"type": "mcp_resource", "content": mcp_res_blob}),
        _att(base + 13, {"type": "edited_image_file", "content": {"type": "image", "source": {"type": "base64", "data": huge_b64}}}),
        _user(base + 14, "Check payment reconciliation."),
        _asst_usage("r1", base + 15, cr=5000, w1=15000, text="Inspecting handle_payment_reconciliation_v9 now."),
        # Turn 2: exact repeats of edited_text_file, IDE, todo, TO hook, 3rd-party hook
        _att(base + 20, {"type": "edited_text_file", "filename": "src/pay.py", "content": edited_blob}),
        _att(base + 21, {"type": "opened_file_in_ide", "content": ide_blob}),
        _att(base + 22, {"type": "todo_reminder", "content": todo_blob}),
        _att(base + 23, {"type": "hook_additional_context", "hookEvent": "UserPromptSubmit", "content": to_hook_blob}),
        _att(base + 24, {"type": "hook_additional_context", "hookEvent": "UserPromptSubmit", "content": ext_hook_blob}),
        _user(base + 25, "Continue with billing_ledger_v4."),
        _asst_usage("r2", base + 26, cr=22000, w1=4000, text="Updated handle_payment_reconciliation_v9 and billing_ledger_v4."),
        # Turn 3: carries everything forward
        _user(base + 30, "Done?"),
        _asst_usage("r3", base + 31, cr=26000, w1=500, text="All verified."),
    ]
    _write_jsonl(tmp_path / "sess_att.jsonl", rows)

    report, paths = oao.analyze_attachments_and_other(tmp_path)
    s1 = report["section_1_attachments_breakdown"]
    bc = s1["by_class"]

    # Non-vacuous check: every tested class has real events & units!
    for cls in (
        "file_edited_snapshot", "file_ide_context", "todo_and_task",
        "deferred_tools_listing", "skill_listing_and_invoked", "mcp_resource",
        "hook_additional_context_to", "hook_additional_context_other",
        "diagnostics", "plan_mode", "memory_and_instructions",
        "image_and_media", "non_context_telemetry",
    ):
        assert bc[cls]["events"] >= 1, f"expected events for {cls}"

    # Exact-hash repeats counted accurately.
    assert bc["file_edited_snapshot"]["exact_hash_repeat_events"] == 1
    assert bc["file_ide_context"]["exact_hash_repeat_events"] == 1
    assert bc["todo_and_task"]["exact_hash_repeat_events"] == 1
    assert bc["hook_additional_context_to"]["exact_hash_repeat_events"] == 1
    assert bc["hook_additional_context_other"]["exact_hash_repeat_events"] == 1

    # Later-turn usage vs unused: edited_text_file & plan_mode were referenced; IDE & todo were NOT!
    assert bc["file_edited_snapshot"]["used_in_later_turn_events"] == 2
    assert bc["plan_mode"]["used_in_later_turn_events"] == 1
    assert bc["file_ide_context"]["unused_in_later_turn_events"] == 2
    assert bc["file_ide_context"]["used_in_later_turn_events"] == 0
    assert bc["todo_and_task"]["unused_in_later_turn_events"] == 2

    # Base64 media priced via vision model (<= 1600 tok), NOT ~7200 text tokens!
    assert bc["image_and_media"]["arrival_tokens"] == 1600
    assert s1["diagnostics"]["base64_inflation_prevented_tokens"] > 5000

    # Non-context telemetry excluded from model cost (0 tokens, 0 units, 0 ceiling).
    assert bc["non_context_telemetry"]["events"] == 2
    assert bc["non_context_telemetry"]["total_units"] == 0.0
    assert bc["non_context_telemetry"]["zero_loss_ceiling_units"] == 0.0
    assert s1["diagnostics"]["telemetry_excluded_events"] == 2

    # Privacy self-check passes cleanly with zero secret leaks.
    rendered = json.dumps(report, indent=2, sort_keys=True) + "\n"
    fmt.privacy_self_check(rendered, report, paths, allowed_strings=oao.ALLOWED_REPORT_STRINGS, check_short=True)
    assert "secret_project_alpha" not in rendered
    assert "handle_payment_reconciliation_v9" not in rendered


def test_other_decomposition_reconciles_exact_with_savings_hunt(tmp_path: Path) -> None:
    """Remaining 'other' decomposes into named causes and reconciles bit-for-bit with oracle_savings_hunt."""
    base = 1_760_100_000.0
    rows = [
        # Request 1: partial warm hit (cr=4000) + large unlogged Turn-0 write (w1=16000)
        # -> unlogged_host_initial_prefix carries into req 2+!
        _user(base, "Start session"),
        _asst_usage("r1", base + 1, cr=4000, w1=16000, text="Starting."),
        # Request 2: full_input jumps by unlogged Turn-0 write now in cr (cr=20200), plus ToolSearch call
        _user(base + 5, "Search tools"),
        _asst_usage(
            "r2", base + 6, cr=20200, w1=600,
            text="Searching.",
            extra_blocks=[{"type": "tool_use", "id": "tu_ts1", "name": "ToolSearch", "input": {"query": "slack"}}],
        ),
        {
            "type": "user",
            "timestamp": _ts(base + 7),
            "message": {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "tu_ts1", "content": "loaded"},
                    # Orphan tool_result with no matching tool_use -> orphan_and_server_tool_blocks!
                    {"type": "tool_result", "tool_use_id": "tu_orphan_99", "content": "orphan payload " * 60},
                ],
            },
        },
        # Request 3: mid-epoch dynamic tool load step-up (+3000 unexplained after ToolSearch) + redacted_thinking!
        _asst_usage(
            "r3", base + 10, cr=24200, w1=500,
            text="Using tool.",
            extra_blocks=[{"type": "redacted_thinking", "data": "opaque_ciphertext_" * 40}],
        ),
        # Request 4: opaque thinking step-up (+1200) carried into cr
        _user(base + 15, "Next step"),
        _asst_usage("r4", base + 16, cr=26000, w1=200, text="Done."),
        # Compaction boundary -> post_compaction_unlogged_restore
        {"type": "system", "subtype": "compact_boundary", "timestamp": _ts(base + 20)},
        _user(base + 21, "This session is being continued from a previous conversation. Summary here."),
        _asst_usage("r5", base + 22, cr=3000, w1=9000, text="Resumed."),
        _user(base + 25, "Continue"),
        _asst_usage("r6", base + 26, cr=12200, w1=200, text="Continued."),
    ]
    _write_jsonl(tmp_path / "sess_other.jsonl", rows)

    deep_report, paths = oao.analyze_attachments_and_other(tmp_path)
    hunt_report, _ = osh.analyze_savings_hunt(tmp_path)

    s2 = deep_report["section_2_other_decomposition"]
    hunt_other_tok = hunt_report["section_1_unknown_decomposition"]["components"]["other"]["reconciled_tokens"]

    # Bit-for-bit parity with oracle_savings_hunt.py's `other` total!
    assert s2["reconciliation_exact"] is True
    assert s2["legacy_other_reconciled_tokens"] == hunt_other_tok
    assert hunt_other_tok > 0

    causes = s2["by_cause"]
    assert sum(c["tokens"] for c in causes.values()) == hunt_other_tok
    assert causes["unlogged_host_initial_prefix"]["tokens"] > 0
    assert causes["post_compaction_unlogged_restore"]["tokens"] > 0
    assert causes["orphan_and_server_tool_blocks"]["tokens"] > 0
    assert causes["mid_epoch_dynamic_tool_or_skill_load"]["tokens"] > 0
    assert causes["opaque_thinking_usage_step"]["tokens"] > 0
    assert s2["named_other_pct_of_other"] >= 80.0

    # Hunt attachments reconciliation parity check!
    hunt_att_tok = hunt_report["section_1_unknown_decomposition"]["components"]["attachments"]["reconciled_tokens"]
    assert deep_report["section_1_attachments_breakdown"]["hunt_attachments_reconciled"]["hunt_attachments_tokens"] == hunt_att_tok

    fmt.privacy_self_check(
        oao.format_report(deep_report), deep_report, paths,
        allowed_strings=oao.ALLOWED_REPORT_STRINGS, check_short=True,
    )


def test_unrecognized_attachment_type_never_leaks_and_isolated_cli_works(tmp_path: Path) -> None:
    """Known-bad privacy control: unrecognized attachment type names are NEVER emitted;
    isolated `python3 -I -S -B` CLI succeeds on both text and --json."""
    base = 1_760_200_000.0
    secret_raw_type = "secret_vendor_internal_widget_9911"
    rows = [
        _att(base, {"type": secret_raw_type, "content": "PrivateSecretTokenValue_445566 " * 20}),
        _user(base + 1, "Hello"),
        _asst_usage("r1", base + 2, cr=1000, w1=500, text="Hi"),
        _user(base + 3, "Again"),
        _asst_usage("r2", base + 4, cr=1600, w1=100, text="Ok"),
    ]
    _write_jsonl(tmp_path / "secret_session_name.jsonl", rows)

    for extra_args in (["--aggregates-only"], ["--aggregates-only", "--json"]):
        proc = subprocess.run(
            [sys.executable, "-I", "-S", "-B", str(REPO_ROOT / "scripts" / "oracle_attachments_other.py"),
             str(tmp_path), *extra_args],
            capture_output=True, text=True, timeout=30, check=False,
        )
        assert proc.returncode == 0, f"CLI failed: {proc.stderr}"
        assert secret_raw_type not in proc.stdout
        assert "PrivateSecretTokenValue_445566" not in proc.stdout
        assert "secret_session_name" not in proc.stdout
        if "--json" in extra_args:
            parsed = json.loads(proc.stdout)
            assert parsed["privacy_self_check"] == "passed"
            assert parsed["section_1_attachments_breakdown"]["diagnostics"]["distinct_unrecognized_type_count"] == 1
            assert "unrecognized_type" in parsed["section_1_attachments_breakdown"]["by_known_attachment_type"]

    # Known-bad control: tampering a non-allowlisted string into report MUST fail privacy_self_check!
    report, paths = oao.analyze_attachments_and_other(tmp_path)
    tampered = dict(report)
    tampered["leaked_field"] = secret_raw_type
    with pytest.raises(fmt.PrivacyCheckError):
        fmt.privacy_self_check(
            json.dumps(tampered), tampered, paths,
            allowed_strings=oao.ALLOWED_REPORT_STRINGS, check_short=True,
        )
