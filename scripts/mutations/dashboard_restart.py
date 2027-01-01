"""An update of the page server that is cut off is finished later, and only then.

Shape: (name, [test node ids], file_relpath, [(old, new), ...]).
"""

GATE = "skills/token-optimizer/scripts/_measure/dashboard_restart.py"
T = "tests/test_dashboard_restart_gate.py::"
ALONE = T + "test_a_working_dashboard_is_left_alone_when_a_restart_cannot_help"

MUTATIONS = [
    ("dashboard restart: only a remembered update is finished", [T + "test_an_update_that_was_cut_off_is_finished_later"], GATE,
     [("    served = m._daemon_served_version()\n    if served is None:\n        return \"noop-healthy\"\n    try:",
       "    served = m._daemon_served_version()\n    if served is None or not (m.SNAPSHOT_DIR / STATE_NAME).exists():\n"
       "        return \"noop-healthy\"\n    try:")]),
    ("dashboard restart: a job is restarted on a script that is not ours", [ALONE], GATE,
     [("    if not found or any(s[0] != m.TOKEN_OPTIMIZER_VERSION for s in found):\n        return \"noop-healthy\"\n", "")]),
    ("dashboard restart: two sessions restart the job at once", [ALONE], GATE,
     [("if acquired else \"noop-healthy\"", "")]),
    ("dashboard restart: a job that was turned off is restarted", [ALONE], GATE,
     [("    if m._daemon_resurrection_blocked() is not None:\n        return \"noop-healthy\"\n", "")]),
    ("dashboard restart: a restart that never lands is tried forever", [T + "test_an_update_that_never_lands_stops_trying"], GATE,
     [("        if _tried_enough(m):\n            return \"leave\", \"noop-throttled\"\n", "")]),
    ("dashboard restart: an install counts as a failed try", [T + "test_an_update_that_never_lands_stops_trying"], GATE,
     [(' and entry["reason"].startswith(UPDATE)', "")]),
    ("dashboard restart: a cut-off update is not finished outside Claude Code",
     [T + "test_the_real_update_is_finished_by_the_next_session[codex]"], GATE,
     [("if not found or m.detect_runtime() == \"claude\":", "if True:")]),
]
