"""The 30-day number is finished by one page build, not by days of 20-second pieces (5.13.89).

Shape: (name, [test node ids], file_relpath, [(old, new), ...]).
"""

T = "tests/test_notes_30_days.py::test_"
M = "skills/token-optimizer/scripts/_measure/"
E, G = M + "session_effect.py", M + "selfheal_guard.py"
WHOLE = "build and build.notes_read >= BUILD_BYTES"
AGAIN = "        if 0 <= now - at < ROUND_WINDOW_SECONDS and (left >= before or now - at < RETRY_SECONDS):\n            return False\n"

MUTATIONS = [
    ("notes: a page build stops after seconds again", [T + "a_page_build_is_not_stopped_by_the_clock"], E,
     [("    budget = None if _report_build() else DEFAULT_SCAN_BUDGET_S", "    budget = DEFAULT_SCAN_BUDGET_S")]),
    ("notes: the last 30 days do not come first", [T + "the_last_30_days_come_first_whoever_asks_first"], E,
     [("(item[0] in last, -item[1].st_mtime)", "item[0] in last")]),
    ("notes: the older sessions get nothing of what is left",
     [T + "the_last_30_days_come_first_and_the_rest_goes_to_the_older_ones"], E,
     [(WHOLE, "build and (build.notes_read >= BUILD_BYTES or build.notes_read and len(paths) > 2)")]),
    ("notes: every window gets the whole limit",
     [T + "the_last_30_days_come_first_and_the_rest_goes_to_the_older_ones"], E,
     [("getattr(work, 'notes_read', 0)", "0")]),
    ("notes: the session-end worker gets the large limit", [T + "everything_else_keeps_the_short_time_limit"], E,
     [("not in archive_proof.REPORTS:", "not in archive_proof.REPORTS | {archive_proof.WORKER}:")]),
    ("notes: a stopped build loses its finished sessions", [T + "a_stopped_build_keeps_every_finished_session"], E,
     [("                conn.commit()\n            except Exception:\n                writable = False\n    return out",
       "            except Exception:\n                writable = False\n    conn.commit()\n    return out")]),
    ("notes: a session larger than the limit is never read", [T + "a_session_larger_than_the_whole_limit_is_read"], E,
     [(WHOLE, "build and build.notes_read + st.st_size > BUILD_BYTES")]),
    ("handover: nobody finishes what the worker leaves over",
     [T + "the_session_end_worker_hands_over_after_it_let_go_of_the_lock"], M + "lifecycle.py",
     [("selfheal_guard.after_page(_measure_facade)", "pass")]),
    ("handover: a build although nothing is left", [T + "a_worker_that_leaves_sessions_over_starts_the_background_build"], G,
     [("    if not left:\n        return False\n", "")]),
    ("handover: the same count starts it for ever",
     [T + "the_background_build_is_started_again_only_when_the_last_one_helped"], G, [(AGAIN, "")]),
    ("handover: started while the worker holds the lock",
     [T + "the_session_end_worker_hands_over_after_it_let_go_of_the_lock"], G,
     [("report_work.after_release(lambda: hand_over(facade, left))", "hand_over(facade, left)")]),
    ("handover: an unfinished correction is left alone",
     [T + "the_session_end_worker_hands_over_after_it_let_go_of_the_lock"], G,
     [("        left += not booked_correction.receipt(conn).get(\"done\")\n", "")]),
]
