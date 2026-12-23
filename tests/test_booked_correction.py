"""Savings that older versions booked wrongly are voided once at upgrade: with a reason, never deleted, and undoable.

Synthetic history in the product's own schema; every HOME is a throwaway folder.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from test_lever_materialize import measure  # noqa: F401 (fixture)
from _measure import booked_correction, nudge_followthrough, structural_ledger

MODEL = "claude-opus-5-5"
NOW = datetime.now(timezone.utc).replace(microsecond=0)


def at(days, seconds=0):
    return NOW - timedelta(days=days) + timedelta(seconds=seconds)


def sid(n):
    return "%08d-0000-4000-8000-000000000001" % n


def session(m, n, days, tools=(), extra=()):
    """One day-old-by-`days` session of five requests in project -w."""
    path = Path(m.CLAUDE_DIR) / "projects" / "-w" / (sid(n) + ".jsonl")
    rows = [{"type": "user", "timestamp": at(days).isoformat(), "sessionId": sid(n), "cwd": "/w", "uuid": "u%d" % n,
             "message": {"role": "user", "content": "go"}}]
    if tools:
        rows.append({"type": "attachment", "timestamp": at(days, 1).isoformat(), "attachment": {
            "type": "deferred_tools_delta", "addedNames": list(tools), "addedLines": list(tools), "removedNames": []}})
    for i in range(5):
        rows.append({"type": "assistant", "timestamp": at(days, 5 + i * 20).isoformat(), "sessionId": sid(n), "cwd": "/w",
                     "requestId": "req_%d_%d" % (n, i), "uuid": "a%d_%d" % (n, i), "message": {
                         "id": "msg_%d_%d" % (n, i), "role": "assistant", "model": MODEL,
                         "content": [{"type": "text", "text": "ok"}],
                         "usage": {"input_tokens": 10, "output_tokens": 50, "cache_read_input_tokens": 30000,
                                   "cache_creation_input_tokens": 500}}})
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows + list(extra)), encoding="utf-8")
    then = at(days, 200).timestamp()
    os.utime(path, (then, then))
    return path


def db(m):
    return sqlite3.connect(str(m.TRENDS_DB))


def book(m, event_type, n, days, tokens, usd, detail):
    """Local time, on the clock of the transcripts: this file may have been loaded minutes ago."""
    with db(m) as conn:
        return conn.execute(
            "INSERT INTO savings_events(timestamp,event_type,tokens_saved,cost_saved_usd,session_id,session_uuid,detail,model)"
            " VALUES(?,?,?,?,?,?,?,?)", (at(days).astimezone().replace(tzinfo=None).isoformat(), event_type, tokens, usd,
                                         sid(n), sid(n), detail, MODEL)).lastrowid


def followed_nudge(m, n, days, compaction):
    """A nudge an older version booked as followed. compaction: auto, manual, unsaid or None (transcript gone)."""
    action = at(days, 60).isoformat()
    row = {"type": "system", "subtype": "compact_boundary", "timestamp": action, "sessionId": sid(n)}
    if compaction in ("auto", "manual"):
        row["compactMetadata"] = {"trigger": compaction}
    path = session(m, n, days, extra=[row])
    if compaction is None:
        path.unlink()
    m._init_trends_db().close()
    event = book(m, "nudge_followed", n, days, 1000000, 2.0, "nudge_id=%d" % n)
    with db(m) as conn:
        nudge_followthrough._schema(conn)
        conn.execute("INSERT INTO nudge_events(session_uuid,kind,ts,context_tokens,transcript_path,status,action_ts,"
                     "savings_event_id) VALUES(?,?,?,?,?,?,?,?)",
                     (sid(n), "fresh_session", at(days, 30).isoformat(), 400000, str(path), "followed", action, event))
    return event


def nudge_usd(m):
    return (m._get_merged_savings(days=30).get("nudge_followed") or {}).get("cost_saved_usd", 0)


def voids(m):
    with db(m) as conn:
        return dict(conn.execute("SELECT event_id, reason FROM savings_voids WHERE restored_at IS NULL"))


def trim(m, component, item, scope, before, after, days, source="audit_action", **kw):
    row = structural_ledger.make_trim(component, item, scope, before, after, at(days).isoformat(), source, **kw)
    assert structural_ledger.record_trim(m.SNAPSHOT_DIR, row)
    return row["id"]


def collected_before_the_upgrade(m):
    """The sessions are in the history, but no check of today's version has looked at the trims yet."""
    ledger = Path(m.SNAPSHOT_DIR) / structural_ledger.TRIMS_FILE
    was = ledger.read_bytes()
    m.collect_sessions(days=30, quiet=True)
    ledger.write_bytes(was)


