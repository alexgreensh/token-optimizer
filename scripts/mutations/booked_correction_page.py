"""A page finishes the one-time correction, or says that its total is not final (5.13.89).

Shape: (name, [test node ids], file_relpath, [(old, new), ...]).
"""

T = "tests/test_booked_correction_page.py::test_"
M = "skills/token-optimizer/scripts/_measure/"
C = M + "booked_correction.py"

MUTATIONS = [
    ("correction: a page build stops after 20 seconds again", [T + "a_page_build_finishes_the_correction"], C,
     [("if done[\"done\"] or stuck or report_work.building() not in archive_proof.REPORTS:", "if True:")]),
    ("correction: the session-end worker goes on for ever", [T + "everything_else_stops_after_20_seconds"], C,
     [(" or report_work.building() not in archive_proof.REPORTS:", ":")]),
    ("correction: unfinished, but the total looks final", [T + "an_unfinished_correction_never_shows_a_finished_number"],
     M + "savings_story.py", [(" or bool(summary.get(\"correction_open\"))", "")]),
    ("correction: unfinished, but the summary does not pass it on",
     [T + "an_unfinished_correction_never_shows_a_finished_number"], M + "savings.py",
     [("bool(savings.get(\"correction_open\"))", "False")]),
    ("correction: transcripts are read without the rests", [T + "every_transcript_brings_a_rest"], C,
     [("            if read >= REST_BYTES:\n                report_work.checkpoint()\n", "            if read >= REST_BYTES:\n")]),
    ("correction: followed nudges are read without the rests", [T + "every_transcript_brings_a_rest"], C,
     [("        if n % 1000 == 0:\n            report_work.checkpoint()\n", "")]),
    ("correction: the server is found in lower case only", [T + "the_server_is_found_line_by_line"], C,
     [("needle in line.lower() for line", "needle in line for line")]),
    ("correction: the whole transcript in memory", [T + "the_server_is_found_line_by_line"], C,
     [("any(needle in line.lower() for line in _lines(path))", "needle in path.read_bytes().lower()")]),
    ("correction: an unreadable file stops everything", [T + "a_session_that_cannot_be_read_is_skipped"], C,
     [("                    return None\n        except OSError:\n            unreadable.add(path.stem)\n",
       "                    return None\n        except OSError:\n            raise\n")]),
    ("correction: an unreadable file is not counted", [T + "a_session_that_cannot_be_read_is_skipped"], C,
     [(" + len(done.get(\"unreadable\", ()))", "")]),
    ("correction: what cannot be checked holds it open", [T + "what_can_never_be_checked_does_not_hold_it_open"], C,
     [("done=bool(finished and all_read)", "done=bool(finished and all_read and not unread)")]),
    ("handover: a note that cannot be removed ends the worker", [T + "a_refused_handover_never_ends_the_worker"],
     M + "selfheal_guard.py", [("    except OSError:\n        pass  # then the next one waits a day\n", "    finally:\n        pass\n")]),
]
