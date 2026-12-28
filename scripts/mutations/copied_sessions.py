"""A session stored twice saved once. Planted back by scripts/check_regression_guards.py."""

_S = "skills/token-optimizer/scripts/_measure/"
_T = "tests/test_copied_sessions.py::"

MUTATIONS = [
    ("copied sessions: every copy counts again",
     [_T + "test_the_total_is_that_of_the_one_session"], _S + "trends.py",
     [('statements[i] += " AND " + structural_dedupe.copied_booking_filter(alias, table)', "pass")]),
    ("copied sessions: only shortened command output is held to one copy",
     [_T + "test_a_copied_session_counts_once_and_the_longest_copy_wins"], _S + "trends.py",
     [('statements[i] += " AND " + structural', 'if i: statements[i] += " AND " + structural')]),
    ("copied sessions: the shortest copy wins",
     [_T + "test_a_copied_session_counts_once_and_the_longest_copy_wins"], _S + "structural_dedupe.py",
     [("s.session_uuid = b.session_uuid), 0) DESC, b.id)", "s.session_uuid = b.session_uuid), 0), b.id)")]),
    ("copied sessions: two different calls are taken for copies",
     [_T + "test_different_calls_and_own_bookings_all_count"], _S + "structural_dedupe.py",
     [("PARTITION BY substr(b.backfill_key, instr(b.backfill_key, ':') + 1)", "PARTITION BY b.timestamp")]),
    ("copied sessions: a copy is only known by its whole key",
     [_T + "test_rows_counted_before_the_rule_stop_counting"], _S + "structural_dedupe.py",
     [("substr(b.backfill_key, instr(b.backfill_key, ':') + 1)", "b.backfill_key")]),
]
