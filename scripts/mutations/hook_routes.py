"""Two hook routes that do different things, planted back by scripts/check_regression_guards.py.

Shape: (name, [test node ids], file_relpath, [(old, new), ...]).
"""

AGREE = "tests/test_hook_routes_agree.py::"
RESUME = "tests/test_quality_resume.py::"
DISPATCH = "hooks/fast_dispatch.py"
SLOT = "skills/token-optimizer/scripts/_measure/quality_resume.py"
STEP_4 = "    # 3. Codex SubagentStart / SubagentStop"
WHOLE = AGREE + "test_a_whole_session_says_and_saves_the_same"


def _short(script, call):
    return [(STEP_4, f'''    if script_rel == "{script}" and not script_args:
        {call}
        return 0

''' + STEP_4)]


MUTATIONS = [
    ("hook routes: the default route has its own smaller Stop save again",
     [AGREE + "test_each_save_on_the_default_route_is_a_full_one[Stop--stop]"],
     DISPATCH,
     _short("hooks/stop_runner.py",
            "import hook_checkpoint_fast; hook_checkpoint_fast.handle_stop_or_session_end("
            "scripts_dir, hooks_dir, runtime=runtime)")),

    ("hook routes: the default route has its own session start again",
     [WHOLE + "[roomy]"],
     DISPATCH,
     _short("hooks/sessionstart_runner.py",
            "import hook_lifecycle_fast; hook_lifecycle_fast.handle_session_start(hooks_dir, runtime=runtime)")),

    ("hook routes: the test harness runs the long route whatever it is asked",
     [AGREE + "test_the_harness_takes_the_route_it_names"],
     "tests/_hook_harness.py",
     [('    if (route or _route) == "long":\n', "    if True:\n")]),

    ("quality resume: the state is stored in the middle of a line",
     [RESUME + "test_a_resumed_scan_equals_a_full_one"],
     SLOT,
     [('        if handle.read(1) != b"\\n":\n', "        if False:\n")]),

    ("quality resume: every refresh reads the whole transcript",
     [RESUME + "test_a_refresh_reads_only_the_new_lines"],
     SLOT,
     [("        self.offset = state[\"offset\"]\n        return state\n", "        handle.seek(0)\n        return None\n")]),

    ("quality resume: what a stopped scan had read is thrown away",
     [RESUME + "test_a_stopped_scan_is_not_lost"],
     SLOT,
     [("        store(handle)\n        raise\n", "        raise\n")]),

    ("quality score: every large result walks the session from its first message",
     [RESUME + "test_unused_results_are_found_without_walking_the_whole_session"],
     "skills/token-optimizer/scripts/_measure/quality_archive.py",
     [("range(bisect.bisect_right(positions, ridx) if in_order else 0, len(messages))", "range(0, len(messages))")]),
]
