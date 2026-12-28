"""Guard tests: every oracle meter must use the ONE shared host-billed sizer.

Verifies on synthetic JSONL transcripts containing large base64 PNG/PDF tool
results, attachments, orphan tool_results, user messages, and base64-in-text
that NO meter sizes images/PDFs/base64 by string length, while API-usage bill
totals remain untouched.
"""
from __future__ import annotations

import base64
import json
from pathlib import Path
import struct
import sys

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "scripts"
SKILL_SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
for p in (SCRIPTS, SKILL_SCRIPTS):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import bench_replay as replay  # noqa: E402
import milestone_oracle as mo  # noqa: E402
import oracle_attachments_other as oao  # noqa: E402
import oracle_cache_prefix as ocp  # noqa: E402
import oracle_cache_ttl as octtl  # noqa: E402
import oracle_context_components as occ  # noqa: E402
import oracle_postcompact_rereads as oprr  # noqa: E402
import oracle_postcompact_restore as opr  # noqa: E402
import oracle_prefix_carry as opc  # noqa: E402
import oracle_result_carry as orc  # noqa: E402
import oracle_savings_hunt as osh  # noqa: E402
import oracle_system_prompt as osp  # noqa: E402
import oracle_workload as ow  # noqa: E402
import oracle_workload_session as ows  # noqa: E402
import token_estimate as te  # noqa: E402


def _make_fake_png_b64(width: int = 800, height: int = 600, raw_bytes: int = 300_000) -> str:
    """Synthetic PNG header (IHDR with exact dims) + deterministic padding -> ~400K base64 chars."""
    ihdr_data = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    ihdr_chunk = struct.pack(">I", len(ihdr_data)) + b"IHDR" + ihdr_data + b"\x00\x00\x00\x00"
    sig = b"\x89PNG\r\n\x1a\n"
    pad_len = max(0, raw_bytes - len(sig) - len(ihdr_chunk))
    return base64.b64encode(sig + ihdr_chunk + (b"\x5a" * pad_len)).decode("ascii")


def _make_fake_pdf_b64(pages: int = 2, raw_bytes: int = 240_000) -> str:
    """Synthetic PDF with exact /Type /Page markers + deterministic padding -> ~320K base64 chars."""
    body = b"%PDF-1.7\n" + (b"1 0 obj << /Type /Page >> endobj\n" * pages)
    pad = b"%" + (b"A" * max(0, raw_bytes - len(body) - 10)) + b"\n%%EOF\n"
    return base64.b64encode(body + pad).decode("ascii")


