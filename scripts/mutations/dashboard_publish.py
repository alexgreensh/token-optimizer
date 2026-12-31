"""The first page after an update, who may write the page, and the rebuild that waits (5.13.93).

Shape: (name, [test node ids], file_relpath, [(old, new), ...]).
"""

S = "skills/token-optimizer/scripts/_measure/"
PUBLISH, WORK, ADVICE, PAGE, DASH = (S + name + ".py" for name in (
    "dashboard_publish", "report_work", "autocompact_advice", "page_at_once", "dashboard"))
A = "tests/test_dashboard_publish.py::test_"
W = "tests/test_dashboard_waiter.py::test_"
WHEN = [A + "when_the_waiter_builds"]
OTHER = [A + "an_install_that_never_writes_this_page_does_not_stop_it"]
QUEUE = [A + "a_busy_report_gets_one_request_behind_it"]

MUTATIONS = [
    ("dashboard publish: calls os.fchmod unguarded (absent on Windows)",
     ["tests/test_windows_fchmod_guard.py::test_dashboard_generation_survives_missing_fchmod"], PUBLISH,
     [("                handle.write(page)\n", "                os.fchmod(fd, 0o600)\n                handle.write(page)\n")]),
    ("dashboard publish: an older version overwrites a newer page", [A + "newer_page_wins_at_publication"], PUBLISH,
     [("                    if _newer_page(facade, path):\n", "                    if False:\n")]),
    ("dashboard publish: a replaced version keeps building", [A + "a_replaced_version_stops_and_says_so"], PUBLISH,
     [("        raise Superseded(newer[\"version\"])", "        return")]),
    ("dashboard publish: a Claude Code update stops the page of another tool", OTHER, PUBLISH,
     [(" or facade.detect_runtime() != \"claude\"", "")]),
    ("dashboard publish: an install with other data stops this page", OTHER, PUBLISH,
     [(" and _data_dir(home, entry) == facade.SNAPSHOT_DIR", "")]),
    ("dashboard publish: a session end loses its notes after an update", [A + "a_session_that_ends_keeps_its_notes_after_an_update"], WORK,
     [("    if getattr(work, \"page\", False):\n", "    if True:\n")]),
    ("dashboard publish: the early page counts as finished", [A + "partial_preserves_prior_sections_and_full_replaces_them"], PUBLISH,
     [("publish(facade, page, partial=True))", "publish(facade, page))")]),
    ("dashboard publish: the open page stays on the early one", [A + "the_early_page_moves_on_to_the_full_one"], PUBLISH,
     [("    page_at_once.renewing()\n", "    pass\n")]),
    ("dashboard publish: every session end queues another report", QUEUE, PUBLISH,
     [("        if facade.DASHBOARD_PATH.is_file() and not needs_headline(facade):\n", "        if False:\n")]),
    ("dashboard publish: a background request replaces a person's days", QUEUE, PUBLISH,
     [("(QUIET_REQUEST if quiet else REQUEST)))", "REQUEST))")]),
    ("dashboard publish: a quiet request ends the rest of a stopped build",
     [A + "a_resting_background_build_is_not_started_by_a_quiet_request"], PUBLISH,
     [("        if selfheal_guard.backoff_active(facade.SNAPSHOT_DIR):\n", "        if False:\n")]),
    ("dashboard publish: the waiter repeats a finished report", WHEN, PUBLISH,
     [("    asked = asked or _request\n", "    return False\n")]),
    ("dashboard publish: a page for other days counts as the answer", WHEN, PUBLISH,
     [("meta.get(\"days\") == int(asked[\"days\"]) and ", "")]),
    ("dashboard publish: the waiter builds beside a background build", [A + "the_waiter_holds_the_lock_of_a_background_build"], PUBLISH,
     [("            if mine:\n                if already", "            if True:\n                if already")]),
    ("dashboard waiter: a session end never reaches the stop for a newer version",
     [W + "the_real_session_end_worker_keeps_its_notes_after_an_update"], DASH,
     [("    if not _measure_facade._report_work.making_page():\n", "    if not _measure_facade._report_work.active():\n")]),
    ("dashboard waiter: a button on the page counts as background work", [W + "a_button_on_the_page_counts_as_a_person"], PUBLISH,
     [("    quiet = bool(quiet) and not _person.get()\n", "    quiet = bool(quiet)\n")]),
    ("dashboard waiter: a replaced version uses up the request", [W + "a_waiter_that_was_replaced_leaves_the_request_to_the_new_version"], PUBLISH,
     [("    if _hand_over(facade, began, handed_over):\n        return None\n", "")]),
    ("dashboard waiter: a build stopped for a newer version forgets the request",
     [W + "a_waiter_that_is_replaced_during_the_build_puts_the_request_back"], PUBLISH,
     [("            if successor(facade):\n", "            if False:\n")]),
    ("dashboard waiter: a request is removed after it was read", [W + "a_request_that_comes_while_one_is_taken_stays"], PUBLISH,
     [("            page_at_once.swap(str(facade.SNAPSHOT_DIR / name), tmp)  # taken before it is read\n            with open(tmp, encoding=\"utf-8\") as handle:\n                asked = json.load(handle)\n",
       "            with open(facade.SNAPSHOT_DIR / name, encoding=\"utf-8\") as handle:\n                asked = json.load(handle)\n            (facade.SNAPSHOT_DIR / name).unlink()\n")]),
    ("dashboard waiter: a request gets too old while its waiter waits", [W + "a_request_stays_good_for_as_long_as_its_waiter_waits"], PUBLISH,
     [("    asked = _take(facade, began)\n", "    asked = _take(facade, time.time())\n")]),
    ("dashboard waiter: an install starts itself forever", [W + "an_install_that_calls_itself_newer_does_not_start_itself"], PUBLISH,
     [("        return os.path.samefile(script, facade.__file__)\n", "        return False\n")]),
    ("dashboard waiter: versions pass a request on forever", [W + "a_request_is_handed_over_once_and_keeps_its_age"], PUBLISH,
     [("    if not handed_over and any(", "    if any(")]),
    ("dashboard waiter: the wait starts again at a hand-over", [W + "the_waiter_of_the_newer_version_learns_when_the_wait_began"], PUBLISH,
     [("\"measure.py\", began)\n", "\"measure.py\")\n")]),
    ("dashboard waiter: a disk without hard links loses the request", [W + "a_waiter_that_is_replaced_during_the_build_puts_the_request_back"], PUBLISH,
     [("            with open(path, \"x\", encoding=\"utf-8\") as handle:\n                handle.write(text)\n", "            pass\n")]),
    ("dashboard waiter: a finished page says it is waiting", [W + "a_page_that_already_answers_is_not_marked_as_waiting"], PUBLISH,
     [("    if not quiet and not already_answered(facade, {\"at\": asked_at, \"days\": days}):\n", "    if not quiet:\n")]),
    ("dashboard waiter: a finished renewal still counts as shown", [W + "a_finished_renewal_leaves_nothing_on_the_screen"], PAGE,
     [("    _shown = None  # a later", "    # a later")]),
    ("dashboard waiter: a look at the queue stops the waiter", [W + "a_look_at_the_queue_does_not_stop_the_waiter"], PUBLISH,
     [("WAIT_LOCK, timeout=1) as only", "WAIT_LOCK, timeout=0) as only")]),
    ("dashboard waiter: the build limit runs without a build", [W + "waiting_does_not_use_up_the_time_of_the_build"], WORK,
     [("                dashboard_publish.building()\n", "                pass\n")]),
    ("dashboard waiter: the early page appears without its note", [W + "the_early_page_is_never_without_its_note"], PUBLISH,
     [("                page_at_once.sign(tmp)", "                pass")]),
    ("dashboard waiter: days chosen on a first install are forgotten", [W + "days_chosen_on_a_first_install_are_kept"], DASH,
     [("        if explicit and (out or outcome[\"requested\"]) and", "        if explicit and out and")]),
    ("dashboard publish: an old formula's amounts are reused", [A + "reused_compaction_results_belong_to_the_formula_files"], ADVICE,
     [("for source in (__file__, earlier_compaction.__file__)", "for source in (__file__,)")]),
]
