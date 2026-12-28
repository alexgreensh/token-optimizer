"""Setup text a request wrote to the cache is saved at the write price it paid, not at the read price."""
import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/token-optimizer/scripts"))
from test_structural_ledger import HOME, LOCAL, _db, _mods, _req, _session, _trim, m  # noqa: E402,F401
from _measure import setup_attachment_counter, setup_step, setup_writes, structural_ledger  # noqa: E402

OPUS56 = {"input": 4.0, "cache_write": 5.0, "cache_write_1h": 8.0, "cache_read": 0.2, "output": 20.0}
FIRST = {"total": 50_000, "read": 15_000, "components": {"first_user": 500, "agents": 1_500, "skills": 6_000}}


def _claims(m, requests, component="skills", observed=None, tokens=1000):
    """value_trims over one session whose requests are (cr, cc written for an hour)."""
    L, _, _, _, V = _mods()
    conn = _db(m)
    day = datetime.now().replace(hour=12, minute=0, second=0, microsecond=0) - timedelta(days=1)
    d = day.strftime("%Y-%m-%d")
    _session(conn, m, "s1", LOCAL, day)
    for n, (cr, cc) in enumerate(requests):
        _req(conn, m, "s1", n + 1, d, cr=cr, cc=cc, cc_1h=cc)
    conn.commit()
    trims = L.load_trims_from([_trim(L, (day - timedelta(hours=2)).astimezone().isoformat(), tokens=tokens, comp=component)])
    seen = {m._stable_hash63("s1"): observed} if observed else None
    out = V.value_trims(conn, trims, d, d, lambda model, p: OPUS56, HOME, observed=seen)
    conn.close()
    return out["trims"][trims[0]["id"]], out["days"][d]


def test_a_thousand_tokens_written_once_and_read_twice_until_a_compaction(m):
    """The same 1,000 tokens cost $0.0084 as a removed output, as our own note and as setup."""
    got, day = _claims(m, [(0, 40_000), (40_000, 100), (40_100, 100)])
    removed = 1000 * m._counted_oneshot_rate(OPUS56, (40_000, 40_000, 0, 0))[0] / 1e6 + 2 * 1000 * 0.2 / 1e6
    assert got["usd"] == pytest.approx(removed) == pytest.approx(0.0084)
    assert (got["read_tokens"], got["write_tokens"], got["requests"]) == (2000, 1000, 3)
    assert got["write_1h_usd"] == pytest.approx(0.008) and got["write_5m_usd"] == 0
    assert day == {"tokens": 3000, "usd": pytest.approx(0.0084)}


def test_a_first_request_that_read_only_the_system_part_wrote_the_setup(m):
    first, turn, rebuilt = (15_000, 35_000), (50_000, 900), (15_000, 60_000)
    got, _ = _claims(m, [first, turn, rebuilt], observed=FIRST)
    assert (got["read_tokens"], got["write_tokens"]) == (1000, 2000)
    # Without the first-call reading nothing shows where the setup stood: read price.
    got, _ = _claims_fresh(m, [first, turn, rebuilt])
    assert (got["read_tokens"], got["write_tokens"]) == (3000, 0)


def _claims_fresh(m, requests):
    conn = m._init_trends_db()
    conn.execute("DELETE FROM usage_request_claims")
    conn.execute("DELETE FROM session_log")
    conn.commit()
    conn.close()
    return _claims(m, requests)


def test_writing_other_text_is_not_writing_the_setup(m):
    got, _ = _claims(m, [(50_000, 30_000), (16_000, 90_000)], observed=FIRST)
    assert (got["read_tokens"], got["write_tokens"]) == (2000, 0)


def test_a_first_request_that_found_the_message_cached_read_the_setup():
    cached = {**FIRST, "read": 49_000}
    at = setup_writes.limit(cached, "skills", 1000)
    assert not setup_writes.wrote(at, 49_000, 1_000)
    assert setup_writes.wrote(at, 0, 50_000)                 # a full rewrite later is still one