def requests_paid(m, trim_id):
    return next(t["requests"] for t in m._compute_structural_savings(days=30)["trims"] if t["id"] == trim_id)


# ---------------------------------------------------------------- followed nudges

def test_only_the_nudge_that_claude_code_answered_itself_is_voided(measure):  # noqa: F811
    auto = followed_nudge(measure, 1, 3, "auto")
    for n, how in ((2, "manual"), (3, "unsaid"), (4, None)):
        followed_nudge(measure, n, 3, how)
    assert nudge_usd(measure) == 6.0                      # 8.0 booked, 2.0 of it not earned
    assert voids(measure) == {auto: booked_correction.AUTO_COMPACTION}
    with db(measure) as conn:
        assert conn.execute("SELECT COUNT(*), SUM(cost_saved_usd) FROM savings_events").fetchone() == (4, 8.0)
        done = booked_correction.receipt(conn)
    assert (done["done"], done["voided_rows"], done["voided_usd"], done["unchecked"]) == (True, 1, 2.0, 2)
    assert nudge_followthrough.weekly_counts(measure) == {"followed": 3, "total": 4}


def test_it_runs_once_and_undo_is_not_overruled(measure):  # noqa: F811
    followed_nudge(measure, 1, 3, "auto")
    assert nudge_usd(measure) == 0
    with db(measure) as conn:
        first = booked_correction.receipt(conn)
    assert nudge_usd(measure) == 0
    with db(measure) as conn:
        assert booked_correction.receipt(conn) == first
        assert booked_correction.undo(measure, conn) == 1
    assert nudge_usd(measure) == 2.0
    with db(measure) as conn:                              # even a second full pass leaves the undone row alone
        conn.execute("DELETE FROM token_optimizer_meta WHERE key=?", (booked_correction.META_KEY,))
    assert nudge_usd(measure) == 2.0


def test_a_reused_row_id_does_not_inherit_the_void(measure):  # noqa: F811
    event = followed_nudge(measure, 1, 3, "auto")
    assert nudge_usd(measure) == 0
    with db(measure) as conn:
        conn.execute("DELETE FROM savings_events WHERE id=?", (event,))      # pruned, then the id comes round again
        conn.execute("INSERT INTO savings_events(id,timestamp,event_type,tokens_saved,cost_saved_usd,session_id,session_uuid)"
                     " VALUES(?,?,'nudge_followed',5,1.5,?,?)", (event, datetime.now().isoformat(), sid(9), sid(9)))
    assert nudge_usd(measure) == 1.5


# ---------------------------------------------------------------- setup trims

@pytest.mark.parametrize("backup_age_days, off_days, paid", [
    (12, None, 15),     # control: our own change, still in force: all three sessions count
    (12, 5, 10),        # memory switched off five days ago: the session after it does not
    (40, None, 0)])     # the backup is a month older than the change, so it proves nothing
