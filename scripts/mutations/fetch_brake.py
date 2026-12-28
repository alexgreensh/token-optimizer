"""The brake for archived MCP results, planted back by scripts/check_regression_guards.py."""

_T = "tests/test_fetch_brake.py::"
_F = "skills/token-optimizer/scripts/_measure/mcp_archive_tripwire.py"

MUTATIONS = [
    ("fetch brake: the extra request's context is left out", [_T + "test_large_context_stops_and_small_context_stays"], _F,
     [(" + contexts.get(key, 0) * REREAD", "")]),
    ("fetch brake: re-reads of the saved text are left out", [_T + "test_many_rereads_with_few_fetches_stay"], _F,
     [("saved += tokens * (FIRST_WRITE + REREAD * turns)", "saved += tokens * FIRST_WRITE")]),
    ("fetch brake: re-reads of the fetched text are left out", [_T + "test_rereads_count_on_the_fetched_text_too"], _F,
     [("expanded += output * FIRST_WRITE + again * REREAD", "expanded += output * FIRST_WRITE")]),
    ("fetch brake: requests count although the re-reads are unknown",
     [_T + "test_without_known_rereads_the_requests_are_left_out_too"], _F,
     [("full = len(rereads) * 2 >= len(rows)", "full = True")]),
    ("fetch brake: a request that was coming anyway is charged", [_T + "test_shared_and_pending_requests_cost_nothing"], _F,
     [("if ' cache request=' in detail:", "if detail:")]),
    ("fetch brake: a rare tool is never stopped",
     [_T + "test_rare_losers_stop_with_their_server_one_after_the_other"], _F,
     [("if len(rows) < OWN_MIN:\n            return False", "if len(rows) < SAMPLE_SIZE:\n            return False")]),
    ("fetch brake: a losing server stops a tool that pays",
     [_T + "test_a_rare_tool_that_pays_or_is_new_survives_a_losing_server"], _F,
     [("samples = [_server(conn, tool, now), rows]", "samples = [_server(conn, tool, now)]")]),
    ("fetch brake: a rare tool is judged without its server",
     [_T + "test_a_rare_loser_stays_while_its_server_pays_or_is_another"], _F,
     [("samples = [_server(conn, tool, now), rows]\n        if len(samples[0]) < SAMPLE_SIZE:\n            return False",
       "samples = [rows]")]),
]
