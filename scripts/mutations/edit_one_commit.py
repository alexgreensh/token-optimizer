"""One commit per Edit firing, planted back by scripts/check_regression_guards.py.

Shape: (name, [test node ids], file_relpath, [(old, new), ...]).
"""

T = "tests/test_edit_one_commit.py::"
SPOOL = "skills/token-optimizer/scripts/_measure/session_store_spool.py"
EPOCH = "skills/token-optimizer/scripts/reset_epoch.py"
KILL = T + "test_a_kill_at_any_point_loses_and_repeats_nothing"

MUTATIONS = [
    ("edit firing: every record is committed on its own again",
     [T + "test_one_commit_and_no_extra_sync[Edit]"],
     SPOOL,
     [("    _FIRING = _FIRING or _Firing()\n", "    _FIRING = None\n")]),

    ("edit firing: the queued files go before the commit",
     [KILL],
     EPOCH,
     [("            conn.commit()\n            session_store_spool.settle_firing(events)\n",
       "            session_store_spool.settle_firing(events)\n            conn.commit()\n")]),

    ("edit firing: a record replayed after a kill is stored twice",
     [KILL],
     SPOOL,
     [('    if data.get("firing") and conn.execute(\n', "    if False and conn.execute(\n")]),

    ("edit firing: records that missed the commit are left unsynced",
     [T + "test_a_busy_database_leaves_synced_records"],
     SPOOL,
     [("        for _, path, _ in left:\n            _sync(path)\n", "")]),

    ("edit firing: a file that was never read gets no record until the next drain",
     [T + "test_one_commit_per_database[plan0]"],
     SPOOL,
     [("                    events = apply_firing(store, conn)\n", "                    events = []\n")]),

    ("edit firing: a full queue is not drained",
     [T + "test_a_full_queue_is_still_drained"],
     SPOOL,
     [("defer_activity=not _high_water(store))", "defer_activity=True)")]),
]
