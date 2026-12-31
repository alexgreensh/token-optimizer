"""An update of the page server that is cut off is finished later.

Shape: (name, [test node ids], file_relpath, [(old, new), ...]).
"""

GATE = "skills/token-optimizer/scripts/_measure/dashboard_restart.py"
CUT_OFF = ["tests/test_dashboard_restart_gate.py::test_an_update_that_was_cut_off_is_finished_later"]

MUTATIONS = [
    ("dashboard restart: nothing says that a restart is owed", CUT_OFF, GATE,
     [("    if due:\n        _owe_restart(m)\n", "")]),
    ("dashboard restart: the note goes before the restart", CUT_OFF, GATE,
     [("        _owe_restart(m)\n        status = m._restart", "        path.unlink()\n        status = m._restart")]),
]
