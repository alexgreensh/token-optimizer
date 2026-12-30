# Background hook queue and coverage

This map covers background job claims and receipts, Bash coverage counters, and the structure funnel.

## Overview & Storage

| Store | Location and access |
|---|---|
| `.bg-worker.lock` | Snapshot `session-store` directory. A system file lock the one worker holds for as long as it lives. The file stays. A detached worker ends itself after 600 seconds, so a hung one cannot keep it. A paused process (SIGSTOP) keeps it until it is resumed or ended. |
| `.bg-worker.lease` | Beside it. Written by the lock's holder with pid and timestamp: it tells producers a worker runs, and keeps out workers of an older version, or any other on a disk without locks. |
| Queue records | Snapshot `session-store/.bg-queue` directory. Producers publish `<id>.<pid>.writing` to `<id>.pending` with replace. The worker removes handled records or quarantines invalid ones as `<id>.failed` with an optional `<id>.failed.err` note. `.last-error` names the latest unexpected error of a job that is kept for another try. `.swept` dates the last clean-up. |
| `bg_job_receipts` | Snapshot `trends.db` SQLite table. Worker inserts the receipt keyed by event ID in the same transaction as the `savings_events` row. |
| `bash_coverage` | Snapshot `trends.db` SQLite table. `coverage_funnel.py` inserts one counter per call from PostToolUse or the background worker. `coverage_report.py` reads it for reporting. |
| `structure_funnel.jsonl` | Snapshot `diagnostics` directory. The PreToolUse Read hook in `read_cache.py` emits a decision via `_measure/structure_funnel.py`. Its replay summarizes supplied records against transcript results. |

`hook_lifecycle.py` stages fast health and routing maintenance. Other producers stage savings, reset cleanup, session spool drains, SessionEnd flush, archive and index work, codemap cleanup, PostToolUse intelligence and coverage. Drain runs in a detached worker or a permitted inline fallback.

## States

- A version-1 queue record carries runtime, session ID, generation, sequence, event ID, kind, payload and timestamp. Publication caps the encoded record at 262,144 bytes. A record is staged, pending, applying, acknowledged by a savings receipt, removed, or failed.
- A worker owns the queue while it holds the lock. Its lease is absent, active for a live pid with age under 30 seconds, or reclaimable by the next lock holder. A worker runs against a 15-second monotonic deadline. Individual jobs can outlast a drain slice.
- Bash coverage records one of `error_or_short`, `already_compressed`, `not_read_only`, `under_10pct` or `compressed`. Classification considers 100 characters for short output and a 10% minimum removed share in replay.
- Structure funnel tracks hook entry, state lookup, metadata and range checks, eligibility, output emission and event write. Delivery evidence is computed by matching a short tool result in a transcript. Duplicate keys are counted as ambiguous and excluded from the stage totals.

## Transitions

| From | Event | Guard | Action | To |
|---|---|---|---|---|
| Absent | Publish | Encoded record within size cap | Create exclusive 0600 staging file and write payload | Staged |
| Staged | Finish write | Flush succeeds, and file sync succeeds if requested | Replace into pending, best-effort parent sync for durable jobs | Pending |
| Staged | Abandoned sweep | At least 86,400 seconds old and pid no longer live | Remove staging file | Removed |
| Pending | Drain | Regular file, matching ID, JSON object and object payload | Sort selected records by timestamp then sequence and dispatch kind | Applying |
| Pending or applying | Invalid record | Parsing/validation fails, or kind is unknown | Quarantine and best-effort reason, falling back to unlink if rename fails | Failed |
| Applying | Savings transaction commits | Consumer consent allows and receipt key is new | Commit receipt and savings together | Acknowledged |
| Applying | Busy worker operation | Handler returns retry | Stop the batch | Pending |
| Applying | Handler raises | Job is under a day old | Leave it and go on to the next job | Pending |
| Applying | Handler raises | Job is 86,400 seconds old or more | Set aside with the error as its reason | Failed |
| Failed | Monthly sweep | Over 30 days old, no job pending | Remove the job and its reason file | Removed |
| Applying | Handler succeeds or deliberately skips | Handler returns success | Unlink pending record | Removed |
| Acknowledged | Normal completion or replay | Existing receipt suppresses a duplicate savings row | Unlink pending record | Removed |
| No lease | Worker starts | Exclusive claim succeeds | Write pid and timestamp | Held |
| Held | Drain exits or another worker claims after expiry/death | Current owner releases or claim sees stale state | Unlink claim | No lease |
| No coverage row | Record counter | Allowed gate, SQLite write available | Insert sanitized fields, sometimes prune older rows, commit | Counted |
| No structure row | Finish diagnostic | Session and tool-use IDs present | Append hashed IDs and stage fields | Logged |
| Logged | Replay | Unique key and eligible output matches transcript evidence | Count as delivered | Delivered |

