"""Warm hook worker regressions, planted back by scripts/check_regression_guards.py.

Each entry breaks one promise in docs/state-machines/hook-worker.md and names
the tests that must turn red.

Shape: (name, [test node ids], file_relpath, [(old, new), ...]).
"""

T = "tests/test_hook_worker.py::"
LIMITS = "tests/test_hook_worker_limits.py::"
WORKER = "hooks/hook_worker.py"
CLIENT = "hooks/hook_client.pl"
SAME_VIEW = T + "test_a_hook_sees_exactly_what_the_ordinary_path_shows_it"

MUTATIONS = [
    ("hook worker: always takes the short route",
     ["tests/test_hook_worker_parity.py::test_the_worker_matches_the_ordinary_path[long_route]"],
     WORKER,
     [('"fast_dispatch.py" if _short_route() else "run.py"', '"fast_dispatch.py"')]),

    ("hook worker: a hook that was killed is run again on the ordinary path",
     [T + "test_a_child_killed_after_commit_is_not_replayed"],
     CLIENT,
     [("direct() if $n && $word eq 'X';", "direct() if !$n || $word eq 'X';")]),

    ("hook worker: a lost commit skips the hook",
     [T + "test_every_failure_before_the_hook_starts_runs_it_the_ordinary_way_once[ran_nothing]"],
     CLIENT,
     [("direct() if $n && $word eq 'X';", "exit 0 if $n && $word eq 'X';")]),

    ("hook worker: the client trusts any answer",
     [T + "test_every_failure_before_the_hook_starts_runs_it_the_ordinary_way_once[garbage]"],
     CLIENT,
     [("sysread($sock, $answer, 1) && $answer eq 'R';", "sysread($sock, $answer, 1);")]),

    ("hook worker: a folder other users can change is trusted",
     [T + "test_a_folder_others_could_control_is_never_used[open_to_group]",
      T + "test_a_folder_others_could_control_is_never_used[symlink]"],
     CLIENT,
     [("return @st && -d _ && $st[4] == $< && !($st[2] & 077);", "return -d $dir;")]),

    ("hook worker: every hook tries to start a worker that cannot start",
     [T + "test_a_worker_that_cannot_start_is_not_tried_again_at_once"],
     CLIENT,
     [("    return if @st && abs(time - $st[9]) < 20;\n", "")]),

    ("hook worker: the off file is ignored",
     [T + "test_the_off_switch[file]"],
     CLIENT,
     [(' || -e "$dir/off"', "")]),

    ("hook worker: cancelling a hook leaves its work running",
     [T + "test_stopping_the_hook_stops_its_work_and_its_children[%s]" % sig for sig in ("term", "kill")],
     WORKER,
     [("            os.kill(os.getpid(), signal.SIGTERM)\n", "            pass\n")]),

    ("hook worker: an edited plugin file keeps running its old code",
     [T + "test_an_edited_file_takes_effect_when_it_would_on_the_ordinary_path[newer]"],
     WORKER,
     [("if held is not None and now is not None and held[0] == now:", "if held is not None:")]),

    ("hook worker: a project's own Python is ignored",
     [T + "test_the_users_choice_of_python_is_respected[%s]" % n for n in ("version_manager", "other_python")],
     CLIENT,
     [("my $pythons = pythons();", "my $pythons = '';")]),

    ("hook worker: a starting worker compiles beside a running compile",
     [T + "test_a_starting_worker_never_compiles_beside_a_running_compile"],
     WORKER,
     [("            module_runner._measure_bytecode_ready(scripts, COMPILE_WAIT_S)\n", "            pass\n")]),

    ("hook worker: a request with other start settings is served anyway",
     [T + "test_a_setting_only_a_new_process_can_take_on_is_never_served_by_the_wrong_worker[%s]" % n for n in ("python", "app")],
     CLIENT,
     [('map { "$_=$ENV{$_}" } @names;\nmy $name', "();\nmy $name")]),

    ("hook worker: the hook keeps the worker's umask",
     [SAME_VIEW], WORKER, [('    os.umask(request["umask"])\n', "")]),

    ("hook worker: the hook's parent is the worker",
     [SAME_VIEW], WORKER, [('    _adopt_parent(request["ppid"])\n', "")]),

    ("hook worker: two workers own one name",
     [T + "test_only_one_worker_survives_a_stampede"],
     WORKER,
     [("        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n", "")]),

    ("hook worker: the worker outlives its folder",
     [T + "test_the_worker_leaves_when_its_folder_is_gone"],
     WORKER,
     [('if not ready and not (reachable() and os.path.isfile(state["entry"])):', "if False:")]),

    ("hook worker: a frozen worker holds a hook with a large request",
     # 64000 bytes fit into Linux's socket buffer, so only the largest size blocks everywhere.
     [LIMITS + "test_a_worker_that_never_reads_costs_a_moment_at_every_request_size[900000]"],
     CLIENT,
     [("        && fcntl($sock, 4, $mac ? 4 : 2048)\n", "")]),

    ("hook worker: a worker that reads slowly stretches the limit",
     [LIMITS + "test_a_worker_that_reads_slowly_does_not_stretch_the_limit"],
     CLIENT,
     # Both rules, because either one alone still ends this wait.
     [("$end ||= $now + $WAIT;", "$end = $now + $WAIT;"),
      ("return 0 unless ready($sock, 1, $left);", "ready($sock, 1, $left);")]),

    ("hook worker: a clock that stands still holds the hook",
     [LIMITS + "test_a_clock_that_stands_still_does_not_hold_the_hook"],
     CLIENT,
     [("return 0 unless ready($sock, 1, $left);", "ready($sock, 1, $left);")]),

    ("hook worker: every hook waits for a frozen worker",
     [LIMITS + "test_only_one_of_twenty_hooks_waits_for_a_frozen_worker"],
     CLIENT,
     [("sub too_slow { touch($slow); direct() }", "sub too_slow { direct() }")]),

    ("hook worker: a worker that was only busy stays unused",
     [LIMITS + "test_a_worker_that_is_well_is_used_again"],
     WORKER,
     [('os.unlink(name + ".slow")', "pass")]),

    ("hook worker: every project visited keeps its own worker",
     [LIMITS + "test_the_least_recently_used_worker_leaves_when_there_are_too_many"],
     WORKER,
     [("IN_USE_S and _leaves_room(name):", "IN_USE_S and False:")]),

    ("hook worker: a missing launcher is reported as a hook error",
     [LIMITS + "test_a_launcher_that_is_gone_is_not_an_error"],
     CLIENT,
     [('    exit 0 unless -r "$root/hooks/python-launcher.sh";\n', "")]),
]
