"""Lines that may or may not stand in the total (5.13.89).

Shape: (name, [test node ids], file_relpath, [(old, new), ...]).
"""

T = "tests/test_total_lines.py::test_"
S = "skills/token-optimizer/scripts/_measure/savings.py"

MUTATIONS = [
    ("total: a guess per subagent beside the counted savings", [T + "started_subagents_add_nothing_to_the_total"], S,
     [("    estimated = sum(estimates.values())\n    net_total",
       "    conn = _measure_facade._init_trends_db()\n"
       "    helpers = conn.execute(\"SELECT subagents_json FROM session_log\").fetchall(); conn.close()\n"
       "    estimated = sum(estimates.values()) + sum(sum(json.loads(r[0] or '{}').values()) for r in helpers)\n"
       "    net_total")]),
]
