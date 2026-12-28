"""A zero-token row or a missing call count never hides the API-call row."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"))

import pytest  # noqa: E402
from test_transformation_card_fix import measure  # noqa: E402,F401
from _measure import own_price_card as o, pilot_report  # noqa: E402

ARM = {"messages": 10, "api_calls": 20, "sessions": 2, "tokens": 100.0}


def _others(before, now):
    return {u["unit"]: u for u in o.other_units("message", before, now, 10.0, 10.0)}


def test_unknown_call_days_keep_the_row_and_say_so():
    # before 10/20 = 0.5 per call, now 10/10 = 1.0: 0.5/1.0 - 1 = -50%.
    row = _others(ARM, dict(ARM, api_calls=10, api_calls_unknown=1))["api_call"]
    assert row["capacity_pct"] == pytest.approx(-50.0) and row["partial"] is True


def test_no_calls_at_all_says_the_row_is_missing():
    assert _others(dict(ARM, api_calls=0), ARM)["api_call"] == {"unit": "api_call", "capacity_pct": None, "missing": True}


def test_pilot_report_prints_both_gaps():
    ba = {"transformation_state": "ok", "actual_monthly_usd": 100.0, "counterfactual_monthly_usd": 110.0,
          "session_weight_pool": {"work_unit": "message", "other_units": [{"unit": "api_call", "capacity_pct": -40.0, "partial": True}]}}
    assert "no gain per API call (some days have no call counts)" in pilot_report._unit_tail({"capacity_units": pilot_report.unit_disclosure(ba)})
    ba["session_weight_pool"]["other_units"] = [{"unit": "api_call", "capacity_pct": None, "missing": True}]
    assert "per API call: not recorded in both periods" in pilot_report._unit_tail({"capacity_units": pilot_report.unit_disclosure(ba)})


def _row(inp, out, calls, msgs):
    return (inp, out, 0, 0, 0.0, '{"claude-opus-4-8": %d}' % (inp + out), None, calls, msgs, None)


def test_price_rows_counts_only_billed_rows_as_sessions(measure):
    mod, _ = measure
    # One billed row and one that netted to nothing: one session.
    assert o.price_rows(mod, [_row(1000, 10, 2, 1), _row(0, 0, 5, 5)], mod._load_pricing_tier())["sessions"] == 1


def test_a_zero_token_row_never_marks_calls_unknown(measure):
    import json
    import sqlite3
    from datetime import datetime
    from test_crosscheck_verdict import _seed_divergent_units
    mod, tmp = measure
    _seed_divergent_units(tmp)
    today = datetime.now().strftime("%Y-%m-%d")
    db = sqlite3.connect(str(Path(tmp) / "trends.db"))
    cols = [r[1] for r in db.execute("PRAGMA table_info(session_log)") if r[1] != "id"]
    row = dict(zip(cols, db.execute("SELECT %s FROM session_log WHERE date=?" % ",".join(cols), (today,)).fetchone()))
    usage = json.loads(row["daily_usage_json"])
    row["daily_usage_json"] = json.dumps({d: {m: dict.fromkeys(v, 0) for m, v in ms.items()} for d, ms in usage.items()})
    row.update(jsonl_path="/s/copy.jsonl", daily_calls_json=None, api_calls=None, input_tokens=0, output_tokens=0)
    db.execute("INSERT INTO session_log (%s) VALUES (%s)" % (",".join(cols), ",".join("?" * len(cols))), list(row.values()))
    db.commit()
    db.close()
    conn = mod._init_trends_db()
    mod.ensure_activity_view(conn)
    # The copy row really is in the ledger, with no tokens and unknown calls.
    assert conn.execute("SELECT COUNT(*) FROM session_activity WHERE input_tokens+output_tokens=0 "
                        "AND COALESCE(api_calls_known,0)=0").fetchone()[0] == 1
    arm = mod._price_parent_window(conn, "AND date >= ?", (today,), mod._load_pricing_tier())
    assert arm["api_calls_unknown"] == 0 and arm["sessions"] == 200


def test_a_new_anchor_accumulates_unmessaged_tokens():
    assert o._blank()["unmessaged_tokens"] == 0.0
