"""The context figure counts against Claude Code's own 400K window where that applies (#396).

Shape: (name, [test node ids], file_relpath, [(old, new), ...]).
"""

T = "tests/test_default_window_display.py::test_"
S = "skills/token-optimizer/scripts/"
LIMITS, LINE, BAR = S + "_measure/lean_resume_threshold.py", S + "statusline.js", S + "_measure/dashboard.py"
COMMAND, STATUS = [T + "the_status_command_names_the_default_window"], [T + "the_status_line_counts_against_it"]

MUTATIONS = [
    ("window: the band never hears of the default", COMMAND, BAR,
     [("limits.tuned_window(_measure_facade, model, resolved, path)", "None")]),
    ("window: an unknown version counts as current for the band", COMMAND, LIMITS,
     [("or (0,)) < (2, 1, 334)", "or (9,)) < (2, 1, 334)")]),
    ("window: the band ignores that compaction is off", COMMAND, LIMITS, [("            or auto_compact_off(facade)):", "            or False):")]),
    ("window: the 4.6 models get the new default", [T + "the_4_6_models_and_a_percentage_count_from_the_full_window"], LIMITS,
     [(' or "-4-6" in facade._canonical_compact_model_id(model)', "")]),
    ("window: a percentage counts from the new default", [T + "the_4_6_models_and_a_percentage_count_from_the_full_window"], LIMITS,
     [("full = pct is not None or ", "full = ")]),
    ("window: 400k is read as 400", [T + "a_suffix_counts_since_2_1_304"], LIMITS, [("if found and (host", "if False and (host")]),
    ("window: the status line ignores the default", STATUS, LINE, [("      tokens = 400000;\n", "")]),
    ("window: the status line reads 400k as 400", STATUS, LINE, [("  if (!m || (", "  if (true || (")]),
    ("window: the status line ignores that compaction is off", STATUS, LINE,
     [("if (isOn('DISABLE_AUTO_COMPACT') || isOn('DISABLE_COMPACT') || (settings && settings.autoCompactEnabled === false)) return null;", "")]),
    ("window: a session past 400K looks full in the status line",
     [T + "the_status_line_of_a_session_past_the_default_keeps_the_hosts_number"], LINE, [(" && liveTokens <= 400000", "")]),
    ("window: the score reads the share of 400K as a share of 1M", [T + "the_quality_score_gets_the_share_of_the_model_window"], LINE,
     [(": Math.min(100, Math.round(liveTokens / modelWindow * 100)),", ": clamped,")]),
]
