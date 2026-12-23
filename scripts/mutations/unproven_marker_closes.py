"""Marker rows without proof leave the stored balance once, and only them. Planted back by scripts/check_regression_guards.py."""

_S = "skills/token-optimizer/scripts/_measure/"
_T = "tests/test_unproven_marker_closes.py::"

MUTATIONS = [
    ("unproven markers: whoever has the copies correction never gets this one",
     [_T + "test_they_come_off_once_also_after_the_copies_correction"], _S + "structural_dedupe.py",
     [('WHERE key = ?", (kind[0],)).fetchone()]', 'WHERE key = ?", ("copied_sessions_corrected",)).fetchone()]')]),
    ("unproven markers: since install keeps them while session files are gone",
     [_T + "test_since_install_falls_by_exactly_them_although_session_files_are_gone"], _S + "structural_dedupe.py",
     [("            previous = lower\n    return previous\n", "    return previous\n")]),
    ("unproven markers: a balance that never held them is lowered later",
     [_T + "test_a_balance_that_never_held_them_is_not_lowered"], _S + "structural_dedupe.py",
     [("json.dumps({day: remove[day][0] for day in closed}, sort_keys=True)", "json.dumps({day: usd for day, (usd, _) in remove.items()}, sort_keys=True)"),
      ("""        conn.execute("UPDATE token_optimizer_meta SET value = '{}' WHERE key = ?", (key,))
        if previous is None:
            continue
""", """        if previous is None:
            continue
        conn.execute("UPDATE token_optimizer_meta SET value = '{}' WHERE key = ?", (key,))
""")]),
    ("unproven markers: a marker Claude received comes off too",
     [_T + "test_a_marker_claude_received_stays"], _S + "structural_dedupe.py",
     [("counted_markers.unproven_rows(facade, stored).items() if key not in foreign]",
       "stored.items() if row['source'] == 'mk' and key not in foreign]"),
      ("max(own_usd, round(usd - remove[day][0], 6))", "round(usd - remove[day][0], 6)")]),
    ("unproven markers: another tool's ledger loses them twice",
     [_T + "test_another_tools_ledger_loses_them_only_once"], _S + "structural_dedupe.py",
     [(" if key not in foreign]", "]")]),
]
