"""R7 snapshot validation and differential parity tests (small/large/unique-large)."""
from __future__ import annotations

import json
from pathlib import Path
import sys

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
BENCH = REPO / "scripts"
for _p in (SCRIPTS, BENCH):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import bench_hook_fixtures_r7 as r7f  # noqa: E402
import hook_quality_fast  # noqa: E402


def test_unique_large_fixture_has_non_repeating_lines_and_compaction(tmp_path):
    for rt, expected_lines in (("claude", 13000), ("codex", 13001), ("cursor", 4200)):
        p = tmp_path / f"u-{rt}.jsonl"
        r7f.write_transcript(p, "unique-large", runtime=rt)
        lines = p.read_text(encoding="utf-8").splitlines()
        assert len(lines) == expected_lines
        # Ensure records are genuinely unique (not repeated blocks).
        assert len(set(lines)) == len(lines), f"{rt} unique-large had duplicate lines"
        if rt == "claude":
            assert any("compact_boundary" in ln for ln in lines)


def test_incremental_scan_handles_zero_append_small_append_truncate_prefix_edit_and_partial(tmp_path):
    p = tmp_path / "t.jsonl"
    rec1 = json.dumps({"type": "user", "sessionId": "s1", "message": {"role": "user", "content": "hello"}})
    rec2 = json.dumps({"type": "assistant", "sessionId": "s1", "message": {"role": "assistant", "content": [{"type": "text", "text": "hi"}]}})
    p.write_text(rec1 + "\n", encoding="utf-8")

    st1 = hook_quality_fast.scan_incremental(str(p))
    assert st1["total_entries"] == 1 and st1["user_turns"] == 1

    # 0-byte append (unchanged)
    st_same = hook_quality_fast.scan_incremental(str(p), st1)
    assert st_same == st1

    # Partial trailing record: offset must NOT advance past incomplete JSON line.
    with p.open("ab") as fh:
        fh.write(b'{"type": "assistant", "partial": ')
    st_partial = hook_quality_fast.scan_incremental(str(p), st1)
    assert st_partial["offset"] == st1["offset"] and st_partial["total_entries"] == 1

    # Complete the record cleanly.
    p.write_text(rec1 + "\n" + rec2 + "\n", encoding="utf-8")
    st2 = hook_quality_fast.scan_incremental(str(p), st1)
    assert st2["total_entries"] == 2 and st2["assistant_turns"] == 1

    # Same-size prefix edit (anchor mismatch) must invalidate and rescan from 0.
    edited = rec1.replace("hello", "world") + "\n" + rec2 + "\n"
    assert len(edited.encode()) == p.stat().st_size
    p.write_text(edited, encoding="utf-8")
    st_edit = hook_quality_fast.scan_incremental(str(p), st2)
    assert st_edit["total_entries"] == 2 and st_edit["anchor"] != st2["anchor"]

    # Truncation must reset cleanly.
    p.write_text(rec1 + "\n", encoding="utf-8")
    st_trunc = hook_quality_fast.scan_incremental(str(p), st_edit)
    assert st_trunc["total_entries"] == 1 and st_trunc["assistant_turns"] == 0