## State Diagram

```mermaid
stateDiagram-v2
    [*] --> Staged
    Staged --> Pending: "publish by atomic replace"
    Staged --> Removed: "sweep aged dead-owner file"
    Pending --> Applying: "drain selected record"
    Pending --> Failed: "quarantine malformed record"
    Applying --> Failed: "quarantine unknown kind or invalid value"
    Applying --> Pending: "handler asks to retry, or raises"
    Applying --> Failed: "still raising after a day"
    Applying --> Acknowledged: "commit savings with receipt"
    Applying --> Removed: "successful or intentionally skipped job"
    Acknowledged --> Removed: "unlink pending after commit or replay"
    Removed --> [*]: "file is gone"
    Failed --> Removed: "sweep after 30 days"
```

```mermaid
stateDiagram-v2
    [*] --> Available
    Available --> Held: "exclusive creation succeeds"
    Held --> Available: "release or stale claim removal"
```

## Invariants

- A savings receipt and its accounting row commit together. Replaying after commit and before unlink leaves one savings row. See `tests/test_durable_bg_queue.py::test_crash_before_and_after_commit_leaves_exactly_one_savings_row`.
- An explicitly opted-out runtime does not receive a queued savings write. See `tests/test_durable_bg_queue.py::test_disabled_consent_suppresses_savings_commit`.
- Malformed payloads are quarantined without stopping later valid work. See `tests/test_state_machine_background_queue.py::test_malformed_payload_does_not_block_following_savings_job`.
- A job that raises never holds up the jobs behind it. See `tests/test_state_machine_background_queue.py::test_a_job_that_raises_does_not_hold_up_the_rest`.
- A worker stops after 6 passes in a row that finish nothing, with growing waits between them, and leaves the rest to the next producer. See `tests/test_state_machine_background_queue.py::test_a_worker_gives_up_on_a_stuck_job_without_spinning_or_respawning`.
- Bash coverage rows contain counts, gate, sanitized reason and pattern, optional UUID and timestamp. A failed diagnostic write leaves the hook result alone. See `tests/test_coverage_funnel.py::test_rows_hold_no_command_or_output_text` and `tests/test_coverage_funnel.py::test_unwritable_ledger_never_breaks_the_hook`.
- Structure replay requires transcript evidence before counting delivery. See `tests/test_structure_funnel.py::test_funnel_replay_requires_a_matching_delivered_result` and `tests/test_structure_funnel.py::test_records_are_not_written_without_a_tool_id`.

## Crash Behavior at Each Write Step

