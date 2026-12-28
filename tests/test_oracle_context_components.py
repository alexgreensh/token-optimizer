"""Synthetic fixture tests for scripts/oracle_context_components.py (Section 4).

Tests known-size synthetic components, opaque reasoning (zero invented tokens),
five real-boundary-shaped resets, duplicated metadata, truncated starting
histories, signed overestimation before clipping, reasoning hypothesis falsifier,
privacy fail-closed, and byte-for-byte billing preservation.
"""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import pytest

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from scripts import bench_replay as replay
from scripts import oracle_context_components as occ
from scripts import oracle_workload as ow
from scripts import oracle_workload_billing as billing
from scripts import oracle_workload_format as fmt
from scripts import oracle_workload_session as sess_mod


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def test_known_size_components_and_zero_invented_tokens_for_opaque_reasoning(tmp_path):
    schema_text = "SYSTEM_SCHEMA_WORD " * 200
    thinking_text = "REASONING_STEP_ALPHA " * 300
    reminder_text = "<system-reminder>REMINDER_RULE_BETA " + ("rule " * 80) + "</system-reminder>"
    user_text = "USER_REQUEST_GAMMA " * 50
    asst_text = "ASSISTANT_REPLY_DELTA " * 40
    encrypted_blob = "ENC_BLOB_" * 2000  # 18,000 bytes of ciphertext -> MUST produce 0 tokens!

    exp_schema = replay.estimate(schema_text)
    exp_thinking = replay.estimate(thinking_text)
    exp_reminder = replay.estimate(reminder_text)

    claude_rows = [
        {"type": "system", "subtype": "init", "system": schema_text},
        # Duplicate schema attachment -> must be deduplicated and counted!
        {"type": "attachment", "attachment": {"type": "skill_listing", "content": schema_text}},
        {"type": "user", "message": {"role": "user", "content": user_text + "\n" + reminder_text}},
        # Request 1: sees schema + user + reminder; emits thinking + redacted_thinking + text
        {
            "type": "assistant", "requestId": "r1",
            "message": {
                "id": "r1", "model": "claude-sonnet-4-6",
                "content": [
                    {"type": "thinking", "thinking": thinking_text},
                    {"type": "redacted_thinking", "data": encrypted_blob},
                    {"type": "text", "text": asst_text},
                ],
                "usage": {"input_tokens": 500, "cache_read_input_tokens": 5000, "output_tokens": 300},
            },
        },
        # Duplicate reminder occurrence in turn 2 -> carried again + counted as duplicate occurrence!
        {"type": "user", "message": {"role": "user", "content": "Follow up.\n" + reminder_text}},
        # Request 2: NOW sees r1's thinking + text + second reminder!
        {
            "type": "assistant", "requestId": "r2",
            "message": {
                "id": "r2", "model": "claude-sonnet-4-6",
                "content": [{"type": "text", "text": "Done."}],
                "usage": {"input_tokens": 200, "cache_read_input_tokens": 12000, "output_tokens": 100},
            },
        },
    ]
    _write_jsonl(tmp_path / "claude_known.jsonl", claude_rows)

    # Also add a Codex session with developer message + reasoning summary + encrypted_content
    codex_dev = "DEVELOPER_POLICY " * 100
    codex_reas = "CODEX_REASONING_SUMMARY " * 120
    codex_enc = "CODEX_CIPHERTEXT_" * 500
    codex_rows = [
        {"type": "session_meta", "payload": {"cwd": "/repo", "model": "gpt-5.3-codex"}},
        {"type": "response_item", "payload": {"type": "message", "role": "developer", "content": codex_dev}},
        {"type": "response_item", "payload": {"type": "reasoning", "summary": [codex_reas], "encrypted_content": codex_enc}},
        {"type": "response_item", "payload": {"type": "message", "role": "user", "content": "Run check."}},
        {
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "total_token_usage": {"input_tokens": 8000, "cached_input_tokens": 6000, "output_tokens": 150},
                    "last_token_usage": {"input_tokens": 8000, "cached_input_tokens": 6000, "output_tokens": 150},
                },
            },
        },
    ]
    _write_jsonl(tmp_path / "codex_known.jsonl", codex_rows)

    report, _ = occ.analyze_context_components(tmp_path)
    comps = report["components"]

    # Opaque reasoning MUST have 0 carried tokens and 0 invented_tokens, while tracking blocks & bytes!
    assert comps["opaque_reasoning"]["raw_carried_tokens"] == 0
    assert comps["opaque_reasoning"]["reconciled_tokens"] == 0
    assert report["opaque_reasoning_telemetry"]["invented_tokens"] == 0
    assert report["opaque_reasoning_telemetry"]["opaque_blocks"] == 2
    assert report["opaque_reasoning_telemetry"]["opaque_bytes"] == len(encrypted_blob.encode()) + len(codex_enc.encode())

    # Observable thinking attributed accurately (Claude r2 carries exp_thinking, Codex carries codex_reas)
    assert comps["observable_thinking"]["raw_carried_tokens"] == exp_thinking + replay.estimate(codex_reas)
    # Duplicated schema deduplicated
    assert report["metadata_dedup_telemetry"]["duplicate_schema_pieces"] == 1
    assert report["metadata_dedup_telemetry"]["duplicate_schema_tokens_skipped"] == exp_schema
    # Duplicated reminder occurrences counted
    assert report["reminder_telemetry"]["occurrence_count"] == 2
    assert report["reminder_telemetry"]["duplicate_occurrence_count"] == 1
    assert comps["reminder_occurrences"]["raw_carried_tokens"] == 3 * exp_reminder  # r1 has 1x, r2 has 2x

    # By-runtime and by-context-band breakdowns exist and reconcile strictly to total_cache_read
    assert set(report["by_runtime"].keys()) == {"claude", "codex"}
    reconciled_sum = sum(comps[k]["reconciled_tokens"] for k in occ.COMPONENT_BUCKETS)
    assert reconciled_sum == report["corpus"]["total_cache_read_tokens"]


