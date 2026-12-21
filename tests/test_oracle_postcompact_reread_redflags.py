"""Synthetic regression tests proving & fixing the 4 re-read meter red flags.

Red flags verified (all synthetic fixtures, zero real transcripts):
  1. Image / PDF / notebook / base64 / list-of-block / tool_result wrapper / Bash cat
     results must be sized as the host bills them (pixel formula or conservative
     vision/document constant, never base64 character length), with aggregate
     breakdowns by file type class (code, markdown, json, image, pdf, notebook,
     log, other) and result kind.
  2. `unused_0pct` means no later edit or citation was observed; reading to
     understand leaves no trace. Never price unused-looking re-reads as 100%
     avoidable; only replace with a pre-compact working range or code outline,
     and always price the insist/widen path. Report the share of re-reads of
     files fully read within the last N turns before compaction.
  3. `combined_zero_loss_lever` must NEVER exceed the union of its individual
     options (if every individual option has elig=0, combined must have elig=0).
  4. Concentration must report the re-read and combined-lever figures with the
     top-1 re-reading session removed (`ex_top1_session`).
"""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import struct
import sys
import time

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
for p in (REPO, SCRIPTS):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from scripts import oracle_postcompact_restore as opr  # noqa: E402
from scripts import oracle_workload_format as fmt  # noqa: E402
import postcompact_reread as prr  # noqa: E402


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row) + "\n")


def _make_fake_png_b64(width: int = 800, height: int = 600, raw_pad_bytes: int = 420_000) -> str:
    """Valid PNG IHDR header with deterministic padding -> ~560K base64 chars (~170K fake text tokens)."""
    sig = b"\x89PNG\r\n\x1a\n"
    ihdr_data = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    ihdr = struct.pack(">I", len(ihdr_data)) + b"IHDR" + ihdr_data + b"\x00\x00\x00\x00"
    payload = sig + ihdr + (b"\x5a" * raw_pad_bytes)
    return base64.b64encode(payload).decode("ascii")


def _make_fake_pdf_b64(pages: int = 2, raw_pad_bytes: int = 320_000) -> str:
    """Minimal synthetic PDF header with N /Type /Page markers + binary stream padding."""
    page_objs = b"".join(f"{i} 0 obj << /Type /Page >> endobj\n".encode("ascii") for i in range(1, pages + 1))
    raw = b"%PDF-1.4\n1 0 obj << /Type /Pages /Count " + str(pages).encode("ascii") + b" >> endobj\n" + page_objs + (b"\x42" * raw_pad_bytes)
    return base64.b64encode(raw).decode("ascii")


def _make_py_lines(n_lines: int = 320, prefix: str = "calc_mod") -> str:
    out = []
    for i in range(1, n_lines + 1):
        if i % 40 == 1:
            out.append(f"{i:4d}\u2192def {prefix}_{i}(val):")
        else:
            out.append(f"{i:4d}\u2192    acc_{i} = val + {i}  # synthetic python body line {i}")
    return "\n".join(out)


def _make_md_lines(n_lines: int = 360) -> str:
    return "\n".join(
        f"{i:4d}\u2192# Section {i}: Synthetic architecture documentation explaining workflow invariants and design choices {i}"
        for i in range(1, n_lines + 1)
    )


def _make_log_lines(n_lines: int = 120) -> str:
    return "\n".join(
        f"{i:4d}\u21922026-12-20T10:00:{i%60:02d}Z INFO synthetic_worker={i%4} seq={i} detail=event_payload_{i:04d}"
        for i in range(1, n_lines + 1)
    )


