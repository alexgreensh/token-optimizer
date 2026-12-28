"""Our own notes cost money in every session whose savings are counted (5.13.89).

Shape: (name, [test node ids], file_relpath, [(old, new), ...]).
"""

T = "tests/test_notes_everywhere.py::test_"
E = "skills/token-optimizer/scripts/_measure/session_effect.py"
CHARGED = "        if v['dated'] or su in saved or su in logged:"
PAYER = "payer.setdefault(name, su)"
LEFT = "if not left.isdisjoint(files))"

MUTATIONS = [
    ("everywhere: the delegated mark leaves the notes out", [T + "a_delegated_session_pays_for_its_notes"], E,
     [(CHARGED, "        if su in window:")]),
    ("everywhere: a saving without dated traffic has free notes",
     [T + "a_delegated_session_without_dated_traffic_pays_when_it_saved"], E,
     [(CHARGED, "        if v['dated']:")]),
    ("everywhere: subagent files are left out", [T + "subagent_files_pay_for_their_notes"], E,
     [("in os.walk(folder)\n", "in ()\n")]),
    ("everywhere: only the first folder level is read", [T + "subagent_files_pay_for_their_notes"], E,
     [("in os.walk(folder)\n", "in list(os.walk(folder))[:1]\n")]),
    ("everywhere: a request a fork repeats is billed again", [T + "the_request_a_fork_repeats_is_billed_once"], E,
     [("        if _ASSISTANT_RE.search(line) and active:\n",
       "        if _ASSISTANT_RE.search(line) and not active and 'subagents' in os.path.normpath(path).split(os.sep):\n"
       "            out['days'].setdefault(day, [0, 0, 0, 0])[1] += 100\n"
       "        if _ASSISTANT_RE.search(line) and active:\n")]),
    ("everywhere: a file named twice is billed twice", [T + "a_file_named_by_two_rows_is_billed_once"], E,
     [(PAYER, "payer.setdefault((name, len(payer)), su)"), ("    for name, su in payer.items():", "    for (name, _), su in payer.items():"),
      ("list(payer)", "list(dict.fromkeys(name for name, _ in payer))")]),
    ("everywhere: a file under two session ids is billed twice", [T + "a_file_named_by_two_rows_is_billed_once"], E,
     [(PAYER, "payer.setdefault((name, su), su)"), ("    for name, su in payer.items():", "    for (name, _), su in payer.items():"),
      ("list(payer)", "list(dict.fromkeys(name for name, _ in payer))")]),
    ("everywhere: a session is complete with one file unread",
     [T + "a_session_is_open_while_one_of_its_files_is_unread"], E, [(LEFT, "if files and files[0] in left)")]),
    ("everywhere: delegated sessions change the coverage",
     [T + "coverage_share_and_typical_session_stay_without_delegated_work"], E,
     [("if not v['side'] and (v['traffic'] > 0 or su in saved)}", "if v['dated'] or su in saved}")]),
    ("everywhere: subagent notes change the fleet share",
     [T + "coverage_share_and_typical_session_stay_without_delegated_work"], E,
     [("inj, rr = overhead(v['path'])[:2]", "inj, rr = map(sum, zip(*(overhead(f)[:2] for f in charged[su])))")]),
    ("deleted: the stored scan of a deleted file is ignored", [T + "a_deleted_transcript_keeps_its_cost"], E,
     [("            if scan:\n                out[path] = scan\n            if isinstance", "            if isinstance")]),
    ("deleted: the subagent files are lost with their folder", [T + "a_deleted_transcript_keeps_its_cost"], E,
     [(" + kept.get(path, [])", "")]),
    ("deleted: an older format costs nothing", [T + "a_scan_in_an_older_format_costs_the_average_rates"], E,
     [("        elif deleted:", "        elif False:")]),
    ("deleted: an older format counts as final for a file that is there",
     [T + "an_older_scan_of_a_file_that_is_there_is_not_used"], E, [("        elif deleted:", "        elif True:")]),
    ("unreadable: a drive that is gone counts as deleted", [T + "a_transcript_without_an_answer_keeps_its_cost"], E,
     [("not isinstance(error, (FileNotFoundError, NotADirectoryError, PermissionError))", "not isinstance(error, OSError)")]),
    ("unreadable: a file of another user holds the page open", [T + "a_transcript_without_an_answer_keeps_its_cost"], E,
     [("NotADirectoryError, PermissionError)", "NotADirectoryError)")]),
    ("unreadable: a file that does not open is final at once", [T + "a_transcript_that_does_not_open_waits_three_days"], E,
     [("if time.time() - st.st_mtime < UNREADABLE_SECONDS:", "if False:")]),
    ("unreadable: an old file that does not open holds the page open", [T + "a_transcript_that_does_not_open_waits_three_days"], E,
     [("if time.time() - st.st_mtime < UNREADABLE_SECONDS:", "if True:")]),
    ("unreadable: its stored cost is dropped", [T + "a_transcript_that_does_not_open_waits_three_days"], E,
     [("            if path in last:\n                out[path] = last[path]\n            continue\n        out[path] = scan",
       "            continue\n        out[path] = scan")]),
]
