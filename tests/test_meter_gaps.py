"""Four meter gaps the second cross-check found. Each test has a control that must still earn.

KNOWN-BAD CONTROL: every "nothing changed", "sibling" and "session end" case fails on e98c5397.
Synthetic fixtures only; every HOME is a throwaway folder.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path

import pytest

from test_lever_materialize import measure  # noqa: F401 (fixture)
from test_meter_review import announced, iso, reply, write
from _measure import structural_ledger, structural_value, trim_truth


@pytest.mark.parametrize("before, after, tokens", [
    ((38000, 0), (38000, 0), 0),                    # half the starts were warm, half still are
    ((38000, 0), (38000, 38000), 10 * 19000),       # control: now they all are
    ((38000, 38000), (38000, 0), -5 * 38000)])      # it got worse, and says so
def test_cold_starts_after_the_change_count_too(measure, before, after, tokens):  # noqa: F811
    import mcp_cache_stability as mcs
    measure._init_trends_db().close()
    db = Path(measure.SNAPSHOT_DIR) / "trends.db"

    def start(n, at, names, cr):
        sid = "%08d-0000-4000-8000-000000000001" % n
        return write(Path(measure.CLAUDE_DIR) / "projects" / "-w" / (sid + ".jsonl"), [
            announced(at, *names), {"type": "user", "timestamp": iso(at + 1), "sessionId": sid,
                                    "message": {"role": "user", "content": "go"}},
            reply(sid, at + 5, "s%d" % n, cr=cr, cw1=39000 - cr)])

    pre = [start(i, i * 300, ["mcp__flap__a", "mcp__ok__b"], before[(i + 1) % 2]) for i in range(11)]
    post = [start(20 + i, 3600 + i * 300, ["mcp__ok__b"], after[i % 2]) for i in range(11)]
    receipt = {"receipt_id": "r1", "status": "complete", "ts": iso(3400),
               "items": [{"id": "stabilize_mcp:flap", "kind": "stabilize_mcp", "ok": True}]}
    for _ in range(2):                              # booking twice changes nothing
        mcs.book_post_apply_savings(measure, pre + post, [receipt], db_path=db)
        with sqlite3.connect(str(db)) as conn:
            got, usd = conn.execute("SELECT COALESCE(SUM(tokens_saved),0), COALESCE(SUM(cost_saved_usd),0) FROM savings_events "
                                    "WHERE event_type='mcp_cache_reuse_measured'").fetchone()
        # The first start after the change has no partner with the server off.
        assert got == tokens
        assert (usd > 0) == (tokens > 0) and (usd < 0) == (tokens < 0)


@pytest.mark.parametrize("source", ["claude.json", "transcript"])
@pytest.mark.parametrize("folder, loads", [
    ("shop", True), ("shop/api", True), ("shop/old", True),     # controls
    ("shop-old", False), ("shop-old/api", False), ("other", False)])
def test_a_trim_earns_only_in_its_own_folder(measure, tmp_path, source, folder, loads):  # noqa: F811
    home = Path(measure.HOME)
    getattr(trim_truth, "_FOLDERS", {}).clear()
    cwd = str(tmp_path / folder)
    project = structural_ledger.encode_project(cwd)
    if source == "claude.json":
        write(home / ".claude.json", [{"projects": {cwd: {}}}])
    else:
        write(Path(measure.CLAUDE_DIR) / "projects" / project / "a.jsonl", [{"type": "user", "cwd": cwd}])
    scope = "tree:" + structural_ledger.encode_project(tmp_path / "shop")
    assert structural_value.scope_matches(scope, project, str(home)) is loads


def test_an_unknown_folder_or_a_shared_key_earns_nothing(measure, tmp_path):  # noqa: F811
    getattr(trim_truth, "_FOLDERS", {}).clear()
    scope = "tree:" + structural_ledger.encode_project(tmp_path / "shop")
    project = structural_ledger.encode_project(tmp_path / "shop" / "old")
    assert not structural_value.scope_matches(scope, project, str(measure.HOME))
    getattr(trim_truth, "_FOLDERS", {}).clear()
    both = {str(tmp_path / "shop" / "old"): {}, str(tmp_path / "shop-old"): {}}
    write(Path(measure.HOME) / ".claude.json", [{"projects": both}])
    assert not structural_value.scope_matches(scope, project, str(measure.HOME))


@pytest.mark.parametrize("audited, source", [(True, "audit_action"), (False, None)])
def test_an_audit_is_booked_at_session_end_before_a_late_hand_edit(measure, audited, source):  # noqa: F811
    m, md = measure, Path(measure.CLAUDE_DIR) / "CLAUDE.md"
    long = "# Notes\n\n" + "".join("Rule %d: a line the audit removes.\n\n" % i for i in range(300))
    md.write_text(long, encoding="utf-8")
    structural_ledger.session_start_tick(m, force=True)
    history = Path(m.SNAPSHOT_DIR) / structural_ledger.HISTORY_FILE
    rows = [dict(json.loads(line), ts=iso(-3600)) for line in history.read_text(encoding="utf-8").splitlines()]
    write(history, rows)
    if audited:
        backup = Path(m.CLAUDE_DIR) / "_backups" / "token-optimizer-Ab12Cd34"
        write(backup / "x", [])
        (backup / "CLAUDE.md").write_text(long, encoding="utf-8")
        then = time.time() - 60
        os.utime(backup, (then, then))
    md.write_text("# Notes\n\nThe audits short version.\n", encoding="utf-8")
    structural_ledger.audit_end_tick(m)
    md.write_text("# Notes\n\nThe audit's short version.\n", encoding="utf-8")
    got = [t["source"] for t in structural_ledger.load_trims(m.SNAPSHOT_DIR) if t["component"] == "claude_md_global"]
    assert got == ([source] if source else [])
