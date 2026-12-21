"""Tests for scripts/oracle_workload.py using synthetic transcripts only.

All expected metric numbers are hand-computed independently of the code under
test (exact ASCII token counts via ceil(len(text) / 3.3)).
"""

from __future__ import annotations

import json
import math
from pathlib import Path
import subprocess
import sys

import pytest

from scripts import bench_replay as replay
from scripts import oracle_workload as oracle

REPO = Path(__file__).resolve().parents[1]


def _tok(text: str) -> int:
    """Independent non-CJK reference formula for hand-computed synthetic fixtures."""
    assert all(ord(ch) < 0x3040 for ch in text)
    return 0 if not text else max(1, math.ceil(len(text) / 3.3))


def _write_jsonl(path: Path, rows: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as out:
        for row in rows:
            out.write(json.dumps(row) + "\n")
    return path


def _claude_pair(
    call_id: str,
    name: str,
    args: dict,
    result: object,
    *,
    req_id: str = "",
    usage: dict | None = None,
    cwd: str = "",
    is_error: bool = False,
) -> list[dict]:
    asst_msg: dict = {"role": "assistant", "content": [{"type": "tool_use", "id": call_id, "name": name, "input": args}]}
    if req_id:
        asst_msg["id"] = req_id
    if usage is not None:
        asst_msg["usage"] = usage
    asst_row: dict = {"type": "assistant", "message": asst_msg}
    if req_id:
        asst_row["requestId"] = req_id
    if cwd:
        asst_row["cwd"] = cwd
    user_block: dict = {"type": "tool_result", "tool_use_id": call_id, "content": result}
    if is_error:
        user_block["is_error"] = True
    user_row: dict = {"type": "user", "message": {"role": "user", "content": [user_block]}}
    if cwd:
        user_row["cwd"] = cwd
    return [asst_row, user_row]


def _numbered_read(lines: list[str], start: int = 1) -> str:
    return "\n".join(f"{start + i:6d}\u2192{txt}" for i, txt in enumerate(lines))


def test_totals_by_tool_bash_family_ext_buckets_and_replay_parity(tmp_path):
    """Hand-computed totals, tool/family/ext breakdowns, size buckets, and bench_replay parity."""
    r1 = _numbered_read([f"line_{i:02d}_value" for i in range(1, 11)], start=1)  # 10 short lines
    r2 = "a" * 1500  # 1k_to_4k_chars
    r3 = "b" * 4500  # 4k_to_16k_chars
    r4 = "c" * 17000  # 16k_to_64k_chars
    r5 = "d" * 200  # 0_to_1k_chars, private script -> "other"
    r6 = "e" * 330  # 0_to_1k_chars, mcp__* -> "mcp"

    rows = []
    rows += _claude_pair("c1", "Read", {"file_path": "/repo/app.py"}, r1, cwd="/repo")
    rows += _claude_pair("c2", "Bash", {"command": "cd /repo && git status"}, r2, cwd="/repo")
    rows += _claude_pair("c3", "Bash", {"command": "FOO=1 sed -n '1,5p' app.py"}, r3, cwd="/repo")
    rows += _claude_pair("c4", "Bash", {"command": "/usr/bin/rg -n foo src/"}, r4, cwd="/repo")
    rows += _claude_pair("c5", "Bash", {"command": "./private_client_tool.sh --run"}, r5, cwd="/repo")
    rows += _claude_pair("c6", "mcp__private_srv__lookup", {"q": "x"}, r6, cwd="/repo")

    log = _write_jsonl(tmp_path / "logs" / "s1.jsonl", rows)
    report, paths = oracle.analyze_folder(tmp_path / "logs")
    assert paths == [log]

    # Hand-computed token counts:
    # r1: each line is 6 chars num + 1 arrow + 13 chars text = 20 chars, 10 lines + 9 newlines = 209 chars
    # ceil(209 / 3.3) = 64
    t1, t2, t3, t4, t5, t6 = 64, 455, 1364, 5152, 61, 100
    assert (_tok(r1), _tok(r2), _tok(r3), _tok(r4), _tok(r5), _tok(r6)) == (t1, t2, t3, t4, t5, t6)
    total_tok = t1 + t2 + t3 + t4 + t5 + t6  # 7196

    # Bit-for-bit parity with bench_replay.read_run + bench_replay.estimate
    rt, events = replay.read_run(log)
    assert rt == "claude"
    replay_tokens = sum(replay.estimate(replay.render(c.result)) for start, c in events if not start)
    assert replay_tokens == total_tok

    t = report["totals"]
    assert report["denominator"] == "total_tool_result_tokens"
    assert t["total_calls"] == 6
    assert t["total_tool_result_tokens"] == total_tok
    assert t["by_tool"]["Bash"]["calls"] == 4
    assert t["by_tool"]["Bash"]["tokens"] == t2 + t3 + t4 + t5
    assert t["by_tool"]["Read"]["tokens"] == t1
    assert t["by_tool"]["mcp"]["tokens"] == t6
    assert "mcp__private_srv__lookup" not in t["by_tool"]

    assert t["by_bash_family"]["git"]["tokens"] == t2
    assert t["by_bash_family"]["sed"]["tokens"] == t3
    assert t["by_bash_family"]["rg"]["tokens"] == t4
    assert t["by_bash_family"]["other"]["tokens"] == t5
    assert "private_client_tool.sh" not in t["by_bash_family"]

    assert t["by_read_extension"][".py"]["calls"] == 2  # Read + sed -n on app.py
    assert t["by_read_extension"][".py"]["tokens"] == t1 + t3

    sb = t["size_buckets"]
    assert sb["0_to_1k_chars"]["calls"] == 3 and sb["0_to_1k_chars"]["tokens"] == t1 + t5 + t6
    assert sb["1k_to_4k_chars"]["calls"] == 1 and sb["1k_to_4k_chars"]["tokens"] == t2
    assert sb["4k_to_16k_chars"]["calls"] == 1 and sb["4k_to_16k_chars"]["tokens"] == t3
    assert sb["16k_to_64k_chars"]["calls"] == 1 and sb["16k_to_64k_chars"]["tokens"] == t4
    assert sb["64k_plus_chars"]["calls"] == 0 and sb["64k_plus_chars"]["tokens"] == 0

    o4 = t["over_4k_chars"]
    assert o4["all_calls"] == 2 and o4["all_tokens"] == t3 + t4
    assert o4["bash_calls"] == 2 and o4["bash_tokens"] == t3 + t4


def _assert_lever3_edit_invalidation_case(folder: Path, expected_read_tok: int, expected_partial_tok: int, expected_cross_tok: int) -> None:
    report, _ = oracle.analyze_folder(folder)
    l3 = report["lever_3_proven_reuse"]
    assert l3["exact_repeat_calls"] == 1
    assert l3["exact_repeat_tokens"] == expected_read_tok
    assert l3["partial_overlap_calls"] == 2  # partial Read (lines 6..15) + cross-tool sed (lines 1..5)
    assert l3["partial_overlap_tokens"] == expected_partial_tok + expected_cross_tok
    assert l3["reusable_calls"] == 3
    assert l3["reusable_tokens"] == expected_read_tok + expected_partial_tok + expected_cross_tok
    # The read AFTER Edit MUST NOT be reusable; it MUST be recorded as blocked by edit.
    assert l3["not_reusable_after_edit_calls"] == 1
    assert l3["not_reusable_after_edit_tokens"] == expected_read_tok


def test_lever3_proven_reuse_and_known_bad_edit_control(tmp_path, monkeypatch):
    """Exact repeat, partial overlap, cross-tool sed overlap, edit invalidation, and known-bad control."""
    lines_1_10 = [f"body_line_{i:02d}_content_here" for i in range(1, 11)]
    lines_6_15 = [f"body_line_{i:02d}_content_here" for i in range(6, 16)]

    read_1_10 = _numbered_read(lines_1_10, start=1)
    read_6_15 = _numbered_read(lines_6_15, start=6)
    sed_1_5 = "\n".join(lines_1_10[:5])

    # Hand-computed tokens:
    # Each numbered line: 6 + 1 + 25 = 32 chars. 10 lines + 9 newlines = 329 chars -> ceil(329/3.3) = 100
    tok_read_1_10 = 100
    assert _tok(read_1_10) == tok_read_1_10
    # Partial overlap of read_6_15: lines 6..10 (5 lines: 5*32 + 4 = 164 chars -> ceil(164/3.3) = 50)
    tok_overlap_6_10 = 50
    assert _tok("\n".join(read_6_15.splitlines()[:5])) == tok_overlap_6_10
    # Cross-tool sed_1_5: 5 lines * 25 + 4 newlines = 129 chars -> ceil(129/3.3) = 40
    tok_sed_1_5 = 40
    assert _tok(sed_1_5) == tok_sed_1_5

    rows = []
    # Call 1: initial Read lines 1..10
    rows += _claude_pair("c1", "Read", {"file_path": "/repo/mod.py", "offset": 1, "limit": 10}, read_1_10, cwd="/repo")
    # Call 2: exact repeat Read lines 1..10 -> reusable (exact_repeat)
    rows += _claude_pair("c2", "Read", {"file_path": "/repo/mod.py", "offset": 1, "limit": 10}, read_1_10, cwd="/repo")
    # Call 3: partial overlap Read lines 6..15 -> reusable (partial_overlap, 5 lines)
    rows += _claude_pair("c3", "Read", {"file_path": "/repo/mod.py", "offset": 6, "limit": 10}, read_6_15, cwd="/repo")
    # Call 4: cross-tool Bash sed -n '1,5p' mod.py -> reusable (partial_overlap, subset of active 1..15)
    rows += _claude_pair("c4", "Bash", {"command": "sed -n '1,5p' mod.py"}, sed_1_5, cwd="/repo")
    # Call 5: Edit /repo/mod.py -> invalidates mod.py!
    rows += _claude_pair(
        "c5",
        "Edit",
        {"file_path": "/repo/mod.py", "old_string": "body_line_01_content_here", "new_string": "body_line_01_edited"},
        "OK",
        cwd="/repo",
    )
    # Call 6: Re-read lines 1..10 after Edit -> NOT reusable (even for identical lines)!
    rows += _claude_pair("c6", "Read", {"file_path": "/repo/mod.py", "offset": 1, "limit": 10}, read_1_10, cwd="/repo")

    folder = tmp_path / "l3"
    _write_jsonl(folder / "session.jsonl", rows)

    # Real implementation MUST pass
    _assert_lever3_edit_invalidation_case(folder, tok_read_1_10, tok_overlap_6_10, tok_sed_1_5)

    # KNOWN-BAD CONTROL: variant that ignores edits and counts reads across an edit as reusable MUST fail!
    monkeypatch.setattr(oracle, "_apply_edit_invalidation", lambda *args, **kwargs: None)
    with pytest.raises(AssertionError):
        _assert_lever3_edit_invalidation_case(folder, tok_read_1_10, tok_overlap_6_10, tok_sed_1_5)


def test_lever2_read_planning_oversized_and_small_edit(tmp_path):
    """Oversized read/search followed within 3 calls by narrower read, and full-file read with small edit."""
    # 120 lines x 36 chars each (numbered: 43 chars/line) -> 5279 chars (>= 4000 large threshold)
    big_lines = [f"def func_{i:03d}(arg): return arg + {i:03d}" for i in range(1, 121)]
    big_read = _numbered_read(big_lines, start=1)
    assert len(big_read) >= 4000
    narrow_read = _numbered_read(big_lines[9:19], start=10)

    # Large search output (>= 4000 chars) hitting /repo/target.rs followed 2 calls later by sed -n
    search_lines = [f"target.rs:{i}:fn handler_{i:03d}(x: usize) -> usize {{ x + {i:03d} }}" for i in range(1, 90)]
    big_search = "\n".join(search_lines)
    assert len(big_search) >= 4000
    sed_narrow = "\n".join(f"fn handler_{i:03d}(x: usize) -> usize {{ x + {i:03d} }}" for i in range(10, 15))

    # 40-line full file read where only 4 lines (10% <= 25%) are edited later
    edit_file_lines = [f"item_{i:02d} = {i:02d} * 2" for i in range(1, 41)]
    full_edit_read = _numbered_read(edit_file_lines, start=1)
    # 40-line full file read where 12 lines (30% > 25%) are edited later -> must NOT qualify
    large_edit_lines = [f"keep_{i:02d} = {i:02d} * 3" for i in range(1, 41)]
    full_large_edit_read = _numbered_read(large_edit_lines, start=1)

    rows = []
    # 1. Big read on /repo/big.py followed on next call (distance 1 <= 3) by narrower read
    rows += _claude_pair("c1", "Read", {"file_path": "/repo/big.py"}, big_read, cwd="/repo")
    rows += _claude_pair("c2", "Read", {"file_path": "/repo/big.py", "offset": 10, "limit": 10}, narrow_read, cwd="/repo")
    # 2. Big search followed at distance 2 (<= 3) by narrower sed on target.rs
    rows += _claude_pair("c3", "Bash", {"command": "rg -n handler target.rs"}, big_search, cwd="/repo")
    rows += _claude_pair("c4", "Bash", {"command": "git status"}, "clean", cwd="/repo")
    rows += _claude_pair("c5", "Bash", {"command": "sed -n '10,14p' target.rs"}, sed_narrow, cwd="/repo")
    # 3. Full read of small_edit.py (40 lines) -> Edit references 4 lines (10%)
    rows += _claude_pair("c6", "Read", {"file_path": "/repo/small_edit.py"}, full_edit_read, cwd="/repo")
    rows += _claude_pair(
        "c7",
        "Edit",
        {
            "file_path": "/repo/small_edit.py",
            "old_string": "\n".join(edit_file_lines[4:8]),
            "new_string": "replaced",
        },
        "OK",
        cwd="/repo",
    )
    # 4. Full read of big_edit.py (40 lines) -> Edit references 12 lines (30% > 25%, excluded)
    rows += _claude_pair("c8", "Read", {"file_path": "/repo/big_edit.py"}, full_large_edit_read, cwd="/repo")
    rows += _claude_pair(
        "c9",
        "Edit",
        {
            "file_path": "/repo/big_edit.py",
            "old_string": "\n".join(large_edit_lines[0:12]),
            "new_string": "replaced_block",
        },
        "OK",
        cwd="/repo",
    )
    # 5. Large read on far.py followed at distance 4 (> 3, excluded) by narrower read
    rows += _claude_pair("c10", "Read", {"file_path": "/repo/far.py"}, big_read, cwd="/repo")
    rows += _claude_pair("c11", "Bash", {"command": "pwd"}, "/repo", cwd="/repo")
    rows += _claude_pair("c12", "Bash", {"command": "pwd"}, "/repo", cwd="/repo")
    rows += _claude_pair("c13", "Bash", {"command": "pwd"}, "/repo", cwd="/repo")
    rows += _claude_pair("c14", "Read", {"file_path": "/repo/far.py", "offset": 10, "limit": 10}, narrow_read, cwd="/repo")

    _write_jsonl(tmp_path / "l2" / "s.jsonl", rows)
    report, _ = oracle.analyze_folder(tmp_path / "l2")
    l2 = report["lever_2_read_planning"]

    tok_big_read = _tok(big_read)
    tok_narrow_read = _tok(narrow_read)
    tok_big_search = _tok(big_search)
    tok_sed_narrow = _tok(sed_narrow)
    tok_full_edit = _tok(full_edit_read)
    unref_lines = [ln for idx, ln in enumerate(full_edit_read.splitlines()) if not (4 <= idx < 8)]
    tok_unref = _tok("\n".join(unref_lines))

    assert l2["oversized_followed_narrow_calls"] == 2
    assert l2["oversized_followed_narrow_tokens"] == tok_big_read + tok_big_search
    assert l2["oversized_excess_tokens"] == (tok_big_read - tok_narrow_read) + (tok_big_search - tok_sed_narrow)
    assert l2["full_read_small_edit_calls"] == 1
    assert l2["full_read_small_edit_tokens"] == tok_full_edit
    assert l2["full_read_unreferenced_tokens"] == tok_unref
    assert l2["combined_pool_calls"] == 3
    assert l2["combined_pool_tokens"] == tok_big_read + tok_big_search + tok_full_edit
    assert l2["combined_avoidable_tokens"] == (tok_big_read - tok_narrow_read) + (tok_big_search - tok_sed_narrow) + tok_unref


def test_lever1_usage_streaming_dedup_and_not_in_transcript(tmp_path):
    """Lever 1 deduplicates streamed Claude requests, measures prefix, and says 'not in transcript' when absent."""
    # Case A: Claude transcript with streaming duplicate requestId, usage, and attachments
    instr_text = "Always run tests before shipping changes to production."
    tools_text = "Read, Edit, Bash, Grep, Glob"
    rows_a = [
        {"type": "attachment", "attachment": {"type": "instructions", "files": [{"path": "/repo/CLAUDE.md", "content": instr_text}]}},
        {"type": "attachment", "attachment": {"type": "deferred_tools_delta", "addedLines": tools_text}},
        # Streamed chunk 1 for req-1 (partial output_tokens)
        {
            "type": "assistant",
            "requestId": "req-1",
            "message": {
                "id": "msg-1",
                "role": "assistant",
                "content": [{"type": "text", "text": "thinking"}],
                "usage": {
                    "input_tokens": 100,
                    "cache_read_input_tokens": 2000,
                    "cache_creation_input_tokens": 500,
                    "output_tokens": 10,
                },
            },
        },
        # Streamed chunk 2 for same req-1 (final output_tokens=45) -> MUST NOT double count!
        *_claude_pair(
            "c1",
            "Bash",
            {"command": "pwd"},
            "/repo",
            req_id="req-1",
            usage={
                "input_tokens": 100,
                "cache_read_input_tokens": 2000,
                "cache_creation_input_tokens": 500,
                "output_tokens": 45,
            },
        ),
        # Second distinct API request req-2
        *_claude_pair(
            "c2",
            "Bash",
            {"command": "git status"},
            "clean",
            req_id="req-2",
            usage={
                "input_tokens": 120,
                "cache_read_input_tokens": 2500,
                "cache_creation_input_tokens": 0,
                "output_tokens": 30,
            },
        ),
    ]
    _write_jsonl(tmp_path / "with_usage" / "a.jsonl", rows_a)
    rep_a, _ = oracle.analyze_folder(tmp_path / "with_usage")
    l1_a = rep_a["lever_1_lazy_context"]

    assert l1_a["separate_from_tool_denominator"] is True
    assert l1_a["api_requests"] == 2
    assert l1_a["requests_with_usage"] == 2
    assert l1_a["sessions_with_usage"] == 1
    assert l1_a["system_tool_prefix_tokens"] == _tok(instr_text) + _tok(tools_text)
    assert l1_a["first_turn_context_median"] == 2600  # 100 + 2000 + 500
    assert l1_a["input_tokens"] == 220
    assert l1_a["cache_read_tokens"] == 4500
    assert l1_a["cache_write_tokens"] == 500
    assert l1_a["output_tokens"] == 75

    # Case B: Transcript without usage or prefix metadata -> "not in transcript"
    rows_b = _claude_pair("c1", "Bash", {"command": "git status"}, "clean")
    _write_jsonl(tmp_path / "no_usage" / "b.jsonl", rows_b)
    rep_b, _ = oracle.analyze_folder(tmp_path / "no_usage")
    l1_b = rep_b["lever_1_lazy_context"]

    assert l1_b["api_requests"] == 1
    assert l1_b["requests_with_usage"] == 0
    assert l1_b["system_tool_prefix_tokens"] == "not in transcript"
    assert l1_b["first_turn_context_median"] == "not in transcript"
    assert l1_b["input_tokens"] == "not in transcript"
    assert l1_b["cache_read_tokens"] == "not in transcript"
    assert l1_b["cache_write_tokens"] == "not in transcript"
    assert l1_b["output_tokens"] == "not in transcript"


def test_lever4_compaction_dedup_and_10_call_window(tmp_path):
    """Paired compact_boundary + isCompactSummary counts as 1 compaction; tracks 10-call re-read window and Lever 3 block."""
    body_a = _numbered_read([f"alpha_line_{i:02d}" for i in range(1, 11)], start=1)
    body_b = _numbered_read([f"bravo_line_{i:02d}" for i in range(1, 11)], start=1)
    body_new = _numbered_read([f"charlie_ln_{i:02d}" for i in range(1, 11)], start=1)
    tok_a = _tok(body_a)
    tok_b = _tok(body_b)

    rows = []
    # Pre-compaction reads of a.py and b.py
    rows += _claude_pair("pre1", "Read", {"file_path": "/repo/a.py"}, body_a, cwd="/repo")
    rows += _claude_pair("pre2", "Read", {"file_path": "/repo/b.py"}, body_b, cwd="/repo")
    # Paired Claude compaction boundary + summary (MUST count as 1 compaction, not 2!)
    rows.append({"type": "system", "subtype": "compact_boundary", "uuid": "cb-1"})
    rows.append({"type": "user", "isCompactSummary": True, "uuid": "cs-1", "message": {"role": "user", "content": "Summary"}})
    # Post-compaction call 1: re-read a.py -> counts in Lever 4 AND blocked-by-compaction in Lever 3!
    rows += _claude_pair("p1", "Read", {"file_path": "/repo/a.py"}, body_a, cwd="/repo")
    # Post-compaction call 2: read brand new c.py -> NOT a pre-compaction file
    rows += _claude_pair("p2", "Read", {"file_path": "/repo/c.py"}, body_new, cwd="/repo")
    # Post-compaction calls 3..9: 7 filler Bash calls
    for k in range(3, 10):
        rows += _claude_pair(f"p{k}", "Bash", {"command": "pwd"}, "/repo", cwd="/repo")
    # Post-compaction call 10 (still inside 10-call window): re-read b.py -> counts in Lever 4!
    rows += _claude_pair("p10", "Read", {"file_path": "/repo/b.py"}, body_b, cwd="/repo")
    # Post-compaction call 11 (OUTSIDE 10-call window): re-read a.py -> must NOT count in Lever 4!
    # (It DOES count as Lever 3 exact repeat of p1, since p1 re-established a.py after compaction.)
    rows += _claude_pair("p11", "Read", {"file_path": "/repo/a.py"}, body_a, cwd="/repo")

    _write_jsonl(tmp_path / "l4" / "s.jsonl", rows)
    report, _ = oracle.analyze_folder(tmp_path / "l4")

    l4 = report["lever_4_compaction_rereads"]
    assert l4["compaction_count"] == 1
    assert l4["sessions_with_compaction"] == 1
    assert l4["rereads_within_10_calls"] == 2
    assert l4["reread_tokens_within_10_calls"] == tok_a + tok_b

    l3 = report["lever_3_proven_reuse"]
    assert l3["not_reusable_after_compact_calls"] == 2  # p1 (a.py) and p10 (b.py)
    assert l3["not_reusable_after_compact_tokens"] == tok_a + tok_b
    assert l3["exact_repeat_calls"] == 1  # p11 repeats p1 in post-compaction epoch
    assert l3["exact_repeat_tokens"] == tok_a


def test_lever5_reversible_grouping_and_lossless_roundtrip(tmp_path):
    """Search outputs with repeated path prefixes quantify pool and verified lossless adjacent-run savings."""
    # Search 1: Grep with adjacent repeated file paths, trailing space, CRLF, Unicode, and @-line
    grep_raw = (
        "src/deep/module/handlers/auth_service.py:10:def verify_token(x):  \r\n"
        "src/deep/module/handlers/auth_service.py:11:    return x == '\u03b1'\r\n"
        "src/deep/module/handlers/auth_service.py:12:    # trailing\r\n"
        "src/deep/module/handlers/auth_service.py:13:    pass\r\n"
        "@literal_marker_line\r\n"
        "src/deep/module/handlers/user_service.py:20:class User:\r\n"
        "src/deep/module/handlers/user_service.py:21:    name = 'a'\r\n"
    )
    # Search 2: Glob bare path list with repeated directory prefix
    glob_raw = "\n".join(f"packages/core/src/components/widgets/item_{i}.ts" for i in range(6)) + "\n"
    # Search 3: Unique single-hit search (no repeated path prefixes -> NOT in repeated pool)
    unique_raw = "a.py:1:foo\nb.py:2:bar\n"

    rows = []
    rows += _claude_pair("s1", "Grep", {"pattern": "verify"}, grep_raw, cwd="/repo")
    rows += _claude_pair("s2", "Glob", {"pattern": "*.ts"}, glob_raw, cwd="/repo")
    rows += _claude_pair("s3", "Bash", {"command": "rg -n foo"}, unique_raw, cwd="/repo")

    _write_jsonl(tmp_path / "l5" / "s.jsonl", rows)
    report, _ = oracle.analyze_folder(tmp_path / "l5")
    l5 = report["lever_5_reversible_grouping"]

    # Hand-compute exact expected encoded strings for s1 and s2
    expected_grep_encoded = (
        "@4 src/deep/module/handlers/auth_service.py\n"
        ":10:def verify_token(x):  \r\n"
        ":11:    return x == '\u03b1'\r\n"
        ":12:    # trailing\r\n"
        ":13:    pass\r\n"
        "@@literal_marker_line\r\n"
        "@2 src/deep/module/handlers/user_service.py\n"
        ":20:class User:\r\n"
        ":21:    name = 'a'\r\n"
    )
    assert oracle.decode_adjacent_runs(expected_grep_encoded) == grep_raw
    expected_glob_encoded = (
        "@6 packages/core/src/components/widgets/\n"
        + "".join(f"item_{i}.ts\n" for i in range(6))
    )
    assert oracle.decode_adjacent_runs(expected_glob_encoded) == glob_raw

    tok_grep = replay.estimate(grep_raw)
    tok_glob = _tok(glob_raw)
    tok_unique = _tok(unique_raw)
    exp_save = (tok_grep - replay.estimate(expected_grep_encoded)) + (tok_glob - _tok(expected_glob_encoded))

    assert l5["search_calls"] == 3
    assert l5["search_tokens"] == tok_grep + tok_glob + tok_unique
    assert l5["repeated_prefix_pool_calls"] == 2
    assert l5["repeated_prefix_pool_tokens"] == tok_grep + tok_glob
    assert l5["adjacent_run_savings_tokens"] == exp_save
    assert l5["adjacent_run_savings_tokens"] > 0
    assert l5["reconstruction_verified"] is True


def test_codex_transcript_end_to_end(tmp_path):
    """Codex rollout with session_meta, token_count, exec_command wrapper, apply_patch, and compaction."""
    file_lines = [f"fn step_{i:02d}() -> i32 {{ {i:02d} }}" for i in range(1, 25)]  # 24 lines (>= 20)
    cat_body = "\n".join(file_lines)
    cat_wrapped = f"Chunk ID: ch1\nWall time: 0.01 seconds\nProcess exited with code 0\nOutput:\n{cat_body}"
    sed_body = "\n".join(file_lines[:5])
    sed_wrapped = f"Chunk ID: ch2\nWall time: 0.01 seconds\nProcess exited with code 0\nOutput:\n{sed_body}"
    base_instr = "Follow repository coding standards."

    patch_input = (
        "*** Begin Patch\n"
        "*** Update File: src/lib.rs\n"
        "@@\n"
        " fn step_01() -> i32 { 01 }\n"
        "-fn step_02() -> i32 { 02 }\n"
        "+fn step_02() -> i32 { 99 }\n"
        "*** End Patch\n"
    )

    rows = [
        {"type": "session_meta", "payload": {"cwd": "/work/proj", "base_instructions": {"text": base_instr}}},
        {"type": "turn_context", "payload": {"cwd": "/work/proj", "base_instructions": {"text": base_instr}}},
        # Call 1: cat src/lib.rs (24 lines)
        {"type": "response_item", "payload": {"type": "function_call", "name": "exec_command", "call_id": "k1", "arguments": json.dumps({"cmd": "cat src/lib.rs"})}},
        {"type": "response_item", "payload": {"type": "function_call_output", "call_id": "k1", "output": cat_wrapped}},
        {"type": "event_msg", "payload": {"type": "token_count", "info": {
            "last_token_usage": {"input_tokens": 1200, "cached_input_tokens": 800, "output_tokens": 50},
            "total_token_usage": {"input_tokens": 1200, "cached_input_tokens": 800, "output_tokens": 50},
        }}},
        # Call 2: sed -n '1,5p' src/lib.rs -> Lever 3 partial overlap (subset of cat!)
        {"type": "response_item", "payload": {"type": "function_call", "name": "exec_command", "call_id": "k2", "arguments": json.dumps({"cmd": "sed -n '1,5p' src/lib.rs"})}},
        {"type": "response_item", "payload": {"type": "function_call_output", "call_id": "k2", "output": sed_wrapped}},
        # Call 3: apply_patch updating 2 of 24 lines (8.3% <= 25%) -> Lever 2 small edit + invalidates lib.rs!
        {"type": "response_item", "payload": {"type": "custom_tool_call", "name": "apply_patch", "call_id": "k3", "input": patch_input}},
        {"type": "response_item", "payload": {"type": "custom_tool_call_output", "call_id": "k3", "output": "Success."}},
        # Codex paired compaction: compacted + context_compacted -> MUST count as 1 compaction!
        {"type": "compacted", "payload": {"replacement_history": []}},
        {"type": "event_msg", "payload": {"type": "context_compacted"}},
        # Call 4: post-compaction re-read of src/lib.rs -> Lever 4 re-read + Lever 3 blocked (edit+compaction -> both!)
        {"type": "response_item", "payload": {"type": "function_call", "name": "exec_command", "call_id": "k4", "arguments": json.dumps({"cmd": "sed -n '1,5p' src/lib.rs"})}},
        {"type": "response_item", "payload": {"type": "function_call_output", "call_id": "k4", "output": sed_wrapped}},
        {"type": "event_msg", "payload": {"type": "token_count", "info": {
            "last_token_usage": {"input_tokens": 900, "cached_input_tokens": 400, "output_tokens": 40},
            "total_token_usage": {"input_tokens": 2100, "cached_input_tokens": 1200, "output_tokens": 90},
        }}},
    ]

    _write_jsonl(tmp_path / "codex" / "rollout-2026-12-20.jsonl", rows)
    report, _ = oracle.analyze_folder(tmp_path / "codex")

    tok_cat = _tok(cat_wrapped)
    tok_sed = _tok(sed_wrapped)
    tok_patch = _tok("Success.")

    assert report["corpus"]["sessions_by_runtime"] == {"codex": 1}
    assert report["totals"]["total_calls"] == 4
    assert report["totals"]["total_tool_result_tokens"] == tok_cat + tok_sed + tok_patch + tok_sed
    assert report["totals"]["by_bash_family"]["cat"]["tokens"] == tok_cat
    assert report["totals"]["by_bash_family"]["sed"]["tokens"] == 2 * tok_sed
    assert report["totals"]["by_read_extension"][".rs"]["calls"] == 3

    # Lever 1: base_instructions deduplicated across session_meta + turn_context!
    l1 = report["lever_1_lazy_context"]
    assert l1["api_requests"] == 2
    assert l1["system_tool_prefix_tokens"] == _tok(base_instr)
    assert l1["input_tokens"] == 2100
    assert l1["cache_read_tokens"] == 1200
    assert l1["cache_write_tokens"] == "not in transcript"
    assert l1["output_tokens"] == 90

    # Lever 2: cat src/lib.rs had 2 of 24 lines referenced by apply_patch
    l2 = report["lever_2_read_planning"]
    assert l2["full_read_small_edit_calls"] == 1
    assert l2["full_read_small_edit_tokens"] == tok_cat

    # Lever 3: k2 is partial overlap (subset of k1), k4 is blocked after edit+compaction.
    # Reuse credits only matched file lines, excluding the Codex wrapper header.
    sed_wrapper = "Chunk ID: ch2\nWall time: 0.01 seconds\nProcess exited with code 0\nOutput:\n"
    tok_sed_content_saved = tok_sed - _tok(sed_wrapper)
    l3 = report["lever_3_proven_reuse"]
    assert l3["partial_overlap_calls"] == 1
    assert l3["partial_overlap_tokens"] == tok_sed_content_saved
    assert l3["not_reusable_after_both_calls"] == 1
    assert l3["not_reusable_after_both_tokens"] == tok_sed_content_saved

    # Lever 4: 1 compaction, 1 post-compaction re-read
    l4 = report["lever_4_compaction_rereads"]
    assert l4["compaction_count"] == 1
    assert l4["rereads_within_10_calls"] == 1
    assert l4["reread_tokens_within_10_calls"] == tok_sed


def test_privacy_planted_secrets_and_self_check_controls(tmp_path):
    """Planted secret path and long unique string never appear in CLI output; self-check catches leaks."""
    secret_path = "/Users/secret_acme_client/vault_dir/confidential_merger_ledger.py"
    secret_script = "/Users/secret_acme_client/run_confidential_billing_pipeline_2026.sh"
    secret_mcp = "mcp__secret_acme_internal_vault__get_confidential_records_2026"
    secret_long = "UNIQUE_PLANTED_SECRET_TOKEN_ALPHA_BRAVO_CHARLIE_9876543210_NEVER_EMIT"
    secret_file = "secret-client-session-name-2026.jsonl"

    rows = [
        {"type": "user", "message": {"role": "user", "content": f"Check {secret_path} for {secret_long}"}},
        *_claude_pair("c1", "Read", {"file_path": secret_path}, _numbered_read([secret_long, "x = 1"]), cwd="/Users/secret_acme_client"),
        *_claude_pair("c2", "Bash", {"command": f"{secret_script} --secret {secret_long}"}, f"output: {secret_long}"),
        *_claude_pair("c3", secret_mcp, {"query": secret_long}, f"result: {secret_long}"),
    ]
    folder = tmp_path / "priv_logs"
    log_path = _write_jsonl(folder / secret_file, rows)

    for extra_args in ([], ["--json"]):
        proc = subprocess.run(
            [sys.executable, str(REPO / "scripts" / "oracle_workload.py"), str(folder), *extra_args],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr + proc.stdout
        combined = proc.stdout + proc.stderr
        for forbidden in (
            secret_path,
            "secret_acme_client",
            "confidential_merger_ledger",
            "run_confidential_billing_pipeline",
            "secret_acme_internal_vault",
            secret_long,
            secret_long[:41],
            secret_file,
        ):
            assert forbidden not in combined
        assert "/" not in proc.stdout and "\\" not in proc.stdout
        if extra_args:
            data = json.loads(proc.stdout)
            assert data["privacy_self_check"] == "passed"

    # Known-bad privacy self-check controls: MUST raise PrivacyCheckError on leaked >40-char substring or path sep
    report, paths = oracle.analyze_folder(folder)
    assert paths == [log_path]
    with pytest.raises(oracle.PrivacyCheckError):
        oracle.privacy_self_check(f"leaked: {secret_long[:41]}", report, paths)
    with pytest.raises(oracle.PrivacyCheckError):
        oracle.privacy_self_check("leaked path/separator here", report, paths)


@pytest.mark.parametrize("private", [".codex", ".claude/projects", ".claude/token-optimizer"])
def test_refuses_private_dirs_and_sanitizes_errors(tmp_path, capsys, private):
    """Reuses bench_replay.exports safety gate and never leaks paths in error JSON."""
    secret_dir = tmp_path / private
    secret_dir.mkdir(parents=True)
    _write_jsonl(secret_dir / "s.jsonl", _claude_pair("c1", "Bash", {"command": "pwd"}, "/x"))

    rc = oracle.main([str(secret_dir), "--json"])
    out, err = capsys.readouterr()
    assert rc == 2
    payload = json.loads(out)
    assert payload["error"] == "oracle analysis failed"
    assert payload["kind"] == "ValueError"
    assert private not in out + err
    assert str(tmp_path) not in out + err


def test_mac_shaped_multi_session_scale_and_oracle_gate(tmp_path):
    """Mac-shaped synthetic corpus: 40 nested mixed Claude+Codex transcripts, orphans, and 25% gate."""
    root = tmp_path / "mac_exports"
    repeated_body = _numbered_read([f"row_{i:03d} = 'payload_value_{i:03d}'" for i in range(1, 31)], start=1)
    tok_body = _tok(repeated_body)

    for s_idx in range(20):
        # 20 Claude sessions: 1 initial read + 1 exact repeat + 1 orphan result -> 50% reusable!
        rows = []
        rows += _claude_pair("a1", "Read", {"file_path": f"/proj/f{s_idx}.py"}, repeated_body, cwd="/proj")
        rows += _claude_pair("a2", "Read", {"file_path": f"/proj/f{s_idx}.py"}, repeated_body, cwd="/proj")
        # Orphan tool_result + unpaired tool_use
        rows.append({"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "ghost", "content": "orphan"}]}})
        rows.append({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "tool_use", "id": "dangling", "name": "Bash", "input": {"command": "pwd"}}]}})
        _write_jsonl(root / "claude" / f"s{s_idx:02d}.jsonl", rows)

    for s_idx in range(20):
        # 20 Codex sessions: 1 cat + 1 exact repeat cat -> 50% reusable!
        raw_text = "\n".join(f"line_{i:03d} = {i:03d}" for i in range(1, 21))
        rows = [
            {"type": "session_meta", "payload": {"cwd": "/proj"}},
            {"type": "response_item", "payload": {"type": "function_call", "name": "exec_command", "call_id": "c1", "arguments": json.dumps({"cmd": f"cat m{s_idx}.py"})}},
            {"type": "response_item", "payload": {"type": "function_call_output", "call_id": "c1", "output": raw_text}},
            {"type": "response_item", "payload": {"type": "function_call", "name": "exec_command", "call_id": "c2", "arguments": json.dumps({"cmd": f"cat m{s_idx}.py"})}},
            {"type": "response_item", "payload": {"type": "function_call_output", "call_id": "c2", "output": raw_text}},
        ]
        _write_jsonl(root / "codex" / f"2026/12/{s_idx:02d}.jsonl", rows)

    report, paths = oracle.analyze_folder(root)
    assert len(paths) == 40
    assert report["corpus"]["sessions"] == 40
    assert report["corpus"]["sessions_by_runtime"] == {"claude": 20, "codex": 20}
    assert report["corpus"]["skipped_unpaired"] == {"calls": 20, "results": 20}

    codex_raw = "\n".join(f"line_{i:03d} = {i:03d}" for i in range(1, 21))
    tok_codex = _tok(codex_raw)
    expected_total = 20 * 2 * tok_body + 20 * 2 * tok_codex
    expected_reuse = 20 * tok_body + 20 * tok_codex
    assert report["totals"]["total_tool_result_tokens"] == expected_total
    assert report["lever_3_proven_reuse"]["exact_repeat_tokens"] == expected_reuse
    assert report["lever_3_proven_reuse"]["reusable_pct"] == 50.0
    assert report["oracle_gate"]["supports_25pct_direct_2_3_5"] is True

    # Run full privacy self-check over all 40 files
    rendered = json.dumps(report, indent=2, ensure_ascii=True)
    oracle.privacy_self_check(rendered, report, paths)


def test_bash_edit_invalidation_and_gate_rejection_and_bad_inputs(tmp_path, capsys):
    """Bash sed -i invalidates reuse; low-headroom workload rejects 25% gate; bad inputs fail cleanly."""
    lines_a = [f"unique_alpha_line_{i:03d} = {i:03d}" for i in range(1, 21)]
    read_a = _numbered_read(lines_a, start=1)
    unique_bash = "z" * 3300  # 1000 tokens of non-reusable unique output

    rows = []
    rows += _claude_pair("c1", "Read", {"file_path": "/repo/mod.py"}, read_a, cwd="/repo")
    # In-place Bash edit MUST invalidate /repo/mod.py!
    rows += _claude_pair("c2", "Bash", {"command": "sed -i '' 's/alpha/beta/' mod.py"}, "", cwd="/repo")
    # Re-read after sed -i -> NOT reusable, blocked by edit!
    rows += _claude_pair("c3", "Read", {"file_path": "/repo/mod.py"}, read_a, cwd="/repo")
    rows += _claude_pair("c4", "Bash", {"command": "pytest tests/"}, unique_bash, cwd="/repo")

    folder = tmp_path / "reject_gate"
    _write_jsonl(folder / "s.jsonl", rows)
    report, _ = oracle.analyze_folder(folder)

    assert report["lever_3_proven_reuse"]["reusable_tokens"] == 0
    assert report["lever_3_proven_reuse"]["not_reusable_after_edit_calls"] == 1
    assert report["lever_3_proven_reuse"]["not_reusable_after_edit_tokens"] == _tok(read_a)
    assert report["oracle_gate"]["supports_25pct_direct_2_3_5"] is False
    assert report["oracle_gate"]["supports_25pct_with_lever_4"] is False

    # Empty folder and corrupt JSON must exit 2 without leaking private content or filenames
    empty_dir = tmp_path / "empty_dir"
    empty_dir.mkdir()
    assert oracle.main([str(empty_dir), "--json"]) == 2
    out, err = capsys.readouterr()
    assert "empty_dir" not in out + err
    assert json.loads(out)["error"] == "oracle analysis failed"

    bad_dir = tmp_path / "bad_json_dir"
    bad_dir.mkdir()
    (bad_dir / "secret-bad-file.jsonl").write_text("SECRET_CORRUPT_LINE_DO_NOT_LEAK\n", encoding="utf-8")
    assert oracle.main([str(bad_dir), "--json"]) == 2
    out, err = capsys.readouterr()
    assert "SECRET_CORRUPT_LINE_DO_NOT_LEAK" not in out + err
    assert "secret-bad-file" not in out + err
    assert json.loads(out)["error"] == "oracle analysis failed"

