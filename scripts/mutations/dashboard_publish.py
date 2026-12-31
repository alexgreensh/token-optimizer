"""The first page after an update, who may write the page, and the rebuild that waits (5.13.93).

Shape: (name, [test node ids], file_relpath, [(old, new), ...]).
"""

S = "skills/token-optimizer/scripts/_measure/"
PUBLISH, WORK, ADVICE = (S + name + ".py" for name in ("dashboard_publish", "report_work", "autocompact_advice"))
A = "tests/test_dashboard_publish.py::test_"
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
     [("            raise Superseded(entry[\"version\"])", "            return")]),
    ("dashboard publish: a Claude Code update stops the page of another tool", OTHER, PUBLISH,
     [(" or facade.detect_runtime() != \"claude\"", "")]),
    ("dashboard publish: an install with other data stops this page", OTHER, PUBLISH,
     [(" and _data_dir(home, entry) == facade.SNAPSHOT_DIR", "")]),
    ("dashboard publish: a session end loses its notes after an update", [A + "a_session_that_ends_keeps_its_notes_after_an_update"], WORK,
     [("    if getattr(work, \"page\", False):\n", "    if True:\n")]),
    ("dashboard publish: the early page counts as finished", [A + "partial_preserves_prior_sections_and_full_replaces_them"], PUBLISH,
     [("publish(facade, page, partial=True))", "publish(facade, page))")]),
    ("dashboard publish: the open page stays on the early one", [A + "the_early_page_moves_on_to_the_full_one"], PUBLISH,
     [("    page_at_once.renewing(facade, paths(facade))", "    pass")]),
    ("dashboard publish: every session end queues another report", QUEUE, PUBLISH,
     [("        if facade.DASHBOARD_PATH.is_file() and not needs_headline(facade):\n", "        if False:\n")]),
    ("dashboard publish: a background request replaces a person's days", QUEUE, PUBLISH,
     [("if not (quiet and earlier and not earlier.get(\"quiet\")):", "if True:")]),
    ("dashboard publish: a quiet request ends the rest of a stopped build",
     [A + "a_resting_background_build_is_not_started_by_a_quiet_request"], PUBLISH,
     [("        if selfheal_guard.backoff_active(facade.SNAPSHOT_DIR):\n", "        if False:\n")]),
    ("dashboard publish: the waiter repeats a finished report", WHEN, PUBLISH,
     [("    asked = asked or _request\n", "    return False\n")]),
    ("dashboard publish: a page for other days counts as the answer", WHEN, PUBLISH,
     [("meta.get(\"days\") == int(asked[\"days\"]) and ", "")]),
    ("dashboard publish: the waiter builds beside a background build", [A + "the_waiter_holds_the_lock_of_a_background_build"], PUBLISH,
     [("            if mine:\n", "            if True:\n")]),
    ("dashboard publish: an old formula's amounts are reused", [A + "reused_compaction_results_belong_to_the_formula_files"], ADVICE,
     [("for source in (__file__, earlier_compaction.__file__)", "for source in (__file__,)")]),
]