def test_a_part_the_session_never_sent_was_not_written():
    assert setup_writes.limit({**FIRST, "components": {"first_user": 5}}, "agents", 10) is None
    assert setup_writes.limit(None, "agents", 10) is None     # subagents carry no agent list


def test_requests_of_others_in_a_session_leave_the_least_it_wrote():
    rows = [("d", "x", 1, 15_000, 35_000, 35_000, 50_000), ("d", "x", 1, 0, 40_000, 40_000, 40_000),
            ("d", "x", 1, 50_000, 10, 10, 50_010)]
    card_at = lambda model, prompt, day: OPUS56  # noqa: E731
    assert setup_writes.of_session(FIRST, rows, 3, 3, card_at)["agents"] == (2, pytest.approx(16e-6), 0)
    assert setup_writes.of_session(FIRST, rows, 2, 3, card_at)["agents"][0] == 1
    assert setup_writes.of_session(FIRST, rows, 1, 3, card_at) == {}


def test_a_session_without_an_agent_list_gets_neither_price():
    def one(version, parts):
        return {"version": version, "components": parts}
    listed, none, old, moved = (one("2.1.300", {"agents": 9}), one("2.1.356", {"first_user": 3}),
                                one("2.1.176", {"first_user": 3}), one("2.1.356", {"agents": 0}))
    rows = [listed, none, old, moved, one(None, {})]
    setup_writes.never_sent(rows)
    assert [bool(r.get("absent")) for r in rows] == [False, True, False, False, False]
    trim = T0.timestamp()
    series = [{"ts_epoch": trim + (i - 25) * 60, "total": 60_000 if i < 25 else 45_000, "components": {"first_user": 0},
               "api_calls": 10, "model": "m1"} for i in range(50)]
    series[-1]["absent"] = ("agents",)
    step = setup_step.measure_step(series, trim, rate_fn=lambda model: 2e-7, shares={"agents": 1.0})
    assert step["calls_since"] == 240 and step["usd"] == pytest.approx(15_000 * 240 * 2e-7)


# ---- the first-call step ----------------------------------------------------

T0 = datetime(2030, 1, 1, tzinfo=timezone.utc)


def test_a_step_prices_the_calls_that_wrote_the_list_at_the_write_price(tmp_path, m):
    """50 sessions, 20 calls each: call 1 writes the agent list, the rest read it."""
    data = tmp_path / "data"
    data.mkdir()
    conn = sqlite3.connect(data / "trends.db")
    conn.execute("CREATE TABLE session_log(jsonl_path TEXT, api_calls INTEGER, session_uuid TEXT, is_sidechain INTEGER DEFAULT 0)")
    conn.execute("CREATE TABLE usage_request_claims(owner_hash INTEGER, day TEXT, model TEXT, calls INTEGER, cr INTEGER, "
                 "cc INTEGER, cc_1h INTEGER, inp INTEGER)")
    trim_ts = (T0 + timedelta(hours=24, minutes=30)).isoformat()
    structural_ledger.record_trim(data, structural_ledger.make_trim(
        "agents", "old", "global", 20_000, 5_000, trim_ts, "audit_action", evidence="e"))
    for i in range(50):
        path, ts = tmp_path / ("t%d.jsonl" % i), (T0 + timedelta(hours=i)).isoformat()
        wrote = 45_000 if i < 25 else 30_000
        rows = [{"type": "attachment", "attachment": {"type": "agent_listing_delta", "addedLines": ["a" * 4000]}},
                {"type": "user", "message": {"role": "user", "content": "x" * 400}},
                {"type": "assistant", "timestamp": ts, "message": {"model": "m1", "usage": {
                    "input_tokens": 0, "cache_read_input_tokens": 15_000, "cache_creation_input_tokens": wrote}}}]
        path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        conn.execute("INSERT INTO session_log VALUES (?,?,?,0)", (str(path), 20, "u%d" % i))
        owner = m._stable_hash63("u%d" % i)
        conn.execute("INSERT INTO usage_request_claims VALUES (?,?,?,1,15000,?,?,0)", (owner, ts[:10], "m1", wrote, wrote))
        conn.executemany("INSERT INTO usage_request_claims VALUES (?,?,?,1,60000,50,50,0)", [(owner, ts[:10], "m1")] * 19)
    conn.commit()
    conn.close()
    out = setup_step.collect(data / "trends.db", data, card_fn=lambda model, prompt: OPUS56)
    step = out["steps"][0]
    assert step["status"] == "measured" and step["calls_since"] == 500
    assert step["usd"] == pytest.approx(15_000 * (475 * 0.2 + 25 * 8.0) / 1e6, abs=1e-3)
    assert "owners" not in out


