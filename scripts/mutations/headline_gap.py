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
     [("(gap > 1 ? '<p>'", "(gap > -100 ? '<p>'")]),
    ("headline gap: missing files are blamed while the figure is still being checked",
     [_T + "test_a_figure_still_being_checked_does_not_blame_missing_files"], _J,
     [("(o.rechecking || ai.remeasuring || ai.routing_pending ? ' counts. They", "(false ? ' counts. They")]),
    ("own costs: nobody is told that the lines add up to more",
     [_T + "test_a_cost_is_said_to_be_off_the_total_and_never_as_an_amount"], _J,
     [("return cost >= 0.005 ? '<p>Costs", "return false ? '<p>Costs")]),
    ("own costs: the amount is back on the page",
     ["tests/test_own_costs_never_shown.py::test_the_savings_tab_never_shows_what_we_cost"], _J,
     [("Costs are already taken off the total, so", "Costs of ' + savingsCents(cost) + ' are already taken off the total, so")]),
    ("headline gap: a rounding rest leaves an empty estimates row",
     [_T + "test_earlier_auto_compact_as_the_only_estimate_leaves_no_empty_row"], _J,
     [("rest = Math.round((estimated - early) * 100) / 100", "rest = Math.abs(estimated - early)")]),
]
