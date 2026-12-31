"""Regression cases for the signed savings ledger and deferred verification."""
import json
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/token-optimizer/scripts"))
import archive_verify
from test_savings_evidence_labels import m, SID
from no_wait import NO_WAIT_S


def test_pending_rows_do_not_starve_recent_or_missing_results(tmp_path):
    db = tmp_path / "trends.db"
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(json.dumps({"message": {"content": [
        {"type": "tool_result", "tool_use_id": "r51", "content": "x" * 8000}]}}))
    with sqlite3.connect(db) as conn:
        conn.execute(archive_verify._SCHEMA)
        conn.executemany("INSERT INTO archive_verifications VALUES (?, 'sid', ?, 'tool', 8000, 300, ?, ?, NULL, NULL)",
                         [("r%d" % i, i, str(transcript), "2020-01-01T00:00:%02d" % i)
                          for i in range(1, 52)])
    assert archive_verify.verify(db, "sid") == 1
    archive_verify.verify(db, "sid")
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT verdict FROM archive_verifications WHERE event_id=51").fetchone() == ("full",)
        # One look at the end of a file never proves a result missing, however old the row.
        assert conn.execute("SELECT count(*) FROM archive_verifications WHERE verdict IS NULL").fetchone() == (50,)
        assert archive_verify.health(conn)["verified"] == 1


def test_signed_cache_write_split_does_not_create_a_fictitious_offset():
    import measure
    from _measure.limit_units import limit_units
    units = limit_units({"model": "claude-sonnet-4-6", "cache_write_5m": -1000,
                         "cache_read": 600}, facade=measure)
    assert units["units"] == pytest.approx(-1190)


def test_losses_survive_all_reports(m, monkeypatch):
    from _measure import capacity_gain, headline, pilot_report, savings_headline, session_effect
    from test_savings_story_render import call
    data = {"total_cost_usd": 2, "total_tokens": -1000, "counted_period": {"available": True, "reread_tokens": 600},
            "keepwarm_estimated": {"cost_saved_usd": -12},
            "model_routing": {"baseline_source": "snapshot", "baseline_opus_share": 0.8,
                              "realized_cost_usd": 4, "evidence": "estimated"}}
    monkeypatch.setattr(m, "_install_date", lambda: datetime.now().date().isoformat())
    monkeypatch.setattr(m, "_get_merged_savings", lambda **kw: data.copy())
    monkeypatch.setattr(m, "_counted_cumulative_summary", lambda **kw: data["counted_period"])
    monkeypatch.setattr(m, "detect_runtime", lambda: "claude")
    monkeypatch.setattr(session_effect, "summary", lambda days, since=None: {})
    data["action_savings"] = action = m._action_savings_components(data)
    data["since_install"] = si = m._savings_since_install()
    si["spend_usd"] = 100
    data["token_headline"] = headline.token_headline(data)
    assert data["token_headline"]["total_tokens"] == -400
    assert action["display"]["total_cents"] == -1000
    assert si["measured_usd"] == 2 and si["estimated_usd"] == -12
    assert si["total_usd"] == si["all_in"]["total_usd"] == -6
    assert savings_headline.build(data)["usd_30d"] == -6
    assert pilot_report._since_install(data)["net_usd"] == -6
    assert pilot_report._weekly_limit(data) is None
    assert capacity_gain.compute(data) is None
    view = json.loads(call("JSON.stringify(savingsSinceInstall(data))", {"savings": data}))
    assert view["measured"] == 2 and view["all"] == -6
    assert float(call("String(savingsStoryBands(data).totalTok)", {"savings": data})) == -400
    data.update(session_effect={"available": True}, overall_headline={"usd": 4},
                before_after={"transformation_state": "ok", "actual_monthly_usd": 100, "counterfactual_monthly_usd": 190})
    html = call("savingsStoryHtml(data)", {"savings": data, "runway": {}})
    assert "-$" not in html and ">$0<" in html and "What Token Optimizer saved" in html  # signed above, zero on the page
    assert "Your limits go further" not in html and "Your weekly limit lasts longer" not in html


def test_injections_include_expand_once_and_keepwarm_only_overlap(m):
    from _measure import savings_story
    data = {"total_cost_usd": 3, "session_effect": {"overhead": {"usd": 9, "expand_usd": 1}}}
    assert m._action_savings_components(data)["total_usd"] == -6
    arm = {"prefix_proxy": 100000, "ttl_kind": "5m", "model": "sonnet"}
    full = savings_story.keepwarm_reload_value(m, arm)
    assert full > 0
    assert savings_story.keepwarm_reload_value(m, dict(arm, cache_read=51000)) == pytest.approx(full * .51)
    assert savings_story.keepwarm_reload_value(m, dict(arm, model="unknown")) == 0


