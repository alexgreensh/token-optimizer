"""The replay behind shorter MCP guides, and the reason agent types are left alone. Synthetic rows only."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import oracle_listing_trim as oracle  # noqa: E402

START = datetime(2026, 1, 1, tzinfo=timezone.utc)
GUIDE = "## garden\nLooks after beds. " + "Water them first. " * 100
PLAIN = "- web: Reads pages. " + "It is quick and quiet. " * 20 + "(Tools: Read)"
TRIGGER = "- web: Reads pages. " + "Use it for every page you are given. " * 20 + "(Tools: Read)"


def corpus(folder, count, line=PLAIN, calls=()):
    """`count` sessions of ten requests; `calls` = {session: (tool, input)} at the fifth."""
    folder.mkdir()
    for i in range(count):
        at = (START + timedelta(hours=i)).isoformat()
        listing = [{"type": "attachment", "timestamp": at, "attachment": item} for item in (
            {"type": "mcp_instructions_delta", "addedNames": ["garden"], "addedBlocks": [GUIDE]},
            {"type": "agent_listing_delta", "addedTypes": ["web"], "addedLines": [line]})]
        replies = [{"type": "assistant", "timestamp": at, "message": {"id": f"m{n}", "model": "x", "content": [
            {"type": "tool_use", "name": dict(calls)[i][0], "input": dict(calls)[i][1]}] if n == 4 and i in dict(calls) else [],
            "usage": {"input_tokens": 0, "output_tokens": 300, "cache_read_input_tokens": 50_000,
                      "cache_creation_input_tokens": 0}}} for n in range(10)]
        (folder / f"s{i:02}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in [*listing, *replies]))
    return str(folder)


def result(folder, rule="causal"):
    return oracle.run(folder)[f"{rule}/prose_3.0_all_read"]


def test_only_earlier_sessions_decide(tmp_path):
    folder = corpus(tmp_path / "c", 13)
    assert result(folder)["mcp_gain"] == 3 and result(folder, "oracle")["mcp_gain"] == 13


def test_a_server_needed_after_all_costs_its_text(tmp_path):
    unused = result(corpus(tmp_path / "a", 13))
    needed = result(corpus(tmp_path / "b", 13, calls={12: ("mcp__garden__plant", {})}))
    assert needed["servers_needed_after_all"] == 1 and needed["mcp_pct"] < unused["mcp_pct"]


def test_a_held_agent_run_costs_more_than_the_line_ever_saved(tmp_path):
    held = result(corpus(tmp_path / "c", 13, calls={12: ("Agent", {"subagent_type": "web"})}))
    assert held["agents_held"] == 1 and held["agents_pct"] < 0


@pytest.mark.parametrize("line, saves", [(PLAIN, True), (TRIGGER, False)])
def test_text_that_says_when_to_use_an_agent_is_not_a_saving(line, saves):
    assert (len(oracle.agent_line(line, True)) < len(line)) is saves
    assert len(oracle.agent_line(line)) < len(line)
