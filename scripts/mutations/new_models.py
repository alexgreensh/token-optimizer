"""Names and tests that a new model must not break, planted back by scripts/check_regression_guards.py."""

_S = "skills/token-optimizer/scripts/"
_E = "tests/test_effort_names.py::"
_ANY = '-(minimal|low|medium|high|xhigh|(?<!-codex-)max)$"'

MUTATIONS = [
    ("new models: an effort level at the end of a name leaves it without a price",
     [_E + "test_a_name_with_an_effort_ending_costs_what_the_model_costs"], _S + "_measure/pricing.py",
     [("model_families.without_effort(value) if hit is None else None", "None")]),
    ("new models: the effort ending goes before the exact name is looked up",
     [_E + "test_a_name_with_its_own_card_keeps_its_own_price"], _S + "_measure/pricing.py",
     [("    base = model_families.without_effort(value) if hit is None else None",
       "    base = model_families.without_effort(value)")]),
    ("new models: codex-max is read as an effort level",
     [_E + "test_codex_max_is_a_model_and_not_an_effort"], _S + "_measure/model_families.py",
     [("(?<!-codex-)max", "max")]),
    ("new models: the attachment hook does not know effort names",
     [_E + "test_the_hooks_find_the_same_card"], _S + "attachment_guard.py", [(_ANY, '-never$"')]),
    ("new models: the task hook does not know effort names",
     [_E + "test_the_hooks_find_the_same_card"], _S + "task_boundary_guard.py", [(_ANY, '-never$"')]),
    ("new models: a test names the newest model again",
     ["tests/test_new_models.py::test_newer_models_turn_no_test_red"], "tests/test_own_price_card.py",
     [('newest_claude("opus")[0]', '"claude-opus-5-6"')]),
    ("new models: the fallback test wants every new model in the code",
     ["tests/test_new_models.py::test_newer_models_turn_no_test_red"], "tests/test_bundled_prices.py",
     [("return bool(known) and new[1] > max(known)", "return False")]),
    ("new models: the fallback test lets an older missing card pass",
     ["tests/test_bundled_prices.py::test_only_a_newer_generation_may_be_missing"], "tests/test_bundled_prices.py",
     [("return bool(known) and new[1] > max(known)", "return True")]),
    ("new models: Antigravity keeps its own list of Gemini models",
     ["tests/test_antigravity_session.py::test_every_priced_gemini_model_is_found_by_its_display_name",
      "tests/test_antigravity_measure_dispatch.py::test_a_session_stored_at_zero_gets_its_price_once"],
     _S + "antigravity_session.py", [("sorted({*listed, *_OLDER_GEMINI_IDS}", "sorted({*_OLDER_GEMINI_IDS}")]),
]
