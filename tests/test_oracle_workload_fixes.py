"""Regression tests for Astra's oracle audit findings and new oracle measurements.

Every test here MUST FAIL on commit aee31253 (known-bad control) and PASS after
the fixes. All fixtures are synthetic and hand-computed independently of the
code under test.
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
    assert all(ord(ch) < 0x3040 for ch in text)
    return 0 if not text else max(1, math.ceil(len(text) / 3.3))


def _write_jsonl(path: Path, rows: list[dict]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as out:
        for row in rows:
            out.write(json.dumps(row) + "\n")
    return path


def _numbered(lines: list[str], start: int = 1) -> str:
    return "\n".join(f"{start + i:6d}\u2192{txt}" for i, txt in enumerate(lines))


def _claude_pair(
    call_id: str,
    name: str,
    args: dict,
    result: object,
    *,
    req_id: str = "",
    usage: dict | None = None,
    model: str = "",
    cwd: str = "/repo",
    is_error: bool = False,
    assistant_text: str = "",
    thinking_text: str = "",
) -> list[dict]:
    content: list[dict] = []
    if thinking_text:
        content.append({"type": "thinking", "thinking": thinking_text})
    if assistant_text:
        content.append({"type": "text", "text": assistant_text})
    content.append({"type": "tool_use", "id": call_id, "name": name, "input": args})
    asst_msg: dict = {"role": "assistant", "content": content}
    if req_id:
        asst_msg["id"] = req_id
    if model:
        asst_msg["model"] = model
    if usage is not None:
        asst_msg["usage"] = usage
    asst_row: dict = {"type": "assistant", "message": asst_msg, "cwd": cwd}
    if req_id:
        asst_row["requestId"] = req_id
    user_block: dict = {"type": "tool_result", "tool_use_id": call_id, "content": result}
    if is_error:
        user_block["is_error"] = True
    user_row: dict = {"type": "user", "cwd": cwd, "message": {"role": "user", "content": [user_block]}}
    return [asst_row, user_row]


def test_missing_reads_chained_sed_eof_stderr_and_multifile_cat(tmp_path):
    """Finding 1: 2,$p, chained sed, stderr redirection, multi-file cat map overlaps; ambiguous decline."""
    a_lines = [f"alpha_code_line_{i:02d} = {i:02d}" for i in range(1, 6)]
    b_lines = [f"bravo_code_line_{i:02d} = {i:02d}" for i in range(1, 4)]

    read_a = _numbered(a_lines, start=1)
    read_b = _numbered(b_lines, start=1)
    sed_eof = "\n".join(a_lines[1:])  # lines 2..5 via 2,$p
    sed_semi = "\n".join(a_lines[0:2] + a_lines[3:5])  # 1,2p;4,5p
    sed_dash_e = "\n".join(a_lines[0:2] + a_lines[3:5])  # -e 1,2p -e 4,5p
    sed_shell_chain = "\n".join(a_lines[0:2] + b_lines[0:2])  # sed 1,2p a && sed 1,2p b
    sed_stderr = "\n".join(a_lines[0:3])  # sed -n '1,3p' a.py 2>/dev/null
    cat_stderr = "\n".join(a_lines)  # cat a.py 2>&1
    cat_multi = "\n".join(a_lines + b_lines)  # cat a.py b.py

    rows: list[dict] = []
    # Initial reads establish a.py and b.py
    rows += _claude_pair("c1", "Read", {"file_path": "/repo/a.py"}, read_a)
    rows += _claude_pair("c2", "Read", {"file_path": "/repo/b.py"}, read_b)
    # 1. sed 2,$p
    rows += _claude_pair("c3", "Bash", {"command": "sed -n '2,$p' a.py"}, sed_eof)
    # 2. chained sed with ';'
    rows += _claude_pair("c4", "Bash", {"command": "sed -n '1,2p;4,5p' a.py"}, sed_semi)
    # 3. chained sed with multiple -e
    rows += _claude_pair("c5", "Bash", {"command": "sed -n -e '1,2p' -e '4,5p' a.py"}, sed_dash_e)
    # 4. shell-chained sed across two files
    rows += _claude_pair("c6", "Bash", {"command": "sed -n '1,2p' a.py && sed -n '1,2p' b.py"}, sed_shell_chain)
    # 5. stderr redirection on sed and cat
    rows += _claude_pair("c7", "Bash", {"command": "sed -n '1,3p' a.py 2>/dev/null"}, sed_stderr)
    rows += _claude_pair("c8", "Bash", {"command": "cat a.py 2>&1"}, cat_stderr)
    # 6. multi-file cat of known files
    rows += _claude_pair("c9", "Bash", {"command": "cat a.py b.py"}, cat_multi)
    # 7. Ambiguous cases MUST be declined and logged in read_mapping_coverage
    rows += _claude_pair("c10", "Bash", {"command": "sed 's/alpha/gamma/' a.py"}, "gamma_code_line_01 = 01")
    rows += _claude_pair("c11", "Bash", {"command": "cat unknown1.py unknown2.py"}, "u1\nu2\nu3")
    rows += _claude_pair("c12", "Bash", {"command": "tail -n 2 a.py"}, "\n".join(a_lines[3:]))

    _write_jsonl(tmp_path / "f1" / "s.jsonl", rows)
    report, paths = oracle.analyze_folder(tmp_path / "f1")

    expected_reuse = (
        _tok(sed_eof)
        + _tok(sed_semi)
        + _tok(sed_dash_e)
        + _tok(sed_shell_chain)
        + _tok(sed_stderr)
        + _tok(cat_stderr)
        + _tok(cat_multi)
    )
    l3 = report["lever_3_proven_reuse"]
    assert l3["reusable_calls"] == 7
    assert l3["reusable_tokens"] == expected_reuse

    cov = report["read_mapping_coverage"]
    assert cov["mapped_read_calls"] == 9  # c1..c9 mapped
    assert cov["unmapped_read_calls"] == 3  # c10..c12 declined
    assert cov["failure_reasons"]["sed_non_print_or_transform"]["calls"] == 1
    assert cov["failure_reasons"]["multi_file_ambiguous"]["calls"] == 1
    assert cov["failure_reasons"]["tail_from_eof_unknown_line"]["calls"] == 1
    oracle.privacy_self_check(json.dumps(report), report, paths)


def test_multifile_cat_before_read_resolves_prefix_overlap(tmp_path):
    """Finding 1b: multi-file cat BEFORE Read still proves overlap for first file and last full file."""
    a_lines = [f"first_file_line_{i:02d}" for i in range(1, 5)]
    b_lines = [f"second_file_line_{i:02d}" for i in range(1, 4)]
    cat_multi = "\n".join(a_lines + b_lines)
    read_a = _numbered(a_lines, start=1)
    read_b = _numbered(b_lines, start=1)

    rows: list[dict] = []
    rows += _claude_pair("c1", "Bash", {"command": "cat a.py b.py"}, cat_multi)
    rows += _claude_pair("c2", "Read", {"file_path": "/repo/a.py"}, read_a)
    rows += _claude_pair("c3", "Read", {"file_path": "/repo/b.py"}, read_b)

    _write_jsonl(tmp_path / "f1b" / "s.jsonl", rows)
    report, _ = oracle.analyze_folder(tmp_path / "f1b")
    l3 = report["lever_3_proven_reuse"]
    assert l3["reusable_calls"] == 2
    assert l3["reusable_tokens"] == _tok(read_a) + _tok(read_b)


def test_search_numbered_lines_reuse_bidirectional_and_only_matching_excluded(tmp_path):
    """Finding 2a: numbered rg hits join reuse history both ways; -o partial matches do not."""
    file_lines = [
        "def alpha():",
        "    return 101",
        "def beta():",
        "    return 202",
    ]
    rg_hit = "src/mod.py:1:def alpha():\nsrc/mod.py:2:    return 101"
    sed_1_2 = "def alpha():\n    return 101"
    rg_single_file = "3:def beta():\n4:    return 202"
    read_3_4 = _numbered(file_lines[2:4], start=3)
    rg_repeat = "src/mod.py:3:def beta():"
    rg_only_matching = "src/mod.py:1:alpha"

    rows: list[dict] = []
    # 1. rg with file:line:text -> subsequent sed -n '1,2p' earns overlap!
    rows += _claude_pair("c1", "Bash", {"command": "rg -n alpha src/mod.py"}, rg_hit)
    rows += _claude_pair("c2", "Bash", {"command": "sed -n '1,2p' src/mod.py"}, sed_1_2)
    # 2. single-file rg -n without filename prefix -> subsequent Read lines 3..4 earns overlap!
    rows += _claude_pair("c3", "Bash", {"command": "rg -n beta src/mod.py"}, rg_single_file)
    rows += _claude_pair("c4", "Read", {"file_path": "/repo/src/mod.py", "offset": 3, "limit": 2}, read_3_4)
    # 3. Read already active -> later rg hit on line 3 earns overlap on search output!
    rows += _claude_pair("c5", "Bash", {"command": "rg -n beta src/"}, rg_repeat)
    # 4. rg -o (--only-matching) is NOT a full line -> must NOT match or overwrite full line 1!
    rows += _claude_pair("c6", "Bash", {"command": "rg -n -o alpha src/mod.py"}, rg_only_matching)

    _write_jsonl(tmp_path / "f2a" / "s.jsonl", rows)
    report, _ = oracle.analyze_folder(tmp_path / "f2a")
    l3 = report["lever_3_proven_reuse"]
    assert l3["reusable_calls"] == 3  # c2, c4, c5
    assert l3["reusable_tokens"] == _tok(sed_1_2) + _tok(read_3_4) + _tok(rg_repeat)
    assert l3["search_overlap_calls"] == 1
    assert l3["search_overlap_tokens"] == _tok(rg_repeat)


def test_codex_exec_tool_normalization_and_result_mapping(tmp_path):
    """Finding 2b: Codex `exec` and `container.exec` normalize to Bash and map reads + JSON wrappers."""
    lines = [f"pub fn item_{i}() -> u32 {{ {i} }}" for i in range(1, 6)]
    full_body = "\n".join(lines)
    slice_body = "\n".join(lines[:3])
    json_ok_1 = json.dumps({"output": full_body, "metadata": {"exit_code": 0, "duration_seconds": 0.02}})
    json_ok_2 = json.dumps({"output": slice_body, "metadata": {"exit_code": 0, "duration_seconds": 0.01}})
    json_err = json.dumps({"output": full_body, "metadata": {"exit_code": 1, "duration_seconds": 0.01}})

    rows = [
        {"type": "session_meta", "payload": {"cwd": "/work/proj"}},
        # Codex `exec` with list argv
        {"type": "response_item", "payload": {
            "type": "function_call", "name": "exec", "call_id": "e1",
            "arguments": json.dumps({"cmd": ["bash", "-lc", "cat src/core.rs"]}),
        }},
        {"type": "response_item", "payload": {"type": "function_call_output", "call_id": "e1", "output": json_ok_1}},
        # Codex `container.exec` with string command
        {"type": "response_item", "payload": {
            "type": "function_call", "name": "container.exec", "call_id": "e2",
            "arguments": json.dumps({"command": "sed -n '1,3p' src/core.rs"}),
        }},
        {"type": "response_item", "payload": {"type": "function_call_output", "call_id": "e2", "output": json_ok_2}},
        # Codex `exec` failing with JSON exit_code=1 -> must NOT map or earn reuse!
        {"type": "response_item", "payload": {
            "type": "function_call", "name": "exec", "call_id": "e3",
            "arguments": json.dumps({"cmd": "cat src/core.rs"}),
        }},
        {"type": "response_item", "payload": {"type": "function_call_output", "call_id": "e3", "output": json_err}},
    ]
    log = _write_jsonl(tmp_path / "f2b" / "rollout.jsonl", rows)

    # Verify bench_replay.codex_input directly normalizes exec -> Bash
    host, events = replay.read_run(log)
    assert host == "codex"
    assert [c.name for start, c in events if start] == ["Bash", "Bash", "Bash"]

    report, _ = oracle.analyze_folder(tmp_path / "f2b")
    t = report["totals"]
    assert "exec" not in t["by_tool"]
    assert t["by_tool"]["Bash"]["calls"] == 3
    assert t["by_bash_family"]["cat"]["calls"] == 2
    assert t["by_bash_family"]["sed"]["calls"] == 1
    assert t["by_read_extension"][".rs"]["calls"] == 2  # e1 and e2 only; e3 failed!
    assert report["lever_3_proven_reuse"]["reusable_calls"] == 1
    assert report["lever_3_proven_reuse"]["reusable_tokens"] == _tok(slice_body)
    assert report["read_mapping_coverage"]["failure_reasons"]["nonzero_exit"]["calls"] == 1


def test_false_reuse_nonzero_exit_without_colon_and_changed_reminder(tmp_path):
    """Finding 3: `Process exited with code 1` rejected; changed reminder/wrapper not credited."""
    err_wrapped = (
        "Chunk ID: ch1\nWall time: 0.01 seconds\n"
        "Process exited with code 1\nOutput:\n"
        "cat: missing.py: No such file or directory"
    )
    # A 2-token repeated line followed by a changed ~22-token system reminder
    line_only = "     1\u2192x"
    rem_1 = "\n<system-reminder>First reminder payload with extra words to inflate size.</system-reminder>"
    rem_2 = "\n<system-reminder>Changed second reminder payload with different words here.</system-reminder>"
    read_1 = line_only + rem_1
    read_2 = line_only + rem_2
    assert _tok(line_only) <= 3
    assert _tok(read_2) >= 20

    # Session A (Codex): nonzero wrapper without colon must NOT become file content
    rows_codex = [
        {"type": "session_meta", "payload": {"cwd": "/repo"}},
        {"type": "response_item", "payload": {
            "type": "function_call", "name": "exec_command", "call_id": "k1",
            "arguments": json.dumps({"cmd": "cat missing.py"}),
        }},
        {"type": "response_item", "payload": {"type": "function_call_output", "call_id": "k1", "output": err_wrapped}},
        {"type": "response_item", "payload": {
            "type": "function_call", "name": "exec_command", "call_id": "k2",
            "arguments": json.dumps({"cmd": "cat missing.py"}),
        }},
        {"type": "response_item", "payload": {"type": "function_call_output", "call_id": "k2", "output": err_wrapped}},
    ]
    _write_jsonl(tmp_path / "f3a" / "codex.jsonl", rows_codex)
    rep_a, _ = oracle.analyze_folder(tmp_path / "f3a")
    assert rep_a["totals"]["by_read_extension"] == {}
    assert rep_a["lever_3_proven_reuse"]["reusable_calls"] == 0
    assert rep_a["lever_3_proven_reuse"]["reusable_tokens"] == 0
    assert rep_a["read_mapping_coverage"]["failure_reasons"]["nonzero_exit"]["calls"] == 2

    # Session B (Claude): repeated 2-token line + changed reminder earns ONLY the line's tokens, not 24!
    rows_claude: list[dict] = []
    rows_claude += _claude_pair("c1", "Read", {"file_path": "/repo/tiny.py", "offset": 1, "limit": 1}, read_1)
    rows_claude += _claude_pair("c2", "Read", {"file_path": "/repo/tiny.py", "offset": 1, "limit": 1}, read_2)
    _write_jsonl(tmp_path / "f3b" / "claude.jsonl", rows_claude)
    rep_b, _ = oracle.analyze_folder(tmp_path / "f3b")
    l3_b = rep_b["lever_3_proven_reuse"]
    assert l3_b["reusable_calls"] == 1
    # Delivered output after removing matched line_only is rem_2 -> savings = tok(read_2) - tok(rem_2)
    expected_saved = _tok(read_2) - _tok(rem_2)
    assert expected_saved <= 4
    assert l3_b["reusable_tokens"] == expected_saved
    assert l3_b["reusable_tokens"] < 10  # Definitely NOT 24!


def test_false_read_planning_disjoint_ranges_zero_avoidable(tmp_path):
    """Finding 4: disjoint ranges (lines 1-2 then line 6) earn ZERO Lever 2 avoidable tokens."""
    long_line_1 = "a" * 2100
    long_line_2 = "b" * 2100
    read_1_2 = _numbered([long_line_1, long_line_2], start=1)
    assert len(read_1_2) >= 4000
    read_6 = _numbered(["short_line_six"], start=6)

    rows: list[dict] = []
    rows += _claude_pair("c1", "Read", {"file_path": "/repo/wide.py", "offset": 1, "limit": 2}, read_1_2)
    rows += _claude_pair("c2", "Read", {"file_path": "/repo/wide.py", "offset": 6, "limit": 1}, read_6)
    _write_jsonl(tmp_path / "f4" / "s.jsonl", rows)

    report, _ = oracle.analyze_folder(tmp_path / "f4")
    l2 = report["lever_2_read_planning"]
    assert l2["oversized_followed_narrow_calls"] == 0
    assert l2["oversized_excess_tokens"] == 0
    assert l2["combined_avoidable_tokens"] == 0
    assert l2["is_heuristic_candidate_pool"] is True
    assert l2["proven_avoidable_tokens"] == 0


def test_overlapping_savings_span_union_and_single_owner(tmp_path):
    """Finding 5: overlapping Lever 3 + Lever 5 (and Lever 2 + Lever 3) use span union, never double-count."""
    # Part A: Search output with 4 repeated-prefix lines; 2 of them already read earlier (L3),
    # plus 2 new lines in the same file (L5 can only group the remaining 2 lines!).
    file_lines = [f"def handler_{i:02d}(payload_value): return payload_value + {i:02d}" for i in range(1, 5)]
    read_1_2 = _numbered(file_lines[:2], start=1)
    search_raw = (
        f"src/deep/package/service/handler_module.py:1:{file_lines[0]}\n"
        f"src/deep/package/service/handler_module.py:2:{file_lines[1]}\n"
        f"src/deep/package/service/handler_module.py:3:{file_lines[2]}\n"
        f"src/deep/package/service/handler_module.py:4:{file_lines[3]}\n"
    )
    # After L3 removes lines 1..2, remaining text is lines 3..4:
    rem_after_l3 = (
        f"src/deep/package/service/handler_module.py:3:{file_lines[2]}\n"
        f"src/deep/package/service/handler_module.py:4:{file_lines[3]}\n"
    )
    # L5 grouping on ONLY remaining lines 3..4:
    rem_after_l3_l5 = (
        "@2 src/deep/package/service/handler_module.py\n"
        f":3:{file_lines[2]}\n"
        f":4:{file_lines[3]}\n"
    )
    assert oracle.decode_adjacent_runs(rem_after_l3_l5) == rem_after_l3

    # Also test a case where ALL 4 lines of a search were already read (L3 removes 100%, L5 owned = 0!)
    read_3_4 = _numbered(file_lines[2:4], start=3)

    rows: list[dict] = []
    rows += _claude_pair("c1", "Read", {"file_path": "/repo/src/deep/package/service/handler_module.py", "offset": 1, "limit": 2}, read_1_2)
    rows += _claude_pair("c2", "Grep", {"pattern": "handler"}, search_raw)
    rows += _claude_pair("c3", "Read", {"file_path": "/repo/src/deep/package/service/handler_module.py", "offset": 3, "limit": 2}, read_3_4)
    rows += _claude_pair("c4", "Grep", {"pattern": "handler"}, search_raw)  # all 4 lines already active!

    _write_jsonl(tmp_path / "f5" / "s.jsonl", rows)
    report, _ = oracle.analyze_folder(tmp_path / "f5")

    su = report["span_union_savings"]
    tok_search = _tok(search_raw)
    expected_c2_l3 = tok_search - _tok(rem_after_l3)
    expected_c2_l5 = _tok(rem_after_l3) - _tok(rem_after_l3_l5)
    # On c3: lines 3..4 were just added by c2's search hits! So c3 is 100% L3 reuse!
    expected_c3_l3 = _tok(read_3_4)
    # On c4: all 4 lines already active -> L3 owns 100% (tok_search), L5 owns 0!
    expected_c4_l3 = tok_search
    expected_c4_l5 = 0

    assert su["lever_3_owned_tokens"] == expected_c2_l3 + expected_c3_l3 + expected_c4_l3
    assert su["lever_5_owned_tokens"] == expected_c2_l5 + expected_c4_l5
    assert su["proven_3_5_union_tokens"] == su["lever_3_owned_tokens"] + su["lever_5_owned_tokens"]
    assert su["naive_overlap_eliminated_tokens"] > 0
    assert report["oracle_gate"]["proven_3_5_ceiling_tokens"] == su["proven_3_5_union_tokens"]
    assert report["oracle_gate"]["direct_2_3_5_ceiling_tokens"] == su["combined_2_3_5_union_tokens"]

    # Part B: Lever 2 + Lever 3 overlapping on the SAME lines of a 25-line read MUST NOT double-count below cap.
    # Pre-read lines 11..20 (10 lines), then full-read lines 1..25 (25 lines), then Edit lines 1..5 (5 lines = 20% <= 25%).
    # L3 owns lines 11..20 (10 lines); L2 claims lines 6..25 (20 lines) -> overlap on lines 11..20!
    # Old code: min(tok(25), tok(10) + tok(20)) = tok(25) (falsely claimed edited lines 1..5 were removable!).
    # Span union: removes lines 6..25 ONCE, leaving edited lines 1..5 intact!
    doc_lines = [f"statement_row_{i:02d} = compute_value({i:02d})" for i in range(1, 26)]
    pre_11_20 = _numbered(doc_lines[10:20], start=11)
    full_1_25 = _numbered(doc_lines, start=1)
    kept_1_5 = "\n".join(full_1_25.splitlines()[:5]) + "\n"
    rows_b: list[dict] = []
    rows_b += _claude_pair("b1", "Read", {"file_path": "/repo/doc.py", "offset": 11, "limit": 10}, pre_11_20)
    rows_b += _claude_pair("b2", "Read", {"file_path": "/repo/doc.py"}, full_1_25)
    rows_b += _claude_pair(
        "b3", "Edit",
        {"file_path": "/repo/doc.py", "old_string": "\n".join(doc_lines[:5]), "new_string": "updated = 1"},
        "OK",
    )
    _write_jsonl(tmp_path / "f5b" / "s.jsonl", rows_b)
    rep_b, _ = oracle.analyze_folder(tmp_path / "f5b")
    su_b = rep_b["span_union_savings"]
    expected_union = _tok(full_1_25) - _tok(kept_1_5)
    assert su_b["combined_2_3_5_union_tokens"] == expected_union
    assert su_b["combined_2_3_5_union_tokens"] < _tok(full_1_25)  # Edited lines 1..5 are NOT removed!
    assert su_b["lever_3_owned_tokens"] + su_b["lever_2_owned_tokens"] == expected_union
    assert su_b["naive_overlap_eliminated_tokens"] > 0


def test_compaction_vs_partial_eviction_separation_and_delayed_rereads(tmp_path):
    """Finding 6: microcompact / clear_tool_uses separated from full compaction; delayed rereads >10 tracked."""
    body_a = _numbered([f"alpha_{i:02d}" for i in range(1, 6)], start=1)
    body_b = _numbered([f"bravo_{i:02d}" for i in range(1, 6)], start=1)
    rows: list[dict] = []
    rows += _claude_pair("c1", "Read", {"file_path": "/repo/a.py"}, body_a)
    # Partial eviction #1: microcompact_boundary
    rows.append({"type": "system", "subtype": "microcompact_boundary", "uuid": "mc-1"})
    rows += _claude_pair("c2", "Read", {"file_path": "/repo/a.py"}, body_a)
    # Partial eviction #2: context_management clear_tool_uses
    rows.append({
        "type": "assistant",
        "requestId": "req-evict",
        "message": {
            "id": "msg-evict",
            "role": "assistant",
            "content": [{"type": "text", "text": "continuing"}],
            "context_management": {
                "applied_edits": [{"type": "clear_tool_uses_20250919", "cleared_tool_uses": 2, "cleared_input_tokens": 500}],
            },
        },
    })
    rows += _claude_pair("c3", "Read", {"file_path": "/repo/b.py"}, body_b)
    # Full compaction boundary + paired summary (counts as 1 full compaction)
    rows.append({"type": "system", "subtype": "compact_boundary", "uuid": "cb-1"})
    rows.append({"type": "user", "isCompactSummary": True, "uuid": "cs-1", "message": {"role": "user", "content": "Summary"}})
    # 11 filler calls (so the reread at call 12 is BEYOND the 10-call window!)
    for k in range(1, 12):
        rows += _claude_pair(f"f{k}", "Bash", {"command": "pwd"}, "/repo")
    rows += _claude_pair("c_late", "Read", {"file_path": "/repo/b.py"}, body_b)

    _write_jsonl(tmp_path / "f6" / "s.jsonl", rows)
    report, _ = oracle.analyze_folder(tmp_path / "f6")

    l4 = report["lever_4_compaction_rereads"]
    assert l4["full_compaction_count"] == 1
    assert l4["compaction_count"] == 1
    assert l4["partial_eviction_count"] == 2
    assert l4["total_boundary_count"] == 3
    assert l4["by_boundary_type"]["full_compaction"] == 1
    assert l4["by_boundary_type"]["microcompact"] == 1
    assert l4["by_boundary_type"]["context_edit_clear_tool_uses"] == 1
    assert l4["rereads_within_10_calls"] == 0
    assert l4["rereads_after_full_compaction"] == 1
    assert l4["reread_tokens_after_full_compaction"] == _tok(body_b)
    assert l4["rereads_after_partial_eviction"] == 1
    assert l4["reread_tokens_after_partial_eviction"] == _tok(body_a)


def test_codex_disjoint_billing_no_double_count_and_5m_1h_model_cards(tmp_path):
    """Finding 7: Codex fresh input = 900 (1,470 units vs 2,670); 5m vs 1h writes + per-request cards."""
    # Session 1: Astra's exact Codex fixture (2,100 total input, 1,200 cached, 90 output)
    codex_rows = [
        {"type": "session_meta", "payload": {"cwd": "/work/proj", "model": "gpt-5.4"}},
        {"type": "response_item", "payload": {"type": "function_call", "name": "exec_command", "call_id": "k1", "arguments": json.dumps({"cmd": "pwd"})}},
        {"type": "response_item", "payload": {"type": "function_call_output", "call_id": "k1", "output": "/work/proj"}},
        {"type": "event_msg", "payload": {"type": "token_count", "info": {
            "last_token_usage": {"input_tokens": 1200, "cached_input_tokens": 800, "output_tokens": 50},
            "total_token_usage": {"input_tokens": 1200, "cached_input_tokens": 800, "output_tokens": 50},
        }}},
        {"type": "response_item", "payload": {"type": "function_call", "name": "exec_command", "call_id": "k2", "arguments": json.dumps({"cmd": "pwd"})}},
        {"type": "response_item", "payload": {"type": "function_call_output", "call_id": "k2", "output": "/work/proj"}},
        {"type": "event_msg", "payload": {"type": "token_count", "info": {
            "last_token_usage": {"input_tokens": 900, "cached_input_tokens": 400, "output_tokens": 40},
            "total_token_usage": {"input_tokens": 2100, "cached_input_tokens": 1200, "output_tokens": 90},
        }}},
    ]
    _write_jsonl(tmp_path / "f7_codex" / "rollout.jsonl", codex_rows)
    rep_codex, _ = oracle.analyze_folder(tmp_path / "f7_codex")

    # Existing raw metric preserved alongside disjoint fresh_input
    assert rep_codex["lever_1_lazy_context"]["input_tokens"] == 2100
    assert rep_codex["lever_1_lazy_context"]["fresh_input_tokens"] == 900
    bill_c = rep_codex["billing"]
    assert bill_c["disjoint_tokens"]["fresh_input"] == 900
    assert bill_c["disjoint_tokens"]["cache_read"] == 1200
    assert bill_c["disjoint_tokens"]["output"] == 90
    # 900*1 + 1200*0.1 + 90*5 = 900 + 120 + 450 = 1470.0 (NOT 2670.0!)
    assert bill_c["reference_units"]["total"] == 1470.0
    assert bill_c["by_runtime"]["codex"]["fresh_input"] == 900
    assert bill_c["by_runtime"]["codex"]["reference_units"] == 1470.0

    # Session 2: Claude 5m vs 1h cache writes + exact Opus card + unknown model stays unpriced
    claude_rows: list[dict] = []
    claude_rows += _claude_pair(
        "c1", "Bash", {"command": "pwd"}, "/repo",
        req_id="req-1", model="claude-opus-4-6",
        usage={
            "input_tokens": 100,
            "cache_read_input_tokens": 5000,
            "cache_creation_input_tokens": 3000,
            "cache_creation": {
                "ephemeral_5m_input_tokens": 1000,
                "ephemeral_1h_input_tokens": 2000,
            },
            "output_tokens": 50,
        },
    )
    claude_rows += _claude_pair(
        "c2", "Bash", {"command": "pwd"}, "/repo",
        req_id="req-2", model="mystery-unlisted-model-99",
        usage={
            "input_tokens": 200,
            "cache_read_input_tokens": 1000,
            "cache_creation_input_tokens": 0,
            "output_tokens": 20,
        },
    )
    _write_jsonl(tmp_path / "f7_claude" / "s.jsonl", claude_rows)
    rep_cl, _ = oracle.analyze_folder(tmp_path / "f7_claude")
    bill_cl = rep_cl["billing"]
    dt = bill_cl["disjoint_tokens"]
    assert dt["fresh_input"] == 300
    assert dt["cache_read"] == 6000
    assert dt["cache_write_5m"] == 1000
    assert dt["cache_write_1h"] == 2000
    assert dt["output"] == 70
    # req-1 ref units: 100*1 + 1000*1.25 + 2000*2.0 + 5000*0.1 + 50*5 = 6100.0
    # req-2 ref units: 200*1 + 1000*0.1 + 20*5 = 400.0 -> total 6500.0
    assert bill_cl["reference_units"]["total"] == 6500.0
    assert bill_cl["by_ttl"]["5m_explicit"] == 1000
    assert bill_cl["by_ttl"]["1h_explicit"] == 2000
    # Exact card pricing: req-1 priced on Opus (100 + 1250 + 4000 + 500 + 250 = 6100.0), req-2 unpriced!
    mcp = bill_cl["model_card_pricing"]
    assert mcp["priced_requests"] == 1
    assert mcp["unpriced_requests"] == 1
    assert mcp["unpriced_tokens"] == 1220
    assert mcp["units_total"] == 6100.0
    assert bill_cl["by_request_class"]["first_turn"]["requests"] == 1
    assert bill_cl["context_size"]["requests"] == 2


def test_prefix_dedup_system_init_once_and_request_weighted_mean(tmp_path):
    """Finding 8: system-init counted once (not twice); later injections separated; request-weighted mean."""
    sys_init = "You are a helpful coding assistant."  # 35 chars -> ceil(35/3.3) = 11 tokens
    tok_init = _tok(sys_init)
    later_hook = "Hook injected mid-session reminder text for this single prompt."
    tok_hook = _tok(later_hook)

    # Session A: 1 API request, prefix = sys_init (11 tok), plus 1 mid-session UserPromptSubmit hook
    rows_a: list[dict] = [
        {"type": "system", "subtype": "init", "system": sys_init},
        *_claude_pair("a1", "Bash", {"command": "pwd"}, "/repo", req_id="ra-1",
                      usage={"input_tokens": 50, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 0, "output_tokens": 10}),
        {"type": "attachment", "attachment": {"type": "hook_additional_context", "hookEvent": "UserPromptSubmit", "content": later_hook}},
    ]
    # Session B: 3 API requests, prefix = 3x longer string
    sys_b = "B" * 99  # 30 tokens
    tok_b = _tok(sys_b)
    rows_b: list[dict] = [
        {"type": "system", "subtype": "init", "system": sys_b},
    ]
    for k in range(1, 4):
        rows_b += _claude_pair(f"b{k}", "Bash", {"command": "pwd"}, "/repo", req_id=f"rb-{k}",
                               usage={"input_tokens": 50, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 0, "output_tokens": 10})

    _write_jsonl(tmp_path / "f8" / "a.jsonl", rows_a)
    _write_jsonl(tmp_path / "f8" / "b.jsonl", rows_b)
    report, _ = oracle.analyze_folder(tmp_path / "f8")

    l1 = report["lever_1_lazy_context"]
    # Session A prefix MUST be tok_init (counted ONCE, not 2*tok_init, and without later_hook!)
    assert l1["system_tool_prefix_total"] == tok_init + tok_b
    assert l1["later_injection_tokens_total"] == tok_hook
    # Request-weighted mean: (1 * tok_init + 3 * tok_b) / 4
    expected_rw = round((1 * tok_init + 3 * tok_b) / 4.0, 2)
    assert l1["request_weighted_prefix_mean"] == expected_rw
    assert l1["requests_with_prefix_metadata"] == 4


def test_request_level_context_attribution_aggregate_only(tmp_path):
    """New feature: request-level context attribution (tool results, assistant text, user, injections, prefix)."""
    sys_init = "P" * 330  # 100 tok
    user_txt = "U" * 165  # 50 tok
    asst_txt = "A" * 198  # 60 tok
    hidden_thinking = "T" * 3300  # 1000 tok — MUST be excluded from visible assistant_text carry!
    tool_res = "R" * 660  # 200 tok
    reminder = "<system-reminder>" + ("I" * 100) + "</system-reminder>"
    tool_res_with_rem = tool_res + "\n" + reminder

    rows: list[dict] = [
        {"type": "system", "subtype": "init", "system": sys_init},
        {"type": "user", "message": {"role": "user", "content": user_txt}},
        # Turn 1: carries prefix (100) + user (50) + unlogged prefix (850) -> cache_read = 1000
        *_claude_pair(
            "c1", "Bash", {"command": "pwd"}, tool_res_with_rem,
            req_id="req-1", model="claude-opus-4-6",
            assistant_text=asst_txt, thinking_text=hidden_thinking,
            usage={"input_tokens": 50, "cache_read_input_tokens": 1000, "cache_creation_input_tokens": 0, "output_tokens": 80},
        ),
        # Turn 2: now carries prefix + user + assistant_text (visible only!) + tool_calls + tool_results + reminder injection
        *_claude_pair(
            "c2", "Bash", {"command": "pwd"}, "ok",
            req_id="req-2", model="claude-opus-4-6",
            usage={"input_tokens": 20, "cache_read_input_tokens": 2000, "cache_creation_input_tokens": 0, "output_tokens": 10},
        ),
    ]

    _write_jsonl(tmp_path / "ctx" / "s.jsonl", rows)
    report, paths = oracle.analyze_folder(tmp_path / "ctx")
    ca = report["context_attribution"]

    assert ca["requests_with_cache_read"] == 2
    assert ca["total_cache_read_tokens"] == 3000
    attr = ca["attributed_cache_read"]
    assert sum(v["tokens"] for v in attr.values()) == 3000
    # Prefix seen on both req-1 and req-2 = 200 tok
    assert attr["prefix"]["tokens"] == 200
    # User seen on both req-1 and req-2 = 100 tok
    assert attr["user"]["tokens"] == 100
    # Visible assistant text seen on req-2 ONLY (60 tok), hidden thinking (1000 tok) MUST NOT be counted!
    assert attr["assistant_text"]["tokens"] == 60
    # Tool result (excluding reminder) seen on req-2 = 200 tok
    assert attr["tool_results"]["tokens"] == _tok(tool_res)
    # Reminder injection separated into injections on req-2
    assert attr["injections"]["tokens"] == _tok(reminder)
    # Remaining unlogged system prompt / history explicitly in unattributed
    assert attr["unattributed"]["tokens"] > 0
    oracle.privacy_self_check(json.dumps(report), report, paths)


def test_persistence_weighted_value_same_batch_eviction_rebuilds_and_debits(tmp_path):
    """New feature: persistence value (arrival write class + later cache hits + rebuilds, stop at eviction, same-batch excluded, debits)."""
    body = _numbered([f"line_{i:02d}_value_here" for i in range(1, 11)], start=1)
    tok_body = _tok(body)  # exact hand-computed tokens

    rows: list[dict] = [
        # Batch 1: TWO identical parallel Read calls in ONE assistant message (same batch!)
        # c1_b MUST NOT claim Lever 3 reuse from c1_a because c1_a wasn't delivered before c1_b was issued!
        {
            "type": "assistant", "requestId": "req-batch-1", "cwd": "/repo",
            "message": {
                "id": "msg-b1", "role": "assistant", "model": "claude-opus-4-6",
                "content": [
                    {"type": "tool_use", "id": "c1_a", "name": "Read", "input": {"file_path": "/repo/app.py"}},
                    {"type": "tool_use", "id": "c1_b", "name": "Read", "input": {"file_path": "/repo/app.py"}},
                ],
                "usage": {"input_tokens": 100, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0, "output_tokens": 20},
            },
        },
        {
            "type": "user", "cwd": "/repo",
            "message": {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "c1_a", "content": body},
                    {"type": "tool_result", "tool_use_id": "c1_b", "content": body},
                ],
            },
        },
        # Sequential call c2: repeats app.py AFTER Batch 1 was delivered -> PROVEN reuse!
        *_claude_pair(
            "c2", "Read", {"file_path": "/repo/app.py"}, body,
            req_id="req-2", model="claude-opus-4-6",
            usage={"input_tokens": 50, "cache_read_input_tokens": 500, "cache_creation_input_tokens": 0, "output_tokens": 10},
        ),
        # Arrival request for c2's result (req-3): writes at 1h TTL (2.0x)
        *_claude_pair(
            "c3", "Bash", {"command": "pwd"}, "/repo",
            req_id="req-3", model="claude-opus-4-6",
            usage={
                "input_tokens": 10,
                "cache_read_input_tokens": 500,
                "cache_creation_input_tokens": 400,
                "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 400},
                "output_tokens": 10,
            },
        ),
        # Later hit 1 (req-4): warm cache hit (0.1x)
        *_claude_pair(
            "c4", "Bash", {"command": "pwd"}, "/repo",
            req_id="req-4", model="claude-opus-4-6",
            usage={"input_tokens": 10, "cache_read_input_tokens": 900, "cache_creation_input_tokens": 0, "output_tokens": 10},
        ),
        # Later hit 2 (req-5): cache miss rebuild (cache_read=0, 5m write=950 >= tok_body -> 1.25x!)
        *_claude_pair(
            "c5", "Bash", {"command": "pwd"}, "/repo",
            req_id="req-5", model="claude-opus-4-6",
            usage={
                "input_tokens": 10,
                "cache_read_input_tokens": 0,
                "cache_creation_input_tokens": 950,
                "cache_creation": {"ephemeral_5m_input_tokens": 950, "ephemeral_1h_input_tokens": 0},
                "output_tokens": 10,
            },
        ),
        # Later hit 3 (req-6): warm cache hit (0.1x)
        *_claude_pair(
            "c6", "Bash", {"command": "pwd"}, "/repo",
            req_id="req-6", model="claude-opus-4-6",
            usage={"input_tokens": 10, "cache_read_input_tokens": 960, "cache_creation_input_tokens": 0, "output_tokens": 10},
        ),
        # Partial eviction boundary! Persistence MUST stop here!
        {"type": "system", "subtype": "microcompact_boundary", "uuid": "mc-stop"},
        # Post-eviction requests (req-7, req-8): MUST NOT add hits to c2!
        *_claude_pair(
            "c7", "Bash", {"command": "pwd"}, "/repo",
            req_id="req-7", model="claude-opus-4-6",
            usage={"input_tokens": 10, "cache_read_input_tokens": 400, "cache_creation_input_tokens": 0, "output_tokens": 10},
        ),
        # Expansion debit call (measure.py expand): debits its arrival cost!
        *_claude_pair(
            "c8", "Bash", {"command": "python3 skills/token-optimizer/scripts/measure.py expand call_abc --session s1"}, "expanded_text_here",
            req_id="req-8", model="claude-opus-4-6",
            usage={"input_tokens": 10, "cache_read_input_tokens": 420, "cache_creation_input_tokens": 0, "output_tokens": 10},
        ),
        # Final request after expansion (so expansion arrives at req-9)
        {
            "type": "assistant", "requestId": "req-9", "cwd": "/repo",
            "message": {
                "id": "msg-9", "role": "assistant", "model": "claude-opus-4-6",
                "content": [{"type": "text", "text": "done"}],
                "usage": {"input_tokens": 20, "cache_read_input_tokens": 440, "cache_creation_input_tokens": 0, "output_tokens": 10},
            },
        },
    ]

    _write_jsonl(tmp_path / "pers" / "s.jsonl", rows)
    report, _ = oracle.analyze_folder(tmp_path / "pers")

    l3 = report["lever_3_proven_reuse"]
    assert l3["reusable_calls"] == 1  # ONLY c2! c1_b excluded as same-batch!
    assert l3["reusable_tokens"] == tok_body
    assert l3["same_batch_excluded_calls"] == 1
    assert l3["same_batch_excluded_tokens"] == tok_body

    pv = report["persistence_value"]
    l3_pv = pv["by_lever"]["lever_3_proven_reuse"]
    # Arrival at req-3 (1h write = 2.0x)
    expected_arrival = round(tok_body * 2.0, 2)
    # Later hits before microcompact: req-4 (0.1x) + req-5 (rebuild 5m = 1.25x) + req-6 (0.1x) = 1.45x
    expected_later = round(tok_body * (0.1 + 1.25 + 0.1), 2)
    assert l3_pv["removed_tokens"] == tok_body
    assert l3_pv["later_cache_hit_tokens"] == tok_body * 3
    assert l3_pv["rebuild_hit_turns"] == 1
    assert l3_pv["arrival_units"] == expected_arrival
    assert l3_pv["later_hit_units"] == expected_later
    assert l3_pv["gross_persistence_units"] == round(expected_arrival + expected_later, 2)
    assert pv["survival_duration"]["stopped_by_partial_eviction"] >= 1
    # Expansion debit recorded
    exp_tok = _tok("expanded_text_here")
    assert pv["debits"]["expansion_calls"] == 1
    assert pv["debits"]["expansion_tokens"] == exp_tok
    assert pv["debits"]["expansion_units"] == round(exp_tok * 1.0, 2)
    assert l3_pv["net_persistence_units"] == round(l3_pv["gross_persistence_units"] - pv["debits"]["expansion_units"], 2)


def test_privacy_self_check_on_all_new_report_sections_and_cli_format(tmp_path):
    """Privacy gate: new billing/context/persistence/coverage sections + text CLI emit zero secrets/paths."""
    secret_long = "CONFIDENTIAL_PROJECT_TOKEN_9876543210_ALPHA_BETA_GAMMA_DELTA_SECRET"
    secret_model = f"custom/{secret_long}"
    rows: list[dict] = [
        {"type": "system", "subtype": "init", "system": f"Private instructions {secret_long}"},
        {"type": "user", "message": {"role": "user", "content": f"Inspect /secret/dir/{secret_long}.py"}},
        *_claude_pair(
            "c1", "Read", {"file_path": f"/secret/dir/{secret_long}.py"}, _numbered([secret_long, "y = 2"]),
            req_id="r1", model=secret_model,
            usage={"input_tokens": 100, "cache_read_input_tokens": 500, "cache_creation_input_tokens": 200, "output_tokens": 30},
        ),
        *_claude_pair(
            "c2", "Bash", {"command": f"sed -n '1,2p' /secret/dir/{secret_long}.py 2>/dev/null"}, f"{secret_long}\ny = 2",
            req_id="r2", model="claude-opus-4-6",
            usage={"input_tokens": 50, "cache_read_input_tokens": 800, "cache_creation_input_tokens": 0, "output_tokens": 20},
        ),
    ]
    folder = tmp_path / "priv_new"
    _write_jsonl(folder / "secret_session.jsonl", rows)

    for extra_args in ([], ["--json"]):
        proc = subprocess.run(
            [sys.executable, str(REPO / "scripts" / "oracle_workload.py"), str(folder), *extra_args],
            capture_output=True, text=True, check=False,
        )
        assert proc.returncode == 0, proc.stderr + proc.stdout
        assert secret_long not in proc.stdout + proc.stderr
        assert secret_long[:41] not in proc.stdout + proc.stderr
        assert "secret_session" not in proc.stdout + proc.stderr
        assert "/" not in proc.stdout and "\\" not in proc.stdout
        if extra_args:
            data = json.loads(proc.stdout)
            assert data["privacy_self_check"] == "passed"
            assert "other_model" in data["billing"]["by_model"]
            assert "claude-opus-4-6" in data["billing"]["by_model"]
