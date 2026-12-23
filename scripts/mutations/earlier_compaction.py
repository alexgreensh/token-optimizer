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

    ("earlier compaction: every compaction counts as a foreign one too",
     [T + "test_a_second_compaction_adds_to_the_first"],
     ADVICE, [("if stop.replace(microsecond=0) not in counted]", "if stop not in {event['stamp'] for event in events}]")]),

    ("earlier compaction: a receipt counts after the window was changed back",
     [T + "test_a_receipt_counts_only_while_its_value_is_in_force"],
     ADVICE, [("if end is None and current != window:", "if False:")]),

    ("earlier compaction: a copied session is booked again",
     [T + "test_a_copied_session_is_not_booked_again"],
     ADVICE, [("or owners.get(event['boundary_id'], (session_uuid,))[0] != session_uuid:", "or False:")]),

    ("earlier compaction: a smaller model's own limit is credited",
     [T + "test_a_compaction_the_new_window_did_not_start_is_not_booked"],
     REPLAY, [("return window - BAND <= before <= window", "return before <= window")]),

    ("earlier compaction: an old window without proof is accepted",
     [T + "test_a_change_without_proof_is_refused"],
     REPLAY, [("if near(earlier, before) < 3 or near(earlier, after) >= near(earlier, before):", "if False:")]),

    ("earlier compaction: the preview already writes",
     [T + "test_a_preview_writes_nothing_and_a_yes_writes_once"],
     REPLAY, [("        if not confirmed:\n", "        if False:\n")]),
]