def test_a_memory_trim_earns_only_while_it_was_ours_and_loaded(measure, backup_age_days, off_days, paid):  # noqa: F811
    live = Path(measure.CLAUDE_DIR) / "projects" / "-w" / "memory" / "MEMORY.md"
    live.parent.mkdir(parents=True)
    live.write_text("- short\n", encoding="utf-8")
    copy = Path(measure.CLAUDE_DIR) / "_backups" / "token-optimizer-Ab12Cd34" / "MEMORY--w.md"
    copy.parent.mkdir(parents=True)
    copy.write_text("".join("- a line that was cut later on\n" for _ in range(100)), encoding="utf-8")
    then = at(backup_age_days).timestamp()
    os.utime(copy.parent, (then, then))
    before = int(structural_ledger.trim_truth._tokens(copy, "memory_md"))
    tid = trim(measure, "memory_md", "MEMORY.md", "project:-w", before, 10, 11, evidence=str(copy), origin="snapshot_diff")
    for n, days in ((1, 9), (2, 7), (3, 2)):
        session(measure, n, days)
    if off_days:
        measure.SETTINGS_PATH.write_text('{"autoMemoryEnabled": false}', encoding="utf-8")
        then = at(off_days).timestamp()
        os.utime(measure.SETTINGS_PATH, (then, then))
    collected_before_the_upgrade(measure)
    assert requests_paid(measure, tid) == paid


@pytest.mark.parametrize("settled_first", [False, True])
def test_a_server_that_came_back_stops_earning_from_that_session_on(measure, settled_first):  # noqa: F811
    lab, gone = [trim(measure, "mcp_tools", name, "project:-w", 3000, 0, 11, "apply_safe", evidence="settings.bak")
                 for name in ("lab", "gone")]
    session(measure, 1, 9)
    session(measure, 2, 7, tools=["mcp__lab__run"])
    session(measure, 3, 2)
    measure.SETTINGS_PATH.write_text(json.dumps({"mcpServers": {"lab": {"command": "lab"}}}), encoding="utf-8")
    collected_before_the_upgrade(measure)
    if settled_first:                                     # the session start after the upgrade closes it as of today
        structural_ledger.session_start_tick(measure, force=True)
    assert (requests_paid(measure, lab), requests_paid(measure, gone)) == (5, 15)


def test_rows_booked_after_a_trim_ended_are_voided_and_undo_brings_both_back(measure):  # noqa: F811
    tid = trim(measure, "mcp_tools", "lab", "project:-w", 3000, 0, 11, "apply_safe", evidence="settings.bak")
    session(measure, 1, 9)
    session(measure, 2, 7, tools=["mcp__lab__run"])
    session(measure, 3, 2)
    collected_before_the_upgrade(measure)
    with db(measure) as conn:
        conn.execute("DELETE FROM savings_events")
    kept, back, after = [book(measure, "unused_setup_trim", n, days, 15000, 1.0, json.dumps({"trim_id": tid, "tier": "measured"}))
                         for n, days in ((1, 9), (2, 7), (3, 2))]
    assert requests_paid(measure, tid) == 5
    assert voids(measure) == dict.fromkeys((back, after), "setup change: server loaded again")
    with db(measure) as conn:
        assert booked_correction.undo(measure, conn) == 2
    structural_ledger.session_start_tick(measure, force=True)
    assert requests_paid(measure, tid) == 15 and not voids(measure)


def test_an_archived_skill_the_model_never_saw_is_withdrawn(measure):  # noqa: F811
    ids = []
    for name, extra in (("seen", ""), ("unseen", "disable-model-invocation: true\n")):
        folder = Path(measure.CLAUDE_DIR) / "_backups" / "skills-archived" / name
        folder.mkdir(parents=True)
        (folder / "SKILL.md").write_text("---\nname: %s\ndescription: d\n%s---\nbody\n" % (name, extra), encoding="utf-8")
        ids.append(trim(measure, "skills", name, "global", 200, 0, 11, evidence=str(folder), origin="skill_archive"))
    session(measure, 1, 9)
    collected_before_the_upgrade(measure)
    booked_correction.run_once(measure)
    closed = {t["id"]: t["close_reason"] for t in structural_ledger.load_trims(measure.SNAPSHOT_DIR)}
    assert closed == {ids[0]: None, ids[1]: "skill was never listed"}


