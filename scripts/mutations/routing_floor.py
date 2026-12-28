"""A person choosing a dearer model must never lower a savings total (5.13.89).

The signed model-choice amount once reached the big number on the page, the
status bar and the totals. Each planted bug takes one floor out.

Shape: (name, [test node ids], file_relpath, [(old, new), ...]).
"""

T = "tests/test_routing_never_a_loss.py"
M = "skills/token-optimizer/scripts/_measure/"

MUTATIONS = [
    ("a dearer model counts as our loss in the total",
     [T + "::test_a_dearer_mix_adds_nothing_to_the_total_or_the_status_bar"],
     M + "savings_story.py",
     [('return max(0.0, float(routing.get("realized_cost_usd") or 0))',
       'return float(routing.get("realized_cost_usd") or 0)')]),
    ("a dearer model counts as our loss in the page's big number",
     [T + "::test_the_page_shows_the_same_total_and_says_why"],
     "skills/token-optimizer/assets/savings_story.js",
     [("|| mr.evidence === 'unavailable' || routing30 < 0) routing30 = 0;",
       "|| mr.evidence === 'unavailable') routing30 = 0;")]),
    ("a dearer model counts as our loss in the status bar",
     [T + "::test_a_dearer_mix_adds_nothing_to_the_total_or_the_status_bar"],
     M + "savings_headline.py",
     [("realized = max(0.0, realized or 0.0)", "realized = realized or 0.0")]),
]