def test_redflag1_media_pdf_notebook_base64_wrappers_and_bash_cat_sizing(tmp_path: Path) -> None:
    """Red flag 1: image/PDF/notebook/base64/wrapper/Bash cat must be host-billed, never base64 length."""
    proj = "/synthetic/workspace/media_app"
    png_b64 = _make_fake_png_b64(width=800, height=600, raw_pad_bytes=420_000)  # 800*600/750 = 640 tok!
    pdf_b64 = _make_fake_pdf_b64(pages=2, raw_pad_bytes=320_000)  # 2 * 1500 = 3000 tok!
    nb_png_b64 = _make_fake_png_b64(width=400, height=300, raw_pad_bytes=180_000)  # 400*300/750 = 160 tok!
    inline_png_b64 = _make_fake_png_b64(width=600, height=600, raw_pad_bytes=180_000)  # 600*600/750 = 480 tok!

    img_result = [{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": png_b64}}]
    pdf_result = [{"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": pdf_b64}}]
    nb_result = [
        {"type": "text", "text": "Cell 1: print('synthetic notebook chart output')\n" * 6},
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": nb_png_b64}},
    ]
    md_wrapper_result = {
        "type": "tool_result",
        "content": [{"type": "text", "text": _make_md_lines(40)}],
    }
    json_base64_result = json.dumps({
        "title": "synthetic_report",
        "thumbnail": f"data:image/png;base64,{inline_png_b64}",
    })
    log_text = "\n".join(f"2026-12-20T10:00:{i%60:02d}Z INFO line {i} payload=abc123" for i in range(1, 50))

    rows = [
        {"type": "user", "sessionId": "rf1", "cwd": proj, "uuid": "u0", "timestamp": "2026-12-20T10:00:00Z",
         "message": {"role": "user", "content": "Inspect screenshot, pdf, notebook, docs, json, and log."}},
        {"type": "assistant", "sessionId": "rf1", "cwd": proj, "uuid": "a0", "timestamp": "2026-12-20T10:00:05Z",
         "message": {"id": "m0", "model": "claude-sonnet-4-6", "role": "assistant",
                     "usage": {"input_tokens": 500, "cache_creation_input_tokens": 20000, "cache_read_input_tokens": 0, "output_tokens": 120},
                     "content": [
                         {"type": "tool_use", "id": "r_img0", "name": "Read", "input": {"file_path": f"{proj}/shot.png"}},
                         {"type": "tool_use", "id": "r_pdf0", "name": "Read", "input": {"file_path": f"{proj}/spec.pdf"}},
                         {"type": "tool_use", "id": "r_nb0", "name": "Read", "input": {"file_path": f"{proj}/eda.ipynb"}},
                         {"type": "tool_use", "id": "r_md0", "name": "Read", "input": {"file_path": f"{proj}/notes.md"}},
                         {"type": "tool_use", "id": "r_js0", "name": "Read", "input": {"file_path": f"{proj}/export.json"}},
                         {"type": "tool_use", "id": "r_log0", "name": "Bash", "input": {"command": f"cat {proj}/run.log"}},
                     ]}},
        {"type": "user", "sessionId": "rf1", "cwd": proj, "uuid": "u0r", "timestamp": "2026-12-20T10:00:06Z",
         "message": {"role": "user", "content": [
             {"type": "tool_result", "tool_use_id": "r_img0", "content": img_result},
             {"type": "tool_result", "tool_use_id": "r_pdf0", "content": pdf_result},
             {"type": "tool_result", "tool_use_id": "r_nb0", "content": nb_result},
             {"type": "tool_result", "tool_use_id": "r_md0", "content": md_wrapper_result},
             {"type": "tool_result", "tool_use_id": "r_js0", "content": json_base64_result},
             {"type": "tool_result", "tool_use_id": "r_log0", "content": log_text},
         ]}},
        {"type": "system", "subtype": "compact_boundary", "sessionId": "rf1", "cwd": proj, "uuid": "cb1",
         "timestamp": "2026-12-20T10:05:00Z", "content": "Compacted"},
        {"type": "user", "isCompactSummary": True, "sessionId": "rf1", "cwd": proj, "uuid": "sum1",
         "timestamp": "2026-12-20T10:05:01Z", "message": {"role": "user", "content": "Summary."}},
        {"type": "assistant", "sessionId": "rf1", "cwd": proj, "uuid": "a1", "timestamp": "2026-12-20T10:05:10Z",
         "message": {"id": "m1", "model": "claude-sonnet-4-6", "role": "assistant",
                     "usage": {"input_tokens": 300, "cache_creation_input_tokens": 30000, "cache_read_input_tokens": 0, "output_tokens": 120},
                     "content": [
                         {"type": "tool_use", "id": "r_img1", "name": "Read", "input": {"file_path": f"{proj}/shot.png"}},
                         {"type": "tool_use", "id": "r_pdf1", "name": "Read", "input": {"file_path": f"{proj}/spec.pdf"}},
                         {"type": "tool_use", "id": "r_nb1", "name": "Read", "input": {"file_path": f"{proj}/eda.ipynb"}},
                         {"type": "tool_use", "id": "r_md1", "name": "Read", "input": {"file_path": f"{proj}/notes.md"}},
                         {"type": "tool_use", "id": "r_js1", "name": "Read", "input": {"file_path": f"{proj}/export.json"}},
                         {"type": "tool_use", "id": "r_log1", "name": "Bash", "input": {"command": f"cat {proj}/run.log"}},
                     ]}},
        {"type": "user", "sessionId": "rf1", "cwd": proj, "uuid": "u1r", "timestamp": "2026-12-20T10:05:11Z",
         "message": {"role": "user", "content": [
             {"type": "tool_result", "tool_use_id": "r_img1", "content": img_result},
             {"type": "tool_result", "tool_use_id": "r_pdf1", "content": pdf_result},
             {"type": "tool_result", "tool_use_id": "r_nb1", "content": nb_result},
             {"type": "tool_result", "tool_use_id": "r_md1", "content": md_wrapper_result},
             {"type": "tool_result", "tool_use_id": "r_js1", "content": json_base64_result},
             {"type": "tool_result", "tool_use_id": "r_log1", "content": log_text},
         ]}},
        {"type": "assistant", "sessionId": "rf1", "cwd": proj, "uuid": "a2", "timestamp": "2026-12-20T10:05:25Z",
         "message": {"id": "m2", "model": "claude-sonnet-4-6", "role": "assistant",
                     "usage": {"input_tokens": 100, "cache_creation_input_tokens": 500, "cache_read_input_tokens": 35000, "output_tokens": 80},
                     "content": [{"type": "text", "text": "Reviewed all artifacts."}]}},
    ]
    _write_jsonl(tmp_path / "rf1_media.jsonl", rows)

    report, paths = opr.analyze_postcompact_restore(tmp_path)
    s1 = report["section_1_restore_anatomy"]["by_component"]
    s4 = report["section_4_reread_skepticism"]

    # No base64 inflation! Max per-read size must be host-billed (<= 4000 tok), NOT 170K!
    assert s4["size_distribution_tokens"]["max"] <= 4000, f"Base64 inflated max={s4['size_distribution_tokens']['max']}"
    assert s4["overview"]["total_arrival_tokens"] < 8000, f"Base64 inflated total={s4['overview']['total_arrival_tokens']}"
    assert s1["to_postcompact_file_rereads"]["arrival_tokens"] < 8000
    assert s4["overview"]["base64_inflation_prevented_tokens"] > 100_000

    # Aggregate breakdown by all 8 required file type classes
    by_ft = s4["by_file_type"]
    for cls in ("code", "markdown", "json", "image", "pdf", "notebook", "log", "other"):
        assert cls in by_ft
    assert by_ft["image"]["events"] == 1
    assert by_ft["image"]["arrival_tokens"] == 640  # ceil(800 * 600 / 750)
    assert by_ft["pdf"]["events"] == 1
    assert by_ft["pdf"]["arrival_tokens"] == 3000  # 2 pages * 1500
    assert by_ft["notebook"]["events"] == 1
    assert by_ft["notebook"]["arrival_tokens"] < 500  # text + 160 tok image
    assert by_ft["markdown"]["events"] == 1
    assert by_ft["json"]["events"] == 1
    assert by_ft["json"]["arrival_tokens"] < 800  # json text + 480 tok inline data URI
    assert by_ft["log"]["events"] == 1  # captured from Bash cat!

    # Aggregate breakdown by result kind
    by_rk = s4["by_result_kind"]
    assert by_rk["image_block"]["events"] == 1
    assert by_rk["pdf_document_block"]["events"] == 1
    assert by_rk["mixed_text_and_media"]["events"] == 1
    assert by_rk["tool_result_wrapper"]["events"] == 1
    assert by_rk["base64_in_text"]["events"] == 1
    assert by_rk["bash_cat_read"]["events"] == 1

    # Image & PDF byte-identity still preserved despite stripping base64 from text sizing!
    assert s4["by_content_identity"]["byte_identical_whole"]["events"] == 6

    # Privacy check passes with new closed-set strings
    rendered = opr.format_report(report)
    fmt.privacy_self_check(rendered, report, paths, allowed_strings=opr.ALLOWED_REPORT_STRINGS, check_short=True)


def test_redflag2_unused_never_priced_fully_avoidable_and_recency_share(tmp_path: Path) -> None:
    """Red flag 2: unused_0pct never 100% avoidable, insist/widen always priced, pre-compact recency reported."""
    proj = "/synthetic/workspace/unused_app"
    big_md = _make_md_lines(360)          # non-code, NO working range, unused_0pct -> 0 savings!
    recent_py = _make_py_lines(320, "recent_fn")  # code, WITH working range, read 1 turn before compact, unused_0pct
    stale_py = _make_py_lines(320, "stale_fn")    # code, NO working range, read 15 turns before compact, unused_0pct

    rows = [
        {"type": "user", "sessionId": "rf2", "cwd": proj, "uuid": "u0", "timestamp": "2026-12-20T10:00:00Z",
         "message": {"role": "user", "content": "Read stale_py early."}},
        {"type": "assistant", "sessionId": "rf2", "cwd": proj, "uuid": "a0", "timestamp": "2026-12-20T10:00:05Z",
         "message": {"id": "m0", "model": "claude-sonnet-4-6", "role": "assistant",
                     "usage": {"input_tokens": 400, "cache_creation_input_tokens": 20000, "cache_read_input_tokens": 0, "output_tokens": 80},
                     "content": [{"type": "tool_use", "id": "r_stale0", "name": "Read", "input": {"file_path": f"{proj}/stale.py"}}]}},
        {"type": "user", "sessionId": "rf2", "cwd": proj, "uuid": "u0r", "timestamp": "2026-12-20T10:00:06Z",
         "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "r_stale0", "content": stale_py}]}},
    ]
    # 14 intermediate pre-compact turns so stale.py is >10 turns before compaction!
    for t in range(1, 15):
        rows.append({
            "type": "assistant", "sessionId": "rf2", "cwd": proj, "uuid": f"amid{t}",
            "timestamp": f"2026-12-20T10:{t:02d}:00Z",
            "message": {"id": f"mmid{t}", "model": "claude-sonnet-4-6", "role": "assistant",
                        "usage": {"input_tokens": 50, "cache_creation_input_tokens": 100, "cache_read_input_tokens": 22000, "output_tokens": 40},
                        "content": [{"type": "text", "text": f"Intermediate pre-compact step {t}."}]}
        })
    # Immediately before compaction (within last 10 turns): full read of recent.py + ranged read + full read of guide.md
    rows.extend([
        {"type": "assistant", "sessionId": "rf2", "cwd": proj, "uuid": "a_pre1", "timestamp": "2026-12-20T10:15:00Z",
         "message": {"id": "m_pre1", "model": "claude-sonnet-4-6", "role": "assistant",
                     "usage": {"input_tokens": 80, "cache_creation_input_tokens": 500, "cache_read_input_tokens": 24000, "output_tokens": 60},
                     "content": [
                         {"type": "tool_use", "id": "r_rec0", "name": "Read", "input": {"file_path": f"{proj}/recent.py"}},
                         {"type": "tool_use", "id": "r_md0", "name": "Read", "input": {"file_path": f"{proj}/guide.md"}},
                     ]}},
        {"type": "user", "sessionId": "rf2", "cwd": proj, "uuid": "u_pre1r", "timestamp": "2026-12-20T10:15:01Z",
         "message": {"role": "user", "content": [
             {"type": "tool_result", "tool_use_id": "r_rec0", "content": recent_py},
             {"type": "tool_result", "tool_use_id": "r_md0", "content": big_md},
         ]}},
        {"type": "assistant", "sessionId": "rf2", "cwd": proj, "uuid": "a_pre2", "timestamp": "2026-12-20T10:15:10Z",
         "message": {"id": "m_pre2", "model": "claude-sonnet-4-6", "role": "assistant",
                     "usage": {"input_tokens": 80, "cache_creation_input_tokens": 300, "cache_read_input_tokens": 28000, "output_tokens": 50},
                     "content": [
                         {"type": "tool_use", "id": "r_rec_rng", "name": "Read", "input": {"file_path": f"{proj}/recent.py", "offset": 10, "limit": 25}},
                     ]}},
        {"type": "user", "sessionId": "rf2", "cwd": proj, "uuid": "u_pre2r", "timestamp": "2026-12-20T10:15:11Z",
         "message": {"role": "user", "content": [
             {"type": "tool_result", "tool_use_id": "r_rec_rng", "content": "\n".join(recent_py.splitlines()[9:34])},
         ]}},
        # Compaction boundary
        {"type": "system", "subtype": "compact_boundary", "sessionId": "rf2", "cwd": proj, "uuid": "cb1",
         "timestamp": "2026-12-20T10:16:00Z", "content": "Compacted"},
        {"type": "user", "isCompactSummary": True, "sessionId": "rf2", "cwd": proj, "uuid": "sum1",
         "timestamp": "2026-12-20T10:16:01Z", "message": {"role": "user", "content": "Summary."}},
        # Post-compact: model re-reads all 3 files whole to understand context (NO edits, NO citations -> unused_0pct!)
        {"type": "assistant", "sessionId": "rf2", "cwd": proj, "uuid": "a_post1", "timestamp": "2026-12-20T10:16:10Z",
         "message": {"id": "m_post1", "model": "claude-sonnet-4-6", "role": "assistant",
                     "usage": {"input_tokens": 200, "cache_creation_input_tokens": 30000, "cache_read_input_tokens": 0, "output_tokens": 90},
                     "content": [
                         {"type": "tool_use", "id": "pr_rec", "name": "Read", "input": {"file_path": f"{proj}/recent.py"}},
                         {"type": "tool_use", "id": "pr_md", "name": "Read", "input": {"file_path": f"{proj}/guide.md"}},
                         {"type": "tool_use", "id": "pr_stale", "name": "Read", "input": {"file_path": f"{proj}/stale.py"}},
                     ]}},
        {"type": "user", "sessionId": "rf2", "cwd": proj, "uuid": "u_post1r", "timestamp": "2026-12-20T10:16:11Z",
         "message": {"role": "user", "content": [
             {"type": "tool_result", "tool_use_id": "pr_rec", "content": recent_py},
             {"type": "tool_result", "tool_use_id": "pr_md", "content": big_md},
             {"type": "tool_result", "tool_use_id": "pr_stale", "content": stale_py},
         ]}},
    ])
    for t in range(2, 22):
        rows.append({
            "type": "assistant", "sessionId": "rf2", "cwd": proj, "uuid": f"apost{t}",
            "timestamp": f"2026-12-20T10:{16 + t // 2:02d}:{(t * 13) % 60:02d}Z",
            "message": {"id": f"mpost{t}", "model": "claude-sonnet-4-6", "role": "assistant",
                        "usage": {"input_tokens": 80, "cache_creation_input_tokens": 200, "cache_read_input_tokens": 45000, "output_tokens": 60},
                        "content": [{"type": "text", "text": f"Post-compact reasoning turn {t}."}]}
        })
    _write_jsonl(tmp_path / "rf2_unused.jsonl", rows)

    report, paths = opr.analyze_postcompact_restore(tmp_path)
    s4 = report["section_4_reread_skepticism"]
    opts = s4["option_pricing"]

    # All 3 events are unused_0pct
    assert s4["by_utilization_band"]["unused_0pct"]["events"] == 3

    # guide.md has NO working range and NO outline -> NOT eligible for oracle_perfect_range or combined!
    assert opts["oracle_perfect_range"]["eligible_events"] == 2  # only recent.py & stale.py, NOT guide.md!
    assert opts["combined_zero_loss_lever"]["eligible_events"] == 2

    # Never priced as 100% avoidable: gross savings strictly < total reread units, and widen_penalty > 0!
    total_reread_u = s4["overview"]["total_units"]
    assert opts["oracle_perfect_range"]["gross_saved_units"] < total_reread_u * 0.70
    assert opts["restore_guided_ranged_read"]["widen_penalty_units"] > 0.0
    assert opts["pretool_ranged_steer"]["widen_penalty_units"] > 0.0
    assert opts["pretool_outline_substitute"]["widen_penalty_units"] > 0.0
    assert opts["combined_zero_loss_lever"]["widen_penalty_units"] > 0.0

    # Pre-compact recency: 2 of 3 files (recent.py, guide.md) were fully read within last 10 turns before compaction!
    rec = s4["precompact_recency"]
    assert rec["recent_turns_n"] == 10
    assert rec["recent_full_read_events"] == 2
    assert abs(rec["recent_full_read_pct_of_events"] - 66.67) < 0.2
    assert rec["recent_full_read_pct_of_units"] > 50.0

    rendered = opr.format_report(report)
    fmt.privacy_self_check(rendered, report, paths, allowed_strings=opr.ALLOWED_REPORT_STRINGS, check_short=True)


def test_redflag3_combined_lever_never_exceeds_union_of_individual_options(tmp_path: Path) -> None:
    """Red flag 3: when every individual option has elig=0, combined_zero_loss_lever MUST have elig=0."""
    proj = "/synthetic/workspace/noncode_only"
    big_md = _make_md_lines(450)
    big_log = _make_log_lines(450)

    rows = [
        {"type": "user", "sessionId": "rf3", "cwd": proj, "uuid": "u0", "timestamp": "2026-12-20T10:00:00Z",
         "message": {"role": "user", "content": "Read large markdown and log files."}},
        {"type": "assistant", "sessionId": "rf3", "cwd": proj, "uuid": "a0", "timestamp": "2026-12-20T10:00:05Z",
         "message": {"id": "m0", "model": "claude-sonnet-4-6", "role": "assistant",
                     "usage": {"input_tokens": 500, "cache_creation_input_tokens": 20000, "cache_read_input_tokens": 0, "output_tokens": 80},
                     "content": [
                         {"type": "tool_use", "id": "r_md0", "name": "Read", "input": {"file_path": f"{proj}/handbook.md"}},
                         {"type": "tool_use", "id": "r_lg0", "name": "Read", "input": {"file_path": f"{proj}/server.log"}},
                     ]}},
        {"type": "user", "sessionId": "rf3", "cwd": proj, "uuid": "u0r", "timestamp": "2026-12-20T10:00:06Z",
         "message": {"role": "user", "content": [
             {"type": "tool_result", "tool_use_id": "r_md0", "content": big_md},
             {"type": "tool_result", "tool_use_id": "r_lg0", "content": big_log},
         ]}},
        {"type": "system", "subtype": "compact_boundary", "sessionId": "rf3", "cwd": proj, "uuid": "cb1",
         "timestamp": "2026-12-20T10:05:00Z", "content": "Compacted"},
        {"type": "user", "isCompactSummary": True, "sessionId": "rf3", "cwd": proj, "uuid": "sum1",
         "timestamp": "2026-12-20T10:05:01Z", "message": {"role": "user", "content": "Summary."}},
        {"type": "assistant", "sessionId": "rf3", "cwd": proj, "uuid": "a1", "timestamp": "2026-12-20T10:05:10Z",
         "message": {"id": "m1", "model": "claude-sonnet-4-6", "role": "assistant",
                     "usage": {"input_tokens": 200, "cache_creation_input_tokens": 25000, "cache_read_input_tokens": 0, "output_tokens": 90},
                     "content": [
                         {"type": "tool_use", "id": "r_md1", "name": "Read", "input": {"file_path": f"{proj}/handbook.md"}},
                         {"type": "tool_use", "id": "r_lg1", "name": "Read", "input": {"file_path": f"{proj}/server.log"}},
                     ]}},
        {"type": "user", "sessionId": "rf3", "cwd": proj, "uuid": "u1r", "timestamp": "2026-12-20T10:05:11Z",
         "message": {"role": "user", "content": [
             {"type": "tool_result", "tool_use_id": "r_md1", "content": big_md},
             {"type": "tool_result", "tool_use_id": "r_lg1", "content": big_log},
         ]}},
    ]
    for t in range(2, 16):
        rows.append({
            "type": "assistant", "sessionId": "rf3", "cwd": proj, "uuid": f"a{t}",
            "timestamp": f"2026-12-20T10:{5 + t // 2:02d}:{(t * 11) % 60:02d}Z",
            "message": {"id": f"m{t}", "model": "claude-sonnet-4-6", "role": "assistant",
                        "usage": {"input_tokens": 80, "cache_creation_input_tokens": 200, "cache_read_input_tokens": 40000, "output_tokens": 60},
                        "content": [{"type": "text", "text": f"Turn {t}."}]}
        })
    _write_jsonl(tmp_path / "rf3_noncode.jsonl", rows)

    report, _ = opr.analyze_postcompact_restore(tmp_path)
    opts = report["section_4_reread_skepticism"]["option_pricing"]
    indiv_names = (
        "host_restored_skip",
        "restore_guided_ranged_read",
        "pretool_ranged_steer",
        "pretool_outline_substitute",
        "codemap_lookup",
    )
    indiv_elig_sum = sum(opts[n]["eligible_events"] for n in indiv_names)
    indiv_hit_sum = sum(opts[n]["hit_events"] for n in indiv_names)

    assert indiv_elig_sum == 0
    # Combined lever MUST NOT exceed the union of its individual parts!
    assert opts["combined_zero_loss_lever"]["eligible_events"] <= indiv_elig_sum
    assert opts["combined_zero_loss_lever"]["hit_events"] <= indiv_hit_sum
    assert opts["combined_zero_loss_lever"]["eligible_events"] == 0
    assert opts["combined_zero_loss_lever"]["net_saved_units"] == 0.0


def test_redflag4_concentration_ex_top1_session_reported(tmp_path: Path) -> None:
    """Red flag 4: report re-read and combined-lever figures with the top-1 session removed."""
    proj = "/synthetic/workspace/conc_app"
    huge_py = _make_py_lines(520, "outlier_fn")
    small_py = _make_py_lines(160, "normal_fn")

    def _build_session(sid: str, fname: str, content: str, post_turns: int) -> list[dict]:
        rows = [
            {"type": "user", "sessionId": sid, "cwd": proj, "uuid": f"{sid}u0", "timestamp": "2026-12-20T10:00:00Z",
             "message": {"role": "user", "content": f"Work on {fname}."}},
            {"type": "assistant", "sessionId": sid, "cwd": proj, "uuid": f"{sid}a0", "timestamp": "2026-12-20T10:00:05Z",
             "message": {"id": f"{sid}m0", "model": "claude-sonnet-4-6", "role": "assistant",
                         "usage": {"input_tokens": 400, "cache_creation_input_tokens": 20000, "cache_read_input_tokens": 0, "output_tokens": 80},
                         "content": [{"type": "tool_use", "id": f"{sid}r0", "name": "Read", "input": {"file_path": f"{proj}/{fname}"}}]}},
            {"type": "user", "sessionId": sid, "cwd": proj, "uuid": f"{sid}u0r", "timestamp": "2026-12-20T10:00:06Z",
             "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"{sid}r0", "content": content}]}},
            {"type": "assistant", "sessionId": sid, "cwd": proj, "uuid": f"{sid}a0b", "timestamp": "2026-12-20T10:00:08Z",
             "message": {"id": f"{sid}m0b", "model": "claude-sonnet-4-6", "role": "assistant",
                         "usage": {"input_tokens": 80, "cache_creation_input_tokens": 200, "cache_read_input_tokens": 22000, "output_tokens": 50},
                         "content": [{"type": "tool_use", "id": f"{sid}r0rng", "name": "Read", "input": {"file_path": f"{proj}/{fname}", "offset": 5, "limit": 20}}]}},
            {"type": "user", "sessionId": sid, "cwd": proj, "uuid": f"{sid}u0rb", "timestamp": "2026-12-20T10:00:09Z",
             "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"{sid}r0rng", "content": "\n".join(content.splitlines()[4:24])}]}},
            {"type": "system", "subtype": "compact_boundary", "sessionId": sid, "cwd": proj, "uuid": f"{sid}cb",
             "timestamp": "2026-12-20T10:05:00Z", "content": "Compacted"},
            {"type": "user", "isCompactSummary": True, "sessionId": sid, "cwd": proj, "uuid": f"{sid}sum",
             "timestamp": "2026-12-20T10:05:01Z", "message": {"role": "user", "content": "Summary."}},
            {"type": "assistant", "sessionId": sid, "cwd": proj, "uuid": f"{sid}a1", "timestamp": "2026-12-20T10:05:10Z",
             "message": {"id": f"{sid}m1", "model": "claude-sonnet-4-6", "role": "assistant",
                         "usage": {"input_tokens": 200, "cache_creation_input_tokens": 25000, "cache_read_input_tokens": 0, "output_tokens": 80},
                         "content": [{"type": "tool_use", "id": f"{sid}r1", "name": "Read", "input": {"file_path": f"{proj}/{fname}"}}]}},
            {"type": "user", "sessionId": sid, "cwd": proj, "uuid": f"{sid}u1r", "timestamp": "2026-12-20T10:05:11Z",
             "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"{sid}r1", "content": content}]}},
            {"type": "assistant", "sessionId": sid, "cwd": proj, "uuid": f"{sid}a2", "timestamp": "2026-12-20T10:05:20Z",
             "message": {"id": f"{sid}m2", "model": "claude-sonnet-4-6", "role": "assistant",
                         "usage": {"input_tokens": 80, "cache_creation_input_tokens": 300, "cache_read_input_tokens": 32000, "output_tokens": 60},
                         "content": [{"type": "tool_use", "id": f"{sid}e1", "name": "Edit", "input": {
                             "file_path": f"{proj}/{fname}",
                             "old_string": "    acc_10 = val + 10  # synthetic python body line 10",
                             "new_string": "    acc_10 = val + 100",
                         }}]}},
            {"type": "user", "sessionId": sid, "cwd": proj, "uuid": f"{sid}u2r", "timestamp": "2026-12-20T10:05:21Z",
             "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"{sid}e1", "content": "ok"}]}},
        ]
        for t in range(3, 3 + post_turns):
            rows.append({
                "type": "assistant", "sessionId": sid, "cwd": proj, "uuid": f"{sid}a{t}",
                "timestamp": f"2026-12-20T10:{5 + t // 2:02d}:{(t * 7) % 60:02d}Z",
                "message": {"id": f"{sid}m{t}", "model": "claude-sonnet-4-6", "role": "assistant",
                            "usage": {"input_tokens": 80, "cache_creation_input_tokens": 200, "cache_read_input_tokens": 35000, "output_tokens": 60},
                            "content": [{"type": "text", "text": f"Step {t}."}]}
            })
        return rows

    _write_jsonl(tmp_path / "sess_outlier.jsonl", _build_session("s_out", "outlier.py", huge_py, post_turns=40))
    _write_jsonl(tmp_path / "sess_normal.jsonl", _build_session("s_norm", "normal.py", small_py, post_turns=4))

    report, paths = opr.analyze_postcompact_restore(tmp_path)
    s4 = report["section_4_reread_skepticism"]
    conc = s4["concentration"]

    assert conc["top1_session_pct_of_reread_units"] > 80.0
    ex = conc["ex_top1_session"]
    assert ex["remaining_sessions_with_rereads"] == 1
    assert ex["events"] == 1
    assert ex["total_units"] < s4["overview"]["total_units"] * 0.20
    assert ex["pct_of_remaining_bill"] < s4["overview"]["pct_of_bill"]
    assert ex["pct_of_full_bill"] < ex["pct_of_remaining_bill"]
    assert ex["combined_lever_net_units"] >= 0.0

    # Cross-check ex_top1_session against running the oracle on sess_normal alone!
    solo_dir = tmp_path / "solo"
    solo_dir.mkdir()
    (solo_dir / "sess_normal.jsonl").write_text((tmp_path / "sess_normal.jsonl").read_text(encoding="utf-8"), encoding="utf-8")
    solo_report, _ = opr.analyze_postcompact_restore(solo_dir)
    solo_s4 = solo_report["section_4_reread_skepticism"]
    assert ex["total_units"] == solo_s4["overview"]["total_units"]
    assert ex["pct_of_remaining_bill"] == solo_s4["overview"]["pct_of_bill"]
    assert ex["combined_lever_net_units"] == solo_s4["option_pricing"]["combined_zero_loss_lever"]["net_saved_units"]

    # Single-session corpus: removing top-1 leaves clean 0 / 0.00%
    solo_ex = solo_s4["concentration"]["ex_top1_session"]
    assert solo_ex["events"] == 0
    assert solo_ex["total_units"] == 0.0
    assert solo_ex["pct_of_remaining_bill"] == 0.0

    rendered = opr.format_report(report)
    assert "ex_top1_session:" in rendered
    fmt.privacy_self_check(rendered, report, paths, allowed_strings=opr.ALLOWED_REPORT_STRINGS, check_short=True)


def test_live_hook_never_steers_media_or_blind_noncode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Live postcompact_reread hook must never price PNG/PDF by size_bytes/3.3 or steer media/range-less noncode."""
    monkeypatch.setenv(prr.ENV_STEER_MODE_KEY, "on")
    snap = tmp_path / "snap"
    sid = "sess-prr-media-guard"

    png_file = tmp_path / "big_screenshot.png"
    png_file.write_bytes(base64.b64decode(_make_fake_png_b64(800, 600, 420_000)))
    pdf_file = tmp_path / "big_spec.pdf"
    pdf_file.write_bytes(base64.b64decode(_make_fake_pdf_b64(2, 320_000)))
    log_file = tmp_path / "giant_unranged.log"
    log_file.write_text("\n".join(f"2026-12-20T10:00:{i%60:02d}Z INFO row={i} payload=synthetic_{i:04d}" for i in range(700)) + "\n", encoding="utf-8")

    class _Store:
        def __init__(self, entries):
            self._e = entries
        def get_all_file_entries(self):
            return self._e

    entries = {}
    for p in (png_file, pdf_file, log_file):
        st = os.stat(p)
        entries[str(p)] = {
            "mtime_ns": st.st_mtime_ns,
            "size_bytes": st.st_size,
            "tokens_est": prr._estimate_tokens_from_bytes(st.st_size),
            "ranges_seen": [[0, 0]],
            "last_access": time.time(),
        }
    prr.snapshot_from_store(snap, sid, _Store(entries))

    # Media files must NEVER be steered as text reads!
    assert prr.check_pretool_read(snap, session_id=sid, file_path=str(png_file), offset=0, limit=0, mode="soft_block", tool_use_id="m1") is None
    assert prr.check_pretool_read(snap, session_id=sid, file_path=str(pdf_file), offset=0, limit=0, mode="soft_block", tool_use_id="m2") is None
    # Range-less non-code file without outline must NEVER be steered blindly!
    assert prr.check_pretool_read(snap, session_id=sid, file_path=str(log_file), offset=0, limit=0, mode="soft_block", tool_use_id="m3") is None