def test_five_real_boundary_shaped_resets_and_compaction_summaries(tmp_path):
    """Test all 5 boundary shapes:
    1) Claude compact_boundary + isCompactSummary
    2) Claude microcompact_boundary
    3) Claude context_management edit clear
    4) Codex compacted with replacement summary
    5) Codex event_msg context_compacted
    """
    claude_summary = "CLAUDE_COMPACT_SUMMARY " * 150
    claude_rows = [
        {"type": "user", "message": {"role": "user", "content": "Initial " * 100}},
        {
            "type": "assistant", "requestId": "c1",
            "message": {
                "id": "c1", "model": "claude-sonnet-4-6",
                "content": [{"type": "thinking", "thinking": "OLD_THINK " * 200}, {"type": "text", "text": "ok"}],
                "usage": {"input_tokens": 100, "cache_read_input_tokens": 4000, "output_tokens": 50},
            },
        },
        # Boundary 1: Claude full compact_boundary + isCompactSummary
        {"type": "system", "subtype": "compact_boundary", "uuid": "cb1", "compactMetadata": {"trigger": "auto", "preTokens": 4000, "postTokens": 1200}},
        {"type": "user", "isCompactSummary": True, "message": {"role": "user", "content": claude_summary}},
        {
            "type": "assistant", "requestId": "c2",
            "message": {
                "id": "c2", "model": "claude-sonnet-4-6",
                "content": [{"type": "text", "text": "after full compact"}],
                "usage": {"input_tokens": 100, "cache_read_input_tokens": 2000, "output_tokens": 50},
            },
        },
        # Boundary 2: Claude microcompact_boundary (partial eviction)
        {"type": "system", "subtype": "microcompact_boundary", "uuid": "mb1", "microcompactMetadata": {"preTokens": 2000}},
        # Boundary 3: Claude context_management applied_edits (partial eviction)
        {
            "type": "assistant", "requestId": "c3",
            "message": {
                "id": "c3", "model": "claude-sonnet-4-6",
                "context_management": {"applied_edits": [{"type": "clear_tool_uses_20250919", "cleared_tool_uses": 3, "cleared_input_tokens": 500}]},
                "content": [{"type": "text", "text": "after cm edit"}],
                "usage": {"input_tokens": 100, "cache_read_input_tokens": 1800, "output_tokens": 50},
            },
        },
    ]
    _write_jsonl(tmp_path / "claude_resets.jsonl", claude_rows)

    codex_summary = "CODEX_REPLACEMENT_SUMMARY " * 120
    codex_rows = [
        {"type": "session_meta", "payload": {"cwd": "/repo", "model": "gpt-5.3-codex"}},
        {"type": "response_item", "payload": {"type": "message", "role": "user", "content": "Before compact."}},
        {
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "total_token_usage": {"input_tokens": 3000, "cached_input_tokens": 2500, "output_tokens": 50},
                    "last_token_usage": {"input_tokens": 3000, "cached_input_tokens": 2500, "output_tokens": 50},
                },
            },
        },
        # Boundary 4: Codex compacted record with summary payload
        {"type": "compacted", "payload": {"summary": codex_summary}},
        {
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "total_token_usage": {"input_tokens": 4500, "cached_input_tokens": 3800, "output_tokens": 100},
                    "last_token_usage": {"input_tokens": 1500, "cached_input_tokens": 1300, "output_tokens": 50},
                },
            },
        },
        # Boundary 5: Codex standalone event_msg context_compacted
        {"type": "event_msg", "payload": {"type": "context_compacted"}},
        {
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "total_token_usage": {"input_tokens": 5500, "cached_input_tokens": 4700, "output_tokens": 150},
                    "last_token_usage": {"input_tokens": 1000, "cached_input_tokens": 900, "output_tokens": 50},
                },
            },
        },
    ]
    _write_jsonl(tmp_path / "codex_resets.jsonl", codex_rows)

    report, _ = occ.analyze_context_components(tmp_path)
    assert report["corpus"]["full_compactions"] == 3  # 1 Claude + 2 Codex
    assert report["corpus"]["partial_evictions"] == 2  # microcompact + context_management
    # Both Claude and Codex compaction summaries must survive their own reset boundary!
    assert report["components"]["compaction_summaries"]["raw_carried_tokens"] >= (
        replay.estimate(claude_summary) + replay.estimate(codex_summary)
    )
    # Old Claude thinking before boundary 1 was reset -> not carried into c2/c3!
    assert report["components"]["observable_thinking"]["raw_carried_tokens"] == 0


