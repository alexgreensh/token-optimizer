"""The tool-prefix oracle prices by position and replays the product's own rule. Synthetic rows only."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import oracle_tool_prefix as oracle  # noqa: E402

START = datetime(2026, 1, 1, tzinfo=timezone.utc)


def req(cr, w=0, total=None):
    return {"cr": cr, "w": w, "wr": 2.0, "fresh": 0, "out": 0, "units": 0.0, "total": cr + w if total is None else total}


def test_text_attached_after_a_compaction_sits_near_the_front():
    """Regression: the pre-compaction length was taken as the position, so every later
    cache read looked like a rewrite and the list was priced at twenty times its cost."""
    requests = [req(900_000), req(0, 40_000), req(40_000, 1_000)]
    position = oracle.attach_position(requests, 1)
    assert position == 24_000
    assert oracle.block_units(requests, 1, 3, position, 1.0) == pytest.approx(2.0 + oracle.READ)
    old_position = min(requests[0]["total"], 1e12)  # what the bug used
    assert oracle.block_units(requests, 1, 3, old_position, 1.0) == pytest.approx(4.0)


def test_grouped_names_expand_back_to_the_same_names():
    names = ["Zed", "mcp__a__x", "mcp__a__y_z", "mcp__b__only", "WebSearch"]
    grouped = oracle.group_names(names)
    assert grouped == ["Zed", "mcp__a__{x,y_z}", "mcp__b__only", "WebSearch"]
    assert sorted(oracle.expand_names(grouped)) == sorted(names)


def corpus(folder, n, used=()):
    folder.mkdir()
    for i in range(n):
        at = (START + timedelta(hours=i)).isoformat()
        tools = [{"name": t, "description": "d" * 3000, "input_schema": {}} for t in ("Bash", "Read", "Edit", "Workflow")]
        calls = [{"type": "tool_use", "name": "Workflow", "input": {}}] if i in used else []
        rows = [{"type": "api-request-shape", "timestamp": at, "shape": {"tools": tools, "system": []}},
                {"type": "assistant", "timestamp": at, "message": {"id": "m", "model": "x", "content": calls, "usage": {
                    "input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 100_000,
                    "cache_creation_input_tokens": 0}}}]
        (folder / f"s{i:02}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    return str(folder)


def test_shipped_replay_acts_only_once_ten_earlier_sessions_say_so(tmp_path):
    report = oracle.run(corpus(tmp_path / "c", 13))
    assert report["defer_oracle"]["sessions_acted"] == 13
    assert report["defer_shipped"]["sessions_acted"] == 3
    assert report["defer_shipped"]["net_pct"] > 0


def test_a_later_use_never_leaks_into_an_earlier_decision(tmp_path):
    report = oracle.run(corpus(tmp_path / "c", 13, used={12}))
    assert report["defer_shipped"]["tools_deferred_then_used"] == 1


def test_read_price_moves_the_bill(tmp_path):
    folder = corpus(tmp_path / "c", 2)
    assert oracle.run(folder, read=0.05)["units"] == pytest.approx(oracle.run(folder, read=0.1)["units"] / 2)
