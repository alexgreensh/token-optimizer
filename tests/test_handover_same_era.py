"""Handover re-work is compared within a month, floored only at the end."""
import ast
from pathlib import Path

import pytest

# The measure that `ledger` patches. Importing it here by name could give another
# copy: a file collected in between may have loaded its own.
from test_counted_closes import ledger, measure  # noqa: F401


def _sessions(conn, month, restored, other):
    for arm, values in (("r", restored), ("b", other)):
        for i, waste in enumerate(values):
            sid = f"{month}-{arm}{i}"
            conn.execute("INSERT INTO session_log(date, jsonl_path, stale_waste_tokens) VALUES (?,?,?)",
                         (month + "-10", f"/x/{sid}.jsonl", waste))
            if arm == "r":
                conn.execute("INSERT INTO savings_events(timestamp, event_type, session_id, tokens_saved) "
                             "VALUES (?, 'checkpoint_restore', ?, 0)", (month + "-10T10:00:00", sid))
    conn.commit()


@pytest.fixture
def run(ledger, monkeypatch):
    from datetime import datetime

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 29, 10, 0)
    monkeypatch.setattr(measure, "datetime", Clock)
    monkeypatch.setattr(measure, "_window_input_rate_per_mtok", lambda days=30: 5.0)
    return lambda: measure._estimate_handover_rerun_savings(days=90)


def _fixtures(path):
    return {node.name for node in ast.parse(path.read_text(encoding="utf-8")).body
            if isinstance(node, ast.FunctionDef) and any("fixture" in ast.dump(d) for d in node.decorator_list)}


def _split(source, fixtures):
    """Fixtures a test file borrows while importing its own measure beside them."""
    body = ast.parse(source).body
    own = any(isinstance(n, ast.Import) and any(a.name == "measure" for a in n.names) for n in body)
    return [a.name for n in body if own and isinstance(n, ast.ImportFrom)
            for a in n.names if a.name in fixtures(n.module or "")]


def test_a_borrowed_fixture_and_its_test_share_one_measure():
    tests = Path(__file__).parent

    def fixtures(module):
        path = tests / (module + ".py")
        return _fixtures(path) if path.is_file() else set()

    found = {p.name: _split(p.read_text(encoding="utf-8"), fixtures) for p in sorted(tests.glob("test_*.py"))}
    assert {name: names for name, names in found.items() if names} == {}
    bad = "import measure\nfrom test_counted_closes import ledger\n"
    assert _split(bad, fixtures) == ["ledger"]
    assert _split(bad.replace("import measure\n", ""), fixtures) == []


def test_an_era_difference_is_not_credited(ledger, run):
    # Each month the arms are equal. Pooled over both months the restored
    # sessions look better, only because most of them fall in the cheap month.
    _sessions(ledger, "2026-10", [900] * 3, [900] * 9)
    _sessions(ledger, "2026-11", [100] * 9, [100] * 3)
    got = run()
    assert got["tokens_saved"] == 0 and got["cost_saved_usd"] == 0


def test_signed_month_gaps_are_pooled_by_treated_sessions(ledger, run):
    # Oct: 3 restored, gap 1000 - 400 = +600. Nov: 4 restored, gap 100 - 300 = -200.
    # 3 x 600 - 4 x 200 = 1000 tokens, over 7 sessions. At $5 per million: $0.005.
    _sessions(ledger, "2026-10", [400] * 3, [1000] * 5)
    _sessions(ledger, "2026-11", [300] * 4, [100] * 3)
    got = run()
    assert got["tokens_saved"] == 1000
    assert got["cost_saved_usd"] == 0.005
    assert got["restored_sessions"] == 7 and got["baseline_sessions"] == 8
    assert got["delta_tokens_per_session"] == 142   # 1000 / 7 = 142.86
    assert got["confidence"] == "medium" and got["evidence"] == "estimated"


def test_a_negative_total_is_floored_at_zero(ledger, run):
    # +3 x 600 = 1800, -4 x 900 = -3600: total -1800.
    _sessions(ledger, "2026-10", [400] * 3, [1000] * 5)
    _sessions(ledger, "2026-11", [1000] * 4, [100] * 3)
    got = run()
    assert got["tokens_saved"] == 0 and got["delta_tokens_per_session"] == 0


def test_a_month_below_the_minimum_in_either_arm_is_left_out(ledger, run):
    _sessions(ledger, "2026-10", [0] * 2, [9000] * 8)    # 2 restored: out
    _sessions(ledger, "2026-11", [100] * 3, [300] * 3)   # 3 x 200 = 600
    got = run()
    assert got["tokens_saved"] == 600 and got["restored_sessions"] == 3


def test_no_month_qualifies(ledger, run):
    _sessions(ledger, "2026-10", [0] * 2, [9000] * 8)
    _sessions(ledger, "2026-11", [0] * 2, [9000] * 8)
    got = run()
    assert got["tokens_saved"] == 0 and got["confidence"] == "insufficient"
    assert got["restored_sessions"] == 4 and got["baseline_sessions"] == 16
