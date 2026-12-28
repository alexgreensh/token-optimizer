"""On Windows a hook gets its message although the host keeps the pipe open (5.13.89).

Shape: (name, [test node ids], file_relpath, [(old, new), ...]).
"""

_HOOK_IO = "skills/token-optimizer/scripts/hook_io.py"
_TESTS = "tests/test_hook_input_left_open.py::"

MUTATIONS = [
    ("hook input: a message is thrown away because the pipe stays open",
     [_TESTS + "test_the_message_arrives_while_the_host_keeps_the_pipe_open"],
     _HOOK_IO,
     [("            break  # the host went quiet: take what arrived\n        if chunk:",
       "            return \"\"\n        if chunk:"),
      ("            if _whole_object(chunks):\n                break",
       "            if _whole_object(chunks):\n                pass")]),
    ("hook input: a complete message waits for the pipe to close",
     [_TESTS + "test_a_complete_message_does_not_wait_for_the_host_to_close"],
     _HOOK_IO,
     [("            if _whole_object(chunks):\n                break",
       "            if _whole_object(chunks):\n                pass")]),
    ("hook input: a message ends at any closing brace",
     [_TESTS + "test_a_message_that_comes_in_pieces_is_not_cut_at_an_inner_brace"],
     _HOOK_IO,
     [("        return isinstance(json.loads(b\"\".join(chunks)), dict)", "        return True")]),
    ("hook input: a clock step drops a message that is already there",
     [_TESTS + "test_a_message_that_is_there_survives_a_clock_step_over_the_limit"],
     _HOOK_IO,
     [("    while total < limit:\n        # Never read an empty pipe",
       "    while total < limit and clock() - start < total_cap:\n        # Never read an empty pipe")]),
    ("hook input: a reader thread waits inside the buffer, which aborts Python at exit",
     [_TESTS + "test_the_reader_thread_never_waits_inside_the_buffer"],
     _HOOK_IO,
     [('read = getattr(getattr(buf, "raw", None), "read", None) or getattr(buf, "read1", buf.read)',
       'read = getattr(buf, "read1", buf.read)')]),
]