def test_a_scan_that_runs_out_of_time_goes_on_where_it_stopped(measure, monkeypatch):  # noqa: F811
    tid = trim(measure, "mcp_tools", "lab", "project:-w", 3000, 0, 11, "apply_safe", evidence="settings.bak")
    session(measure, 1, 9)
    session(measure, 2, 7, tools=["mcp__lab__run"])
    collected_before_the_upgrade(measure)
    with monkeypatch.context() as slow:
        slow.setattr(booked_correction, "SCAN_SECONDS", -1.0)
        assert booked_correction.run_once(measure)["done"] is False
    assert booked_correction.run_once(measure)["done"] is True
    assert next(t for t in structural_ledger.load_trims(measure.SNAPSHOT_DIR) if t["id"] == tid)["closed_at"]


def test_a_broken_history_never_breaks_the_summary(measure, monkeypatch):  # noqa: F811
    followed_nudge(measure, 1, 3, "auto")
    with monkeypatch.context() as broken:
        broken.setattr(booked_correction, "_nudges", lambda conn: 1 / 0)
        assert nudge_usd(measure) == 2.0                  # not corrected yet, and not marked as done
    assert nudge_usd(measure) == 0


def test_a_row_booked_for_a_folder_with_a_similar_name_is_voided(measure, tmp_path):  # noqa: F811
    from _measure import trim_truth
    getattr(trim_truth, "_FOLDERS", {}).clear()
    shop, folders = tmp_path / "shop", {1: "shop/api", 2: "shop-old", 3: "shop-gone"}
    trim = structural_ledger.make_trim("claude_md_dedupe", "CLAUDE.md", "tree:" + structural_ledger.encode_project(shop),
                                       1500, 30, at(9).isoformat(), "apply_safe", evidence="b")
    assert structural_ledger.record_trim(measure.SNAPSHOT_DIR, trim)
    (Path(measure.HOME) / ".claude.json").write_text(
        json.dumps({"projects": {str(tmp_path / f): {} for n, f in folders.items() if n != 3}}), encoding="utf-8")
    measure._init_trends_db().close()
    rows = {}
    for n, folder in folders.items():
        with db(measure) as conn:
            conn.execute("INSERT INTO session_log (jsonl_path,date,project,session_uuid,api_calls) VALUES (?,?,?,?,5)",
                         ("/t/%d.jsonl" % n, at(5).strftime("%Y-%m-%d"), structural_ledger.encode_project(tmp_path / folder), sid(n)))
        rows[n] = book(measure, "unused_setup_trim", n, 5, 1470, 0.5, json.dumps({"trim_id": trim["id"]}))
    booked_correction.run_once(measure)
    with db(measure) as conn:
        assert conn.execute("SELECT event_id, reason FROM savings_voids").fetchall() == [
            (rows[2], "the session ran in another folder")]        # not 3: nobody knows where it ran


# ---------------------------------------------------------------- long outputs

LONG = "x" * 30001


def shortened_output(m, n, stored="b1c2d3e4f.txt", text=LONG, version="2.1.300", calls=1, keep=True, tokens=9091):
    """A Bash output an older version shortened. stored: the file Claude Code itself kept of it, or None."""
    command = "cat build.log | tail -n 5000"
    rows = []
    for i in range(calls):
        rows += [{"type": "assistant", "timestamp": at(3, 200).isoformat(), "message": {"role": "assistant", "content": [
                     {"type": "tool_use", "id": "toolu_%d" % i, "name": "Bash", "input": {"command": command}}]}},
                 {"type": "user", "timestamp": at(3, 210).isoformat(), "version": version, "message": {
                     "role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_%d" % i, "content": "short"}]}}]
    path = session(m, n, 3, extra=rows)
    if stored:
        kept = path.with_suffix("") / "tool-results" / stored
        kept.parent.mkdir(parents=True)
        kept.write_text(text, encoding="utf-8")
        os.utime(kept, (at(3, 209).timestamp(),) * 2)
    if not keep:
        path.unlink()
    m._init_trends_db().close()
    with db(m) as conn:
        return conn.execute(
            "INSERT INTO compression_events(timestamp,session_id,session_uuid,feature,command_pattern,original_tokens,"
            "compressed_tokens,verified,model) VALUES(?,?,?,'bash_compress_pipeline',?,?,1000,1,?)",
            (at(3, 210).astimezone().replace(tzinfo=None).isoformat(), sid(n), sid(n), command[:20], tokens, MODEL)).lastrowid


