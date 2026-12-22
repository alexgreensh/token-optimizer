"""Long skills come back shorter after a compaction: what is credited, charged and kept whole.

Synthetic transcripts only. Each saving test has a control beside it that differs in one fact.
"""
from __future__ import annotations

from datetime import timedelta
import json
from pathlib import Path
import re
import sqlite3

import pytest

from test_tool_loading import NOW, REPO, reply, write
from test_lever_materialize import measure  # noqa: F401  (fixture: a facade in a temp HOME)

from _measure import lever_materialize, lever_savings, skill_bodies  # noqa: E402

DAY = 86400
T = NOW.timestamp()
FILE = "/home/me/.claude/skills/tide-table/SKILL.md"
GONE = 14000
COMPACTED = {"type": "system", "subtype": "compact_boundary", "timestamp": NOW.isoformat()}


@pytest.fixture()
def facade(measure, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(measure, "QUALITY_CACHE_DIR", tmp_path / ".claude" / "token-optimizer")
    monkeypatch.setenv(skill_bodies.SWITCH, '1')
    return measure


@pytest.fixture()
def conn(facade):
    connection = facade._init_trends_db()
    lever_savings.ensure_schema(connection)
    skill_bodies.ensure_schema(connection)
    connection.commit()
    yield connection
    connection.close()


def note(path=FILE):
    return (f"[Shortened to save room. The opening, headings and rules of this skill are here. The steps, commands, tables and "
            f"formats between them are left out, and they still apply. Before you do work that this skill covers, read {path} once. "
            "Do not guess what is missing.]")


SENT = ("The following skills were invoked EARLIER in this session.\n\n### Skill: harbour:tide-table\nPath: plugin:harbour:tide-table\n\n"
        + note() + "\n\n# Tides\n\n---\n\n### Skill: tidy\nPath: userSettings:tidy\n\nBe brief.")


def brought_back(text=SENT):
    return {"type": "attachment", "timestamp": NOW.isoformat(), "textRewritten": True,
            "rendered": [{"content": f"<system-reminder>\n{text}\n</system-reminder>"}],
            "attachment": {"type": "invoked_skills", "skills": [{"name": "tide-table", "path": "plugin:x", "content": ""}]}}


def receipt(facade, sid="sess-one", sent=len(SENT), name="harbour:tide-table", **over):
    folder = Path(facade.QUALITY_CACHE_DIR) / skill_bodies.RECEIPT_DIR
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{sid}.json").write_text(json.dumps({
        "v": 1, "session": sid, "rows": [{"at": 1, "sent": sent, "skills": [{"name": name, "gone": GONE, "left": 900}]}], **over}), encoding="utf-8")


def turns(count, start=0, cr=20000, **kw):
    return [reply(f"m{start + i}", NOW + timedelta(minutes=start + i), cr=cr, w1=500, **kw) for i in range(count)]


def call(mid, minute, tool, given, cr=20000):
    row = reply(mid, NOW + timedelta(minutes=minute), cr=cr, w1=500)
    row["message"]["content"] = [{"type": "tool_use", "id": f"t-{mid}", "name": tool, "input": given}]
    return row


def result(mid, text):
    return {"type": "user", "timestamp": NOW.isoformat(), "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": f"t-{mid}", "content": text}]}}


def count(facade, conn, tmp_path, rows, sid="sess-one"):
    with conn:
        return skill_bodies.materialize(facade, conn, session_uuid=sid, transcript=write(tmp_path, sid, rows))


def rates(facade):
    row = turns(1)[0]["message"]
    card = lever_savings._card_for(facade, row["model"], lever_savings._tier_data(facade), 20500, as_of=NOW.replace(tzinfo=None))
    return float(card["cache_read"]), float(card["cache_write_1h"]), float(card["output"])


def test_the_first_request_saves_the_write_and_the_others_the_read(facade, conn, tmp_path):
    receipt(facade)
    out = count(facade, conn, tmp_path, [*turns(2), COMPACTED, brought_back(), *turns(5, 2)])
    read, write_1h, _ = rates(facade)
    assert out["cost_saved_usd"] == pytest.approx(GONE / 2.8 * (write_1h + 4 * read) / 1e6, rel=1e-3)
    detail = json.loads(conn.execute("SELECT detail FROM savings_events WHERE event_type = ?", (skill_bodies.EVENT,)).fetchone()[0])
    assert (detail["requests"], detail["skills"], detail["opened_again"], detail["tier"]) == (5, 1, 0, "measured")


@pytest.mark.parametrize("change", ["no receipt", "another session", "another length", "another skill", "not on record", "whole on record", "malformed"])
def test_half_the_evidence_earns_nothing(facade, conn, tmp_path, change):
    row = brought_back()
    if change == "another session":
        receipt(facade, session="sess-two")
    elif change == "another length":
        receipt(facade, sent=len(SENT) + 1)
    elif change == "another skill":
        receipt(facade, name="other")
    elif change == "malformed":
        receipt(facade, rows=[{"sent": "x"}])
    elif change != "no receipt":
        receipt(facade)
    if change == "not on record":
        row.pop("rendered")
    if change == "whole on record":
        row = brought_back(SENT.replace(note(), "All of it."))
    assert count(facade, conn, tmp_path, [*turns(2), row, *turns(5, 2)])["inserted"] == 0
    assert conn.execute("SELECT COUNT(*) FROM savings_events").fetchone()[0] == 0


