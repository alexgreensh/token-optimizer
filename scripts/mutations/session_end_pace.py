"""The worker after a session uses its 20 seconds for work (5.13.89).

Shape: (name, [test node ids], file_relpath, [(old, new), ...]).
"""

T = "tests/test_session_end_worker_pace.py::test_"
W = "skills/token-optimizer/scripts/_measure/report_work.py"
SLICE = "else spent + (WORKER_CPU_SECONDS if worker else CPU_SECONDS))"

MUTATIONS = [
    ("worker: rests eat its time limit", [T + "the_worker_does_not_rest_inside_its_20_seconds"], W,
     [(SLICE, "else spent + CPU_SECONDS)")]),
    ("worker: runs on the slowest cores", [T + "the_worker_does_not_rest_inside_its_20_seconds"], W,
     [("            if worker:\n                _give_way()\n            elif not", "            if not")]),
    ("worker: never rests, limit or not", [T + "a_worker_without_a_time_limit_rests_after_them"], W,
     [("WORKER_CPU_SECONDS = 20", "WORKER_CPU_SECONDS = 1e9")]),
    ("worker: every quiet report stops resting", [T + "other_quiet_work_still_rests_and_stays_on_the_slow_cores"], W,
     [(SLICE, "else spent + WORKER_CPU_SECONDS)")]),
    ("worker: lowers a host that is not ours", [T + "giving_way_lowers_our_own_process_only"], W,
     [("        return False\n    try:\n        os.nice(", "        pass\n    try:\n        os.nice(")]),
]
