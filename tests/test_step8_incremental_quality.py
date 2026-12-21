"""Known-bad controls for Speed Step 8: incremental quality evaluation."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import hook_quality_fast  # noqa: E402


def _line(rtype: str, *, inp: int = 100, cache_read: int = 80, tool: bool = False, err: bool = False, compact: bool = False) -> str:
    if compact:
        return json.dumps({"type": "system", "subtype": "compact_boundary"}) + "\n"
    if rtype == "assistant":
        content = [{"type": "text", "text": "working"}]
        if tool:
            content.append({"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "a.py"}})
        return json.dumps({
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": content,
                "usage": {"input_tokens": inp, "cache_read_input_tokens": cache_read, "cache_creation_input_tokens": 0},
            },
        }) + "\n"
    if err:
        return json.dumps({
            "type": "user",
            "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "is_error": True, "content": "fail"}]},
        }) + "\n"
    return json.dumps({"type": "user", "message": {"role": "user", "content": "hello"}}) + "\n"


def test_incremental_matches_full_parse_across_append_partial_rotate_replace_truncate(tmp_path):
    log = tmp_path / "sess.jsonl"
    log.write_text(_line("user") + _line("assistant", inp=500, cache_read=400, tool=True), encoding="utf-8")

    s1 = hook_quality_fast.scan_incremental(str(log))
    full1 = hook_quality_fast.scan_incremental(str(log), None)
    assert s1 == full1
    assert s1["total_entries"] == 2 and s1["tool_calls"] == 1

    # 1. Append complete lines + partial trailing line (no newline yet).
    partial = '{"type":"user","message":{"role":"user","content":"incomplete'
    with log.open("a", encoding="utf-8") as fh:
        fh.write(_line("user", err=True) + _line("system", compact=True) + partial)
    s2 = hook_quality_fast.scan_incremental(str(log), s1)
    full2 = hook_quality_fast.scan_incremental(str(log), None)
    assert s2 == full2
    assert s2["total_entries"] == 4 and s2["compactions"] == 1 and s2["error_results"] == 1
    assert s2["offset"] == log.stat().st_size - len(partial.encode("utf-8"))

    # Complete the partial line.
    with log.open("a", encoding="utf-8") as fh:
        fh.write('"}}\n')
    s3 = hook_quality_fast.scan_incremental(str(log), s2)
    full3 = hook_quality_fast.scan_incremental(str(log), None)
    assert s3 == full3
    assert s3["total_entries"] == 5

    # 2. Same-size replacement (anchor mismatch MUST trigger full rescan!).
    orig_bytes = log.read_bytes()
    # Replace content with same length but different compaction count.
    alt = (_line("system", compact=True) * 20).encode("utf-8")
    if len(alt) < len(orig_bytes):
        alt += b" " * (len(orig_bytes) - len(alt) - 1) + b"\n"
    else:
        # Build exact same length valid JSONL.
        base = _line("system", compact=True).encode("utf-8")
        reps = max(1, (len(orig_bytes) - 30) // len(base))
        pad_len = len(orig_bytes) - reps * len(base) - len(b'{"type":"user","p":""}\n')
        alt = base * reps + (b'{"type":"user","p":"' + b"x" * max(0, pad_len) + b'"}\n')
    log.write_bytes(alt)
    s4 = hook_quality_fast.scan_incremental(str(log), s3)
    full4 = hook_quality_fast.scan_incremental(str(log), None)
    assert s4 == full4
    assert s4["compactions"] >= 1

    # 3. Rotation (new inode via atomic replace).
    rotated = tmp_path / "sess.jsonl.new"
    rotated.write_text(_line("user") + _line("assistant", inp=1000, cache_read=900, tool=True), encoding="utf-8")
    os.replace(rotated, log)
    s5 = hook_quality_fast.scan_incremental(str(log), s4)
    full5 = hook_quality_fast.scan_incremental(str(log), None)
    assert s5 == full5
    assert s5["total_entries"] == 2 and s5["compactions"] == 0

    # 4. Truncation (smaller file).
    log.write_text(_line("user"), encoding="utf-8")
    s6 = hook_quality_fast.scan_incremental(str(log), s5)
    full6 = hook_quality_fast.scan_incremental(str(log), None)
    assert s6 == full6
    assert s6["total_entries"] == 1


def test_once_only_warning_on_low_score(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(tmp_path))
    log = tmp_path / "bad.jsonl"
    # Build a transcript whose canonical compute_quality_score drops below warn_threshold=85.
    lines = [_line("system", compact=True) for _ in range(5)]
    for _ in range(10):
        lines.append(_line("assistant", inp=10000, cache_read=0, tool=True))
        lines.append(_line("user", err=True))
    log.write_text("".join(lines), encoding="utf-8")

    r1 = hook_quality_fast.update_quality_cache("s-warn", str(log), warn=True, warn_threshold=85, quiet=True)
    out1 = capsys.readouterr().out
    assert r1["measured"] is True
    assert r1["score"] < 85
    assert "Quality " in out1

    # Second call within cooldown MUST NOT repeat warning.
    hook_quality_fast.update_quality_cache("s-warn", str(log), warn=True, warn_threshold=85, quiet=True)
    out2 = capsys.readouterr().out
    assert out2 == ""
