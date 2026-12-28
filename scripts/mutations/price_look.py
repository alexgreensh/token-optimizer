"""Counted savings without a price get one new look per price list, for the price only (5.13.89).

Shape: (name, [test node ids], file_relpath, [(old, new), ...]).
"""

T = "tests/test_counted_price_look.py::test_"
S = "skills/token-optimizer/scripts/_measure/savings.py"
V = "skills/token-optimizer/scripts/_measure/counted_pricing_v5.py"
OLDER = 'and detail.get("price_list") != cards\n'
UNPRICED = "any(detail.get(key) for key in _UNPRICED) and"

MUTATIONS = [
    ("price look: a finished session never gets its price", [T + "a_finished_session_gets_its_price_when_the_card_arrives"], S,
     [("if not fresh or wanted:", "if not fresh:")]),
    ("price look: read again on every collect", [T + "a_row_whose_model_stays_unknown_is_looked_at_once"], V,
     [(OLDER, "and True\n")]),
    ("price look: the first count leaves no note", [T + "a_new_row_without_a_price_is_not_read_twice"], S,
     [("pricing.looked(conn, [key for key, *_ in evs], cards)", "pricing.looked(conn, wanted or (), cards)")]),
    ("price look: any note will do", [T + "a_changed_card_is_a_new_look_and_the_same_cards_are_not"], V,
     [(OLDER, 'and not detail.get("price_list")\n')]),
    ("price look: the cards are not in the note", [T + "a_changed_card_is_a_new_look_and_the_same_cards_are_not"], V,
     [("repr(cards)", 'repr("cards")')]),
    ("price look: a priced row is read again", [T + "a_row_with_a_price_is_left_alone"], V,
     [(UNPRICED, "bool(detail) and")]),
    ("price look: a priced neighbour is rewritten", [T + "a_row_with_a_price_is_left_alone"], S,
     [("if wanted is not None and key not in wanted: continue", "if False: continue")]),
    ("price look: an unreadable transcript spoils the row", [T + "an_unreadable_transcript_keeps_the_row_and_is_tried_once"], S,
     [("if key in stored and wanted is None:\n                        _measure_facade._counted_mark_incomplete(conn, key, _measure_facade._counted_pricing_detail(stored[key].get(\"pricing_detail\")), proof)\n                pricing",
       "if key in stored:\n                        _measure_facade._counted_mark_incomplete(conn, key, _measure_facade._counted_pricing_detail(stored[key].get(\"pricing_detail\")), proof)\n                pricing")]),
    ("price look: an unreadable transcript is tried for ever", [T + "an_unreadable_transcript_keeps_the_row_and_is_tried_once"], S,
     [("pricing.looked(conn, wanted or (), cards)", "pass")]),
    ("price look: other counts come with the price", [T + "other_counts_are_never_taken_over_with_the_price"], S,
     [("and not pricing.same_counts(stored[key], int(tok or 0), score): continue", "and False: continue")]),
    ("price look: old prices go before new work", [T + "the_newest_work_comes_before_old_prices"], S,
     [("todo.append((not fresh, mtime,", "todo.append((True, mtime,")]),
    ("price look: a table with other keys ends the count", [T + "the_note_takes_every_real_price_table"], V,
     [("repr(cards)", "json.dumps(cards, sort_keys=True)")]),
    ("price look: an open look counts as a row to measure again", [T + "open_looks_do_not_make_a_finished_total_look_unfinished"], S,
     [("return (detail.get(\"version\") != _measure_facade._COUNTED_PRICING_VERSION\n            and",
       "return (detail.get(\"price_list\") is None or detail.get(\"version\") != _measure_facade._COUNTED_PRICING_VERSION\n            and")]),
]