@pytest.mark.parametrize("tool, given", [
    ("Read", {"file_path": FILE}), ("Bash", {"command": "cat ~/.claude/skills/tide-table/SKILL.md"}), ("Skill", {"skill": "harbour:tide-table"}),
])
def test_opening_it_again_is_charged_with_its_own_request(facade, conn, tmp_path, tool, given):
    receipt(facade)
    text = "x" * 24000
    rows = [brought_back(), *turns(2), call("open", 2, tool, given), result("open", text), *turns(3, 3)]
    out = count(facade, conn, tmp_path, rows)
    read, write_1h, output = rates(facade)
    cut, back = GONE / 2.8, len(text) / 2.4
    want = cut * (write_1h + 5 * read) - (back * (write_1h + 2 * read) + 20500 * read + 150 * output)
    assert out["cost_saved_usd"] == pytest.approx(want / 1e6, rel=1e-3) and out["cost_saved_usd"] < 0
    assert [row[0] for row in conn.execute("SELECT skill FROM skill_bodies_opened")] == ["tide-table"]


def test_opening_another_file_is_not_charged(facade, conn, tmp_path):
    receipt(facade)
    plain = count(facade, conn, tmp_path, [brought_back(), *turns(6)])
    receipt(facade, sid="sess-two")
    other = count(facade, conn, tmp_path, [brought_back(), *turns(2), call("open", 2, "Read", {"file_path": "/x/SKILL.md"}), result("open", "x" * 24000), *turns(3, 3)], sid="sess-two")
    assert other["cost_saved_usd"] == plain["cost_saved_usd"] > 0


def test_the_saving_ends_with_the_next_compaction(facade, conn, tmp_path):
    receipt(facade)
    one = count(facade, conn, tmp_path, [brought_back(), *turns(4, cr=90000)])
    receipt(facade, sid="sess-two")
    two = count(facade, conn, tmp_path, [brought_back(), *turns(4, cr=90000), COMPACTED, *turns(4, 4, cr=9000)], sid="sess-two")
    assert two["cost_saved_usd"] == one["cost_saved_usd"] > 0


def test_a_second_reading_books_nothing_and_a_subagent_never(facade, conn, tmp_path):
    receipt(facade)
    rows = [brought_back(), *turns(4)]
    assert count(facade, conn, tmp_path, rows)["inserted"] == 1
    assert count(facade, conn, tmp_path, rows)["inserted"] == 0
    receipt(facade, sid="sess-two")
    assert count(facade, conn, tmp_path, [{**row, "isSidechain": True} for row in rows], sid="sess-two")["inserted"] == 0


def test_a_broken_transcript_costs_only_this_lever(facade, conn, tmp_path, monkeypatch):
    receipt(facade)
    monkeypatch.setattr(skill_bodies, "record_session", lambda *a, **k: (_ for _ in ()).throw(KeyError("x")))
    rows = [brought_back(), call("open", 0, "Read", {"file_path": FILE}), result("open", "x"), *turns(2, 1)]
    assert count(facade, conn, tmp_path, rows) == {"inserted": 0}
    assert conn.execute("SELECT COUNT(*) FROM skill_bodies_opened").fetchone()[0] == 0
    monkeypatch.setattr(skill_bodies, "record_session", lambda *a, **k: (_ for _ in ()).throw(sqlite3.OperationalError("locked")))
    with pytest.raises(sqlite3.OperationalError):
        count(facade, conn, tmp_path, rows)


def policy(facade):
    return json.loads((Path(facade.QUALITY_CACHE_DIR) / skill_bodies.POLICY_FILE).read_text(encoding="utf-8"))


def test_a_skill_opened_again_stays_whole_for_thirty_days(facade, conn, tmp_path):
    receipt(facade)
    assert skill_bodies.refresh_policy(facade, conn, now=T)["whole"] == []
    count(facade, conn, tmp_path, [brought_back(), call("open", 0, "Read", {"file_path": FILE}), result("open", "x" * 9), *turns(2, 1)])
    assert skill_bodies.refresh_policy(facade, conn, now=T + 60)["whole"] == ["tide-table"]
    assert policy(facade) == {"v": 1, "built_at": int(T + 60), "whole": ["tide-table"], "off": False}
    assert skill_bodies.refresh_policy(facade, conn, now=T + 29 * DAY)["whole"] == ["tide-table"]
    assert skill_bodies.refresh_policy(facade, conn, now=T + 31 * DAY)["whole"] == []


