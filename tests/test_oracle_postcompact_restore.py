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
            assert "section_4_reread_skepticism" in parsed


def _make_large_py_content(n_lines: int = 400, prefix: str = "calc_item") -> str:
    lines = []
    for i in range(1, n_lines + 1):
        if i % 40 == 1:
            lines.append(f"{i:4d}\u2192def {prefix}_{i}(val):")
        else:
            lines.append(f"{i:4d}\u2192    acc_{i} = val + {i}  # synthetic line padding for token weight")
    return "\n".join(lines)


def test_skepticism_meter_pareto_identity_utilization_and_widen_penalty(tmp_path: Path) -> None:
    """Multi-session synthetic corpus verifying concentration, byte-identity, line utilization, and honest widen penalties."""
    proj = "/synthetic/workspace/skeptic_app"
    big_unused_py = _make_large_py_content(500, "unused_mod")
    edited_in_range_py = _make_large_py_content(300, "inrange_fn")
    edited_out_range_py = _make_large_py_content(300, "outrange_fn")
    changed_py_v1 = _make_large_py_content(120, "changed_fn")
    changed_py_v2 = changed_py_v1.replace("val + 10", "val + 999")
    big_noncode_log = "\n".join(f"{i:4d}\u21922026-12-20T10:00:{i%60:02d}Z INFO synthetic log entry {i} payload=abcdef123456" for i in range(1, 520))

    # Session 1 (HEAVY outlier): 1 giant unused non-code log + 1 large unchanged code file (edited narrow slice IN pre-compact range)
    # Carried across 25 post-compact turns -> carries >80% of all re-read units!
    s1_rows = [
        {"type": "user", "sessionId": "s1", "cwd": proj, "uuid": "s1u0", "timestamp": "2026-12-20T10:00:00Z", "message": {"role": "user", "content": "Investigate logs and fix inrange_fn."}},
        {"type": "assistant", "sessionId": "s1", "cwd": proj, "uuid": "s1a0", "timestamp": "2026-12-20T10:00:05Z",
         "message": {"id": "s1m0", "model": "claude-sonnet-4-6", "role": "assistant",
                     "usage": {"input_tokens": 500, "cache_creation_input_tokens": 20000, "cache_read_input_tokens": 0, "output_tokens": 100},
                     "content": [
                         {"type": "tool_use", "id": "s1r_log", "name": "Read", "input": {"file_path": f"{proj}/huge.log"}},
                         {"type": "tool_use", "id": "s1r_in", "name": "Read", "input": {"file_path": f"{proj}/inrange.py"}},
                         {"type": "tool_use", "id": "s1e_in", "name": "Edit", "input": {"file_path": f"{proj}/inrange.py", "old_string": "    acc_10 = val + 10  # synthetic line padding for token weight", "new_string": "    acc_10 = val + 10  # precompact edit"}},
                     ]}},
        {"type": "user", "sessionId": "s1", "cwd": proj, "uuid": "s1u0r", "timestamp": "2026-12-20T10:00:06Z",
         "message": {"role": "user", "content": [
             {"type": "tool_result", "tool_use_id": "s1r_log", "content": big_noncode_log},
             {"type": "tool_result", "tool_use_id": "s1r_in", "content": edited_in_range_py},
             {"type": "tool_result", "tool_use_id": "s1e_in", "content": "ok"},
         ]}},
        # Re-read inrange.py before compaction so precompact_working_spans is populated from Edit AND content matches post-compact
        {"type": "assistant", "sessionId": "s1", "cwd": proj, "uuid": "s1a0b", "timestamp": "2026-12-20T10:00:08Z",
         "message": {"id": "s1m0b", "model": "claude-sonnet-4-6", "role": "assistant",
                     "usage": {"input_tokens": 100, "cache_creation_input_tokens": 1000, "cache_read_input_tokens": 25000, "output_tokens": 60},
                     "content": [
                         {"type": "tool_use", "id": "s1r_in2", "name": "Read", "input": {"file_path": f"{proj}/inrange.py", "offset": 5, "limit": 20}},
                     ]}},
        {"type": "user", "sessionId": "s1", "cwd": proj, "uuid": "s1u0r2", "timestamp": "2026-12-20T10:00:09Z",
         "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "s1r_in2", "content": "\n".join(edited_in_range_py.splitlines()[4:24])}]}},
        # Compaction boundary
        {"type": "system", "subtype": "compact_boundary", "sessionId": "s1", "cwd": proj, "uuid": "s1cb", "timestamp": "2026-12-20T10:05:00Z", "content": "Compacted"},
        {"type": "user", "isCompactSummary": True, "sessionId": "s1", "cwd": proj, "uuid": "s1sum", "timestamp": "2026-12-20T10:05:01Z", "message": {"role": "user", "content": "Summary of work."}},
        # Post-compact whole-file re-reads of BOTH huge.log (never used!) and inrange.py (only line 12 edited!)
        {"type": "assistant", "sessionId": "s1", "cwd": proj, "uuid": "s1a1", "timestamp": "2026-12-20T10:05:10Z",
         "message": {"id": "s1m1", "model": "claude-sonnet-4-6", "role": "assistant",
                     "usage": {"input_tokens": 200, "cache_creation_input_tokens": 30000, "cache_read_input_tokens": 0, "output_tokens": 100},
                     "content": [
                         {"type": "tool_use", "id": "s1pr_log", "name": "Read", "input": {"file_path": f"{proj}/huge.log"}},
                         {"type": "tool_use", "id": "s1pr_in", "name": "Read", "input": {"file_path": f"{proj}/inrange.py"}},
                     ]}},
        {"type": "user", "sessionId": "s1", "cwd": proj, "uuid": "s1u1r", "timestamp": "2026-12-20T10:05:11Z",
         "message": {"role": "user", "content": [
             {"type": "tool_result", "tool_use_id": "s1pr_log", "content": big_noncode_log},
             {"type": "tool_result", "tool_use_id": "s1pr_in", "content": edited_in_range_py},
         ]}},
        {"type": "assistant", "sessionId": "s1", "cwd": proj, "uuid": "s1a2", "timestamp": "2026-12-20T10:05:20Z",
         "message": {"id": "s1m2", "model": "claude-sonnet-4-6", "role": "assistant",
                     "usage": {"input_tokens": 100, "cache_creation_input_tokens": 500, "cache_read_input_tokens": 45000, "output_tokens": 80},
                     "content": [
                         {"type": "tool_use", "id": "s1pe_in", "name": "Edit", "input": {"file_path": f"{proj}/inrange.py", "old_string": "    acc_12 = val + 12  # synthetic line padding for token weight", "new_string": "    acc_12 = val + 120"}},
                     ]}},
        {"type": "user", "sessionId": "s1", "cwd": proj, "uuid": "s1u2r", "timestamp": "2026-12-20T10:05:21Z",
         "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "s1pe_in", "content": "ok"}]}},
    ]
    for t in range(3, 28):
        s1_rows.append({
            "type": "assistant", "sessionId": "s1", "cwd": proj, "uuid": f"s1a{t}",
            "timestamp": f"2026-12-20T10:{5 + t // 2:02d}:{(t * 17) % 60:02d}Z",
            "message": {"id": f"s1m{t}", "model": "claude-sonnet-4-6", "role": "assistant",
                        "usage": {"input_tokens": 80, "cache_creation_input_tokens": 200, "cache_read_input_tokens": 46000 + t * 100, "output_tokens": 60},
                        "content": [{"type": "text", "text": f"Continuing step {t}."}]}
        })
    _write_jsonl(tmp_path / "sess_heavy.jsonl", s1_rows)

    # Session 2: out-of-range edit (triggers WIDEN penalty!) + changed file after edit
    s2_rows = [
        {"type": "user", "sessionId": "s2", "cwd": proj, "uuid": "s2u0", "timestamp": "2026-12-20T11:00:00Z", "message": {"role": "user", "content": "Edit outrange and changed."}},
        {"type": "assistant", "sessionId": "s2", "cwd": proj, "uuid": "s2a0", "timestamp": "2026-12-20T11:00:05Z",
         "message": {"id": "s2m0", "model": "claude-sonnet-4-6", "role": "assistant",
                     "usage": {"input_tokens": 300, "cache_creation_input_tokens": 15000, "cache_read_input_tokens": 0, "output_tokens": 80},
                     "content": [
                         {"type": "tool_use", "id": "s2r_out", "name": "Read", "input": {"file_path": f"{proj}/outrange.py"}},
                         {"type": "tool_use", "id": "s2r_chg", "name": "Read", "input": {"file_path": f"{proj}/changed.py"}},
                     ]}},
        {"type": "user", "sessionId": "s2", "cwd": proj, "uuid": "s2u0r", "timestamp": "2026-12-20T11:00:06Z",
         "message": {"role": "user", "content": [
             {"type": "tool_result", "tool_use_id": "s2r_out", "content": edited_out_range_py},
             {"type": "tool_result", "tool_use_id": "s2r_chg", "content": changed_py_v1},
         ]}},
        {"type": "assistant", "sessionId": "s2", "cwd": proj, "uuid": "s2a0b", "timestamp": "2026-12-20T11:00:08Z",
         "message": {"id": "s2m0b", "model": "claude-sonnet-4-6", "role": "assistant",
                     "usage": {"input_tokens": 100, "cache_creation_input_tokens": 500, "cache_read_input_tokens": 20000, "output_tokens": 60},
                     "content": [
                         # Pre-compact working range is near line 10, while post-compact edit will be near line 280!
                         {"type": "tool_use", "id": "s2r_out_rng", "name": "Read", "input": {"file_path": f"{proj}/outrange.py", "offset": 5, "limit": 15}},
                         {"type": "tool_use", "id": "s2e_chg", "name": "Edit", "input": {"file_path": f"{proj}/changed.py", "old_string": "val + 10", "new_string": "val + 999"}},
                     ]}},
        {"type": "user", "sessionId": "s2", "cwd": proj, "uuid": "s2u0r2", "timestamp": "2026-12-20T11:00:09Z",
         "message": {"role": "user", "content": [
             {"type": "tool_result", "tool_use_id": "s2r_out_rng", "content": "\n".join(edited_out_range_py.splitlines()[4:19])},
             {"type": "tool_result", "tool_use_id": "s2e_chg", "content": "ok"},
         ]}},
        {"type": "system", "subtype": "compact_boundary", "sessionId": "s2", "cwd": proj, "uuid": "s2cb", "timestamp": "2026-12-20T11:05:00Z", "content": "Compacted"},
        {"type": "user", "isCompactSummary": True, "sessionId": "s2", "cwd": proj, "uuid": "s2sum", "timestamp": "2026-12-20T11:05:01Z", "message": {"role": "user", "content": "Summary."}},
        {"type": "assistant", "sessionId": "s2", "cwd": proj, "uuid": "s2a1", "timestamp": "2026-12-20T11:05:10Z",
         "message": {"id": "s2m1", "model": "claude-sonnet-4-6", "role": "assistant",
                     "usage": {"input_tokens": 200, "cache_creation_input_tokens": 25000, "cache_read_input_tokens": 0, "output_tokens": 90},
                     "content": [
                         {"type": "tool_use", "id": "s2pr_out", "name": "Read", "input": {"file_path": f"{proj}/outrange.py"}},
                         {"type": "tool_use", "id": "s2pr_chg", "name": "Read", "input": {"file_path": f"{proj}/changed.py"}},
                     ]}},
        {"type": "user", "sessionId": "s2", "cwd": proj, "uuid": "s2u1r", "timestamp": "2026-12-20T11:05:11Z",
         "message": {"role": "user", "content": [
             {"type": "tool_result", "tool_use_id": "s2pr_out", "content": edited_out_range_py},
             {"type": "tool_result", "tool_use_id": "s2pr_chg", "content": changed_py_v2},
         ]}},
        # Post-compact edit far outside pre-compact range (line 280 vs line 5-19) -> forces widen penalty!
        {"type": "assistant", "sessionId": "s2", "cwd": proj, "uuid": "s2a2", "timestamp": "2026-12-20T11:05:20Z",
         "message": {"id": "s2m2", "model": "claude-sonnet-4-6", "role": "assistant",
                     "usage": {"input_tokens": 100, "cache_creation_input_tokens": 400, "cache_read_input_tokens": 35000, "output_tokens": 80},
                     "content": [
                         {"type": "tool_use", "id": "s2pe_out", "name": "Edit", "input": {"file_path": f"{proj}/outrange.py", "old_string": "    acc_280 = val + 280  # synthetic line padding for token weight", "new_string": "    acc_280 = val + 999"}},
                     ]}},
        {"type": "user", "sessionId": "s2", "cwd": proj, "uuid": "s2u2r", "timestamp": "2026-12-20T11:05:21Z",
         "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "s2pe_out", "content": "ok"}]}},
        {"type": "assistant", "sessionId": "s2", "cwd": proj, "uuid": "s2a3", "timestamp": "2026-12-20T11:05:30Z",
         "message": {"id": "s2m3", "model": "claude-sonnet-4-6", "role": "assistant",
                     "usage": {"input_tokens": 80, "cache_creation_input_tokens": 200, "cache_read_input_tokens": 36000, "output_tokens": 60},
                     "content": [{"type": "text", "text": "Done."}]}},
    ]
    _write_jsonl(tmp_path / "sess_widen.jsonl", s2_rows)

    report, paths = opr.analyze_postcompact_restore(tmp_path)
    s4 = report["section_4_reread_skepticism"]

    # Overview & split
    assert s4["overview"]["total_reread_events"] == 4
    assert s4["overview"]["code_events"] == 3
    assert s4["overview"]["noncode_events"] == 1
    assert s4["overview"]["carry_share_pct"] > 50.0

    # Pareto concentration: 1 heavy session carries >= 80% of re-read units!
    assert s4["concentration"]["sessions_with_rereads"] == 2
    assert s4["concentration"]["sessions_for_80pct_units"] == 1
    assert s4["concentration"]["top1_session_pct_of_reread_units"] >= 80.0

    # Content identity: byte-identical vs changed_after_session_edit
    assert s4["by_content_identity"]["byte_identical_whole"]["events"] == 3
    assert s4["by_content_identity"]["changed_after_session_edit"]["events"] == 1

    # Utilization: unused_0pct, narrow_slice_lt15pct, in-range vs out-of-range
    assert s4["by_utilization_band"]["unused_0pct"]["events"] >= 1
    assert s4["utilization_summary"]["edited_events"] == 2
    assert s4["utilization_summary"]["used_within_precompact_range_events"] == 1
    assert s4["utilization_summary"]["used_outside_precompact_range_events"] == 1

    # Honest option pricing: widen penalty MUST be charged when out-of-range!
    opts = s4["option_pricing"]
    assert opts["restore_guided_ranged_read"]["widen_or_miss_events"] == 1
    assert opts["restore_guided_ranged_read"]["widen_penalty_units"] > 0.0
    assert opts["pretool_ranged_steer"]["widen_or_miss_events"] == 1
    assert opts["pretool_ranged_steer"]["widen_penalty_units"] > 0.0
    # Oracle perfect range >= combined zero-loss lever (theoretical ceiling!)
    assert opts["oracle_perfect_range"]["net_saved_units"] >= opts["combined_zero_loss_lever"]["net_saved_units"]
    assert opts["combined_zero_loss_lever"]["net_saved_units"] > 0.0
    # Codemap only covers Python/JS/TS, NOT huge.log!
    assert opts["codemap_lookup"]["eligible_events"] == 2

    # Privacy check on both JSON and text outputs
    rendered = opr.format_report(report)
    from scripts import oracle_workload_format as fmt
    fmt.privacy_self_check(rendered, report, paths, allowed_strings=opr.ALLOWED_REPORT_STRINGS, check_short=True)

