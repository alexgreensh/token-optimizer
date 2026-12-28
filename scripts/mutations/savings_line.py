"""The one savings line: a missing price changes what it says, it never takes it away (5.13.89).

Shape: (name, [test node ids], file_relpath, [(old, new), ...]).
"""

T = "tests/test_savings_headline.py::test_a_missing_price_"
H = "skills/token-optimizer/scripts/_measure/savings_headline.py"
WAITS = 'None if action.get("costs_pending") and usd_30d >= 0 else'
QUOTED = 'quoted = 0.0 if action.get("pricing_complete") is False and usd_30d > 0 else usd_30d'

MUTATIONS = [
    ("line: a missing price takes the line away", [T + "shows_tokens_instead_of_no_line_at_all"], H,
     [(WAITS, 'None if (action.get("pricing_complete") is False or action.get("costs_pending")) and usd_30d >= 0 else')]),
    ("line: dollars with a missing price are quoted", [T + "shows_tokens_instead_of_no_line_at_all"], H,
     [(QUOTED, "quoted = usd_30d")]),
    ("line: a missing price hides a loss", [T + "never_turns_a_loss_into_a_token_win"], H,
     [(QUOTED, 'quoted = 0.0 if action.get("pricing_complete") is False else usd_30d')]),
    ("line: an unfinished count shows a line", [T + "shows_no_line_while_costs_are_still_counted"], H,
     [(WAITS, "None if False else")]),
]