def test_truncated_starting_history_and_signed_overestimation_before_clipping(tmp_path):
    # Session A: truncated starting history -> huge first-request cache_read (100K) with tiny visible prompt,
    # staying flat across turns -> attributed to inherited_history & first_request_in_session, NOT growth!
    rows_trunc = [
        {"type": "user", "message": {"role": "user", "content": "Continue."}},
        {
            "type": "assistant", "requestId": "t1",
            "message": {"id": "t1", "model": "claude-sonnet-4-6", "content": [{"type": "text", "text": "Ok."}],
                        "usage": {"input_tokens": 100, "cache_read_input_tokens": 100_000, "output_tokens": 20}},
        },
        {"type": "user", "message": {"role": "user", "content": "Next."}},
        {
            "type": "assistant", "requestId": "t2",
            "message": {"id": "t2", "model": "claude-sonnet-4-6", "content": [{"type": "text", "text": "Done."}],
                        "usage": {"input_tokens": 100, "cache_read_input_tokens": 100_050, "output_tokens": 20}},
        },
    ]
    _write_jsonl(tmp_path / "truncated.jsonl", rows_trunc)

    # Session B: deliberate overestimation (visible prompt ~2000 tokens, measured cache_read only 500)
    rows_over = [
        {"type": "user", "message": {"role": "user", "content": "OVERESTIMATE_WORD " * 600}},
        {
            "type": "assistant", "requestId": "o1",
            "message": {"id": "o1", "model": "claude-sonnet-4-6", "content": [{"type": "text", "text": "Short."}],
                        "usage": {"input_tokens": 100, "cache_read_input_tokens": 500, "output_tokens": 20}},
        },
    ]
    _write_jsonl(tmp_path / "overest.jsonl", rows_over)

    report, _ = occ.analyze_context_components(tmp_path)
    # First-request residual captures the ~100K truncated starting history
    assert report["first_request_vs_growth"]["first_request_in_session"]["positive_residual"] > 95_000
    assert report["components"]["inherited_history"]["raw_carried_tokens"] > 190_000  # carried on t1 and t2
    # Signed overestimation before clipping MUST be exposed (not silently floored to 0!)
    assert report["reconciliation"]["overestimation_before_clipping"] > 1000
    assert report["reconciliation"]["overestimated_requests"] >= 1
    # Reconciled buckets still sum strictly to measured cache_read
    rec_sum = sum(report["components"][k]["reconciled_tokens"] for k in occ.COMPONENT_BUCKETS)
    assert rec_sum == report["reconciliation"]["measured_cache_read_tokens"]


