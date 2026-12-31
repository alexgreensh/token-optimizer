"""A click on a feature switch is saved or says why not, and a dead lock claim does not block it (5.13.93).

Shape: (name, [test node ids], file_relpath, [(old, new), ...]).
"""

R = "skills/token-optimizer/"
SWITCH, PAGE, LOCK = R + "scripts/feature_switch.py", R + "assets/feature_switches.js", R + "scripts/hook_runtime.py"
S = "tests/test_feature_switch.py::test_"
P = "tests/test_feature_switch_page.py::test_"
C = "tests/test_dead_lock_claim.py::test_"
UNLOCK = [S + "unlocking_removes_one_line_and_keeps_the_feature_as_it_is"]
SERVER = [S + "the_background_server_saves_unlocks_and_shows_what_is_saved"]

MUTATIONS = [
    ("feature switch: a dead claim blocks its lock for good", [C + "a_claim_left_by_a_dead_process_is_cleared"], LOCK,
     [("            if not clear_dead_claim(claim):\n                return False\n", "            return False\n")]),
    ("feature switch: a claim in use is taken away", [C + "a_claim_in_use_is_left_alone"], LOCK,
     [("max(info.st_mtime, info.st_ctime)", "info.st_mtime")]),
    ("feature switch: a dead claim blocks the file map", [C + "the_two_other_locks_recover_too"], R + "scripts/codemap_hint.py",
     [("                if clear_dead_claim(claim):\n", "                if False:\n")]),
    ("feature switch: a dead claim blocks the compile", [C + "the_two_other_locks_recover_too"], "hooks/module_runner.py",
     [("<= _DEAD_CLAIM_S:", "<= float(\"inf\"):")]),
    ("feature switch: a failed save is called saved", [S + "a_choice_that_was_not_saved_is_not_called_saved"], SWITCH,
     [("        if time.monotonic() >= stop:\n            return False\n", "        if time.monotonic() >= stop:\n            return True\n"),
      ("    if facade._is_v5_feature_enabled(name) is not enabled:\n", "    if False:\n")]),
    ("feature switch: a locked switch is called saved", [S + "a_locked_switch_says_who_decides_it"], SWITCH,
     [("    if lock and not (unlock and lock[\"can_unlock\"]):\n", "    if False:\n"),
      ("    if facade._is_v5_feature_enabled(name) is not enabled:\n", "    if False:\n")]),
    ("feature switch: an unlock leaves the line in place", UNLOCK, SWITCH,
     [("        del env[var]\n", ""), ("    if facade._is_v5_feature_enabled(name) is not enabled:\n", "    if False:\n")]),
    ("feature switch: the home folder's own file counts twice", UNLOCK, SWITCH,
     [("        if real in seen:", "        if False:")]),
    ("feature switch: a lock from the shell is offered an unlock", [S + "a_lock_from_elsewhere_is_not_offered_an_unlock"], SWITCH,
     [("    if ours and process in (None, found[0][1]):\n", "    if ours or not found:\n")]),
    ("feature switch: the server drops the unlock", SERVER, R + "scripts/_measure/daemon.py",
     [("                    call.append(\"--unlock\")\n", "                    pass\n")]),
    ("feature switch: a click that failed stays flipped", [P + "a_click_that_was_not_saved_goes_back_and_says_why"], PAGE,
     [("        input.checked = !enabled;\n      });\n", "      });\n")]),
    ("feature switch: a failure without words", [P + "a_click_that_was_not_saved_goes_back_and_says_why"], PAGE,
     [("throw new Error(switchFailure(resp))", "throw new Error(resp.msg)")]),
    ("feature switch: an unlock happens without asking", [P + "unlocking_asks_first_and_keeps_the_feature_as_it_is"], PAGE,
     [("function() { ask.hidden = false; open.hidden = true; yes.focus(); }", "function() { ask.hidden = false; yes.on.click(); }")]),
    ("feature switch: a reload shows the old state", [P + "an_older_page_learns_what_is_saved_now"], PAGE,
     [("applySwitchStates(features, resp.v5_features)) page.render(); })", "false) page.render(); })")]),
]
