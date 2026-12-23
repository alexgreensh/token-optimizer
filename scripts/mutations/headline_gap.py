"""The page names the part of the since-install headline its lines do not explain. Planted back by scripts/check_regression_guards.py."""

_J = "skills/token-optimizer/assets/savings_story.js"
_T = "tests/test_headline_gap.py::"

MUTATIONS = [
    ("headline gap: the breakdown stays silent about it",
     [_T + "test_the_gap_is_named_with_its_amount_at_both_breakdowns"], _J,
     [("return split + savingsEarlierCounts(s, SI) +", "return split +")]),
    ("headline gap: the full ledger stays silent about it",
     [_T + "test_the_gap_is_named_with_its_amount_at_both_breakdowns"], _J,
     [("'</ul>' + savingsEarlierCounts(s, SI);", "'</ul>';")]),
    ("headline gap: named although there is none",
     [_T + "test_without_a_gap_above_one_dollar_there_is_no_sentence"], _J,
     [("gap > 1) ? ''", "gap > -100) ? ''")]),
    ("headline gap: missing files are blamed while the figure is still being checked",
     [_T + "test_a_figure_still_being_checked_does_not_blame_missing_files"], _J,
     [("o.rechecking || ai.remeasuring || ai.routing_pending ? 'They", "false ? 'They")]),
    ("headline gap: a cost the lines cannot show goes unnamed",
     [_T + "test_a_cost_the_lines_cannot_show_is_named_so_the_lines_add_up"], _J,
     [("(cost >= 0.005 ?", "(false ?")]),
]
