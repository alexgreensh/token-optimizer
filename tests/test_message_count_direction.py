"""Which side may keep a message count that still holds replayed replies.

Hand-worked. Baseline: $100 for 10 real messages ($10.00 each). Now: $60 for
10 real messages ($6.00 each). True capacity gain 10/6 - 1 = 66.7%; true
saving (10 - 6) x 10 = $40.

A stale baseline count of 12 (two replayed replies) prices the past at $8.33 a
message: gain 38.9%, saving $23.33. Lower, never higher. The same two replies
on the CURRENT side price today at $5.00: gain 100%, saving $60. Higher, which
is why the current side counts such a row as missing until it is re-counted.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "token-optimizer" / "scripts"))

from _measure import own_price_card  # noqa: E402


def _arm(messages):
    return {"messages": messages, "sessions": 1, "tokens": 1000.0, "unmessaged_tokens": 0.0,
            "api_calls": 5, "classes": None}


def _gain(b_msgs, n_msgs, b_usd=100.0, n_usd=60.0):
    rows = own_price_card.other_units("api_call", _arm(b_msgs), _arm(n_msgs), b_usd, n_usd)
    return next(r["capacity_pct"] for r in rows if r["unit"] == "message")


def _saving(b_msgs, n_msgs, b_usd=100.0, n_usd=60.0):
    return (b_usd / b_msgs - n_usd / n_msgs) * n_msgs


def test_hand_worked_numbers():
    assert _gain(10, 10) == 66.7 and round(_saving(10, 10), 2) == 40.0
    assert _gain(12, 10) == 38.9 and round(_saving(12, 10), 2) == 23.33
    assert _gain(10, 12) == 100.0 and round(_saving(10, 12), 2) == 60.0


def test_extra_baseline_messages_never_raise_the_saving():
    for real in (1, 3, 10, 250):
        for replayed in range(0, 40):
            assert _gain(real + replayed, 10) <= _gain(real, 10)
            assert _saving(real + replayed, 10) <= _saving(real, 10) + 1e-9


def test_extra_current_messages_would_raise_it():
    assert _gain(10, 11) > _gain(10, 10) and _saving(10, 11) > _saving(10, 10)


def test_a_complete_frozen_baseline_is_not_traded_for_a_dark_one():
    import sqlite3
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE session_activity (date TEXT, input_tokens INT, output_tokens INT, "
                 "message_count INT, is_sidechain INT, usage_parser_version INT, messages_version INT)")
    conn.execute("INSERT INTO session_activity VALUES ('2026-03-16', 500, 0, 4, 0, 3, NULL)")
    conn.execute("INSERT INTO session_activity VALUES ('2026-03-17', 500, 0, 0, 0, 3, 1)")
    frozen = {"tokens": 1000, "messages": 9, "sessions": 2, "unmessaged_tokens": 0.0, "messages_basis": 2}
    assert not own_price_card.lend_messages(frozen, conn, ("2026-03-01", "2026-03-31"), 3)
    assert frozen["messages"] == 9
    # The unstamped row's stored count is lent, never zeroed.
    conn.execute("UPDATE session_activity SET message_count = 3 WHERE date = '2026-03-17'")
    assert own_price_card.lend_messages(frozen, conn, ("2026-03-01", "2026-03-31"), 3)
    assert frozen["messages"] == 7
