"""The dashboard command shows the last page at once and renews it behind (5.13.89).

Shape: (name, [test node ids], file_relpath, [(old, new), ...]).
"""

S = "skills/token-optimizer/scripts/"
WORK = S + "_measure/report_work.py"
DASH, PAGE = S + "_measure/dashboard.py", S + "_measure/page_at_once.py"
A = "tests/test_page_at_once.py::test_"
J = A + "what_the_page_says_and_when_it_switches"

MUTATIONS = [
    ("page at once: opened only after the build", [A + "the_last_page_is_open_before_the_new_one_is_made"], DASH,
     [("shown = page_at_once.show(_measure_facade) if at_once else None", "shown = None")]),
    ("page at once: opened a second time", [A + "the_last_page_is_open_before_the_new_one_is_made"], DASH,
     [("elif out and not quiet and shown is None:", "elif out and not quiet:")]),
    ("page at once: a crash leaves it renewing", [A + "a_failed_renewal_is_on_the_page_and_in_the_terminal"], DASH,
     [("            page_at_once.finish(_measure_facade, shown, None)\n            raise", "            raise")]),
    ("page at once: a failed build counts as renewed", [A + "a_failed_renewal_is_on_the_page_and_in_the_terminal"], PAGE,
     [("if out and shown.renewed():", "if True:")]),
    ("page at once: another period shows the old one", [A + "what_must_wait_for_the_new_page"], DASH,
     [("not (quiet or serve or explicit or ", "not (quiet or serve or ")]),
    ("page at once: a hook opens a browser", [A + "what_must_wait_for_the_new_page"], DASH,
     [("not (quiet or serve or explicit or ", "not (serve or explicit or ")]),
    ("page at once: the note makes the page look new", [A + "the_note_keeps_the_time_of_the_page"], PAGE,
     [("        os.utime(tmp, ns=(stamp, stamp))\n", ""), ("lambda: os.stat(path).st_mtime_ns == stamp)", "lambda: True)")]),
    ("page at once: notes pile up", [A + "the_note_keeps_the_time_of_the_page"], PAGE, [('_NOTE.sub(b"", shown)', "shown")]),
    ("page at once: a late note replaces the new page", [A + "a_new_page_is_never_replaced_by_the_old_one"], PAGE,
     [("lambda: os.stat(path).st_mtime_ns == stamp)", "lambda: True)")]),
    ("page at once: nothing said before the first page", [A + "the_first_page_has_a_waiting_line"], PAGE,
     [("Making your first page.", "")]),
    ("page at once: a page of a newer version renews for ever", [A + "a_page_of_a_newer_version_gets_no_note"], PAGE,
     [("    if not facade._dashboard_on_disk_is_newer(facade.DASHBOARD_PATH):\n", "    if True:\n")]),
    ("page at once: a killed renewal looks alive", [J], PAGE, [("else if (Date.now() / 1000 > S.at + S.limit)", "else if (false)")]),
    ("page at once: a failed renewal looks alive", [J], PAGE, [("if (S.state === 'failed') text", "if (false) text")]),
    ("page at once: the page does not name its time", [J], PAGE, [("'As of ' + clock(S.page) + '. ' + text", "text")]),
    ("page at once: the page names the time of the file", [A + "the_last_page_is_open_before_the_new_one_is_made"], PAGE,
     [('"page": int(self.time)', '"page": stamp // 10**9')]),
    ("page at once: a damaged page is shown", [A + "a_damaged_page_is_not_shown"], PAGE,
     [('if not page.rstrip().endswith("</html>") or _DATA not in page:', "if False:")]),
    ("page at once: a page without numbers is shown", [A + "a_damaged_page_is_not_shown", A + "the_template_makes_a_page_that_can_be_shown"], PAGE,
     [("if not isinstance(data, dict) or not data:", "if False:")]),
    ("page at once: no signs of life", [A + "a_running_build_keeps_signing_and_a_killed_one_stops"], PAGE,
     [("        self.thread.start()\n", "")]),
    ("page at once: a sign of life nobody sees", [A + "a_running_build_keeps_signing_and_a_killed_one_stops"], PAGE,
     [("self.beats % 2 if", "0 if"), ("if len(head + note + end + tail) == len(shown):", "if False:")]),
    ("page at once: the sign after a lost one looks the same", [A + "after_a_lost_note_the_next_one_still_has_another_length"], PAGE,
     [("if len(head + note + end + tail) == len(shown):", "if False:")]),
    ("page at once: signs of life after the end", [A + "a_running_build_keeps_signing_and_a_killed_one_stops"], PAGE,
     [("        self.end.set()\n", "")]),
    ("page at once: a second command says renewed", [A + "a_second_command_leaves_the_first_one_its_page"], PAGE,
     [("if out and shown.renewed():", "if out:")]),
    ("page at once: the page does not hear of the end", [J], PAGE, [("if (now === size) return;", "return;")]),
    ("page at once: the new page is not fetched", [J], PAGE, [("/ 1000 > S.file)", "/ 1000 > 1e12)")]),
    ("page at once: slow is told as failed", [A + "a_build_that_moves_to_the_background_says_so"], PAGE,
     [("    elif behind:\n", "    elif False:\n")]),
    ("page at once: a closed terminal leaves it renewing", [A + "a_closed_terminal_is_a_failed_renewal"], PAGE,
     [("        _on_stop(_stopped, signal.SIG_DFL)\n", "")]),
    ("page at once: --user builds at the resting pace", [A + "a_person_who_waits_gets_the_fast_build"], WORK,
     [('("--user" in sys.argv or sys.stderr.isatty())', "sys.stderr.isatty()")]),
    ("page at once: a build does not give way", [A + "every_build_gives_way_to_everything_else"], WORK,
     [("            _give_way()\n            token = ", "            token = ")]),
]
