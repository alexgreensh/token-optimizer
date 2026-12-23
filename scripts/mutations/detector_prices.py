"""Old fixed prices in the detectors, planted back by scripts/check_regression_guards.py."""

_D = "skills/token-optimizer/scripts/detectors/"
_T = "tests/test_detector_prices.py::"

MUTATIONS = [
    ("detector prices: Sonnet at the old fixed 3 dollars",
     [_T + "test_each_model_is_compared_at_its_own_card"], _D + "overpowered.py",
     [('float(sonnet["input"]) / float(own["input"])', '3.0 / float(own["input"])')]),
    ("detector prices: every model at the plain Opus card",
     [_T + "test_two_models_each_count_at_their_own_price"], _D + "overpowered.py",
     [("own = card(model)", 'own = card("opus")')]),
    ("detector prices: a fixed 90% for cache reads",
     [_T + "test_no_detector_carries_a_fixed_price"], _D + "cache_instability.py",
     [("could be read from the cache, far cheaper than new input, if", "could get cache hits (90% cost reduction) if")]),
]
