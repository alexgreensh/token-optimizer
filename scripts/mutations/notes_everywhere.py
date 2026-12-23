"""Our own notes cost money in every session whose savings are counted (5.13.89).

Shape: (name, [test node ids], file_relpath, [(old, new), ...]).
"""

T = "tests/test_notes_everywhere.py::test_"
E = "skills/token-optimizer/scripts/_measure/session_effect.py"
CHARGED = "for su, v in sessions.items() if v['dated'] or su in saved or su in logged}"
LEFT = "if not left.isdisjoint(files))"

MUTATIONS = [
    ("everywhere: the delegated mark leaves the notes out", [T + "a_delegated_session_pays_for_its_notes"], E,
     [(CHARGED, "for su, v in sessions.items() if su in window}")]),
    ("everywhere: a saving without dated traffic has free notes",
     [T + "a_delegated_session_without_dated_traffic_pays_when_it_saved"], E,
     [(CHARGED, "for su, v in sessions.items() if v['dated']}")]),
    ("everywhere: subagent files are left out", [T + "subagent_files_pay_for_their_notes"], E,
     [("in os.walk(folder)\n", "in ()\n")]),
    ("everywhere: only the first folder level is read", [T + "subagent_files_pay_for_their_notes"], E,
     [("in os.walk(folder)\n", "in list(os.walk(folder))[:1]\n")]),
    ("everywhere: a request a fork repeats is billed again", [T + "the_request_a_fork_repeats_is_billed_once"], E,
     [("        if _ASSISTANT_RE.search(line) and active:\n",
       "        if _ASSISTANT_RE.search(line) and not active and '/subagents/' in str(path):\n"
       "            out['days'].setdefault(day, [0, 0, 0, 0])[1] += 100\n"
       "        if _ASSISTANT_RE.search(line) and active:\n")]),
    ("everywhere: a file named twice is billed twice", [T + "a_file_named_by_two_rows_is_billed_once"], E,
     [("list(dict.fromkeys(f for path in v['files'] for f in _transcripts(path) + kept.get(path, [])))",
       "[f for path in v['files'] for f in _transcripts(path)]")]),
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
    ("deleted: a file that cannot be read just now counts as deleted",
     [T + "a_transcript_that_cannot_be_read_just_now_is_not_deleted"], E,
     [("not isinstance(error, (FileNotFoundError, NotADirectoryError))", "not isinstance(error, OSError)")]),
    ("deleted: a file that does not open is final", [T + "a_transcript_that_cannot_be_read_just_now_is_not_deleted"], E,
     [("        if scan is None:\n            left.add(path)\n", "        if scan is None:\n")]),
]
