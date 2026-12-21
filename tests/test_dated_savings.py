"""A saving never grows because a list price stepped later.

gemini-4-argon: 2/10/0.1 per MTok through 2026-11-30, 4/20/0.2 from 2026-12-01.
Each surface prices the same event with the clock on either side of the step and
must give the same hand-computed dollars. No day known: the cheaper card.
"""
import ast
import importlib
import json
import re
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "skills" / "token-optimizer" / "scripts"
ARGON, OPUS, GPT = "gemini-4-argon", "claude-opus-5-5", "gpt-5.4"
UUID = "11111111-2222-3333-4444-555555555555"
NOV, DEC = "2026-11-30T12:00:00", "2026-12-01T12:00:00"
NOV_DT, DEC_DT = datetime.fromisoformat(NOV), datetime.fromisoformat(DEC)
CLOCKS = ("2026-11-30", "2026-12-01", "2027-06-01")


@pytest.fixture
def m(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    for key, value in (("HOME", home), ("CLAUDE_CONFIG_DIR", home / ".claude"), ("TOKEN_OPTIMIZER_SNAPSHOT_DIR", tmp_path / "snap")):
        monkeypatch.setenv(key, str(value))
    monkeypatch.setenv("TOKEN_OPTIMIZER_RUNTIME", "claude")
    # The suite pins the clock at import, which skips the bundled table; it is set per read below.
    monkeypatch.delenv("TOKEN_OPTIMIZER_PRICING_AS_OF", raising=False)
    monkeypatch.syspath_prepend(str(SCRIPTS))
    saved = sys.modules.pop("measure", None)
    mod = importlib.import_module("measure")
    assert mod.DATED_PRICES[ARGON]
    yield mod
    sys.modules.pop("measure", None)
    if saved is not None:
        sys.modules["measure"] = saved


@pytest.fixture
def same(monkeypatch):
    """Read with the clock before, on and after the step: one answer."""
    def check(read, want):
        for day in CLOCKS:
            monkeypatch.setenv("TOKEN_OPTIMIZER_PRICING_AS_OF", day)
            assert read() == pytest.approx(want, abs=1e-9), day
    return check


def tier(m):
    return m.PRICING_TIERS[m._load_pricing_tier()]


@pytest.mark.parametrize("when,inp", [
    ("2026-11-30", 2), ("2026-12-01", 4), (NOV, 2), (DEC, 4), (NOV_DT, 2), (DEC_DT, 4), (NOV_DT.timestamp(), 2),
    (DEC_DT.timestamp(), 4), ("2026-11-30T12:00:00Z", 2), ("2026-12-01T12:00:00.500+00:00", 4),
    # No usable day: the cheaper card, never the dearer.
    (None, 2), ("", 2), ("garbage", 2), ("2026-13-45", 2), (float("nan"), 2), (-1, 2), (True, 2)])
def test_counted_exact_card(m, same, when, inp):
    for model in (ARGON, "google/" + ARGON):
        same(lambda: m._counted_exact_card(model, tier(m), None, when)["input"], inp)


def test_the_cheaper_card_is_chosen_by_price_not_by_age(m, same, monkeypatch):
    # A price cut: unknown day must take the newer, lower card.
    old = {"input": 9.0, "output": 9.0, "cache_read": 0.9}
    monkeypatch.setattr(m, "DATED_PRICES", {ARGON: [{"before": "2026-12-01", "card": old}]})
    same(lambda: m._counted_exact_card(ARGON, tier(m))["input"], 4)
    same(lambda: m._model_rate_per_mtok(ARGON), 4)
    same(lambda: m._compression_row_rate(ARGON, 0, tier(m)), 4)


def test_counted_turns(m, same):
    turns = [(NOV_DT, ARGON, 1000), (DEC_DT, ARGON, 1000)]
    # 1M tokens: first call at input 2, then one re-read at 0.2 (Dec 1 card).
    read = lambda: m._counted_score_detail(turns, [], NOV_DT - timedelta(hours=1), 1_000_000, tier(m))  # noqa: E731
    same(lambda: read()["oneshot_usd"], 2.0)
    same(lambda: read()["reread_usd"], 0.2)


def test_fresh_session_and_compaction_credit(m, same):
    from _measure import mod_compaction_booking
    base = {"observed": True, "reread_tokens": 0, "turns_counted": 0, "reread_usd": 0.0, "priced_reread_turns": 0}
    score = lambda: mod_compaction_booking.adjust_score(  # noqa: E731
        m, "clean", "5m", [(NOV_DT, ARGON, 1000)], NOV_DT - timedelta(hours=1), 1_000_000, tier(m), base)
    same(lambda: score()["reread_usd"], 0.1)


def session(conn, models, uuid=UUID):
    conn.execute("INSERT INTO session_log (jsonl_path,date,session_uuid,model_usage_json,model_usage_breakdown_json) VALUES (?,?,?,?,?)",
                 ("/x" + uuid, NOV[:10], uuid, json.dumps(models),
                  json.dumps({k: {"fresh_input": v, "cache_read": v, "output": v} for k, v in models.items()})))


def test_counted_rows_without_turn_evidence(m, same):
    conn = m._init_trends_db()
    session(conn, {ARGON: 100})
    row = {"tokens": 1_000_000, "reread_tokens": 1_000_000, "oneshot_usd": 0, "reread_usd": 0, "session_uuid": UUID,
           "source": "sv", "pricing_detail": None, "transcript_mtime": None}
    usd = lambda ts: (lambda r: r["oneshot_usd"] + r["reread_usd"])(m._counted_rollup_rows([dict(row, event_ts=ts)], conn))  # noqa: E731
    same(lambda: usd(NOV), 2.1)
    same(lambda: usd(DEC), 4.2)
    same(lambda: usd(None), 2.1)
    assert "cheaper" in m._counted_rollup_rows([dict(row, event_ts=None)], conn)["price_basis"]
    assert "price_basis" not in m._counted_rollup_rows([dict(row, event_ts=NOV)], conn)
    # Two rows of one session on either side of the step keep their own cards.
    both = m._counted_rollup_rows([dict(row, event_ts=NOV), dict(row, event_ts=DEC)], conn)
    assert both["oneshot_usd"] + both["reread_usd"] == pytest.approx(6.3)
    conn.close()


def test_resume_lean(m, same, monkeypatch):
    from _measure import counted_pricing_v5
    # Family labels only match Claude ids; the day handling is what is under test.
    monkeypatch.setattr(counted_pricing_v5, "resume_exact_model", lambda breakdown, family: ARGON)
    conn = m._init_trends_db()
    session(conn, {ARGON: 100})
    for ts in (NOV, DEC):
        conn.execute("INSERT INTO savings_events (timestamp,event_type,tokens_saved,cost_saved_usd,session_uuid,model,detail) VALUES (?,?,?,?,?,?,?)",
                     (ts, "resume_lean", 1_000_000, 0.0, UUID, "sonnet", "last-turn context (warm cache-read, $0.5/MTok)"))
    out = lambda: counted_pricing_v5.resume_lean_reprice(  # noqa: E731
        conn, "savings_events", "2026-01-01", lambda model, day: m._counted_exact_card(model, tier(m), None, day))
    same(lambda: out()["delta_usd"], 0.3)  # 0.1 + 0.2
    conn.close()


def test_savings_summary_hands_resume_lean_a_dated_card(m, same, monkeypatch):
    from _measure import counted_pricing_v5
    seen = []
    real = counted_pricing_v5.resume_lean_reprice
    monkeypatch.setattr(counted_pricing_v5, "resume_lean_reprice", lambda *a: seen.append(a[3]) or real(*a))
    m._init_trends_db().close()
    m._get_savings_summary(since="2026-01-01")
    assert seen
    for when, inp in ((NOV, 2), (DEC, 4), (None, 2)):
        same(lambda: seen[0](ARGON, when)["input"], inp)


@pytest.mark.parametrize("by_day", [False, True])
def test_event_reprice(m, same, by_day):
    conn = m._init_trends_db()
    other = UUID.replace("1", "9")
    session(conn, {ARGON: 100})
    session(conn, {OPUS: 100}, other)
    for ts, uid in ((NOV, UUID), (DEC, UUID), (NOV, other), (DEC, other)):
        conn.execute("INSERT INTO savings_events (timestamp,event_type,tokens_saved,cost_saved_usd,session_uuid,model) VALUES (?,?,?,?,?,?)",
                     (ts, "tool_archive", 1_000_000, 0.0, uid, "sonnet"))
    opus = tier(m)["claude_models"]["opus_5_5"]["input"]
    # argon 2 + 4, plus two Opus rows at the Opus card.
    same(lambda: sum(m._session_model_reprice(conn, "2026-01-01", by_day=by_day)[0].values()), 6 + 2 * opus)
    if by_day:
        assert m._session_model_reprice(conn, "2026-01-01", by_day=True)[0][("2026-11-30", "tool_archive")] == pytest.approx(2 + opus)
    assert m._session_model_reprice(conn, "2026-01-01", by_day=by_day)[1:] == (4_000_000, 0)
    conn.close()


def compression(m, rows):
    conn = m._init_trends_db()
    for ts, uid, model in rows:
        conn.execute("INSERT INTO compression_events (timestamp,session_id,session_uuid,feature,original_tokens,compressed_tokens,tier,model,verified)"
                     " VALUES (?,?,?,?,?,?,?,?,1)", (ts, uid, uid, "bash_compress_git", 1_000_000, 0, "measured", model))
    conn.commit()
    return conn


@pytest.mark.parametrize("stamp", [ARGON, "unknown"])
def test_compression_summary_and_buckets(m, same, stamp):
    conn = compression(m, [(NOV, UUID, stamp), (DEC, UUID, stamp)])
    session(conn, {ARGON: 100})
    conn.commit()
    same(lambda: m._get_compression_summary(since="2026-01-01")["by_feature"]["bash_compress_git"]["cost_saved_usd"], 6.0)
    same(lambda: m._realized_savings_buckets(conn, "2026-01-01")[""]["usd"], 6.0)
    days = lambda d: m._realized_savings_buckets(conn, "2026-01-01", by_day=True)[d]["usd"]  # noqa: E731
    same(lambda: days("2026-11-30"), 2.0)
    same(lambda: days("2026-12-01"), 4.0)
    conn.close()


@pytest.mark.parametrize("stamp", [ARGON, "unknown"])
def test_compression_row_without_a_day_takes_the_cheaper_card_and_says_so(m, same, stamp):
    conn = compression(m, [("not a date", UUID, stamp)])
    session(conn, {ARGON: 100})
    conn.commit()
    conn.close()
    row = lambda: m._get_compression_summary(since="2026-01-01")["by_feature"]["bash_compress_git"]  # noqa: E731
    same(lambda: row()["cost_saved_usd"], 2.0)
    assert "cheaper" in row()["price_basis"]


def test_rate_helpers(m, same):
    for day, inp, out in (("2026-11-30", 2, 10), ("2026-12-01", 4, 20), (None, 2, 10)):
        same(lambda: m._model_rate_per_mtok(ARGON, day), inp)
        same(lambda: m._model_output_rate_per_mtok(ARGON, day), out)
        same(lambda: m._input_and_cached_read_rates(ARGON, day), (inp, inp / 20))
    same(lambda: m._compression_row_rate(ARGON, 0, tier(m)), 2)


def test_output_waste_has_no_day(m, same, monkeypatch):
    monkeypatch.setattr(m, "_sum_tool_calls", lambda days=None: {"Write": 100, "Edit": 1})
    monkeypatch.setattr(m, "_resolve_session_model", lambda *a: ARGON)
    out = m._estimate_output_waste(days=30)
    same(lambda: m._estimate_output_waste(days=30)["cost_saved_usd"], round(out["tokens_saved"] * 10 / 1e6, 4))
    assert "cheaper" in out["price_basis"]
    monkeypatch.setattr(m, "_resolve_session_model", lambda *a: OPUS)
    assert "price_basis" not in m._estimate_output_waste(days=30)


def test_structural_value(m, same):
    from _measure import structural_value as sv
    card = lambda: sv.card_resolver(m)  # noqa: E731
    same(lambda: card().on_day(ARGON, 10, "2026-11-30")["cache_read"], 0.1)
    same(lambda: card().on_day(ARGON, 10, "2026-12-01")["cache_read"], 0.2)
    one = card()  # one resolver, both days: its cache must not mix them
    assert [one.on_day(ARGON, 10, d)["cache_read"] for d in ("2026-12-01", "2026-11-30", None)] == [0.2, 0.1, 0.1]


@pytest.mark.parametrize("projected,want", [(False, 0.3), (True, 0.4)])
def test_structural_trims_use_the_request_day_and_projections_the_current_card(m, monkeypatch, projected, want):
    from _measure import structural_value as sv
    rows = [("o", day, ARGON, 1, 1, 0, 0, 0, 0) for day in ("2026-11-30", "2026-12-01")]
    monkeypatch.setattr(sv, "load_requests", lambda *a: rows)
    monkeypatch.setenv("TOKEN_OPTIMIZER_PRICING_AS_OF", "2026-12-01")
    trim = {"id": "t", "scope": "global", "tokens": 1_000_000, "ts_epoch": 0.0, "closed_at": None}
    out = sv.value_trims(None, [trim], "2026-11-30", "2026-12-01", sv.card_resolver(m), "/h", projected=projected,
                         sessions={"o": ("/p", 1.0, False)})
    assert out["trims"]["t"]["usd"] == pytest.approx(want)


def test_setup_trims(m, same):
    from _measure import setup_attachment_counter as sac
    from _measure import setup_step, structural_value
    att = lambda ts, n: {"type": "attachment", "timestamp": ts, "attachment": {"type": "skill_listing", "isInitial": True, "content": "x" * n}}  # noqa: E731
    call = {"type": "assistant", "timestamp": "2026-11-30T12:00:01Z", "requestId": "r",
            "message": {"model": ARGON, "usage": {"cache_read_input_tokens": 100}}}
    got = lambda: sac.measure([att("2026-11-01T00:00:00Z", 2_000_000)], [att("2026-11-30T00:00:00Z", 1_000_000), call],  # noqa: E731
                              "2026-11-30T00:00:00Z", "skill_listing", len, structural_value.card_resolver(m))
    same(lambda: got()["usd"], 0.1)
    t0 = NOV_DT.timestamp() - 50 * 600
    rows = [{"ts_epoch": t0 + i * 600, "total": 60_000 if i < 25 else 45_000, "api_calls": 50, "model": ARGON,
             "components": {"first_user": 100}} for i in range(50)]
    rates = []

    def rate(_model):
        raise AssertionError("no day given")
    rate.on_day = lambda model, when: rates.append((model, when)) or 1e-7
    out = setup_step.measure_step(rows, t0 + 24.5 * 600, rate_fn=rate)
    assert out["status"] == "measured" and rates[-1] == (ARGON, rows[-1]["ts_epoch"])


def test_cold_guard(m, same, monkeypatch):
    from _measure import cold_guard
    block = {"model": ARGON, "context": 1_000_000, "ttl": "5m", "told_at": NOV_DT.timestamp(),
             "handover": {"write_unknown": False, "model": ARGON, "context": 1, "write_1h": 0, "write_5m": 0}}
    card = lambda when: cold_guard._price_card(m, ARGON, 1000, when)["input"]  # noqa: E731
    same(lambda: card(block["told_at"]), 2)
    # Both cards of a block come from the moment it was shown.
    seen = []
    monkeypatch.setattr(cold_guard, "_price_card", lambda f, mo, c, when: seen.append(when) or {"cache_write": 3, "cache_read": 1, "input": 2})
    cold_guard._net_estimate(m, block)
    assert seen == [block["told_at"]] * 2
    # The text quotes the price of the next message: current card.
    cold_guard.texts(m, 1000, ARGON, 4000, "5m")
    assert str(seen[-1])[:10] == str(m._pricing_as_of())[:10]


def test_lean_resume_carry(m, same):
    import lean_resume_carry
    same(lambda: lean_resume_carry._card_for(m, ARGON, 1000, tier(m), None, NOV_DT)["cache_read"], 0.1)
    same(lambda: lean_resume_carry._card_for(m, ARGON, 1000, tier(m), None, DEC_DT)["cache_read"], 0.2)


def test_transcript_backfill_prices_the_event_day():
    sys.path.insert(0, str(SCRIPTS))
    from _measure import transcript_backfill as tb
    asked = []
    event = {"tool_use_id": "t", "tool": "mcp__x", "ts": "2026-11-30T12:00:00Z", "model": ARGON, "text": "x", "original_chars": 400_000}
    scan = {"sized": [event]}
    tb.build_rows(UUID, scan, lambda t: 1, lambda n: 100_000, lambda *a: asked.append(a) or 2.0)
    assert asked and asked[0][0] == ARGON and asked[0][1][:10] == "2026-11-30"


def test_nudge_follow_through(m, same, tmp_path, monkeypatch):
    from _measure import nudge_followthrough as nudge
    rows = [{"type": "system", "subtype": "compact_boundary", "timestamp": "2026-11-30T11:59:00+00:00"}]
    for n, ts in enumerate(("2026-11-30T12:00:00+00:00", "2026-12-01T12:00:00+00:00")):
        rows.append({"type": "assistant", "timestamp": ts, "uuid": str(n),
                     "message": {"id": str(n), "model": ARGON, "usage": {"cache_read_input_tokens": 0, "input_tokens": 1}}})
    path = tmp_path / "s.jsonl"
    path.write_text("\n".join(map(json.dumps, rows)))

    def booked():
        db = tmp_path / f"n{len(list(tmp_path.glob('n*.db')))}.db"
        monkeypatch.setattr(m, "_init_trends_db", lambda: sqlite3.connect(db))
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE savings_events (id INTEGER PRIMARY KEY, timestamp TEXT, event_type TEXT, tokens_saved INTEGER, cost_saved_usd REAL, session_id TEXT, session_uuid TEXT, detail TEXT, model TEXT, unjoinable INTEGER)")
        conn.execute("CREATE TABLE compression_events (timestamp TEXT, session_uuid TEXT, session_id TEXT, feature TEXT, verified INTEGER)")
        nudge._schema(conn)
        conn.execute("INSERT INTO nudge_events(session_uuid,kind,ts,context_tokens,transcript_path) VALUES(?,?,?,?,?)",
                     ("s", "compact", "2026-11-30T11:58:00+00:00", 1_000_001, str(path)))
        conn.commit()
        nudge.resolve(m)
        got = conn.execute("SELECT cost_saved_usd FROM savings_events").fetchone()
        conn.close()
        return got[0]
    # 1M avoided on each request: 0.1 on Nov 30, 0.2 on Dec 1.
    same(booked, 0.3)


def test_deterministic_candidates(m, same, tmp_path, monkeypatch):
    import deterministic_candidates as dc
    line = {"type": "assistant", "timestamp": "2026-11-30T12:00:00Z", "requestId": "r1",
            "message": {"id": "m1", "role": "assistant", "model": ARGON, "content": [], "usage": {"input_tokens": 1_000_000}}}
    path = tmp_path / "t.jsonl"
    path.write_text(json.dumps(line) + "\n")
    caught = {}
    monkeypatch.setattr(m, "deterministic_candidates", SimpleNamespace(
        BASIS="x", run=lambda runtime, files, price, **kw: caught.update(price=price) or {}))
    monkeypatch.setattr(m, "_find_all_jsonl_files", lambda **kw: [])
    m._deterministic_candidates_data(days=30)
    price = caught["price"]

    def cost(turn):
        trace = dc.Trace("s")
        trace.turns = [turn]
        return dc._price_turns([trace], [(0, 0)], price)
    turn = dc.Turn(0)
    turn.model, turn.fresh, turn.day = ARGON, 1_000_000, "2026-11-30T12:00:00Z"
    same(lambda: cost(turn)["cost_usd"], 2.0)
    turn.day = "2026-12-01T12:00:00Z"
    same(lambda: cost(turn)["cost_usd"], 4.0)
    assert "price_basis" not in cost(turn)
    turn.day = None
    same(lambda: cost(turn)["cost_usd"], 2.0)
    assert "cheaper" in cost(turn)["price_basis"]


def test_both_transcript_parsers_stamp_the_turn_day(tmp_path):
    import deterministic_candidates as dc
    keys = dc._KeyMaker.__new__(dc._KeyMaker)  # no tool calls here, so it is never used
    claude = {"type": "assistant", "timestamp": NOV + "Z", "requestId": "r1", "message": {
        "id": "m1", "role": "assistant", "model": ARGON, "content": [], "usage": {"input_tokens": 10}}}
    codex = [{"type": "turn_context", "timestamp": NOV + "Z", "payload": {"model": ARGON}},
             {"type": "event_msg", "timestamp": NOV + "Z", "payload": {"type": "token_count", "info": {
                 "total_token_usage": {"input_tokens": 10, "cached_input_tokens": 0, "output_tokens": 1},
                 "last_token_usage": {"input_tokens": 10, "cached_input_tokens": 0, "output_tokens": 1}}}}]
    for name, rows, read in (("c", [claude], lambda p: dc.extract_claude(p, keys, set())),
                             ("x", codex, lambda p: dc.extract_codex(p, keys, set()))):
        path = tmp_path / (name + ".jsonl")
        path.write_text("\n".join(map(json.dumps, rows)) + "\n")
        assert [t.day for t in read(path).turns] == [NOV + "Z"], name


def test_a_logged_event_is_priced_at_the_card_of_the_day_it_is_logged(m, monkeypatch):
    monkeypatch.setattr(m, "detect_runtime", lambda: "codex")
    for day, usd in (("2026-11-30", 2.0), ("2026-12-01", 4.0)):
        monkeypatch.setenv("TOKEN_OPTIMIZER_PRICING_AS_OF", day)
        m._log_savings_event("tool_archive", 1_000_000, session_id=UUID, model=ARGON, detail=day)
        conn = m._init_trends_db()
        assert conn.execute("SELECT cost_saved_usd FROM savings_events WHERE detail=?", (day,)).fetchone()[0] == pytest.approx(usd)
        conn.close()


def test_auto_compact_booking(m, same):
    from _measure import autocompact_advice as aa
    event = {"before": 400_000, "after": 100_000, "window": 400_000, "previous_window": 800_000, "stamp": NOV_DT}
    prior = {"model": ARGON, "stamp": NOV_DT, "cache_creation_1h": 1}
    later = [{"model": ARGON, "stamp": NOV_DT, "cache_read": 300_000, "context": 1000, "cache_creation_1h": 0}]
    out = lambda: aa.estimate_compaction(m, event, prior, later, 1)  # noqa: E731
    # read 300K at 0.1 = 0.03; request 400K at 0.1 = 0.04; output 100K at 10 = 1.0; rebuild write rate is the card's.
    write = m._counted_exact_card(ARGON, tier(m), None, NOV)["cache_write"] if "cache_write" in m._counted_exact_card(
        ARGON, tier(m), None, NOV) else 2 * 1.25
    same(lambda: out()["cost_saved_usd"], 0.03 - 0.04 - 1.0 - 100_000 * write / 1e6)


def test_subagent_cache_payoff(m, same, monkeypatch):
    sub = m.CLAUDE_DIR / "projects" / "p" / "subagents"
    sub.mkdir(parents=True)
    rows = [{"type": "assistant", "isSidechain": True, "timestamp": ts, "requestId": f"r{i}", "uuid": f"u{i}", "message": {
        "id": f"m{i}", "model": ARGON, "usage": {"input_tokens": 1, "output_tokens": 1, "cache_read_input_tokens": 0 if i == 0 else 1_000_000,
        "cache_creation_input_tokens": 10 if i == 0 else 0,
        "cache_creation": {"ephemeral_1h_input_tokens": 10 if i == 0 else 0, "ephemeral_5m_input_tokens": 0}}}}
        for i, ts in enumerate(("2026-11-30T12:00:00.000Z", "2026-11-30T12:10:00.000Z"))]
    path = sub / "agent-aaaa.jsonl"
    path.write_text("\n".join(map(json.dumps, rows)))
    # The read credit is (5m write - read) on 1M tokens: Gemini's write rate is 0, read is 0.1 on Nov 30.
    write = m._get_model_cost(ARGON, 0, 0, 0, 1_000_000, as_of="2026-11-30")
    got = lambda: m.subagent_cache_payoff(days=30, now=DEC_DT.timestamp())  # noqa: E731
    assert got()["realized_reads"] == 1
    same(lambda: got()["savings_usd_est"], write - 0.1)


def test_cold_turns_pass_the_request_day():
    src = (SCRIPTS / "_measure" / "pricing.py").read_text()
    assert 'turn.get("model") or dominant_model, turn.get("timestamp"))' in src


def test_every_exact_card_lookup_names_its_day():
    """The default is the cheaper card; a caller that forgets the day would understate, so each one must pass it."""
    missing = []
    for path in [*SCRIPTS.glob("*.py"), *(SCRIPTS / "_measure").glob("*.py")]:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and getattr(node.func, "attr", None) == "_counted_exact_card":
                if len(node.args) < 4 and not any(k.arg == "as_of" for k in node.keywords):
                    missing.append(f"{path.name}:{node.lineno}")
    # pricing.py only asks whether a card exists.
    assert [x for x in missing if not x.startswith("pricing.py")] == [] and len(missing) == 1


EXPECTED_DAYS = {
    "cold_guard.py": {"when"}, "continuity.py": {"dated_cards.today(_measure_facade)"},  # logged as it happens
    "lean_resume_carry.py": {"when", "ev", "dt"}, "lever_savings.py": {"as_of"},
    "mod_compaction_booking.py": {"turn[0]"}, "mod_fresh_booking.py": {"cutoff"},
    "output_reread.py": {"turn[0]"}, "postcompact_reread_savings.py": {"as_of"}, "postcompact_savings.py": {"as_of"}, "savings.py": {"turns[i][0]", "day"}, "structural_value.py": {"day"}, "transcript_backfill.py": {"day"},
}


def test_which_day_each_exact_card_lookup_passes():
    """Pins the day expression of each caller: a None there would silently mean the cheaper card."""
    found = {}
    for path in [*SCRIPTS.glob("*.py"), *(SCRIPTS / "_measure").glob("*.py")]:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and getattr(node.func, "attr", None) == "_counted_exact_card":
                days = [k.value for k in node.keywords if k.arg == "as_of"] or node.args[3:4]
                if days:
                    found.setdefault(path.name, set()).add(ast.unparse(days[0]))
    assert found == EXPECTED_DAYS
    src = (SCRIPTS / "_measure" / "mod_compaction_booking.py").read_text(encoding="utf-8")
    assert "as_of=dated_cards.pricing_day(facade, model, timestamp))" in src
    src = (SCRIPTS / "lean_resume_carry.py").read_text(encoding="utf-8")
    assert "_card_for(m, model, ctx, tier_data, fallback_key, dt)" in src
    # Every _card_for() call in lever_savings.py must pass an explicit non-None as_of date.
    ls_tree = ast.parse((SCRIPTS / "_measure" / "lever_savings.py").read_text(encoding="utf-8"))
    ls_calls = [
        n for n in ast.walk(ls_tree)
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "_card_for"
    ]
    assert ls_calls, "expected _card_for calls in lever_savings.py"
    for call in ls_calls:
        kw = [k.value for k in call.keywords if k.arg == "as_of"]
        assert kw and ast.unparse(kw[0]) != "None", f"lever_savings.py:{call.lineno} missing dated as_of"


def test_no_claude_or_gpt_figure_depends_on_a_day(m, monkeypatch):
    """For every model without a dated step, each reader returns the same object or number with and without a day."""
    models = [k for k in (*m.OPENAI_MODEL_PRICING, *m.GEMINI_MODEL_PRICING) if k not in m.DATED_PRICES]
    models += ["claude-" + k.replace("_", "-") for k in tier(m)["claude_models"]] + list(tier(m)["claude_models"])
    assert len(models) > 40
    for model in models:
        base = m._counted_exact_card(model, tier(m), 1000)
        rate = m._model_rate_per_mtok(model)
        for when in ("2026-11-30", "2026-12-01", NOV_DT, None):
            assert m._counted_exact_card(model, tier(m), 1000, when) is base
            assert m._model_rate_per_mtok(model, when) == rate == m._get_model_cost(model, 1_000_000, 0)
            assert m._input_and_cached_read_rates(model, when) == m._input_and_cached_read_rates(model)
        assert type(m._compression_row_rate(model, 0, tier(m))) is float or m._compression_row_rate(model, 0, tier(m)) == 0
        from _measure import dated_cards
        assert dated_cards.pricing_day(m, model, NOV) is None
        assert dated_cards.rate(m, model, lambda day: day) is None


@pytest.fixture
def new_york(monkeypatch):
    import time
    if not hasattr(time, "tzset"):
        pytest.skip("no tzset on Windows")
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


# 04:59:59Z on Dec 1 is 23:59:59 on Nov 30 in New York; 05:00:00Z is the step day.
@pytest.mark.parametrize("stamp,usd", [("2026-12-01T04:59:59Z", 2.0), ("2026-12-01T04:59:59+00:00", 2.0),
                                       ("2026-12-01T05:00:00Z", 4.0), ("2026-11-30T23:59:59", 2.0)])
@pytest.mark.parametrize("bucket_day", [False, True])
def test_compression_groups_cut_the_day_like_day_of(m, new_york, stamp, usd, bucket_day):
    from _measure import dated_cards
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE compression_events (timestamp, feature, model, session_uuid, session_id, original_tokens, compressed_tokens, tier)")
    conn.execute("INSERT INTO compression_events VALUES(?,'f',?,?,?,1000000,0,'measured')", (stamp, ARGON, UUID, UUID))
    row = (stamp[:10], "f", ARGON, UUID, UUID)
    assert dated_cards.grouped_usd(m, conn, "compression_events", "2026-01-01", [row], {}, bucket_day)[row] == pytest.approx(usd)


@pytest.mark.parametrize("stamp,usd", [("2026-12-01T04:59:59Z", 2.0), ("2026-12-01T05:00:00Z", 4.0)])
@pytest.mark.parametrize("by_day", [False, True])
def test_event_reprice_cuts_the_day_like_day_of(m, new_york, monkeypatch, stamp, usd, by_day):
    # Same class as the compression groups: the reprice read the first ten characters too.
    monkeypatch.setattr(m, "_session_mix_class_terms", lambda *_a: ([(1.0, argon_rate(m))], 0.0))
    conn = m._init_trends_db()
    conn.execute("INSERT INTO savings_events(timestamp,event_type,tokens_saved,cost_saved_usd,session_id,session_uuid,model) "
                 "VALUES(?,'tool_archive',1000000,0,?,?,?)", (stamp, UUID, UUID, ARGON))
    deltas = m._session_model_reprice(conn, "2026-01-01", by_day=by_day)[0]
    conn.close()
    assert deltas == {(("2026-12-01", "tool_archive") if by_day else "tool_archive"): pytest.approx(usd)}


def argon_rate(m):
    from _measure import dated_cards
    return dated_cards.rate(m, ARGON, lambda day: m._get_model_cost(ARGON, 1_000_000, 0, 0, 0, as_of=day))


@pytest.mark.parametrize("model,known,basis", [(ARGON, False, True), (ARGON, True, False), (OPUS, False, False)])
def test_a_nudge_that_fell_back_says_so(m, tmp_path, monkeypatch, model, known, basis):
    from _measure import dated_cards, nudge_followthrough as nudge
    db = tmp_path / "n.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE savings_events (id INTEGER PRIMARY KEY, timestamp TEXT, event_type TEXT, tokens_saved INTEGER, cost_saved_usd REAL, session_id TEXT, session_uuid TEXT, detail TEXT, model TEXT, unjoinable INTEGER)")
    conn.execute("CREATE TABLE compression_events (timestamp TEXT, session_uuid TEXT, session_id TEXT, feature TEXT, verified INTEGER)")
    nudge._schema(conn)
    path = tmp_path / "s.jsonl"
    path.write_text(json.dumps({"type": "system", "subtype": "compact_boundary", "timestamp": "2026-11-30T11:59:00+00:00"}))
    conn.execute("INSERT INTO nudge_events(session_uuid,kind,ts,context_tokens,transcript_path) VALUES(?,?,?,?,?)",
                 ("s", "compact", "2026-11-30T11:58:00+00:00", 1_000_001, str(path)))
    conn.commit()
    monkeypatch.setattr(m, "_init_trends_db", lambda: sqlite3.connect(db))
    request = {"model": model, "usage": {"input_tokens": 1}, "timestamp": NOV if known else "not a time"}
    monkeypatch.setattr(nudge, "classify", lambda *_a, **_k: ("followed", "2026-11-30T11:59:00+00:00", [request]))
    nudge.resolve(m)
    detail, usd = conn.execute("SELECT detail, cost_saved_usd FROM savings_events").fetchone()
    conn.close()
    assert detail.startswith("nudge_id=1") and (dated_cards.UNKNOWN_DAY_BASIS in detail) is basis
    if model == ARGON:
        assert usd == pytest.approx(0.1)
