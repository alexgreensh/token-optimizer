"""The per-user line for shared session listings: what one session is credited or charged.

Synthetic transcripts only.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import re
import sqlite3
import sys

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
sys.path.insert(0, str(SCRIPTS))

from helpers.measure_split import exec_source_module as _split_exec_module  # noqa: E402
from _measure import lever_materialize, lever_savings, shared_prefix_savings as line  # noqa: E402

MODEL = "claude-opus-4-6"
CORE = "c" * 12000
AGENTS = "Agents:\n" + "- agent: a\n" * 200
SKILLS = "Skills:\n" + "- skill: s\n" * 800
HEAD = line.SECTION_HEAD + "If a later message gives one of these listings again, use the later one."
SECTION = "\n\n".join((HEAD, AGENTS, SKILLS))
PROMPT = "p" * 24000


@pytest.fixture()
def measure(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TOKEN_OPTIMIZER_SNAPSHOT_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("TOKEN_OPTIMIZER_PRICING_TIER", "anthropic")
    monkeypatch.setenv("TOKEN_OPTIMIZER_RUNTIME", "claude")
    monkeypatch.syspath_prepend(str(SCRIPTS))
    sys.modules.pop("measure", None)
    spec = importlib.util.spec_from_file_location("measure", SCRIPTS / "measure.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["measure"] = mod
    _split_exec_module(mod)
    yield mod
    sys.modules.pop("measure", None)


def wrap(text):
    return f"<system-reminder>\n{text}\n</system-reminder>"


def attachment(name, shown="(no content)"):
    return {"type": "attachment", "attachment": {"type": name}, "rendered": [{"content": shown}]}


def snapshot(*blocks):
    return {"type": "attachment", "attachment": {"type": "prompt_snapshot", "systemPrompt": list(blocks)}}


def reply(n, *, read, write, model=MODEL, msg_id=None):
    return {"type": "assistant", "timestamp": f"2026-04-10T10:{n:02d}:00Z", "message": {
        "id": msg_id or f"msg-{n}", "model": model, "usage": {
            "input_tokens": 5, "output_tokens": 9, "cache_read_input_tokens": read,
            "cache_creation_input_tokens": write,
            "cache_creation": {"ephemeral_1h_input_tokens": write, "ephemeral_5m_input_tokens": 0}}}}


def session(*, write, read=20000, shared=True, rows=None, later=2):
    rows = rows if rows is not None else [attachment("agent_listing_delta"), attachment("skill_listing")]
    blocks = [CORE, SECTION] if shared else [CORE]
    return [{"type": "user", "message": {"content": PROMPT}}, *rows, snapshot(*blocks), reply(1, read=read, write=write),
            *[reply(2 + i, read=read + write, write=50) for i in range(later)]]


def cards(measure):
    card = lever_savings._card_for(measure, MODEL, lever_savings._tier_data(measure), as_of=lever_savings._utc_naive("2026-04-10T10:01:00Z"))
    return float(card["cache_write_1h"]), float(card["cache_read"])


# About the messages alone at 0.4 tokens a character; a miss adds the whole system prompt.
WRITE_HIT = int((len(PROMPT) + 24) * 0.4)
WRITE_MISS = int((len(PROMPT) + 24 + len(CORE) + len(SECTION)) * 0.4)


def test_a_hit_is_credited_the_write_it_avoided_at_this_sessions_own_token_rate(measure):
    out = line.price(measure, line.read_session(session(write=WRITE_HIT)))
    write, read = cards(measure)
    tokens = int((len(SECTION) - len(line.SECTION_HEAD)) * WRITE_HIT / (len(PROMPT) + 24))
    assert out["outcome"] == line.HIT and out["tokens"] == tokens
    assert out["usd"] == pytest.approx(tokens * (write - read) / 1e6)


def test_a_miss_and_an_unsure_first_request_are_credited_nothing(measure):
    miss = line.price(measure, line.read_session(session(write=WRITE_MISS)))
    assert (miss["outcome"], miss["usd"], miss["tokens"]) == (line.MISS, 0.0, 0)
    cold = line.price(measure, line.read_session(session(write=WRITE_HIT, read=0)))
    assert (cold["outcome"], cold["usd"]) == (line.MISS, 0.0)
    unsure = line.price(measure, line.read_session(session(write=(WRITE_HIT + WRITE_MISS) // 2)))
    assert (unsure["outcome"], unsure["usd"], unsure["tokens"]) == (line.UNSURE, 0.0, 0)


def test_a_listing_sent_whole_beside_its_old_copy_is_charged_on_every_request(measure):
    rows = [attachment("agent_listing_delta"), attachment("skill_listing", wrap(SKILLS + "- new: n"))]
    chars = len(PROMPT) + 12 + len(wrap(SKILLS + "- new: n"))
    out = line.price(measure, line.read_session(session(write=int(chars * 0.4), rows=rows, later=60)))
    write, read = cards(measure)
    rate = int(chars * 0.4) / chars
    stale = len(SKILLS) + len("- new: n")
    assert out["outcome"] == line.HIT and out["stale_rows"] == 1
    assert out["stale_usd"] == pytest.approx(stale * rate * read * 61 / 1e6)
    assert out["usd"] < 0, "a long session with a stale copy loses money and must say so"


def test_a_listing_the_section_never_held_is_not_charged(measure):
    rows = [attachment("agent_listing_delta"), attachment("mcp_instructions_delta", wrap("Servers:\n- m")), attachment("skill_listing")]
    out = line.price(measure, line.read_session(session(write=WRITE_HIT, rows=rows)))
    assert out["stale_rows"] == 0 and out["stale_usd"] == 0.0


def test_a_listing_taken_back_in_words_is_never_credited(measure):
    note = wrap(f"The listing of MCP server instructions {line.TAKEN_BACK}")
    rows = [attachment("agent_listing_delta"), attachment("skill_listing", note)]
    out = line.price(measure, line.read_session(session(write=WRITE_HIT, rows=rows)))
    assert out["outcome"] == line.HIT and out["tokens"] == 0 and out["saved_usd"] == 0.0
    assert out["usd"] < 0, "the text it took back is still billed on every request"


@pytest.mark.parametrize("records", [
    session(write=WRITE_HIT, shared=False), [], [snapshot(CORE, SECTION)], [None, {"type": "assistant", "message": None}],
    session(write=WRITE_HIT)[:-3] + [reply(1, read=20000, write=WRITE_HIT, model="unknown-model")],
])
def test_nothing_shared_or_nothing_to_price_writes_no_row(measure, records):
    conn = sqlite3.connect(":memory:")
    measure._init_trends_db_on(conn) if hasattr(measure, "_init_trends_db_on") else _schema(conn)
    assert line.record_session(measure, conn, session_uuid="s", records=records)["inserted"] == 0
    assert conn.execute("SELECT COUNT(*) FROM savings_events").fetchone()[0] == 0


def _schema(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS savings_events (id INTEGER PRIMARY KEY, timestamp TEXT, event_type TEXT, tokens_saved INTEGER, "
                 "cost_saved_usd REAL, session_id TEXT, session_uuid TEXT, detail TEXT, model TEXT, unjoinable INTEGER)")


def test_one_row_per_first_request_even_when_a_fork_copied_it(measure):
    conn = sqlite3.connect(":memory:")
    _schema(conn)
    rows = session(write=WRITE_HIT)
    assert line.record_session(measure, conn, session_uuid="one", records=rows)["inserted"] == 1
    assert line.record_session(measure, conn, session_uuid="one", records=rows)["inserted"] == 0
    assert line.record_session(measure, conn, session_uuid="fork", records=rows + [reply(9, read=9000, write=9)])["inserted"] == 0
    (event, detail), = conn.execute("SELECT event_type, detail FROM savings_events").fetchall()
    detail = json.loads(detail)
    assert event == line.EVENT and detail["tier"] == "estimated" and detail["outcome"] == line.HIT
    assert "agent: a" not in json.dumps(detail), "no transcript text in the database"


def test_the_session_end_job_writes_it_and_the_summary_shows_it_as_estimated(measure, tmp_path):
    path = tmp_path / "s.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in session(write=WRITE_HIT)), encoding="utf-8")
    conn = sqlite3.connect(":memory:")
    _schema(conn)
    state, detail = lever_materialize._materialize_job_in_tx(measure, conn, {"session_uuid": "s", "transcript_path": str(path)})
    assert state == lever_materialize.STATE_APPLIED and detail["shared_prefix_inserted"] == 1
    entry = lever_savings.summarize(measure, conn, "2026-01-01", reconcile=False)["shared_prefix"]
    assert entry["status"] == "ok" and entry["tier"] == "estimated" and entry["cost_saved_usd"] > 0
    assert line.EVENT in lever_savings.POPPED_EVENT_TYPES and line.EVENT in measure._RUNWAY_ESTIMATED_EVENT_TYPES


def test_the_module_and_this_line_name_the_section_the_same_way():
    source = (REPO / "desktop/token-optimizer-desktop/src/prefix.ts").read_text(encoding="utf-8")
    head = re.search(r"SECTION_HEAD\s*=\s*'([^']+)'", source).group(1).encode().decode("unicode_escape")
    assert head.startswith(line.SECTION_HEAD)
    assert line.TAKEN_BACK in source
    for name in line.LISTINGS:
        assert f"'{name}'" in source


def skill_row(content, names=("alpha", "beta"), **more):
    return {"type": "attachment", "attachment": {"type": "skill_listing", "content": content, "names": list(names), "isInitial": True}, **more}


# An agent shares a skill's name, and a skill is listed by name only.
MIXED = "\n\n".join((HEAD, "Agents:\n- alpha: an agent", "Skills:\n\n- alpha: first skill\n  second line\n- beta"))


def test_a_skill_list_sent_in_the_system_prompt_is_written_back_into_its_row():
    given = [snapshot(CORE, MIXED), skill_row("(no content)"), reply(1, read=1, write=1)]
    before = json.dumps(given)
    got = list(line.shared_skills(given))
    assert got[1]["attachment"]["content"] == "- alpha: first skill\n  second line\n- beta"
    assert json.dumps(given) == before
    assert [got[0], got[2]] == [given[0], given[2]]


def test_the_row_may_come_before_the_recorded_prompt():
    got = list(line.shared_skills([skill_row("(no content)"), snapshot(CORE, MIXED)]))
    assert "first skill" in got[0]["attachment"]["content"]


@pytest.mark.parametrize("rows", [
    [snapshot(CORE), skill_row("(no content)")],
    [snapshot(CORE, MIXED), skill_row("- alpha: its own words\n- beta")],
    [snapshot(CORE, MIXED), skill_row("(no content)", names=("alpha", "gamma"))],
    [snapshot(CORE, MIXED), skill_row("(no content)", names=())],
    [snapshot(CORE, MIXED), skill_row("(no content)", isSidechain=True)],
    [{"type": "attachment", "attachment": {"type": "prompt_snapshot", "systemPrompt": None}}, skill_row("(no content)"), None, "x"],
], ids=["nothing shared", "row went out whole", "a skill the section lacks", "no names", "subagent", "damaged"])
def test_any_other_row_is_left_as_it_was(rows):
    assert list(line.shared_skills(rows)) == rows


def test_a_single_skill_listed_by_name_only_is_found_at_the_very_end():
    end = "\n\n".join((HEAD, "Skills:\n\n- alpha"))
    got = list(line.shared_skills([snapshot(CORE, end), skill_row("(no content)", names=("alpha",))]))
    assert got[1]["attachment"]["content"] == "- alpha"
