"""Savings we must not claim: each test books a real saving once (the control) and nothing for the look-alike.

Synthetic fixtures only; every HOME is a throwaway folder.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from test_carry_result_shrink import _make_source_file, _run_hook_inproc
from test_lever_materialize import measure  # noqa: F401 (fixture)
from test_nudge_followthrough import assistant, boundary, nudge
from _measure import lever_materialize, lever_savings, limit_units, structural_ledger

MEASURE = Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts" / "measure.py"
BASE = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=6)
MODEL = "claude-opus-5-5"
A, B = "aaaaaaaa-0000-4000-8000-000000000001", "bbbbbbbb-0000-4000-8000-000000000002"


def iso(seconds):
    return (BASE + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


def reply(sid, at, mid, cr=0, cw1=0):
    return {"type": "assistant", "timestamp": iso(at), "sessionId": sid, "requestId": "req_" + mid, "uuid": "u-" + mid,
            "message": {"id": "msg_" + mid, "role": "assistant", "model": MODEL, "content": [{"type": "text", "text": "ok"}],
                        "usage": {"input_tokens": 10, "output_tokens": 50, "cache_read_input_tokens": cr,
                                  "cache_creation_input_tokens": cw1, "cache_creation": {
                                      "ephemeral_1h_input_tokens": cw1, "ephemeral_5m_input_tokens": 0}}}}


def replies(sid, prefix="p"):
    return [reply(sid, i * 20 + 1, prefix + str(i), cr=30000 if i else 0, cw1=500 if i else 30000) for i in range(10)]


def announced(at, *tools):
    return {"type": "attachment", "timestamp": iso(at), "attachment": {
        "type": "deferred_tools_delta", "addedNames": list(tools), "addedLines": list(tools), "removedNames": []}}


def write(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return path


def booked(m, event="unused_setup_trim"):
    with sqlite3.connect(str(Path(m.SNAPSHOT_DIR) / "trends.db")) as conn:
        return [(sid, tok, usd, json.loads(d)) for sid, tok, usd, d in conn.execute(
            "SELECT session_uuid, tokens_saved, cost_saved_usd, detail FROM savings_events WHERE event_type=?", (event,))]


def bill(m, sid, rows, project="-w"):
    p = write(Path(m.CLAUDE_DIR) / "projects" / "-w" / (sid + ".jsonl"), rows)
    lever_materialize.enqueue_session(m.SNAPSHOT_DIR, session_uuid=sid, transcript_path=p, project=project)
    lever_materialize.drain_queue(m)
    return sum(tok for s, tok, _u, _d in booked(m) if s == sid)


def server_off(m, name="lab"):
    trim = structural_ledger.make_trim("mcp_tools", name, "project:-w", 3000, 0, iso(-7200), "apply_safe", evidence="settings.bak")
    assert structural_ledger.record_trim(m.SNAPSHOT_DIR, trim)
    return trim


def archived_skill(m, monkeypatch, name, extra=""):
    md = Path(m.CLAUDE_DIR) / "skills" / name / "SKILL.md"
    md.parent.mkdir(parents=True)
    md.write_text("---\nname: %s\ndescription: %s\n%s---\nbody\n" % (name, "word " * 200, extra), encoding="utf-8")
    with monkeypatch.context() as at:
        at.setattr(structural_ledger, "now_iso", lambda: iso(-600))
        structural_ledger.record_skill_action("archive", name, md.parent, f=m)


# ---------------------------------------------------------------- requests, servers, skills

def test_a_forked_session_does_not_earn_its_parents_requests_again(measure, monkeypatch):  # noqa: F811
    archived_skill(measure, monkeypatch, "big")
    parent = replies(A)
    bill(measure, A, parent)
    bill(measure, B, [dict(r, sessionId=B) for r in parent] + [reply(B, 400 + i * 20, "c%d" % i, cr=30000, cw1=500) for i in range(2)])
    assert {s: d["requests"] for s, _t, _u, d in booked(measure)} == {A: 10, B: 2}


def test_a_server_that_is_back_in_the_session_earns_nothing(measure):  # noqa: F811
    server_off(measure)
    other = [announced(0, "mcp__other__run")] + replies(A)
    assert bill(measure, A, other) == 30000                                     # control: still off
    assert bill(measure, B, [announced(0, "mcp__lab__run")] + replies(B, "q")) == 0


def test_a_server_added_back_to_settings_closes_its_row(measure):  # noqa: F811
    lab, gone = server_off(measure), server_off(measure, "gone")
    measure.SETTINGS_PATH.write_text(json.dumps({"mcpServers": {"lab": {"command": "lab"}}}), encoding="utf-8")
    assert lab["id"] in structural_ledger.session_start_tick(measure, force=True)["closed"]
    still_open = {t["id"] for t in structural_ledger.load_trims(measure.SNAPSHOT_DIR) if not t["closed_at"]}
    assert still_open == {gone["id"]}


@pytest.mark.parametrize("extra, override, listed", [
    ("", None, True), ("disable-model-invocation: true\n", None, False),
    ("", "off", False), ("", "user-invocable-only", False), ("", "on", True)])
def test_archiving_a_skill_earns_only_what_the_listing_carried(measure, monkeypatch, extra, override, listed):  # noqa: F811
    if override:
        measure.SETTINGS_PATH.write_text(json.dumps({"skillOverrides": {"big": override}}), encoding="utf-8")
    archived_skill(measure, monkeypatch, "big", extra)
    assert (bill(measure, A, replies(A)) > 0) is listed


def test_a_project_saving_is_counted_once_whichever_job_comes_first(measure):  # noqa: F811
    server_off(measure)
    user = {"type": "user", "timestamp": iso(0), "sessionId": A, "cwd": "/w", "message": {"role": "user", "content": "go"}}
    p = write(Path(measure.CLAUDE_DIR) / "projects" / "-w" / (A + ".jsonl"), [user] + replies(A))
    assert lever_materialize.enqueue_from_flush_args(
        measure, ["--trigger", "end", "--session-id", A, "--transcript-path", str(p), "--cwd", "/w"])
    lever_materialize.drain_queue(measure)
    measure.collect_sessions(days=30, quiet=True)
    lever_materialize.drain_queue(measure)
    assert [tok for _s, tok, _u, _d in booked(measure)] == [30000]


# ---------------------------------------------------------------- MCP starts, notices, nudges, re-reads

@pytest.mark.parametrize("warm_before, starts, tokens", [(38000, 0, 0), (30000, 4, 4 * 8000), (0, 4, 4 * 38000)])
def test_only_reuse_beyond_the_usual_is_a_saving(measure, warm_before, starts, tokens):  # noqa: F811
    import mcp_cache_stability as mcs
    measure._init_trends_db().close()

    def start(n, at, names, cr):
        sid = "%08d-0000-4000-8000-000000000001" % n
        return write(Path(measure.CLAUDE_DIR) / "projects" / "-w" / (sid + ".jsonl"), [
            announced(at, *names), {"type": "user", "timestamp": iso(at + 1), "sessionId": sid,
                                    "message": {"role": "user", "content": "go"}},
            reply(sid, at + 5, "s%d" % n, cr=cr, cw1=39000 - cr)])

    pre = [start(i, i * 300, ["mcp__flap__a", "mcp__ok__b"], warm_before if i else 0) for i in range(5)]
    post = [start(10 + i, 3000 + i * 300, ["mcp__ok__b"], 38000) for i in range(5)]
    receipt = {"receipt_id": "r1", "status": "complete", "ts": iso(2000),
               "items": [{"id": "stabilize_mcp:flap", "kind": "stabilize_mcp", "ok": True}]}
    out = mcs.book_post_apply_savings(measure, pre + post, [receipt], db_path=Path(measure.SNAPSHOT_DIR) / "trends.db")
    assert (out["booked"], out["tokens"]) == (starts, tokens)


def test_an_automatic_compaction_is_not_somebody_following_the_nudge():
    stamp = "2026-01-01T00:00:00+00:00"
    by = lambda trigger: dict(boundary(), compactMetadata={"trigger": trigger})  # noqa: E731
    assert nudge.classify([assistant(1), by("auto"), assistant(11)], stamp) == ("ignored", None, [])
    assert nudge.classify([assistant(1), by("manual"), assistant(11)], stamp)[0] == "followed"
    assert nudge.classify([assistant(1), boundary(), assistant(11)], stamp)[0] == "followed"


def test_an_attachment_notice_nobody_acted_on_earns_nothing(tmp_path):
    import attachment_guard as ag
    from test_attachment_guard import SID, _asst_row, _att_row, _write_rows
    t0, blob = 1_760_300_000.0, "const code = 1;\n" * 300
    rows = [r for i in range(4) for r in (_att_row(t0 + i * 10, "edited_text_file", blob), _asst_row(t0 + i * 10 + 1))]

    def settle(home, acted):
        snap, pdir = home / "state", home / "projects" / "-work-app"
        path = _write_rows(pdir / (SID + ".jsonl"), rows)
        found = ag.scan_transcript(path, session_id=SID, snapshot_dir=snap, now=t0 + 35)
        assert ag.evaluate({"session_id": SID}, snapshot_dir=snap, now=t0 + 40, env={ag.ENV_MODE_KEY: "warn"})["kind"] == "warn"
        if acted:
            ag.record_action(snapshot_dir=snap, session_id=SID, att_class=found["att_class"], now=t0 + 42,
                             baseline_per_turn_tokens=found["baseline_per_turn_tokens"], project_name=pdir.name)
        _write_rows(path, rows + [_asst_row(t0 + s) for s in (100, 140, 180)])
        out = ag.resolve(snapshot_dir=snap, projects_dir=home / "projects", trends_db=snap / "trends.db", now=t0 + 400)
        return out["resolved_saved"], out["no_change"]

    assert settle(tmp_path / "acted", True) == (1, 0)
    assert settle(tmp_path / "ignored", False) == (0, 1)


# ---------------------------------------------------------------- shrunk results that came back

def test_text_the_model_fetched_back_is_taken_off_the_shrink_saving(measure, monkeypatch, tmp_path):  # noqa: F811
    first, edited = _make_source_file(300, numbered=True), _make_source_file(300, changed={60: "return 2"}, numbered=True)
    cmd = "nl -ba src/worker.py | sed -n '1,300p'"
    monkeypatch.setenv("TOKEN_OPTIMIZER_SESSION_MODEL", MODEL)
    log = tmp_path / "session.jsonl"
    log.write_text('{"type":"user","message":{"role":"user","content":"go"}}\n', encoding="utf-8")
    run = lambda text, tid: _run_hook_inproc(monkeypatch, tmp_path, cmd, text, session_id=A,  # noqa: E731
                                             transcript_path=str(log), tool_use_id=tid)
    assert run(first, "tu_1") is None
    shown = run(edited, "tu_2")
    key = re.findall(r"expand\s+([A-Za-z0-9_-]{8,})", shown)[-1]
    snap = tmp_path / "snap"
    monkeypatch.setattr(measure, "SNAPSHOT_DIR", snap)
    monkeypatch.setattr(measure, "TRENDS_DB", snap / "trends.db")
    measure._init_trends_db().close()

    def line():
        return measure._get_merged_savings(days=30)["lever_savings"]["carry_result_shrink"]["tokens_saved"]

    whole = line()
    assert whole > 1000                                                          # control: nothing fetched back
    limit_units.delivery(measure, A, key, edited, "Bash", [(0, len(edited) // 4)])
    part = line()
    assert 0 < part < whole
    limit_units.delivery(measure, A, key, edited, "Bash", None)
    assert line() == 0


# ---------------------------------------------------------------- whose edit was it, and does it hold?

def _shorten_after_audit(m, copy_text, copy_age_s):
    """An audit copied the global CLAUDE.md, then the file got shorter. Returns the row booked for it."""
    md = Path(m.CLAUDE_DIR) / "CLAUDE.md"
    long = "# Notes\n\n" + "".join("Rule %d: a line that is deleted later on.\n\n" % i for i in range(300))
    md.write_text(long, encoding="utf-8")
    structural_ledger.session_start_tick(m, force=True)
    backup = Path(m.CLAUDE_DIR) / "_backups" / "token-optimizer-Ab12Cd34"
    backup.mkdir(parents=True)
    (backup / "CLAUDE.md").write_text(copy_text or long, encoding="utf-8")
    then = time.time() - copy_age_s
    os.utime(backup, (then, then))
    md.write_text("# Notes\n\nShort.\n", encoding="utf-8")
    structural_ledger.session_start_tick(m, force=True)
    rows = [t for t in structural_ledger.load_trims(m.SNAPSHOT_DIR) if t["component"] == "claude_md_global"]
    assert len(rows) == 1
    return rows[0]


@pytest.mark.parametrize("copy_text, age_s, source", [
    (None, 60, "audit_action"),                       # control: the audit copied this very text, then it was cut
    ("# Notes\n\nOld short text.\n", 60, "detected"),
    (None, 30 * 86400, "detected")])
def test_an_audit_backup_proves_only_the_change_it_was_made_for(measure, copy_text, age_s, source):  # noqa: F811
    assert _shorten_after_audit(measure, copy_text, age_s)["source"] == source


def test_a_row_booked_on_an_unrelated_backup_is_withdrawn_from_its_first_day(measure):  # noqa: F811
    backup = Path(measure.CLAUDE_DIR) / "_backups" / "token-optimizer-Ab12Cd34"
    backup.mkdir(parents=True)
    (Path(measure.CLAUDE_DIR) / "CLAUDE.md").write_text("# Notes\n", encoding="utf-8")
    copy = backup / "CLAUDE.md"
    copy.write_text("word " * 4000, encoding="utf-8")
    before = int(measure.estimate_tokens_from_file(copy))
    kept, wrong = [structural_ledger.make_trim("claude_md_global", "CLAUDE.md", "global", was, 5, iso(at), "audit_action",
                                               evidence=str(copy), origin="snapshot_diff")
                   for was, at in ((before, 0), (before * 3, 10))]
    for row in (kept, wrong):
        assert structural_ledger.record_trim(measure.SNAPSHOT_DIR, row)
    structural_ledger.session_start_tick(measure, force=True)
    got = {t["id"]: t for t in structural_ledger.load_trims(measure.SNAPSHOT_DIR)}
    assert got[kept["id"]]["closed_at"] is None
    assert got[wrong["id"]]["closed_epoch"] == got[wrong["id"]]["ts_epoch"]


@pytest.mark.parametrize("how", ["kept", "removed", "switched_off"])
def test_a_memory_trim_stops_earning_when_memory_stops_loading(measure, how):  # noqa: F811
    live = Path(measure.CLAUDE_DIR) / "projects" / "-w" / "memory" / "MEMORY.md"
    live.parent.mkdir(parents=True)
    live.write_text("- short\n", encoding="utf-8")
    row = structural_ledger.make_trim("memory_md", "MEMORY.md", "project:-w", 5000, 10, iso(0), "audit_action", evidence="x")
    assert structural_ledger.record_trim(measure.SNAPSHOT_DIR, row)
    if how == "removed":
        live.unlink()
    if how == "switched_off":
        measure.SETTINGS_PATH.write_text('{"autoMemoryEnabled": false}', encoding="utf-8")
    structural_ledger.session_start_tick(measure, force=True)
    got = next(t for t in structural_ledger.load_trims(measure.SNAPSHOT_DIR) if t["id"] == row["id"])
    assert bool(got["closed_at"]) is (how != "kept")


# ---------------------------------------------------------------- one approved dedupe, through the real commands

RULE = " ".join("Export step %d must check the region flag and stop with an error outside the EU." % i for i in range(60))
FULL = "# Exports\n\nRun `make export`.\n\n" + RULE + "\n"


class Shop:
    """A parent and a child CLAUDE.md that share a long rule, and the shipped CLI run in a throwaway HOME."""

    def __init__(self, home):
        self.home, self.cwd, self.count = home, home / "shop" / "exports", 0
        self.md = self.cwd / "CLAUDE.md"
        self.cwd.mkdir(parents=True)
        (home / ".claude").mkdir()
        (home / ".claude" / "settings.json").write_text("{}\n", encoding="utf-8")
        (home / "shop" / "CLAUDE.md").write_text("# Shop\n\n" + RULE + "\n", encoding="utf-8")
        self.md.write_text(FULL, encoding="utf-8")
        (home / "bin").mkdir()
        (home / "bin" / "launchctl").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (home / "bin" / "launchctl").chmod(0o755)
        self.env = {"HOME": str(home), "PATH": "%s:/usr/bin:/bin" % (home / "bin"), "LANG": "en_US.UTF-8",
                    "CLAUDE_CONFIG_DIR": str(home / ".claude"), "CLAUDE_PLUGIN_DATA": str(home / "data"),
                    "TOKEN_OPTIMIZER_SNAPSHOT_DIR": str(home / "data"), "TOKEN_OPTIMIZER_RUNTIME": "claude",
                    "TMPDIR": str(home)}

    def run(self, *args):
        return subprocess.run([sys.executable, str(MEASURE), *args], env=self.env, cwd=str(self.cwd),
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, encoding="utf-8", timeout=300).stdout

    def session(self, days):
        self.count += 1
        sid = "11111111-0000-4000-8000-%012d" % self.count
        at = lambda s: (datetime.now(timezone.utc) - timedelta(days=days) + timedelta(seconds=s)).isoformat()  # noqa: E731
        enc = "".join(c if c.isalnum() else "-" for c in str(self.cwd))
        write(self.home / ".claude" / "projects" / enc / (sid + ".jsonl"), [
            {"type": "user", "timestamp": at(1), "sessionId": sid, "cwd": str(self.cwd), "uuid": "u" + sid,
             "message": {"role": "user", "content": "hello"}},
            dict(reply(sid, 0, sid, cw1=20000), timestamp=at(5), cwd=str(self.cwd))])

    def dedupe(self):
        plan = json.loads(self.run("apply-safe", "--json"))
        ids = ",".join(i["id"] for i in plan["items"] if i["kind"] == "dedupe_instructions")
        done = json.loads(self.run("apply-safe", "--yes", "--json", "--token", plan["token"], "--only", ids))
        assert len(self.md.read_text(encoding="utf-8")) < len(FULL) / 2
        return done["receipt"]["receipt_id"]

    def days_pass(self, days):
        for name in ("structural_trims.jsonl", "prefix_history.jsonl"):
            f = self.home / "data" / name
            rows = [json.loads(l) for l in f.read_text(encoding="utf-8").splitlines()] if f.exists() else []
            for r in rows:
                r["ts"] = (datetime.fromisoformat(r["ts"].replace("Z", "+00:00")) - timedelta(days=days)).isoformat()
            write(f, rows)

    def credited(self):
        self.run("collect", "--quiet")
        out = self.run("savings", "--json")
        return [t for t in json.loads(out[out.index("{"):])["structural_detail"]["trims"]
                if t["tier"] in ("measured", "estimated") and t["requests"]]


@pytest.fixture
def shop(tmp_path):
    s = Shop(tmp_path.resolve())
    s.session(40)
    s.session(11)
    return s


def test_one_approved_dedupe_is_booked_once(shop):
    old = shop.home / ".claude" / "_backups" / "token-optimizer-Ab12Cd34"     # an audit of another CLAUDE.md
    old.mkdir(parents=True)
    (old / "CLAUDE.md").write_text("# Me\n\nBe brief.\n", encoding="utf-8")
    shop.run("collect", "--quiet")
    shop.run("ensure-health")
    shop.days_pass(1)
    shop.dedupe()
    shop.run("ensure-health")
    shop.days_pass(5)
    shop.session(0.01)
    rows = shop.credited()
    assert [t["source"] for t in rows] == ["apply_safe"]


@pytest.mark.parametrize("then", ["kept", "put_back", "deleted"])
def test_a_paragraph_put_back_or_a_deleted_file_stops_earning(shop, then):
    shop.run("collect", "--quiet")
    shop.run("ensure-health")
    shop.days_pass(1)
    shop.dedupe()
    if then == "put_back":
        shop.md.write_text(FULL, encoding="utf-8")
    elif then == "deleted":
        shop.md.unlink()
    shop.run("ensure-health")
    shop.days_pass(10)
    shop.session(0.03)
    assert bool(shop.credited()) is (then == "kept")