def _write_synthetic_media_corpus(corpus_dir: Path) -> tuple[Path, dict[str, int]]:
    """Create a synthetic Claude session with ~400K-char PNG & ~320K-char PDF payloads everywhere."""
    corpus_dir.mkdir(parents=True, exist_ok=True)
    png_b64 = _make_fake_png_b64(800, 600, 300_000)   # 800*600/750 = 640 real tokens, ~121,212 bogus b64 tokens
    pdf_b64 = _make_fake_pdf_b64(2, 240_000)           # 2*1500 = 3,000 real tokens, ~96,970 bogus b64 tokens
    data_uri = f"data:image/png;base64,{png_b64}"
    nb_json = json.dumps({
        "cells": [{"cell_type": "code", "outputs": [{"data": {"image/png": png_b64}}]}],
        "note": "synthetic notebook with embedded plot",
    })
    assert len(png_b64) >= 390_000
    assert len(pdf_b64) >= 310_000

    rows = [
        # 0. Init with system prompt containing an inline data URI
        {
            "type": "system",
            "subtype": "init",
            "timestamp": "2026-12-20T10:00:00Z",
            "cwd": "/synthetic/project",
            "system": f"You are a coding assistant.\nLogo: {data_uri}\nFollow instructions carefully.",
            "tools": [{"name": "Read", "description": "Read files"}],
        },
        # 1. Attachment with embedded base64 image
        {
            "type": "attachment",
            "timestamp": "2026-12-20T10:00:01Z",
            "attachment": {
                "type": "file",
                "file_path": "/synthetic/project/preview.png",
                "content": [
                    {"type": "text", "text": "Attached screenshot preview"},
                    {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": png_b64}},
                ],
            },
        },
        # 2. User message with image block + data URI in text
        {
            "type": "user",
            "timestamp": "2026-12-20T10:00:02Z",
            "message": {
                "role": "user",
                "content": [
                    {"type": "text", "text": f"Inspect this diagram {data_uri} and the PDF."},
                    {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": png_b64}},
                ],
            },
        },
        # 3. Assistant turn 1: Read PNG, Read PDF, Read notebook (base64 in text), Bash tool
        {
            "type": "assistant",
            "requestId": "req_001",
            "timestamp": "2026-12-20T10:00:03Z",
            "message": {
                "id": "msg_001",
                "model": "claude-sonnet-4-6",
                "usage": {
                    "input_tokens": 100,
                    "cache_read_input_tokens": 0,
                    "cache_creation_input_tokens": 5000,
                    "cache_creation": {"ephemeral_1h_input_tokens": 5000, "ephemeral_5m_input_tokens": 0},
                    "output_tokens": 200,
                },
                "content": [
                    {"type": "text", "text": "Reading the screenshot, spec PDF, and notebook."},
                    {"type": "tool_use", "id": "tu_png_1", "name": "Read", "input": {"file_path": "/synthetic/project/screen.png"}},
                    {"type": "tool_use", "id": "tu_pdf_1", "name": "Read", "input": {"file_path": "/synthetic/project/spec.pdf", "pages": "1-2"}},
                    {"type": "tool_use", "id": "tu_nb_1", "name": "Read", "input": {"file_path": "/synthetic/project/analysis.ipynb"}},
                ],
            },
        },
        # 4. Tool results: image block, document block, base64-in-text, plus an ORPHAN tool_result with image!
        {
            "type": "user",
            "timestamp": "2026-12-20T10:00:04Z",
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "tu_png_1",
                        "content": [
                            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": png_b64}},
                        ],
                    },
                    {
                        "type": "tool_result",
                        "tool_use_id": "tu_pdf_1",
                        "content": {
                            "type": "tool_result",
                            "content": [
                                {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": pdf_b64}},
                            ],
                        },
                    },
                    {
                        "type": "tool_result",
                        "tool_use_id": "tu_nb_1",
                        "content": nb_json,
                    },
                    {
                        "type": "tool_result",
                        "tool_use_id": "tu_orphan_img",
                        "content": [
                            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": png_b64}},
                        ],
                    },
                ],
            },
        },
        # 5. Assistant turn 2: real API usage stays small (~11,000 total context)
        {
            "type": "assistant",
            "requestId": "req_002",
            "timestamp": "2026-12-20T10:00:10Z",
            "message": {
                "id": "msg_002",
                "model": "claude-sonnet-4-6",
                "usage": {
                    "input_tokens": 50,
                    "cache_read_input_tokens": 5200,
                    "cache_creation_input_tokens": 5000,
                    "cache_creation": {"ephemeral_1h_input_tokens": 5000, "ephemeral_5m_input_tokens": 0},
                    "output_tokens": 150,
                },
                "content": [
                    {"type": "text", "text": "Reviewed all media files cleanly."},
                ],
            },
        },
        # 6. Compaction boundary
        {
            "type": "system",
            "subtype": "compact_boundary",
            "uuid": "cb_001",
            "timestamp": "2026-12-20T10:01:00Z",
            "compactMetadata": {"preTokens": 10250, "postTokens": 2500},
        },
        {
            "type": "user",
            "isCompactSummary": True,
            "timestamp": "2026-12-20T10:01:01Z",
            "message": {
                "role": "user",
                "content": f"This session is being continued from a previous conversation. Summary with ref {data_uri}",
            },
        },
        # 7. Assistant turn 3: post-compact re-read of PNG + PDF
        {
            "type": "assistant",
            "requestId": "req_003",
            "timestamp": "2026-12-20T10:01:05Z",
            "message": {
                "id": "msg_003",
                "model": "claude-sonnet-4-6",
                "usage": {
                    "input_tokens": 40,
                    "cache_read_input_tokens": 2500,
                    "cache_creation_input_tokens": 1500,
                    "cache_creation": {"ephemeral_1h_input_tokens": 1500, "ephemeral_5m_input_tokens": 0},
                    "output_tokens": 120,
                },
                "content": [
                    {"type": "tool_use", "id": "tu_png_2", "name": "Read", "input": {"file_path": "/synthetic/project/screen.png"}},
                    {"type": "tool_use", "id": "tu_pdf_2", "name": "Read", "input": {"file_path": "/synthetic/project/spec.pdf", "pages": "1-2"}},
                ],
            },
        },
        {
            "type": "user",
            "timestamp": "2026-12-20T10:01:06Z",
            "message": {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "tu_png_2",
                        "content": [
                            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": png_b64}},
                        ],
                    },
                    {
                        "type": "tool_result",
                        "tool_use_id": "tu_pdf_2",
                        "content": [
                            {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": pdf_b64}},
                        ],
                    },
                ],
            },
        },
        # 8. Assistant turn 4
        {
            "type": "assistant",
            "requestId": "req_004",
            "timestamp": "2026-12-20T10:01:12Z",
            "message": {
                "id": "msg_004",
                "model": "claude-sonnet-4-6",
                "usage": {
                    "input_tokens": 30,
                    "cache_read_input_tokens": 4000,
                    "cache_creation_input_tokens": 4000,
                    "cache_creation": {"ephemeral_1h_input_tokens": 4000, "ephemeral_5m_input_tokens": 0},
                    "output_tokens": 100,
                },
                "content": [
                    {"type": "text", "text": "Done checking post-compact media."},
                ],
            },
        },
    ]

    sess_path = corpus_dir / "synthetic_media_session.jsonl"
    sess_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    # Exact API-usage reference bill:
    # fresh=220*1.0 + cr=11700*0.1 + cw1h=15500*2.0 + out=570*5.0
    # = 220 + 1170 + 31000 + 2850 = 35240.0
    expected = {
        "bogus_single_png_tokens": len(png_b64) // 4,
        "expected_ref_units": 35240,
    }
    return sess_path, expected


