"""Ways the earlier-compaction amount could claim too much, planted back by scripts/check_regression_guards.py.

Shape: (name, [test node ids], file_relpath, [(old, new), ...]).
"""

T = "tests/test_earlier_compaction.py::"
ADVICE = "skills/token-optimizer/scripts/_measure/autocompact_advice.py"
REPLAY = "skills/token-optimizer/scripts/_measure/earlier_compaction.py"

MUTATIONS = [
    ("earlier compaction: the old window never compacts",
     [T + "test_the_credit_ends_where_the_old_window_would_have_compacted"],
     REPLAY, [("if context + gap >= old:", "if context + gap >= 10 * old:")]),

    ("earlier compaction: our own compaction is free",
     [T + "test_a_session_that_ends_right_after_is_a_loss"],
     REPLAY, [("add(row, -cost, card, own=cost)", "add(row, 0.0, card, own=cost)")]),

    ("earlier compaction: a manual compaction keeps the credit running",
     [T + "test_any_other_compaction_ends_the_credit"],
     REPLAY, [("[(stop, 0, None) for stop in stops]", "[(stop, 0, None) for stop in ()]")]),

    ("earlier compaction: an error line of Claude Code ends the credit",
     [T + "test_an_error_line_of_claude_code_does_not_end_the_credit"],
     REPLAY, [("sorted((t for t in turns if t['context']), key", "sorted((t for t in turns), key")]),

    ("earlier compaction: every compaction counts as a foreign one too",
     [T + "test_a_second_compaction_adds_to_the_first"],
     ADVICE, [("if stop.replace(microsecond=0) not in counted]", "if stop not in {event['stamp'] for event in events}]")]),

    ("earlier compaction: a receipt counts after the window was changed back",
     [T + "test_a_receipt_counts_only_while_its_value_is_in_force"],
     ADVICE, [("if end is None and current != window:", "if False:")]),

    ("earlier compaction: a copied session is booked again",
     [T + "test_a_copied_session_is_not_booked_again"],
     ADVICE, [("if owners.get(event['boundary_id'], session_uuid) != session_uuid:", "if False:")]),

    ("earlier compaction: a smaller model's own limit is credited",
     [T + "test_a_compaction_the_new_window_did_not_start_is_not_booked"],
     REPLAY, [("return window - BAND <= before <= window", "return before <= window")]),

    ("earlier compaction: an old window without proof is accepted",
     [T + "test_a_change_without_proof_is_refused"],
     REPLAY, [("if type(exact) is not int or abs(fires_at(exact)", "if False and abs(fires_at(exact)")]),

    ("earlier compaction: a handful of compactions is proof enough",
     [T + "test_an_unclear_history_is_no_proof"],
     REPLAY, [("AT_LEAST = 10", "AT_LEAST = 1")]),

    ("earlier compaction: Claude Code's own change counts as ours",
     [T + "test_claude_codes_own_defaults_count_as_todays"],
     REPLAY, [("        return DEFAULT_FIRING_SIZES[0]\n", "        return 1000000\n")]),

    ("earlier compaction: sessions a script started are left out",
     [T + "test_sessions_a_script_started_count_with_their_loss"],
     ADVICE, [("(cutoff.date().isoformat(), wanted is not None)", "(cutoff.date().isoformat(), False)")]),

    ("earlier compaction: only the savings command books",
     ["tests/test_autocompact_advice.py::test_a_page_build_books_before_it_shows_the_total"],
     ADVICE, [("if not explicit and report_work.building() != 'generate_standalone_dashboard':", "if not explicit:")]),

    ("earlier compaction: the button overrides a window from the shell",
     ["tests/test_apply_safe_scope.py::test_a_window_in_the_env_block_is_changed_there_and_undone"],
     ADVICE, [("if theirs or in_env is not bool(item.get('in_env')):", "if in_env is not bool(item.get('in_env')):")]),

    ("earlier compaction: undo overwrites a later edit in the env block",
     ["tests/test_apply_safe_scope.py::test_a_window_in_the_env_block_is_changed_there_and_undone"],
     ADVICE, [("str(env.get(earlier_compaction.ENV_NAME)) != str(receipt.get('after'))", "False")]),

    ("earlier compaction: the preview already writes",
     [T + "test_a_preview_writes_nothing_and_a_yes_writes_once"],
     REPLAY, [("        if not confirmed:\n", "        if False:\n")]),
]