def test_reasoning_hypothesis_falsifier_supported_vs_killed(tmp_path):
    # Case 1: Residual growth dominated by observable_thinking -> supported (>50%)
    dir_sup = tmp_path / "sup"
    think_block = "DEEP_REASONING_TOKEN " * 500
    think_est = replay.estimate(think_block)
    _write_jsonl(dir_sup / "s1.jsonl", [
        {"type": "user", "message": {"role": "user", "content": "Start."}},
        {
            "type": "assistant", "requestId": "r1",
            "message": {
                "id": "r1", "model": "claude-sonnet-4-6",
                "content": [{"type": "thinking", "thinking": think_block}, {"type": "text", "text": "Step 1."}],
                "usage": {"input_tokens": 50, "cache_read_input_tokens": 1000, "output_tokens": 50},
            },
        },
        {"type": "user", "message": {"role": "user", "content": "Next."}},
        {
            "type": "assistant", "requestId": "r2",
            "message": {
                "id": "r2", "model": "claude-sonnet-4-6",
                "content": [{"type": "text", "text": "Step 2."}],
                "usage": {"input_tokens": 50, "cache_read_input_tokens": 1000 + think_est + 50, "output_tokens": 50},
            },
        },
    ])
    rep_sup, _ = occ.analyze_context_components(dir_sup)
    gr_sup = rep_sup["first_request_vs_growth"]["within_epoch_growth"]
    assert gr_sup["thinking_share_of_residual_growth_pct"] > 50.0
    assert gr_sup["reasoning_hypothesis_status"] == "supported"

    # Case 2: Large residual growth with ZERO thinking -> killed (<=50%)
    dir_kill = tmp_path / "kill"
    _write_jsonl(dir_kill / "s2.jsonl", [
        {"type": "user", "message": {"role": "user", "content": "Start."}},
        {
            "type": "assistant", "requestId": "r1",
            "message": {
                "id": "r1", "model": "claude-sonnet-4-6",
                "content": [{"type": "text", "text": "Step 1."}],
                "usage": {"input_tokens": 50, "cache_read_input_tokens": 1000, "output_tokens": 50},
            },
        },
        {"type": "user", "message": {"role": "user", "content": "Next."}},
        {
            "type": "assistant", "requestId": "r2",
            "message": {
                "id": "r2", "model": "claude-sonnet-4-6",
                "content": [{"type": "text", "text": "Step 2."}],
                "usage": {"input_tokens": 50, "cache_read_input_tokens": 25_000, "output_tokens": 50},
            },
        },
    ])
    rep_kill, _ = occ.analyze_context_components(dir_kill)
    gr_kill = rep_kill["first_request_vs_growth"]["within_epoch_growth"]
    assert gr_kill["thinking_share_of_residual_growth_pct"] == 0.0
    assert gr_kill["reasoning_hypothesis_status"] == "killed"


def test_billing_preserved_byte_for_byte_and_isolated_cli_privacy(tmp_path):
    canary = "z4m8p2v9"
    p = tmp_path / f"{canary}.jsonl"
    _write_jsonl(p, [
        {"type": "user", "message": {"role": "user", "content": f"Prompt mentioning {canary}"}},
        {
            "type": "assistant", "requestId": "b1",
            "message": {
                "id": "b1", "model": "claude-sonnet-4-6",
                "content": [{"type": "thinking", "thinking": "Think " * 100}, {"type": "text", "text": "Ok."}],
                "usage": {
                    "input_tokens": 300,
                    "cache_read_input_tokens": 50_000,
                    "cache_creation_input_tokens": 4_000,
                    "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 4_000},
                    "output_tokens": 120,
                },
            },
        },
    ])

    # Baseline billing without observer
    s_plain = sess_mod.parse_session(p)
    bill_plain = json.dumps(billing.aggregate_billing([s_plain.requests]), sort_keys=True)
    ow_plain = json.dumps(ow.analyze_folder(tmp_path)[0], sort_keys=True)

    # Run with ComponentObserver attached
    obs = occ.ComponentObserver()
    s_obs = sess_mod.parse_session(p, observer=obs)
    bill_obs = json.dumps(billing.aggregate_billing([s_obs.requests]), sort_keys=True)
    ow_after = json.dumps(ow.analyze_folder(tmp_path)[0], sort_keys=True)

    # Billing MUST be byte-for-byte identical!
    assert bill_plain == bill_obs
    assert ow_plain == ow_after

    # Isolated CLI (-I -S -B) passes privacy self-check and never leaks short canary
    proc = subprocess.run(
        [
            sys.executable, "-I", "-S", "-B",
            str(REPO / "scripts" / "oracle_context_components.py"),
            str(tmp_path), "--aggregates-only", "--json",
        ],
        capture_output=True, text=True, check=True,
    )
    assert canary not in proc.stdout
    parsed = json.loads(proc.stdout)
    assert parsed["privacy_self_check"] == "passed"
    assert parsed["aggregates_only"] is True
