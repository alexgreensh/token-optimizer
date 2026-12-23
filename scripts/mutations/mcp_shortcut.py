"""The MCP shortcut skips Python on systems whose stat rounds the time (5.13.89).

Shape: (name, [test node ids], file_relpath, [(old, new), ...]).
"""

MUTATIONS = [
    ("mcp shortcut: a rounded time from stat starts Python on every call",
     ["tests/test_mcp_preflight_fastpath.py::test_a_stat_that_rounds_the_time_still_matches_the_stamp"],
     "hooks/mcp-preflight.sh",
     [('_out="${_out%%|*}.${_m%% *}:${_rest%%|*}.${_c%% *}"',
       '''_out=$(stat -c '%d:%i:%s:%.9Y:%.9Z' "$_p" 2>/dev/null) || return 1''')]),
]
