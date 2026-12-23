"""Left-out text counts at the write price only where a request is shown to have written it.

Shape: (name, [test node ids], file_relpath, [(old, new), ...]).
"""

G, T = "tests/test_listing_trim.py::test_", "tests/test_tool_loading.py::test_"
M = "skills/token-optimizer/scripts/_measure/"
W, L, D = M + "setup_writes.py", M + "listing_trim.py", M + "tool_loading.py"
B, C = "tests/test_blocked_reads_compound.py::test_", "skills/token-optimizer/scripts/measure.py"

MUTATIONS = [
    ("written once: an unknown first request counts as a write", [G + "a_request_shown_to_have_written_the_text_counts_at_the_write_price"], W,
     [("    return (read, room) if room >= 0 else (0, 0)", "    return (read, max(0, room, 10**6))")]),
    ("written once: a rebuild stays at the read price", [G + "a_request_shown_to_have_written_the_text_counts_at_the_write_price"], L,
     [("setup_writes.rewritten(cuts.values(), read, written)", "(index == 0) * setup_writes.rewritten(cuts.values(), read, written)")]),
    ("written once: a guide in the system prompt counted as a message", [G + "a_text_in_the_system_prompt_was_written_only_by_a_request_that_read_nothing"], L,
     [("at = (0 if any(", "at = (first[0] if any(")]),
    ("written once: a handed-over guide is never charged again", [G + "a_text_handed_over_is_charged_as_a_write_again_when_it_is_written_again"], L,
     [("setup_writes.rewritten(handed_over, read, written)", "0 * setup_writes.rewritten(handed_over, read, written)")]),
    ("written once: any cold tool list counts as saved", [T + "a_cold_list_that_may_have_been_warm_without_us_stays_charged"], D,
     [("same = index > 0 and held[1] is not None and now == held", "same = True")]),
    ("written once: a loaded tool is never charged again", [T + "a_loaded_tool_is_charged_as_a_write_again_when_it_is_written_again"], D,
     [("again = setup_writes.rewritten(later, read, written) * dearer", "again = 0.0")]),
    ("written once: a loaded tool is charged past the compaction", [T + "the_charge_for_a_loaded_tool_ends_at_a_compaction"], D,
     [("(next(end for end in ends if end > index) - index - 1)", "(len(prompts) - index - 1)")]),
    ("written once: a tool loaded again after a compaction is free", [T + "the_charge_for_a_loaded_tool_ends_at_a_compaction"], D,
     [("later, in_prompt = [], set()", "later = []")]),
    ("blocked reads: an ignored file is not followed", [B + "a_million_tokens_are_the_same_dollars_everywhere"], C,
     [('"big_read_preview", "contextignore_block", "redundant_block",\n)', '"big_read_preview", "redundant_block",\n)')]),
    ("blocked reads: the copy in the other ledger counts too", [B + "a_million_tokens_are_the_same_dollars_everywhere", B + "a_retry_after_a_block_costs_the_file_and_the_reply"], C,
     [('"structure_map", "big_read_preview", "contextignore_block", "redundant_block",  #', '"structure_map", "big_read_preview", "contextignore_block",  #')]),
]