def counted_shrinks(m):
    conn = m._init_trends_db()
    try:
        return [r[0] for r in conn.execute("SELECT id FROM " + m._counted_table(conn, "compression_events") + " ORDER BY id")]
    finally:
        conn.close()


@pytest.mark.parametrize("change", [
    {"stored": None},                          # Claude Code kept no file, or it was cleaned up
    {"stored": "toolu_01abc.txt"},             # another tool's output
    {"text": "x" * 30000},                     # exactly at the limit: shown in full
    {"text": "\u00e9" * 29999},                # over 30,000 bytes, not over 30,000 characters
    {"version": "2.1.246"},                    # that version may have shown the long text
    {"calls": 2},                              # two calls fit, nobody can tell
    {"keep": False},                           # transcript gone
    {"tokens": 8000}])                         # a shorter output
def test_a_shortened_output_goes_only_with_proof(measure, change):  # noqa: F811
    proven, unproven = shortened_output(measure, 1), shortened_output(measure, 2, **change)
    assert counted_shrinks(measure) == [proven, unproven]
    assert booked_correction.run_once(measure)["done"] is True
    assert voids(measure) == {proven: booked_correction.LONG_OUTPUT}
    assert counted_shrinks(measure) == [unproven]
    with db(measure) as conn:                              # the row itself stays, and undo counts it again
        assert conn.execute("SELECT COUNT(*) FROM compression_events").fetchone() == (2,)
        assert booked_correction.undo(measure, conn) == 1
    assert counted_shrinks(measure) == [proven, unproven]


def test_long_outputs_go_on_where_the_time_ran_out(measure, monkeypatch):  # noqa: F811
    rows = [shortened_output(measure, n) for n in (1, 2, 3)]
    clock = iter([0, 0, 0, booked_correction.SCAN_SECONDS + 1])
    with monkeypatch.context() as slow:
        slow.setattr(booked_correction.time, "monotonic", lambda: next(clock))
        assert booked_correction.run_once(measure)["done"] is False
    assert set(voids(measure)) == set(rows[:2])
    done = booked_correction.run_once(measure)
    assert done["done"] is True and set(voids(measure)) == set(rows)
    with db(measure) as conn:
        before = conn.execute("SELECT * FROM savings_voids").fetchall()
    assert booked_correction.run_once(measure) == done     # nothing is looked at twice
    with db(measure) as conn:
        assert conn.execute("SELECT * FROM savings_voids").fetchall() == before


@pytest.mark.parametrize("odd", [
    {"input": "plain text"}, {"input": ["a"]}, {"input": None}, {"id": ["a"], "input": {"command": ["b"]}}])
def test_one_odd_tool_call_does_not_stop_the_correction(measure, odd):  # noqa: F811
    rows = {shortened_output(measure, n) for n in (1, 2)}
    path = Path(measure.CLAUDE_DIR) / "projects" / "-w" / (sid(1) + ".jsonl")
    call = {"type": "tool_use", "id": "toolu_odd", "name": "Bash", **odd}
    answer = {"type": "tool_result", "tool_use_id": call["id"], "content": "x"}
    with open(path, "a", encoding="utf-8") as stream:
        for role, block in (("assistant", call), ("user", answer)):
            stream.write(json.dumps({"type": role, "timestamp": at(3, 205).isoformat(), "version": "2.1.300",
                                     "message": {"role": role, "content": [block]}}) + "\n")
    assert booked_correction.run_once(measure)["done"] is True
    assert set(voids(measure)) == rows