def test_shared_sizer_exists_and_handles_all_media_shapes() -> None:
    """token_estimate exposes ONE shared host-billed sizer used by meters and hooks."""
    assert hasattr(te, "size_content"), "shared sizer token_estimate.size_content missing"
    assert hasattr(te, "estimate_host_billed_tokens"), "token_estimate.estimate_host_billed_tokens missing"
    assert hasattr(replay, "size_content"), "bench_replay must re-export shared size_content"

    png_b64 = _make_fake_png_b64(800, 600, 300_000)
    pdf_b64 = _make_fake_pdf_b64(3, 240_000)

    # 1. Image block -> exact pixel formula ceil(800*600/750) = 640
    s_img = te.size_content({"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": png_b64}})
    assert s_img.total_tokens == 640
    assert s_img.media_tokens == 640
    assert s_img.text_tokens == 0
    assert s_img.prevented_base64_tokens > 100_000

    # 2. PDF document block -> 3 pages * 1500 = 4500
    s_pdf = te.size_content({"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": pdf_b64}})
    assert s_pdf.total_tokens == 4500
    assert s_pdf.pdf_blocks == 1
    assert s_pdf.prevented_base64_tokens > 80_000

    # 3. Wrapped tool_result with list-of-blocks
    wrapped = {
        "type": "tool_result",
        "content": [
            {"type": "text", "text": "Chart summary text"},
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": png_b64}},
        ],
    }
    s_wrap = te.size_content(wrapped)
    assert s_wrap.image_blocks == 1
    assert 640 < s_wrap.total_tokens < 700
    assert "Chart summary text" in s_wrap.clean_text
    assert png_b64[:40] not in s_wrap.clean_text

    # 4. Data URI in text + JSON media base64
    s_uri = te.size_content(f"Before data:image/png;base64,{png_b64} After")
    assert s_uri.image_blocks == 1
    assert s_uri.total_tokens < 700
    assert png_b64[:40] not in s_uri.clean_text

    # 5. Standalone raw base64 string
    s_raw = te.size_content(png_b64)
    assert s_raw.image_blocks == 1
    assert s_raw.total_tokens == 640
    assert s_raw.clean_text == ""