def test_repeated_deliveries_share_one_causal_turn(m, tmp_path):
    path = tmp_path / "transcript.jsonl"
    text = "x" * 2000
    start = datetime.now()
    for _ in range(3):
        m._log_reexpand_debit(SID, "key", text, "mcp__lab__query")
    with sqlite3.connect(m.TRENDS_DB) as db:
        assert db.execute("SELECT count(*) FROM savings_events WHERE detail LIKE '%round_trip_unknown'").fetchone() == (3,)
        db.execute("INSERT INTO session_log(jsonl_path,date,session_uuid) VALUES (?, ?, ?)",
                   (str(path), start.date().isoformat(), SID))
    def request(offset, ident, tokens):
        return json.dumps({"timestamp": (start + timedelta(seconds=offset)).isoformat(),
                           "requestId": ident, "type": "assistant",
                           "message": {"model": "claude-sonnet-4-6", "usage": {"cache_read_input_tokens": tokens}}})
    path.write_text("\n".join([request(-5, "prior", 10), request(10, "prior", 10),
                               request(20, "next", 100000), request(30, "later", 1)]))
    for _ in range(2):
        summary = m._get_savings_summary(days=1)
        assert summary["round_trip_unknown"] == 0
        assert summary["total_tokens"] == -3 * m._estimate_tokens(text) - 100000
        assert summary["feature_net"]["tool_archive"]["net_tokens"] == summary["total_tokens"]
    with sqlite3.connect(m.TRENDS_DB) as db:
        assert db.execute("SELECT tokens_saved,cost_saved_usd FROM savings_events WHERE detail LIKE '% cache request=%'").fetchall() == [(100000, .03)]
        assert db.execute("SELECT count(*) FROM savings_events WHERE detail LIKE '% shared request=%'").fetchone() == (2,)


def test_no_credit_for_unverified_replacements_and_denials(m):
    db = m._init_trends_db()
    db.execute(archive_verify._SCHEMA)
    now = datetime.now().isoformat()
    for i, verdict in enumerate(["pointer", "full", "unknown", None]):
        event = db.execute("INSERT INTO savings_events(timestamp,event_type,session_id,tokens_saved) "
                           "VALUES (?,'tool_archive',?,?)", (now, SID, 100 + i))
        db.execute("INSERT INTO archive_verifications(tool_use_id,session_id,event_id,verdict) VALUES (?,?,?,?)",
                   (str(i), SID, event.lastrowid, verdict))
    db.execute("INSERT INTO savings_events(timestamp,event_type,session_id,tokens_saved) "
               "VALUES (?,'tool_archive_refetch_block',?,5000)", (now, SID))
    db.commit()
    db.close()
    from _measure import refetch_credit
    refetch_credit._recorded(m.TRENDS_DB, SID, "1", denial=150)
    result = m._get_savings_summary(days=1)
    assert result["total_tokens"] == -50
    assert "tool_archive_refetch_block" not in result["by_category"]


def test_actual_guard_charges_reason_and_queues_recovery(tmp_path):
    from test_refetch_credit import DENIAL, _setup, _blocked
    db = _setup(tmp_path, verdict=None)
    _blocked(tmp_path, db)
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT tokens_saved FROM savings_events WHERE event_type='refetch_denial'").fetchall() == [(-DENIAL[0],)]
        assert conn.execute("SELECT count(*) FROM savings_events WHERE detail LIKE '%round_trip_unknown'").fetchone() == (1,)


@pytest.mark.parametrize("locked", [False, True])
def test_refetch_denial_survives_zero_opportunity(tmp_path, locked):
    from _measure import refetch_credit
    from archive_result import _SAVINGS_SCHEMA
    from test_refetch_credit import DENIAL, _setup, _blocked

    db = _setup(tmp_path, pointer_chars=120)
    with sqlite3.connect(db) as conn:
        conn.execute(_SAVINGS_SCHEMA)
        if locked:
            conn.execute("BEGIN IMMEDIATE")
        assert _blocked(tmp_path, db) == []
        if locked:
            assert conn.execute("SELECT count(*) FROM savings_events").fetchone() == (0,)
            conn.rollback()
            refetch_credit.drain(conn)
            assert conn.execute("SELECT changes()").fetchone() == (2,)
        refetch_credit.drain(conn)
        assert DENIAL[0] > 0
        assert conn.execute("SELECT event_type, tokens_saved FROM savings_events ORDER BY id").fetchall() == [
            ("refetch_denial", -DENIAL[0]), ("expand_round_trip", 0)]


def test_unconfirmed_credit_cannot_cancel_verified_loss(m):
    with m._init_trends_db() as db:
        db.executemany("INSERT INTO compression_events(timestamp,session_id,feature,command_pattern,"
                       "original_tokens,compressed_tokens,verified,tier,model) "
                       "VALUES (?,?, 'bash_compress_git', 'git log', ?, ?, ?, 'measured', 'claude-sonnet-4-6')",
                       [(datetime.now().isoformat(), SID, *row) for row in
                        [(1000, 100, 1), (2000, 100, 0), (1000, 2000, 1)]])
    result = m._get_compression_summary(days=1)
    assert result["by_feature"]["bash_compress_git"]["tokens_saved"] == -100