def _history(tmp_path, m, note, turns, foreign=(), first=(15_000, 30_000)):
    """50 sessions around one agent trim. note(i): the agent list note of session i. turns: its requests after
    the first as (read, written), or a record as it stands. foreign: requests of subagents billed under it."""
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    conn = sqlite3.connect(data / "trends.db")
    conn.execute("CREATE TABLE session_log(jsonl_path TEXT, api_calls INTEGER, session_uuid TEXT, is_sidechain INTEGER DEFAULT 0)")
    conn.execute("CREATE TABLE usage_request_claims(request_hash INTEGER, owner_hash INTEGER, day TEXT, model TEXT, calls INTEGER, "
                 "cr INTEGER, cc INTEGER, cc_1h INTEGER, inp INTEGER)")
    structural_ledger.record_trim(data, structural_ledger.make_trim(
        "agents", "old", "global", 20_000, 5_000, (T0 + timedelta(hours=24, minutes=30)).isoformat(), "audit_action", evidence="e"))
    for i in range(50):
        path, ts = tmp_path / ("h%d.jsonl" % i), (T0 + timedelta(hours=i)).isoformat()
        rows, bills = [note(i), {"type": "user", "message": {"role": "user", "content": "x" * 400}}], []
        for n, turn in enumerate([(15_000, 45_000) if i < 25 else first, *turns]):
            if not isinstance(turn, tuple):
                rows.append(turn)
                continue
            row = _reply(ts, "r%d-%d" % (i, n), *turn)
            row["message"]["usage"]["input_tokens"] = 0
            rows.append(row)
            bills.append((m._stable_hash63(m._request_base_key(m._usage_request_key(row, row["message"]))), *turn))
        path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        conn.execute("INSERT INTO session_log VALUES (?,?,?,0)", (str(path), len(bills), "u%d" % i))
        bills += [(i * 1000 + k, *f) for k, f in enumerate(foreign)]
        conn.executemany("INSERT INTO usage_request_claims VALUES (?,?,?,?,1,?,?,?,0)",
                         [(h, m._stable_hash63("u%d" % i), ts[:10], "m1", cr, cc, cc) for h, cr, cc in bills])
    conn.commit()
    conn.close()
    return setup_step.collect(data / "trends.db", data, card_fn=lambda model, prompt: OPUS56)["steps"][0]


def _list(*own):
    names = ["general-purpose", "Explore", *own]
    return {"type": "attachment", "attachment": {"type": "agent_listing_delta", "addedTypes": names, "isInitial": True,
                                                 "addedLines": ["a" * 2000] * len(names), "builtInTypes": names[:2]}}


def test_a_session_with_only_built_in_agents_never_carried_a_trimmed_one(tmp_path, m):
    turns = [(45_000, 50)] * 3
    step = _history(tmp_path, m, lambda i: _list("mine") if i % 5 else _list(), turns)
    assert step["status"] == "measured" and step["calls_since"] == 20 * 4     # 5 of the 25 sessions since the trim do not count