@pytest.mark.parametrize('value', [None, '', '0', 'off', 'maybe'])
def test_nothing_is_written_until_the_person_switches_it_on(facade, conn, monkeypatch, value):
    monkeypatch.delenv(skill_bodies.SWITCH) if value is None else monkeypatch.setenv(skill_bodies.SWITCH, value)
    assert skill_bodies.refresh_policy(facade, conn, now=T)['state'] == 'OFF'
    assert not (Path(facade.QUALITY_CACHE_DIR) / skill_bodies.POLICY_FILE).exists()
    monkeypatch.setenv(skill_bodies.SWITCH, '1')
    assert skill_bodies.refresh_policy(facade, conn, now=T)['state'] == 'FRESH'


def test_the_file_is_left_alone_while_fresh_and_when_switched_off(facade, conn, monkeypatch):
    skill_bodies.refresh_policy(facade, conn, now=T)
    skill_bodies.refresh_policy(facade, conn, now=T + DAY)
    assert policy(facade)["built_at"] == int(T)
    skill_bodies.refresh_policy(facade, conn, now=T + 8 * DAY)
    assert policy(facade)["built_at"] == int(T + 8 * DAY)
    monkeypatch.setenv(skill_bodies.SWITCH, "off")
    assert skill_bodies.refresh_policy(facade, conn, now=T + 30 * DAY)["state"] == "OFF"
    assert policy(facade)["built_at"] == int(T + 8 * DAY)


@pytest.mark.parametrize("sessions, usd, off", [(5, -0.01, True), (4, -0.01, False), (5, 0.01, False)])
def test_it_stops_for_a_person_it_costs_money(facade, conn, sessions, usd, off):
    from datetime import datetime
    with conn:
        for i in range(sessions):
            assert lever_savings._insert_event_idempotent(
                conn, timestamp=datetime.fromtimestamp(T - DAY).isoformat(), event_type=skill_bodies.EVENT, tokens_saved=0, cost_saved_usd=usd,
                session_id=f"s{i}", session_uuid=f"s{i}", model="claude-opus-5-6", idempotency_key=f"k{i}", detail={})
    skill_bodies.refresh_policy(facade, conn, now=T)
    assert policy(facade)["off"] is off
    skill_bodies.refresh_policy(facade, conn, now=T + 31 * DAY)
    assert policy(facade)["off"] is False


def test_another_host_gets_no_file(facade, conn, monkeypatch):
    monkeypatch.setattr(facade, "detect_runtime", lambda: "codex")
    assert skill_bodies.refresh_policy(facade, conn, now=T)["state"] == "ABSENT"
    assert not (Path(facade.QUALITY_CACHE_DIR) / skill_bodies.POLICY_FILE).exists()


def test_the_line_shows_only_once_something_was_booked(facade, conn, tmp_path):
    data = lambda: {"levers": lever_savings.summarize(facade, conn, "2000-01-01")}  # noqa: E731
    assert "skill_bodies" not in [x["key"] for x in lever_savings.pilot_levers(data())]
    receipt(facade)
    count(facade, conn, tmp_path, [brought_back(), *turns(4)])
    entry = data()["levers"]["skill_bodies"]
    assert (entry["events"], entry["tier"]) == (1, "measured") and entry["cost_saved_usd"] > 0


@pytest.mark.parametrize("entry, shown", [
    (None, False), ({"events": 0, "status": "not_measured"}, False),
    ({"events": 1, "status": "ok", "tier": "measured", "cost_saved_usd": -0.02, "tokens_saved": 900}, True)])
def test_the_dashboard_has_no_line_for_a_feature_nobody_switched_on(entry, shown):
    from test_lever_savings import _node_eval
    code = (REPO / "skills/token-optimizer/assets/lever_savings.js").read_text(encoding="utf-8")
    head = ("const esc = s => String(s), num = v => Number(v) || 0; const data = JSON.parse(process.argv[2]);\n")
    html = _node_eval(head + code + "\nprocess.stdout.write(leverSavingsHtml(data));",
                      {"savings": {"lever_savings": {} if entry is None else {"skill_bodies": entry}}})
    assert 'data-lever="tool_loading"' in html  # the list itself was drawn
    assert ('data-lever="skill_bodies"' in html) is shown


def test_both_sides_agree_on_names_limits_and_the_note():
    ts = (REPO / "desktop/token-optimizer-desktop/src/skill-bodies.ts").read_text(encoding="utf-8")
    assert f"POLICY_FILE = '{skill_bodies.POLICY_FILE}'" in ts and f"RECEIPT_DIR = '{skill_bodies.RECEIPT_DIR}'" in ts
    assert int(re.search(r"MAX_KEPT = (\d+)", ts)[1]) == skill_bodies.MAX_WHOLE
    template = re.search(r"`(\[Shortened to save room\..*?\])`", ts)[1]
    assert template.replace("${path}", FILE) == note()
    assert skill_bodies.SWITCH in (REPO / "desktop/token-optimizer-desktop/hooks/skill-bodies.ts").read_text(encoding="utf-8")


def test_the_queue_runs_it():
    source = Path(lever_materialize.__file__).read_text(encoding="utf-8")
    assert "skill_bodies.materialize(" in source and "skill_bodies.after_drain(" in source
