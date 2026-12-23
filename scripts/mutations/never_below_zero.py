"""A saving never shows below zero, and the floor never hides a cost (5.13.89).

Three classes of planted bug: a surface that prints a minus again, a total that is
a sum of floored lines, and a floor that reaches the stored number or a brake.

Shape: (name, [test node ids], file_relpath, [(old, new), ...]).
"""

T = "tests/test_never_below_zero.py::"
S = "skills/token-optimizer/scripts/"
M = S + "_measure/"
A = "skills/token-optimizer/assets/"

MIXED = T + "test_ten_saved_and_four_spent_is_six_everywhere"
BELOW = T + "test_a_total_below_zero_shows_zero_and_is_stored_as_it_is"
LINES = T + "test_each_saving_line"
UNITS = T + "test_percentages_and_tokens"

MUTATIONS = [
    ("never below zero: the page of an older payload sums floored lines",
     [T + "test_a_payload_without_a_total_still_nets_before_the_floor"],
     A + "dashboard.html",
     [("].filter(function(it){ return it.amt !== 0 || it.conf; });", "].filter(function(it){ return it.amt > 0 || it.conf; });")]),
    ("never below zero: the total is a sum of floored lines",
     [MIXED, BELOW], M + "savings.py",
     [("    estimated = sum(estimates.values())\n", "    estimated = sum(max(0, v) for v in estimates.values())\n")]),
    ("never below zero: the pilot report sums floored lines",
     [MIXED, BELOW], M + "pilot_report.py",
     [('        estimated = _num(all_in.get("estimated_usd"))\n', '        estimated = shown(_num(all_in.get("estimated_usd")))\n')]),
    ("never below zero: the shared helper lets a loss through",
     [BELOW, LINES, UNITS], M + "savings_headline.py",
     [("    return max(0, value or 0)\n", "    return value or 0\n")]),
    ("never below zero: the 30-day line stores the floored amount",
     [BELOW], M + "savings_headline.py",
     [('"usd_30d": usd_30d,', '"usd_30d": shown(usd_30d),')]),
    ("never below zero: the page's dollars show a minus",
     [BELOW, UNITS], A + "savings_story.js",
     [("      v = Math.max(0, num(v));\n      return v > 0 && v < 1", "      v = num(v);\n      return v > 0 && v < 1")]),
    ("never below zero: the page of an older payload shows a minus",
     [BELOW], A + "dashboard.html",
     [("return '$' + (Math.max(0, c) / 100).toLocaleString(", "return (c < 0 ? '-$' : '$') + (Math.abs(c) / 100).toLocaleString(")]),
    ("never below zero: a correction downwards shows a minus",
     [T + "test_the_since_install_line"], M + "counted_headline.py",
     [('"short": f"Saved {amount} since {short_since}"', '"short": f"Saved {amount} since {short_since}" + (f" (corrected -${abs(correction[\'delta_usd\']):,.2f})" if correction else "")')]),
    ("never below zero: a percentage goes below zero",
     [UNITS], M + "session_effect.py",
     [("'{:.1f}%'.format(100 * max(0, x))", "'{:.1f}%'.format(100 * x)")]),
    ("never below zero: the floor reaches the stored keep-warm amount",
     [T + "test_the_brakes_still_see_the_loss"], M + "lever_savings.py",
     [("    usd = round(float(cost_saved_usd), 4) if has_data else None\n",
       "    usd = max(0, round(float(cost_saved_usd), 4)) if has_data else None\n")]),
    ("never below zero: the status bar shows keep-warm with a minus",
     ["tests/test_keepwarm_auto.py::test_status_bar_shows_keep_warm_at_zero_and_never_below",
      T + "test_no_surface_formats_a_minus_of_its_own"], M + "keepwarm_auto.py",
     [("{'+' if net > 0 else ''}${max(0, net):.2f} est.", "{'-' if net < 0 else '+'}${abs(net):.2f} est.")]),
]