@pytest.mark.parametrize("count,model,unknown", [(0, "claude-sonnet-4-6", 0), (9000, "no-such-model", 1)])
def test_first_causal_request_controls_price_even_if_zero_or_unknown(m, tmp_path, count, model, unknown):
    path = tmp_path / "requests.jsonl"
    start = datetime.now()
    from _measure import limit_units
    limit_units.log_expand_round_trip(m, SID, "id")
    path.write_text("\n".join(json.dumps({"timestamp": (start + timedelta(seconds=i)).isoformat(),
        "requestId": str(i), "message": {"model": name, "usage": {"cache_read_input_tokens": n}}})
        for i, name, n in [(10, model, count), (20, "claude-sonnet-4-6", 100000)]))
    with sqlite3.connect(m.TRENDS_DB) as db:
        db.execute("INSERT INTO session_log(jsonl_path,date,session_uuid) VALUES (?, ?, ?)",
                   (str(path), start.date().isoformat(), SID))
    result = m._get_savings_summary(days=1)
    assert result["total_tokens"] == -count
    assert result["round_trip_unknown"] == unknown
    assert result["round_trip_unpriced_tokens"] == count
    assert result["total_cost_usd"] == 0


def test_locked_denial_replays_and_prices_once(m, tmp_path, monkeypatch):
    from _measure import refetch_credit
    import time
    db = m._init_trends_db()
    db.execute("BEGIN IMMEDIATE")
    try:
        start = time.monotonic()
        assert refetch_credit.credit(m.TRENDS_DB, SID, "id", None, 5000, 3.3, 330) == 0
        assert time.monotonic() - start < NO_WAIT_S
    finally:
        db.rollback()
    path = tmp_path / "turn.jsonl"
    path.write_text(json.dumps({"timestamp": (datetime.now() + timedelta(seconds=1)).isoformat(),
        "requestId": "denial", "message": {"model": "claude-sonnet-4-6",
        "usage": {"cache_read_input_tokens": 100000}}}))
    db.execute("INSERT INTO session_log(jsonl_path,date,session_uuid) VALUES (?, ?, ?)",
               (str(path), datetime.now().date().isoformat(), SID))
    db.commit()
    # Simulate interruption after commit but before acknowledgment.
    with monkeypatch.context() as context:
        context.setattr(Path, "unlink", lambda self: (_ for _ in ()).throw(OSError()))
        refetch_credit.drain(db)
    assert db.execute("SELECT changes()").fetchone()[0] == 2
    db.close()
    for _ in range(2):
        result = m._get_savings_summary(days=1)
        assert result["total_tokens"] == -100100
        assert result["total_cost_usd"] == pytest.approx(-.0303)
    with sqlite3.connect(m.TRENDS_DB) as db:
        assert db.execute("SELECT tokens_saved,cost_saved_usd FROM savings_events "
                          "WHERE event_type='refetch_denial'").fetchall() == [(-100, .0003 * -1)]


def test_no_archive_credit_for_unverified_host_override(m):
    with m._init_trends_db() as db:
        db.executemany("INSERT INTO savings_events(timestamp,event_type,session_id,detail,tokens_saved)"
                       " VALUES (?,?,?,?,5000)", [(datetime.now().isoformat(), kind, SID, "replaced " + tool)
                       for kind, tool in [("tool_archive", "mcp__demo__list"), ("builtin_glob", "Glob")]])
    assert m._get_savings_summary(days=1)["total_tokens"] == 0


def test_unpriced_read_does_not_gain_a_fallback_dollar_amount(m):
    with m._init_trends_db() as db:
        db.execute("INSERT INTO savings_events(timestamp,session_id,event_type,tokens_saved,cost_saved_usd,model) "
                   "VALUES (?,?,'big_read_preview',12500,0.0375,'unknown')", (datetime.now().isoformat(), SID))
    summary = m._get_savings_summary(days=1)
    assert summary["total_tokens"] == 12500
    assert summary["total_cost_usd"] == 0
    assert summary["reprice_detail"]["unpriced_tokens"] == 12500
    assert not m._action_savings_components(summary)["pricing_complete"]


def test_reverse_small_charges_before_rounding(m):
    rows = [("tool_archive", 1, 2, .000002), ("expand_round_trip", 1, 49, .000049)]
    assert m._net_realized_savings(rows, {})[2] == pytest.approx(-.000047)


def test_hook_verification_is_deferred_even_for_a_short_file(m, monkeypatch, tmp_path):
    db = m._init_trends_db()
    db.execute(archive_verify._SCHEMA)
    db.execute("INSERT INTO archive_verifications VALUES ('key',?,1,'tool',8000,300,?,?,NULL,NULL)",
               (SID, str(tmp_path / "absent"), datetime.now().isoformat()))
    db.commit()
    db.close()
    jobs = []
    monkeypatch.setenv("TOKEN_OPTIMIZER_HOOK_STARTED_WALL", "1")
    monkeypatch.setattr(archive_verify, "defer", lambda db, sid: jobs.append(sid))
    monkeypatch.setattr(archive_verify, "_tail_results", lambda *args: pytest.fail("inline transcript scan"))
    assert archive_verify.verify(m.TRENDS_DB, SID) == 0
    assert jobs == [SID]
