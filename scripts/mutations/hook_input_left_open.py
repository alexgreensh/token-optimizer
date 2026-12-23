"""A hook whose host keeps its input open ends cleanly on Windows (5.13.89).

Shape: (name, [test node ids], file_relpath, [(old, new), ...]).
"""

MUTATIONS = [
    ("hook input: a host that keeps the input open crashes Python at exit",
     ["tests/test_hook_input_left_open.py::test_the_windows_reader_ends_cleanly_while_the_host_keeps_the_input_open"],
     "skills/token-optimizer/scripts/hook_io.py",
     [('read = getattr(getattr(buf, "raw", None), "read", None) or getattr(buf, "read1", buf.read)',
       'read = getattr(buf, "read1", buf.read)')]),
]
