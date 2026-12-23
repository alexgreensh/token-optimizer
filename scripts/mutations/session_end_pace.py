"""The worker after a session uses its 20 seconds for work (5.13.89).

Shape: (name, [test node ids], file_relpath, [(old, new), ...]).
"""

T = "tests/test_session_end_worker_pace.py::test_"
W = "skills/token-optimizer/scripts/_measure/report_work.py"
SLICE = "else spent + (WORKER_CPU_SECONDS if worker else CPU_SECONDS))"

MUTATIONS = [
    ("worker: rests eat its time limit", [T + "the_worker_does_not_rest_inside_its_20_seconds"], W,
     [(SLICE, "else spent + CPU_SECONDS)")]),
    ("worker: does not give way to the person", [T + "the_worker_does_not_rest_inside_its_20_seconds"], W,
     [("            _give_way()\n            token = ", "            token = ")]),
    ("worker: never rests, limit or not", [T + "a_worker_without_a_time_limit_rests_after_them"], W,
     [("WORKER_CPU_SECONDS = 20", "WORKER_CPU_SECONDS = 1e9")]),
    ("worker: every quiet report stops resting", [T + "other_quiet_work_still_rests_and_gives_way"], W,
     [(SLICE, "else spent + WORKER_CPU_SECONDS)")]),
    ("worker: lowers a host that is not ours", [T + "giving_way_lowers_our_own_process_only"], W,
     [("        return False\n    try:\n        os.nice(", "        pass\n    try:\n        os.nice(")]),
    ("old state files: the link count comes from the folder listing, so Windows never deletes one",
     ["tests/test_state_machine_report_work.py::test_prune_works_where_folder_listings_have_no_link_counts"], W,
     [("os.lstat(entry.path).st_nlink == 1", "info.st_nlink == 1")]),
]
