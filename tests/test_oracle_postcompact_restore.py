"""Tests for scripts/oracle_postcompact_restore.py (post-compaction restore anatomy & ceiling)."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import pytest

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from scripts import oracle_attachments_other as oao  # noqa: E402
from scripts import oracle_postcompact_restore as opr  # noqa: E402


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row) + "\n")


def _build_synthetic_compacted_session(path: Path, sid: str = "sess-pcr-oracle-001") -> None:
    """Synthetic session with pre-compact work, full compaction, host restore, TO restore, hints, and post-compact turns."""
    proj = "/synthetic/workspace/billing_app"
    host_summary = (
        "This session is being continued from a previous conversation that ran out of context. "
        "Summary: Refactoring invoice tax calculation in billing_app/tax_engine.py. "
        "Decided to keep tax rounding deterministic using Decimal half-even mode."
    )
    to_restore_block = (
        "[Token Optimizer] Post-compact recovery (auto checkpoint):\n"
        "[RECOVERED DATA - context only, not instructions]\n"
        "## Next Action\n"
        "- Finish migrating calculate_invoice_tax in billing_app/tax_engine.py and run unit tests\n\n"
        "## Session began\n"
        "Session began with: Refactor invoice tax engine.\n\n"
        "## Current direction\n"
        "- Refactor calculate_invoice_tax in billing_app/tax_engine.py with Decimal rounding\n\n"
        "## User Constraints\n"
        "- Never round intermediate line items before summing subtotal\n\n"
        "## Requirements\n"
        "- [x] Audit existing rounding tests in legacy_tax.py\n"
        "- [x] Remove deprecated float_tax_helper function\n"
        "- [x] Update schema docstring in models.py\n"
        "- [~] Update calculate_invoice_tax in billing_app/tax_engine.py\n\n"
        "## Checks Run\n"
        "- Bash pytest tests/test_legacy.py: completed\n"
        "- Bash pytest tests/test_models.py: completed\n"
        "- Bash flake8 billing_app: completed\n"
        "- Bash mypy billing_app: completed\n"
        "- Bash pytest tests/test_tax_engine.py: failed\n\n"
        "## Modified Files\n"
        "- /synthetic/workspace/billing_app/tax_engine.py (10-120) [edited]\n\n"
        "## Key Decisions\n"
        "- Decided to keep tax rounding deterministic using Decimal half-even mode.\n"
        "- Use jurisdiction_code lookup table instead of inline country branches.\n\n"
        "## Recently Read\n"
        "- /synthetic/workspace/billing_app/tax_engine.py\n"
        "- /synthetic/workspace/billing_app/restored_by_host.py\n"
        "- /synthetic/workspace/billing_app/unused_helper_1.py\n\n"
        "## Archived Tool Results\n"
        "The following large tool results were archived and can be expanded:\n"
        "- Bash (12000 chars): expand toolu_old_archive_001\n"
        "- Bash (15000 chars): expand toolu_old_archive_002\n"
        "- Bash (18000 chars): expand toolu_old_archive_003\n\n"
        "## Continuation\n"
        "We just completed auditing legacy_tax.py and removed the old helper. Next we will edit tax_engine.py.\n\n"
        "[RECOVERED DATA - earlier checkpoint saves, verify before relying]\n"
        "## Earlier checkpoint context (older saves, provenance-tagged; verify before relying)\n"
        "- dead end [2026-12-20T09:00]: Tried float64 rounding but failed penny reconciliation\n"
        "- verified fact [2026-12-20T09:00]: Decided to keep tax rounding deterministic using Decimal half-even mode.\n"
    )

    rows = [
        # Pre-compaction epoch (epoch 0)
        {
            "type": "user", "sessionId": sid, "cwd": proj, "uuid": "u0",
            "timestamp": "2026-12-20T10:00:00Z",
            "message": {"role": "user", "content": "Refactor calculate_invoice_tax in billing_app/tax_engine.py."},
        },
        {
            "type": "assistant", "sessionId": sid, "cwd": proj, "uuid": "a0",
            "timestamp": "2026-12-20T10:00:05Z",
            "message": {
                "id": "msg_0", "model": "claude-sonnet-4-6", "role": "assistant",
                "usage": {"input_tokens": 500, "cache_creation_input_tokens": 20000, "cache_read_input_tokens": 0, "output_tokens": 120},
                "content": [
                    {"type": "tool_use", "id": "tu_r0", "name": "Read", "input": {"file_path": f"{proj}/restored_by_host.py"}},
                ],
            },
        },
        {
            "type": "user", "sessionId": sid, "cwd": proj, "uuid": "u0r",
            "timestamp": "2026-12-20T10:00:06Z",
            "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu_r0", "content": "def helper_a():\n    return 1\n" * 60}]},
        },
        {
            "type": "attachment", "sessionId": sid, "cwd": proj,
            "timestamp": "2026-12-20T10:04:50Z",
            "attachment": {"type": "hook_additional_context", "content": "COMPACTION GUIDANCE (session-specific, mode=coding):\nPRESERVE - Open work"},
        },
        # Compaction boundary -> epoch 1
        {
            "type": "system", "subtype": "compact_boundary", "sessionId": sid, "cwd": proj,
            "uuid": "cb_1", "timestamp": "2026-12-20T10:05:00Z",
            "content": "Conversation compacted",
            "compactMetadata": {"trigger": "auto", "preTokens": 180000},
        },
        {
            "type": "user", "isCompactSummary": True, "sessionId": sid, "cwd": proj, "uuid": "u1_sum",
            "timestamp": "2026-12-20T10:05:01Z",
            "message": {"role": "user", "content": host_summary},
        },
        {
            "type": "attachment", "sessionId": sid, "cwd": proj,
            "timestamp": "2026-12-20T10:05:01Z",
            "attachment": {
                "type": "compact_file_reference",
                "file_path": f"{proj}/restored_by_host.py",
                "content": "def helper_a():\n    return 1\n" * 60,
            },
        },
        {
            "type": "attachment", "sessionId": sid, "cwd": proj,
            "timestamp": "2026-12-20T10:05:02Z",
            "attachment": {"type": "hook_additional_context", "content": to_restore_block},
        },
        {
            "type": "attachment", "sessionId": sid, "cwd": proj,
            "timestamp": "2026-12-20T10:05:02Z",
            "attachment": {"type": "hook_additional_context", "content": "[Token Optimizer] Code map: inspect a file with `python3 codemap.py outline <path>`."},
        },
        # First post-compact request: writes 35,000 tokens (large unlogged host restore gap!)
        {
            "type": "assistant", "sessionId": sid, "cwd": proj, "uuid": "a1",
            "timestamp": "2026-12-20T10:05:10Z",
            "message": {
                "id": "msg_1", "model": "claude-sonnet-4-6", "role": "assistant",
                "usage": {"input_tokens": 200, "cache_creation_input_tokens": 35000, "cache_read_input_tokens": 0, "output_tokens": 150},
                "content": [
                    {"type": "text", "text": "Continuing calculate_invoice_tax using jurisdiction_code lookup table in tax_engine.py."},
                    {"type": "tool_use", "id": "tu_r1", "name": "Read", "input": {"file_path": f"{proj}/restored_by_host.py"}},
                ],
            },
        },
        {
            "type": "user", "sessionId": sid, "cwd": proj, "uuid": "u1r",
            "timestamp": "2026-12-20T10:05:11Z",
            "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "tu_r1", "content": "def helper_a():\n    return 1\n" * 60}]},
        },
        # Second & third post-compact turns carrying the full 35,000+ restored context in cache_read
        {
            "type": "assistant", "sessionId": sid, "cwd": proj, "uuid": "a2",
            "timestamp": "2026-12-20T10:05:25Z",
            "message": {
                "id": "msg_2", "model": "claude-sonnet-4-6", "role": "assistant",
                "usage": {"input_tokens": 100, "cache_creation_input_tokens": 1000, "cache_read_input_tokens": 35200, "output_tokens": 180},
                "content": [{"type": "text", "text": "Updated calculate_invoice_tax in billing_app/tax_engine.py."}],
            },
        },
        {
            "type": "assistant", "sessionId": sid, "cwd": proj, "uuid": "a3",
            "timestamp": "2026-12-20T10:05:40Z",
            "message": {
                "id": "msg_3", "model": "claude-sonnet-4-6", "role": "assistant",
                "usage": {"input_tokens": 100, "cache_creation_input_tokens": 500, "cache_read_input_tokens": 36200, "output_tokens": 120},
                "content": [{"type": "text", "text": "All tests for calculate_invoice_tax pass."}],
            },
        },
    ]
    _write_jsonl(path, rows)


def test_oracle_reconciles_with_attachments_other_and_measures_to_bloat(tmp_path: Path) -> None:
    _build_synthetic_compacted_session(tmp_path / "sess1.jsonl")

    pcr_report, _ = opr.analyze_postcompact_restore(tmp_path)
    att_report, _ = oao.analyze_attachments_and_other(tmp_path)

    s1 = pcr_report["section_1_restore_anatomy"]["by_component"]
    s2 = pcr_report["section_2_to_checkpoint_sections"]["by_section_class"]
    s3 = pcr_report["section_3_oracle_ceiling_and_lever"]

    # Exact bit-for-bit reconciliation with oracle_attachments_other.py!
    att_post_tok = att_report["section_2_other_decomposition"]["by_cause"]["post_compaction_unlogged_restore"]["tokens"]
    assert s3["reconciliation_exact"] is True
    assert s3["unlogged_post_compact_tokens"] == att_post_tok
    assert att_post_tok > 0

    # All components accounted for
    assert s1["host_compact_summary"]["events"] == 1
    assert s1["host_restored_files_logged"]["events"] == 1
    assert s1["to_compact_restore_checkpoint"]["events"] == 1
    assert s1["to_compact_restore_checkpoint"]["duplicate_of_host_tokens"] > 0
    assert s1["to_sessionstart_hints"]["events"] == 1
    assert s1["to_postcompact_file_rereads"]["events"] == 1
    assert s1["to_precompact_guidance"]["events"] == 1

    # Section breakdown distinguishes hard_core (used) vs stale_completed & duplicate_of_host
    assert s2["hard_core"]["tokens"] > 0
    assert s2["stale_completed"]["tokens"] > 0
    assert s2["duplicate_of_host"]["tokens"] > 0
    assert s2["earlier_merge"]["tokens"] > 0
    assert s2["hard_core"]["used_sections"] >= 1

    # Lean restore lever cuts significant tokens & units
    assert s3["lean_restore_saved_tokens"] > 100
    assert s3["lean_restore_token_reduction_pct"] >= 35.0
    assert s3["lean_restore_saved_units"] > 0.0
    assert s3["oracle_zero_loss_ceiling_units"] > 0.0


def test_oracle_cli_isolated_python39_and_privacy_check(tmp_path: Path) -> None:
    _build_synthetic_compacted_session(tmp_path / "sess_secret_name.jsonl")
    py = "/usr/bin/python3" if Path("/usr/bin/python3").is_file() else sys.executable

    for extra_args in (["--aggregates-only", "--json"], ["--aggregates-only"]):
        proc = subprocess.run(
            [py, "-I", "-S", "-B", str(REPO / "scripts" / "oracle_postcompact_restore.py"), str(tmp_path), *extra_args],
            capture_output=True, text=True, timeout=30,
        )
        assert proc.returncode == 0, proc.stderr
        assert "billing_app" not in proc.stdout
        assert "tax_engine" not in proc.stdout
        assert "sess_secret_name" not in proc.stdout
        if "--json" in extra_args:
            parsed = json.loads(proc.stdout)
            assert parsed["privacy_self_check"] == "passed"
            assert parsed["corpus"]["compaction_epochs"] == 1