1. Interruption before queue replace can strand a staging file. The pending scan ignores it. A handled I/O exception removes the staging file and propagates. Durable publication syncs the file before replace and attempts to sync the parent afterward.
2. Interruption after publication and before worker startup leaves pending work for the next drain. A failed worker spawn also leaves pending records.
3. Interruption between lease creation and pid write can leave empty ownership. The next claim treats it as stale after 2 seconds. Interruption after pid write leaves a lease reclaimable by death or age.
4. Interruption before savings commit rolls back both receipt and ledger insert. Interruption after commit leaves pending work whose receipt suppresses a repeated savings row. SQLite uses WAL and normal synchronization. Receipt protection applies to savings, while other handlers rely on their own behavior.
5. Interruption after quarantine rename can leave a failed job without its reason file. The worker ignores it either way.
6. Interruption before a Bash coverage transaction commits loses that sample. A successful commit can survive while the enclosing queue job remains pending, so replay of a coverage job can count twice.
7. Structure diagnostics append without a sync. Interruption can lose or truncate a row. The replay helper takes parsed rows and provides no repair of the raw file.

## Concurrency Behavior

- A producer can publish without spawning. Eligible ephemeral environments drain inline. Saturation can trigger inline work at 32 pending files when allowed. Inline drain uses a 40 ms hook budget or two seconds outside hooks. The budget is checked between jobs.
- Multiple producers can race to spawn before the worker publishes its claim. The worker claims before applying. Reclaiming moves the stale lease aside and puts it back if another worker replaced it meanwhile (`tests/test_state_machine_background_queue.py::test_reclaiming_a_stale_lease_puts_back_one_that_replaced_it`). A pass longer than 30 seconds makes the lease look stale, but the lock still keeps a second worker out (`tests/test_state_machine_background_queue.py::test_a_long_pass_does_not_let_a_second_worker_in`). A worker that hangs ends itself after 600 seconds, which frees the lock. Savings transactions deduplicate even if two workers apply the same ID.
- Default drain selects at most 128 files before ordering the selected batch. The worker rechecks pending work after release to catch a producer that observed the active claim. A job published during its last idle pass gets its turn too (`tests/test_state_machine_background_queue.py::test_a_job_published_in_the_last_idle_pass_still_runs`).
- Bash coverage uses a zero SQLite timeout and drops diagnostics on contention. Its successful writes sample pruning with a 16-bit random value divisible by 200, removing rows older than 120 days. Structure funnel opens in append mode, and replay excludes ambiguous duplicate keys within the supplied session.

## Lifecycle Events

- `/clear` and compaction use immediate generation markers and can defer physical cleanup of old reads. The queue lives at snapshot scope, so a new context does not discard queued jobs.
- SessionEnd can enqueue a deferred flush. The consumer checks consent before calling the flush worker with its 15-second budget.
- Ordinary plugin updates preserve the queue and receipt table. A later worker consumes pending records in its supported format. Uninstall does not send a per-job cancellation event. Consent-aware handlers skip work for opted-out runtimes, and deleting the snapshot store removes its queue and diagnostics.

## Recovery

Run the worker drain against the same snapshot directory, or let the next producer poke the worker. Busy handlers that request retry leave the pending file in place. The worker skips invalid records and removes abandoned staging files on drain. Failed jobs and savings receipts go after 30 days, checked once a day and only with no job pending, because a pending job may still need its receipt (`tests/test_state_machine_background_queue.py::test_month_old_failures_and_receipts_go_but_not_while_a_job_waits`). The structure log keeps two files of 5 MB.

## Defects & Verification

- Fixed malformed non-object payloads exiting the drain before subsequent valid jobs. The regression asserts the receipt and savings rows in SQLite after draining.
- The existing durability tests include interrupted writes and transaction replay. See `tests/test_durable_bg_queue.py::test_disk_full_surfaces_error_and_leaves_no_partial_pending` and `tests/test_durable_bg_queue.py::test_abandoned_writing_file_from_dead_pid_is_swept`.
- Fixed database contention during receipt setup aborting the worker. It now leaves the job pending for retry, just as it does when the savings transaction is busy. `tests/test_state_machine_background_queue.py::test_receipt_database_busy_during_setup_keeps_job_for_retry`.
