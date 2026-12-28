"""R7 correlated event and tool-call combination tests (and concurrency interval math)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys

import pytest

REPO = Path(__file__).resolve().parent.parent
BENCH = REPO / "scripts"
if str(BENCH) not in sys.path:
    sys.path.insert(0, str(BENCH))

import bench_hook_events as bhe  # noqa: E402
import bench_hook_fixtures_r7 as r7f  # noqa: E402
import bench_hook_matrix as bhm  # noqa: E402


def test_merge_intervals_ns_union_never_exceeds_sum():
    # Two overlapping intervals [10, 40] and [25, 60] => union=50, sum=65.
    assert bhe.merge_intervals_ns([(10, 40), (25, 60)]) == 50
    # Disjoint intervals [0, 20] and [30, 50] => union=40.
    assert bhe.merge_intervals_ns([(30, 50), (0, 20)]) == 40
    assert bhe.merge_intervals_ns([]) == 0


@pytest.mark.skipif(os.name == "nt", reason="POSIX sh hook runner")
@pytest.mark.usefixtures("installer_python")
def test_event_combinations_execute_with_verified_effects(tmp_path):
    log = tmp_path / "claude.jsonl"
    r7f.write_transcript(log, "small", runtime="claude")
    reg_map = {}
    for rt, manifest in bhm.registrations(REPO, tmp_path):
        for ev, tool, cmds in bhm.cases(manifest):
            reg_map[(rt, ev, tool)] = cmds
    tpl = r7f.build_populated_store_template(REPO, tmp_path / "tpl.db")

    for combo_name, steps in (
        ("Read", [("PreToolUse", "Read"), ("PostToolUse", "Read")]),
        ("MCP", [("PreToolUse", "mcp__fixture__lookup"), ("PostToolUse", "mcp__fixture__lookup")]),
    ):
        rec = bhe.run_combo_once(
            REPO, tmp_path / f"combo-{combo_name}", log, "claude", combo_name, steps, reg_map,
            installed_layout=True, cohort="install", size="small", seed=701, sample_idx=0,
            concurrency=1, worker_idx=0, store_template=tpl, verify_effects=True, load_valid=True,
        )
        assert rec["effect_verified"] is True, rec
        assert rec["sum_ns"] > 0
        assert 0 < rec["union_blocked_ns"] <= rec["sum_ns"]
        assert len(rec["steps"]) == len(steps)
