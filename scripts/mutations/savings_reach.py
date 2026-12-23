"""Every saving that is new in 5.13.89 reaches the 30-day total, also from a session that stays open.

Each entry leaves the row in the ledger and only stops it from being added up, or stops an open
session from being counted. Shape: (name, [test node ids], file_relpath, [(old, new), ...]).
"""

T = "tests/test_every_saving_reaches_the_total.py::test_"
M = "skills/token-optimizer/scripts/_measure/"
S, L, B = M + "savings.py", M + "lever_materialize.py", M + "booked_rows.py"
FILE = T + "a_saving_counted_from_the_session_file"
OPEN = T + "an_open_session_counts_and_grows_without_counting_twice"
LIMIT = "tests/test_counted_pass_limit.py::test_"
POPPED = '"codemap_lookup", "keepwarm_estimated", "autocompact_window_estimated", "nudge_followed",'
ADDED = '"cache_break_avoided_estimated", "shared_prefix_estimated", "suggestion_skipped_estimated", "cache_prefix_stabilized_estimated"'

MUTATIONS = [
    ("savings reach: tools on demand not added up", [FILE + "[tools_on_demand-True]"], S, [(POPPED, POPPED + ' "tool_schema_deferral",')]),
    ("savings reach: MCP names not added up", [FILE + "[mcp_names_once-True]"], S, [(POPPED, POPPED + ' "tool_schema_deferral",')]),
    ("savings reach: shorter guides not added up", [FILE + "[shorter_guides-True]"], S, [(POPPED, POPPED + ' "listing_trim",')]),
    ("savings reach: shared listings not added up", [FILE + "[shared_listings-True]"], S,
     [(ADDED, ADDED.replace(' "shared_prefix_estimated",', ""))]),
    ("savings reach: paused guesses not added up", [T + "prompt_guesses_paused[True]"], S,
     [(ADDED, ADDED.replace(' "suggestion_skipped_estimated",', ""))]),
    ("savings reach: shell noise not added up", [T + "shell_noise[True]"], S,
     [("        if feature not in _measure_facade._V5_COMPRESSION_CATEGORIES:\n            continue  # only",
       "        if feature not in _measure_facade._V5_COMPRESSION_CATEGORIES or feature == 'carry_shell_noise_shrink':\n            continue  # only")]),
    ("savings reach: shell noise without its cache price and re-reads", [T + "shell_noise[True]"], S,
     [('        "  AND feature NOT IN (" + ce_excl + ") AND timestamp >= ?",\n',
       '        "  AND feature != \'carry_shell_noise_shrink\' AND feature NOT IN (" + ce_excl + ") AND timestamp >= ?",\n')]),
    ("savings reach: shell noise added up twice", [T + "shell_noise[True]"], S,
     [("        add_cost += cost_saved\n", "        add_cost += cost_saved * (2 if feature == 'carry_shell_noise_shrink' else 1)\n")]),
    ("savings reach: shell noise, the first write counted with the re-reads too", [T + "shell_noise[True]"], S,
     [('float(reread.get("reread_usd", 0) or 0) if reread_available', 'float(reread.get("total_usd", 0) or 0) if reread_available')]),
    ("savings reach: shell noise, the ledger's copy added as well", [T + "shell_noise[True]"], S,
     [('                 "carry_result_shrink", "unused_setup_trim", ', '                 "unused_setup_trim", ')]),
    ("savings reach: keep-warm not added up", [T + "keep_warm_net_of_its_cost[True]"], S,
     [('"structural_estimated", "keepwarm_estimated", "autocompact_window_estimated",\n', '"structural_estimated", "autocompact_window_estimated",\n')]),
    ("savings reach: an open session leaves no note", [T + "a_session_left_open_counts_after_a_pause"], L,
     [("    if qdir.is_symlink() or note.exists():", "    if True:")]),
    ("savings reach: the note is never picked up", [T + "a_session_left_open_counts_after_a_pause"], L,
     [('sorted(qdir.glob("*.waiting"))', "()")]),
    ("savings reach: a busy session waits for ever", [T + "a_session_that_never_pauses_counts_within_half_an_hour"], L,
     [("OPEN_WAIT_S = 1800", "OPEN_WAIT_S = 10 ** 9")]),
    ("savings reach: every turn starts the wait again", [T + "a_session_that_never_pauses_counts_within_half_an_hour"], L,
     [("qdir.is_symlink() or note.exists():", "qdir.is_symlink():")]),
    ("savings reach: every turn is counted at once", [T + "a_session_that_never_pauses_counts_within_half_an_hour"], L,
     [("OPEN_IDLE_S = 300", "OPEN_IDLE_S = 0")]),
    ("savings reach: a growing session keeps its first amount", [OPEN], B, [("requests <= _requests(row[1])", "True")]),
    ("savings reach: a growing session gets a second row", [OPEN], M + "tool_loading.py",
     [('f"lever:tool_loading:{session_uuid}"', 'f"lever:tool_loading:{session_uuid}:{counted}"')]),
    ("savings reach: a slow preparation counts nothing", [LIMIT + "a_slow_preparation_still_counts_one_session_per_pass"], S,
     [('(stats["sessions_walked"] or deadline_seconds <= 0)', "True")]),
    ("savings reach: a session in use takes the only turn", [LIMIT + "a_session_being_written_does_not_take_the_turn"], S,
     [('(stats["sessions_walked"] or deadline_seconds <= 0)', "(uuid != todo[0][2] or deadline_seconds <= 0)")]),
    ("savings reach: the pass has no limit any more", [LIMIT + "the_limit_still_ends_a_pass"], S,
     [('(stats["sessions_walked"] or deadline_seconds <= 0)', "deadline_seconds <= 0")]),
]
