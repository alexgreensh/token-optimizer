"""A command the wrapper passes through shows its output on Windows too (5.13.89).

Shape: (name, [test node ids], file_relpath, [(old, new), ...]).
"""

MUTATIONS = [
    ("wrapper: a passed-through command leaves its streams unnamed",
     ["tests/test_wrapper_passes_output_through.py::test_no_start_leaves_its_output_unnamed"],
     "skills/token-optimizer/scripts/bash_compress.py",
     [("shell=False, stdout=named(sys.stdout),\n                                stderr=named(sys.stderr), creationflags",
       "shell=False, creationflags")]),
    ("wrapper: output without a file number is dropped",
     ["tests/test_wrapper_passes_output_through.py::test_a_replaced_stream_still_gets_the_output"],
     "skills/token-optimizer/scripts/bash_compress.py",
     [("        if data and stream is not None:\n", "        if False:\n")]),
]
