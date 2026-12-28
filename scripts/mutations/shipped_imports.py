"""Files a host copies without what they import, planted back by scripts/check_regression_guards.py."""

_S = "skills/token-optimizer/scripts/"

MUTATIONS = [
    ("shipped imports: Cursor gets archive_result without shown_lines",
     ["tests/test_payload_late_imports.py::test_every_late_import_is_copied_or_has_a_reason"], _S + "cursor_install.py",
     [('    "shown_lines.py",  # archive_result books a replaced result through it\n', "")]),
    ("shipped imports: the Codex health check forgets archive_verify",
     ["tests/test_payload_load_time_imports.py::test_list_holds_every_load_time_import"], _S + "codex_doctor.py",
     [('    # Imported at load time by a file above (tests/test_payload_load_time_imports.py).\n    "scripts/archive_verify.py",\n', "")]),
]
