"""A page build looks for the prices that arrived since a row was counted (5.13.89).

Shape: (name, [test node ids], file_relpath, [(old, new), ...]).
"""

T = "tests/test_price_catchup.py::test_"
C = "skills/token-optimizer/scripts/_measure/price_catchup.py"
S = "skills/token-optimizer/scripts/_measure/savings.py"
L = "skills/token-optimizer/scripts/_measure/limit_units.py"
FIRST = T + "one_build_prices_every_waiting_session_the_newest_first"

MUTATIONS = [
    ("price catch-up: re-reads without a price are worth $0", ["tests/test_savings_story_render.py::test_rereads_without_a_price_are_not_worth_zero"],
     "skills/token-optimizer/assets/savings_story.js", [("(num(cp.reread_usd) > 0 ? '. Worth '", "(has(cp.reread_usd) ? '. Worth '")]),
    ("price catch-up: no build looks", [FIRST], L, [("price_catchup.for_report(facade, conn)", "pass")]),
    ("price catch-up: one session per build", [FIRST], C, [("conn, max_sessions=10**9", "conn, max_sessions=1")]),
    ("price catch-up: the oldest first", [FIRST], C, [("key=lambda t: t[1], reverse=True)", "key=lambda t: t[1])")]),
    ("price catch-up: hooks look too", [T + "hooks_and_collecting_do_not_start_the_look"], C,
     [("report_work.building() not in archive_proof.REPORTS", "False")]),
    ("price catch-up: takes the work of collecting", [T + "work_that_wants_no_price_stays_with_collecting"], C,
     [("if t[5] or any(", "if True or any(")]),
    ("price catch-up: the page says nothing is open", [T + "the_page_says_pending_until_the_look_is_done"], L,
     [("price_catchup.open_sessions(_compat.facade(), conn, cutoff)", "0")]),
    ("price catch-up: one slice of a large transcript", [T + "a_very_large_transcript_is_read_to_its_end"], S,
     [("price_catchup.read_to_the_end(path); ", "")]),
    ("price catch-up: a person waits for all of it", [T + "a_person_who_waits_is_not_held_and_the_row_stays_open"], C,
     [('WAITED_SECONDS if getattr(report_work.current(), "brisk", False) else 10**9', "10**9")]),
    ("price catch-up: a cut look closes the rows", [T + "a_person_who_waits_is_not_held_and_the_row_stays_open"], C,
     [('if stats.get("looked_through") and time.monotonic() < until:', "if True:")]),
    ("price catch-up: a missing transcript waits for ever", [T + "a_session_without_a_transcript_does_not_wait_for_ever"], C,
     [("pricing.looked(conn, list(waiting(facade, conn)), today(facade))", "pass")]),
    ("price catch-up: rows in no total are pending", [T + "a_row_in_no_total_is_not_pending_and_gets_its_price_when_it_counts_again"], C,
     [("if key not in left_out}", "}")]),
]
