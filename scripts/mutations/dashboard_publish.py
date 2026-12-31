"""The first page after an update, and who may write the page (5.13.93).

Shape: (name, [test node ids], file_relpath, [(old, new), ...]).
"""

S = "skills/token-optimizer/scripts/_measure/"
PUBLISH, WORK, ADVICE = S + "dashboard_publish.py", S + "report_work.py", S + "autocompact_advice.py"
A = "tests/test_dashboard_publish.py::test_"

MUTATIONS = [
    ("dashboard publish: an older version overwrites a newer page", [A + "newer_page_wins_at_publication"], PUBLISH,
     [("                    if _newer_page(facade, path):\n", "                    if False:\n")]),
    ("dashboard publish: a replaced version keeps building", [A + "superseded_at_checkpoint_releases_the_report_lock"], PUBLISH,
     [("            raise Superseded\n\n\ndef paths", "            return\n\n\ndef paths")]),
    ("dashboard publish: the early page counts as finished", [A + "partial_preserves_prior_sections_and_full_replaces_them"], PUBLISH,
     [("bool(page and publish(facade, page, partial=True))", "bool(page and publish(facade, page))")]),
    ("dashboard publish: every session end queues another report", [A + "contender_requests_a_forced_refresh_and_returns_old_page"], PUBLISH,
     [("return not quiet or not facade.DASHBOARD_PATH.is_file() or needs_headline(facade)", "return True")]),
    ("dashboard publish: the waiter repeats a finished report", [A + "waiter_builds_only_when_the_report_it_followed_did_not_answer"], WORK,
     [("yield held and not dashboard_publish.already_answered(m)", "yield held")]),
    ("dashboard publish: an old formula's amounts are reused", [A + "reused_compaction_results_belong_to_the_formula_files"], ADVICE,
     [("for source in (__file__, earlier_compaction.__file__)", "for source in (__file__,)")]),
]
