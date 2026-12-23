"""Name the step that refused to shorten an output. The hooks swallow every error and
answer "raw", so a test that fails now and then could not say why."""
import linecache
import os
import sys

_FILES = {name + ".py" for name in ("archive_result", "archive_retention", "bash_compress_hook",
                                    "emit_safety_gate", "hook_runtime", "visibility_rule")}


class Refusals:
    """Inside the with block: every error, and every step that answered no, in the files above."""

    def __init__(self):
        self.steps = []

    def __enter__(self):
        self._before = sys.gettrace()
        sys.settrace(self._call)
        return self

    def __exit__(self, *_):
        sys.settrace(self._before)

    def _call(self, frame, event, arg):
        if os.path.basename(frame.f_code.co_filename) not in _FILES:
            return None
        frame.f_trace_lines = False
        return self._step

    def _step(self, frame, event, arg):
        path, line = frame.f_code.co_filename, frame.f_lineno
        code = linecache.getline(path, line).strip()
        if event == "exception":
            answer = f"{arg[0].__name__}: {arg[1]}"
        elif event == "return" and (arg is False or (arg is None and code.startswith("return"))):
            answer = str(arg)
        else:
            return self._step
        self.steps.append(f"{os.path.basename(path)}:{line} {frame.f_code.co_name}: {answer} | {code}"[:240])
        return self._step

    def __str__(self):
        return "steps that refused, in order:\n" + "\n".join(self.steps[-40:] or ["none"])
