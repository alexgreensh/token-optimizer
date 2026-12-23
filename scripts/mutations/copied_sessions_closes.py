"""The stored balance drops counted copies at once, and only them. Planted back by scripts/check_regression_guards.py."""

_S = "skills/token-optimizer/scripts/_measure/"
_T = "tests/test_copied_sessions_closes.py::"

MUTATIONS = [
    ("copied sessions: the stored balance keeps the copies for a week",
     [_T + "test_the_copy_comes_off_on_the_first_refresh_and_only_once"], _S + "counted_closes.py",
     [("            restated += structural_dedupe.correct_closes(facade, conn, sys.modules[__name__], now.isoformat())\n", "")]),
    ("copied sessions: any other drop of the day comes off with the copies",
     [_T + "test_every_other_drop_of_that_day_keeps_its_seven_days"], _S + "structural_dedupe.py",
     [("max(own_usd, round(usd - remove[day][0], 6))", "own_usd")]),
    ("copied sessions: a copy comes off although the kept booking does not count",
     [_T + "test_a_copy_whose_kept_booking_does_not_count_waits_like_any_drop"], _S + "structural_dedupe.py",
     [('and id(stored.get(f"{prefix}:{kept}")) in counted', "")]),
    ("copied sessions: since install falls by more than the copies",
     [_T + "test_since_install_an_unexplained_rest_is_still_held"], _S + "structural_dedupe.py",
     [("lower = max(current, round(previous - sum(usd for on, usd in waiting.items() if on >= since), 2))", "lower = current")]),
    ("copied sessions: only the last of two reasons is shown",
     [_T + "test_both_reasons_show_when_own_costs_come_off_on_the_same_day"], _S + "counted_closes.py",
     [("GROUP_CONCAT(reason_text, ' ')", "reason_text")]),
]
