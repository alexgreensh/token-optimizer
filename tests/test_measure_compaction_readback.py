"""The count of extra requests after a compaction, on transcripts with a known answer."""
import json
import random
import runpy
from pathlib import Path

import pytest

TOOL = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/measure_compaction_readback.py"))
MODEL = "claude-opus-5-6"


def session(folder, after, quiet=0, always=0, trigger="auto"):
    """45 requests, a compaction, 45 more. `after` look-backs follow the compaction, `quiet`
    follow the point 40 requests before it, and `always` happen in every stretch of 20."""
    rows = []

    def request(command, tool="Bash"):
        key = str(len(rows))
        given = {"command": command} if tool == "Bash" else {"file_path": command}
        row = {"type": "assistant", "requestId": key, "message": {"model": MODEL, "content": [
            {"type": "tool_use", "id": key, "name": tool, "input": given}]}}
        rows.extend([row, row])  # a request is written to the transcript in several lines

    def stretch(look_backs, edits=0):
        for n in range(20):
            if n < look_backs:
                request("python3 tool.py < src/known.py; cat src/known.py tool.py")
            elif n < look_backs + edits:
                request("src/known.py", "Edit")
            else:
                request(f"cat src/new_{len(rows)}.py")

    for _ in range(5):
        request("cat src/known.py tool.py")
    stretch(quiet + always)
    stretch(always)
    rows.append({"type": "system", "subtype": "compact_boundary", "compactMetadata": {"trigger": trigger}})
    stretch(after + always, edits=3)
    stretch(always)
    for _ in range(5):
        request("cat src/known.py")
    (folder / "private-session.jsonl").write_text("\n".join(json.dumps(row) for row in rows), encoding="utf-8")


def same(value):
    return {"mean": value, "95_percent_interval": [value, value]}


@pytest.mark.parametrize("after,quiet,always,extra", [(3, 0, 0, 3), (3, 0, 4, 3), (3, 2, 1, 1), (0, 0, 5, 0)])
def test_only_look_backs_the_compaction_caused_are_counted(tmp_path, after, quiet, always, extra):
    session(tmp_path, after, quiet, always)
    report = TOOL["measure"](tmp_path, workers=1)
    assert report["models"][MODEL] == {"compactions": 1, "sessions": 1, "less_later_requests": same(after),
                                       "less_quiet_point_too": same(extra)}
    assert "known.py" not in json.dumps(report) and "private-session" not in json.dumps(report)


def test_compactions_by_hand_are_left_out(tmp_path):
    session(tmp_path, 3, trigger="manual")
    assert TOOL["measure"](tmp_path, workers=1) == {"files": 1, "models": {}}


def test_the_interval_draws_whole_sessions():
    result = TOOL["spread"]([[1] * 4, [4]], random.Random(56))
    assert result == {"mean": 1.6, "95_percent_interval": [1, 4]}
