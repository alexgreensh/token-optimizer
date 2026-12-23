"""The since-install card reads no transcripts for a number it never shows (5.13.89).

Shape: (name, [test node ids], file_relpath, [(old, new), ...]).
"""

T = "tests/test_since_install_no_history_scan.py"
M = "skills/token-optimizer/scripts/_measure/"

MUTATIONS = [
    ("the since-install card scans the whole history again",
     [T + "::test_the_since_install_card_does_not_scan_the_history"],
     M + "savings_story.py",
     [("        with config_cache.skip_cache_scan():\n            return builder(days=days)",
       "        return builder(days=days)")]),
    ("the skipped scan stays skipped for the 30-day page",
     [T + "::test_the_30_day_page_still_scans_and_shows_its_rebuilds"],
     M + "config_cache.py",
     [("        _skip_scan.reset(token)", "        pass")]),
]