def test_every_oracle_meter_never_sizes_media_by_base64_length(tmp_path: Path) -> None:
    """End-to-end guard across every audited oracle meter on one synthetic media corpus."""
    corpus = tmp_path / "corpus"
    sess_path, exp = _write_synthetic_media_corpus(corpus)
    # Any meter sizing even ONE 300KB PNG by base64 string length jumps > 90,000 tokens.
    MAX_REASONABLE_TOKENS = 25_000

    # 1. oracle_workload_session + oracle_workload
    sess = ows.parse_session(sess_path)
    for c in sess.calls:
        assert c.tokens < 10_000, f"oracle_workload_session inflated call {c.tool_name} to {c.tokens} tok"
    for req in sess.requests:
        for bname, btok in req.observed_ctx.items():
            assert btok < MAX_REASONABLE_TOKENS, f"oracle_workload_session obs_ctx[{bname}]={btok} inflated"
    wl_report, _ = ow.analyze_folder(corpus)
    assert wl_report["totals"]["total_tool_result_tokens"] < MAX_REASONABLE_TOKENS

    # 2. oracle_result_carry
    rc_report, _ = orc.analyze_result_carry(corpus)
    assert rc_report["corpus"]["total_arrival_tokens"] < MAX_REASONABLE_TOKENS
    assert rc_report["corpus"]["reference_bill_units"] == pytest.approx(exp["expected_ref_units"], abs=1.0)

    # 3. oracle_context_components
    cc_report, _ = occ.analyze_context_components(corpus)
    assert cc_report["reconciliation"]["direct_estimated_tokens"] < MAX_REASONABLE_TOKENS

    # 4. oracle_savings_hunt (+ _parts, _sub)
    sh_report, _ = osh.analyze_savings_hunt(corpus)
    assert sh_report["corpus"]["main_reference_bill_units"] == pytest.approx(exp["expected_ref_units"], abs=1.0)
    hunt_obs = osh._parts.HuntSessionObserver(sess_path)
    ows.parse_session(sess_path, observer=hunt_obs)
    for bname, btok in hunt_obs.carried.items():
        assert btok < MAX_REASONABLE_TOKENS, f"oracle_savings_hunt carried[{bname}]={btok} inflated"

    # 5. oracle_attachments_other (+ _parts)
    ao_report, _ = oao.analyze_attachments_and_other(corpus)
    assert ao_report["section_1_attachments_breakdown"]["totals"]["arrival_tokens"] < MAX_REASONABLE_TOKENS
    ao_obs = oao._parts.AttachmentDeepObserver(sess_path)
    ows.parse_session(sess_path, observer=ao_obs)
    assert ao_obs._orphan_server_carried < MAX_REASONABLE_TOKENS, (
        f"oracle_attachments_other orphan_server_carried={ao_obs._orphan_server_carried} inflated by base64"
    )

    # 6. oracle_postcompact_restore + oracle_postcompact_rereads
    pcr_report, _ = opr.analyze_postcompact_restore(corpus)
    s4 = pcr_report["section_4_reread_skepticism"]
    assert s4["overview"]["total_arrival_tokens"] < 10_000
    assert s4["overview"]["base64_inflation_prevented_tokens"] > 150_000
    assert pcr_report["corpus"]["main_reference_bill_units"] == pytest.approx(exp["expected_ref_units"], abs=1.0)

    # 7. oracle_prefix_carry + oracle_system_prompt
    pc_report, _ = opc.analyze_prefix_carry(corpus)
    assert pc_report["prefix_summary"]["mean_prefix_tokens_per_request"] < MAX_REASONABLE_TOKENS
    sp_tracker = osp.SystemPromptTracker()
    png_b64 = _make_fake_png_b64(800, 600, 300_000)
    sp_payload = f"System header.\n![img](data:image/png;base64,{png_b64})\nFooter rules."
    sp_sized = te.size_content(sp_payload)
    sp_tracker.observe(sp_payload, sp_sized.total_tokens)
    sp_parts, _, _, _ = sp_tracker.snapshot()
    assert sum(sp_parts.values()) < 2_000

    # 8. oracle_cache_prefix + oracle_cache_ttl
    ttl_report, _ = octtl.analyze_cache_ttl_folder(corpus)
    assert ttl_report["selection"]["reference_units_total"] == pytest.approx(exp["expected_ref_units"], abs=1.0)
    p1 = ocp.FirstRequestPrefixProfile(
        session_idx=0, model_hash="m1", is_subagent=False, cwd_hash="c1", git_branch_hash="b1",
        cli_version_hash="v1", first_ts=1000.0, last_ts=1100.0, first_cache_read=0,
        first_cache_write_1h=5000, first_cache_write_5m=0,
        slots={"system": f"sys data:image/png;base64,{png_b64}"},
        to_owned_text=f"hint data:image/png;base64,{png_b64}",
    )
    p2 = ocp.FirstRequestPrefixProfile(
        session_idx=1, model_hash="m1", is_subagent=False, cwd_hash="c1", git_branch_hash="b1",
        cli_version_hash="v1", first_ts=1200.0, last_ts=1300.0, first_cache_read=0,
        first_cache_write_1h=5000, first_cache_write_5m=0,
        slots={"system": f"sys data:image/png;base64,{png_b64}", "session_start_hook_to": "extra"},
        to_owned_text=f"hint2 data:image/png;base64,{png_b64}",
    )
    _, lcp_tok, _, _, _, downstream_tok, _, _ = ocp._compare_pair(p2, p1)
    assert lcp_tok < 2_000, f"oracle_cache_prefix lcp_tok={lcp_tok} inflated by base64"
    assert downstream_tok < 2_000

    # 9. milestone_oracle (bill totals + session parsing unchanged/uninflated)
    ms_report, _ = mo.analyze_milestone_folder(corpus)
    assert ms_report["selection"]["sessions"] == 1
    assert ms_report["selection"]["reference_units_total"] == pytest.approx(exp["expected_ref_units"], abs=1.0)

    # 10. bench_replay host-billed token estimator
    assert replay.estimate_billed(
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": png_b64}}
    ) == 640


def test_no_oracle_meter_has_unguarded_estimate_of_render() -> None:
    """Static guard: no oracle meter may compute _replay.estimate(_replay.render(...)) on content."""
    # Allowed exception: oracle_attachments_other_parts explicitly computes raw_uncorrected_tok
    # strictly as a diagnostic denominator to report base64_inflation_prevented_tokens.
    allowed = {("oracle_attachments_other_parts.py", "raw_uncorrected_tok")}
    for path in sorted(SCRIPTS.glob("oracle_*.py")) + [SCRIPTS / "milestone_oracle.py"]:
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if "_replay.estimate(_replay.render(" in line:
                if any(path.name == fn and tok in line for fn, tok in allowed):
                    continue
                pytest.fail(f"{path.name}:{lineno} uses unguarded _replay.estimate(_replay.render(...)): {line.strip()}")