def test_who_trimmed_the_last_own_agent_keeps_the_saving(tmp_path, m):
    step = _history(tmp_path, m, lambda i: _list("mine") if i < 25 else _list(), [(45_000, 50)] * 3)
    assert step["calls_since"] == 25 * 4


SMALL = {"type": "system", "subtype": "compact_boundary"}
# 1 writes the list, 2 reads it; after the compaction 3 writes it behind a longer front, 4 reads it, 5 rebuilds it
LIFE = [(45_000, 50), SMALL, _list("mine"), (20_000, 12_000), (32_000, 50), (20_000, 14_000)]


def _dollars(reads, writes):
    return pytest.approx(15_000 * 25 * (reads * 0.2 + writes * 8.0) / 1e6, abs=1e-3)


def test_each_stretch_between_compactions_has_its_own_position(tmp_path, m):
    step = _history(tmp_path, m, lambda i: _list("mine"), LIFE)
    assert step["calls_since"] == 25 * 5 and step["usd"] == _dollars(2, 3)


def test_requests_of_subagents_take_no_write_away_and_add_none(tmp_path, m):
    step = _history(tmp_path, m, lambda i: _list("mine"), LIFE, foreign=[(0, 20_000)] * 4)
    assert step["calls_since"] == 25 * 5 and step["usd"] == _dollars(2, 3)


def test_after_a_compaction_without_a_new_list_everything_stays_at_the_read_price(tmp_path, m):
    step = _history(tmp_path, m, lambda i: _list("mine"), [SMALL, (20_000, 12_000), (0, 40_000)])
    assert step["usd"] == _dollars(2, 1)


def test_a_first_request_that_may_have_read_the_list_is_not_priced_as_a_write(tmp_path, m):
    # it wrote 1,550 tokens, enough for the list (1,500), but the list and the prompt together are 1,600
    step = _history(tmp_path, m, lambda i: _list("mine"), [(45_000, 50)], first=(43_450, 1_550))
    assert step["calls_since"] == 25 * 2 and step["usd"] == _dollars(2, 0)


def test_without_the_transcript_reading_the_bills_give_the_least(tmp_path, m, monkeypatch):
    from _measure import setup_subagents
    monkeypatch.setattr(setup_subagents.Sessions, "observe", lambda self, path: None)
    step = _history(tmp_path, m, lambda i: _list("mine"), LIFE, foreign=[(0, 20_000)] * 4)
    assert step["usd"] == _dollars(4, 1)     # five requests fit, four are not its own


# ---- the listing counted from the transcript ----------------------------------

def _listing(ts, text):
    return {"type": "attachment", "timestamp": ts, "attachment": {"type": "skill_listing", "content": text}}


def _reply(ts, rid, cr, cc):
    return {"type": "assistant", "timestamp": ts, "requestId": rid, "message": {"model": "m1", "usage": {
        "input_tokens": 1, "cache_read_input_tokens": cr, "cache_creation_input_tokens": cc,
        "cache_creation": {"ephemeral_1h_input_tokens": cc, "ephemeral_5m_input_tokens": 0}}}}


def test_a_shorter_listing_is_credited_as_written_then_read():
    before = [_listing("2030-01-01T00:00:00Z", "s" * 8000)]
    after = [_listing("2030-01-02T00:00:00Z", "s" * 4000), _reply("2030-01-02T00:00:01Z", "r1", 15_000, 20_000),
             _reply("2030-01-02T00:00:02Z", "r2", 35_000, 100), _reply("2030-01-02T00:00:03Z", "r3", 35_100, 5_000)]
    got = setup_attachment_counter.measure(before, after, "2030-01-01T12:00:00Z", "skill_listing",
                                           lambda s: len(s) / 4, lambda model, prompt: OPUS56)
    assert (got["calls"], got["write_tokens"], got["read_tokens"]) == (3, 1000, 2000)
    assert got["usd"] == pytest.approx(0.0084)
