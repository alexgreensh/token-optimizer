"""A dashboard build in which nothing changed does not read old sessions again (5.13.89).

Shape: (name, [test node ids], file_relpath, [(old, new), ...]).
"""

T = "tests/test_fast_page.py::test_"
G = "tests/test_structural_value_frozen.py::test_grouped_requests_are_worth_what_each_request_is"
S = "skills/token-optimizer/scripts/"
LEAN, WORK, WEEK, TRIMS = (S + "lean_resume_carry.py", S + "_measure/report_work.py", S + "_measure/weekly_activity.py",
                           S + "_measure/structural_value.py")
MEMO, LIST = S + "_measure/run_memo.py", T + "one_report_lists_the_transcripts_once_a_minute"
SCAN, SAVINGS = S + "_measure/transcript_product.py", S + "_measure/savings.py"

MUTATIONS = [
    ("page: resume scores are not kept", [T + "a_resume_score_is_kept_for_the_next_report"], LEAN,
     [("return report_work.cached('lean-score:%s' % row.get('id'), receiver, compute, priced=True, valid=same_settings, extra=(",
       "return (lambda *a, **k: compute())('', receiver, compute, priced=True, valid=same_settings, extra=(")]),
    ("page: a kept score ignores the compaction setting", [T + "a_kept_resume_score_follows_the_compaction_setting"], LEAN,
     [("valid=same_settings", "valid=None")]),
    ("page: a kept score ignores the event and the old session",
     [T + "a_kept_resume_score_follows_the_event_and_the_old_session"], LEAN,
     [("hashlib.sha256(repr(key).encode()).hexdigest()", "''")]),
    ("page: a score of an unreadable transcript is kept", [T + "a_score_from_an_unreadable_transcript_is_not_kept"], LEAN,
     [("return not value['score'].get('unread') and all(", "return all(")]),
    ("page: a priced result knows the Claude prices only", [T + "every_price_list_is_part_of_a_priced_result"], WORK,
     [('("PRICING_TIERS", *PRICE_TABLES, *_PRICE_RULES)', '("PRICING_TIERS",)')]),
    ("page: a priced result ignores dated cards and limits", [T + "every_price_list_is_part_of_a_priced_result"], WORK,
     [(", *_PRICE_RULES)]", ")]")]),
    ("page: a new subagent rule keeps old verdicts", [T + "a_new_subagent_rule_asks_again"], WORK,
     [("extra=(SIDECHAIN_RULES, max_lines)", "extra=max_lines")]),
    ("page: the coach reads growing sessions", [T + "the_coach_reads_sessions_that_are_quiet"], WORK,
     [("if row[1] < time.time() - SETTLED_S] or rows", "] or rows")]),
    ("page: a first session gets no findings", [T + "the_coach_reads_sessions_that_are_quiet"], WORK,
     [("SETTLED_S] or rows", "SETTLED_S]")]),
    ("page: subagent verdicts are not kept", [T + "a_subagent_verdict_is_kept_until_the_file_changes"], WORK,
     [("valid=lambda v: v[0] is not None)[0]", "valid=lambda v: False)[0]")]),
    ("page: the week is parsed on every build", [T + "a_week_of_activity_is_parsed_once_per_window"], WEEK,
     [("valid=whole)", "valid=lambda value: False)")]),
    ("page: a kept week ignores its start", [T + "a_week_of_activity_is_parsed_once_per_window"], WEEK,
     [("extra=(start.isoformat(), ", "extra=(")]),
    ("page: a week cut before the last write is kept", [T + "a_week_of_activity_is_parsed_once_per_window"], WEEK,
     [("\n                    and os.stat(path).st_mtime <= end.timestamp())", ")")]),
    ("page: a week cut by a write during the build is kept", [T + "a_line_written_while_the_week_is_read_is_not_lost"], WEEK,
     [("    def whole(value):\n", "    early = os.stat(path).st_mtime\n\n    def whole(value):\n"), ("os.stat(path).st_mtime <= end", "early <= end")]),
    ("page: the runway card prices the week every time", [T + "the_runway_card_does_not_price_the_week_without_need"],
     SAVINGS, [("if 1 <= mult + (direct_pct or 0) / 100 < 1.02 and not _measure_facade._weekly_full_savings(",
                "if not _measure_facade._weekly_full_savings(")]),
    ("page: every caller scans the connectors", [T + "one_report_scans_the_connectors_once"], SCAN,
     [("run_memo.for_a_minute('product-scan', key, lambda: ", "(lambda *a: a[2]())('product-scan', key, lambda: ")]),
    ("page: callers share one scan result", [T + "one_report_scans_the_connectors_once"], SCAN,
     [("return copy.deepcopy(run_memo", "return (lambda v: v)(run_memo")]),
    ("page: every part lists all folders", [LIST], MEMO, [("    if key not in values or time", "    if True or time")]),
    ("page: a long build never looks again", [LIST, T + "one_report_scans_the_connectors_once"], MEMO,
     [("> LISTING_S:", "> 9e9:")]),
    ("page: every window gets the first listing", [LIST], MEMO,
     [("(str(facade.CLAUDE_DIR), days, facade", "(str(facade.CLAUDE_DIR), facade")]),
    ("page: callers share one listing", [LIST], MEMO, [("        return list(rows)", "        return rows"),
                                                       ("            tuple(find(days=days)),", "            find(days=days),")]),
    ("page: a group forgets the price step", [G], TRIMS, [('GROUP BY owner_hash, day, model%s" % (prompt, sides)',
                                                          'GROUP BY owner_hash, day, model%s" % (prompt, "")')]),
    ("page: a group forgets the day", [G], TRIMS, [("GROUP BY owner_hash, day, model", "GROUP BY owner_hash, model")]),
    ("page: a group counts rows, not calls", [G], TRIMS,
     [("SUM(CASE WHEN calls IS NULL THEN 1 WHEN calls > 0 THEN calls \"\n            \"ELSE 0 END)", "COUNT(*)\"\n            \"")]),
]
