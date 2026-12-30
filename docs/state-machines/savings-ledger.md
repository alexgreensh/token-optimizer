# Savings ledger

This map follows savings from observation through booking, correction, and reporting.

## Overview & Storage

| Store | Records |
|---|---|
| Savings and closes | `savings_events`, `compression_events`, `counted_reread`, `counted_corrections`, `counted_day_close`, `overall_corrections`, `overall_day_close` |
| Booking evidence | `lever_materialize_receipts`, `lever_request_claims`, `mod_action_observations`, `mod_action_receipts`, `nudge_events`, `read_savings_receipts` |
| Archive and session evidence | `archive_full_fetches`, `archive_verification_keys`, `archive_void_evidence_v2`, `to_session_evidence`, `session_log_aliases` |
| Files | `weekly_full_value.json`, `subagent_pool.json`, `headline_history.json`, `savings_summary.json`, `compaction_sizes.json`, `verbosity-study.json` |

SQLite stores live in the resolved snapshot directory's `trends.db`. Owner paths below are relative to `skills/token-optimizer/scripts/`.

| Store | Writers and readers |
|---|---|
| `savings_events`, `compression_events` | Read hooks publish signed events with `read_savings.py`. Bash, Read and structured-output compression paths use `compression_log.py`. Archive, lever, mod and nudge paths also write these tables. `_measure/savings.py` reads them for candidate scoring and reports. |
| `counted_reread` | Collect and marker backfill in `_measure/savings.py` store scores keyed by source event or marker. Counted selection, lifetime closes and period reports consume the scores. |
| `counted_day_close`, `counted_corrections`, `overall_day_close`, `overall_corrections` | `_measure/counted_closes.py` refreshes the balances during savings refresh and registers explicit counted corrections. The CLI, dashboard and status line consume saved balances and correction history. |
| `lever_materialize_receipts`, `lever_request_claims` | `_measure/lever_materialize.py` drains SessionEnd, collection and spool work. Job receipts fence replay. Request claims assign a request digest to a session before lever scoring. |
| `mod_action_observations`, `mod_action_receipts` | `_measure/mod_compaction_booking.py` records mod clean actions from the CLI. Receipt joins identify the compaction and its credits and costs. Summary counts include observations that have no price. |
| `nudge_events` | `_measure/nudge_followthrough.py` records emitted advice and resolves pending rows on collect. Weekly counts and the savings ledger read the resulting follow-through. |
| `read_savings_receipts` | `read_savings.py` claims spool tickets and independently keyed retries. The next Read can drain up to eight ticket candidates even if that Read produces no savings. |
| `archive_full_fetches` | `_measure/savings_story.py` records full Bash archive fetches, including intentional repeat fetches. Its report combines those rows with qualifying legacy debits. |
| `archive_verification_keys`, `archive_verifications` | `archive_verify.py` records and correlates archive delivery evidence. Verification inspects the transcript, while health and counted views consume verdicts. MCP keys include session, archive ID and host. |
| `archive_void_evidence_v2` | `_measure/archive_void_evidence.py` records full-result proof and scan completion. Counted selection uses proof checked against source metadata and the session file fingerprint. |
| `to_session_evidence`, `session_log_aliases` | `_measure/session_effect.py` caches transcript evidence for effect reports. `_measure/sessions.py` records and removes path aliases during collection and reconciliation. Session collection and report queries use aliases to resolve alternate transcript paths. |

The snapshot directory also contains derived report state.

| File | Writer, reader and validity |
|---|---|
| `weekly_full_value.json` | `_measure/savings.py` writes and reads the Claude subscription-week estimate. Reuse requires age in [0, 60) seconds, matching week start, workload-anchor mtime, version and activity basis 3, plus comparison start. Whole-workload value overlaps individual mechanisms. |
| `subagent_pool.json` | `_measure/savings.py` caches individual window, baseline-share, runtime and pricing-tier combinations. Reads use a 900-second TTL for windows through 31 days and 21,600 seconds for longer or open-ended windows. Writes prune at 21,600 seconds. |
| `headline_history.json` | `_measure/savings.py` keeps 14 daily samples per reporting window. The tripwire fires for a drop greater than 10% from a prior value of at least $20, with at least 90% of its event count remaining. |
| `savings_summary.json` | `_measure/next_actions.py` accepts this as a fallback dashboard input. No current writer was found in the source tree. |
| `compaction_sizes.json` | `_measure/compaction_survival.py` caches per-transcript compaction sizes by size and nanosecond mtime. Survival weights use the preceding 60 days and require at least 10 compactions at or above the avoided context size. |
| `verbosity-study.json` | `_measure/output_reread.py` computes a 30-day study on user-run or detached collection. Refresh runs at age 20 hours or greater, or when forced. A matching version is eligible for reads up to seven days old. The report credits the estimated reduction net of control. |

## States

- A generic event is absent or booked. A standalone compression row may have delivery proof pending, or have a caller-supplied replay key.
- A Read decision can be in memory, staged as a JSON ticket, committed with signed savings and compression evidence, or quarantined as invalid. A spool receipt lasts through file removal. A keyed retry receipt persists.
- A lever job moves through WRITING, PENDING and APPLIED or CANCELED. Cleanup removes the pending file after commit. FAILED retains a diagnostic file.
- A mod action can be observed without a price or booked with a receipt. A booked action can temporarily lack its separately written observation.
- A nudge is pending, followed or ignored. Followed may carry a savings row. Multiple observations can describe the same credited boundary.
- Archive verification begins pending and can end with a verdict. Full-result proof can be current or stale. A full fetch is independent usage evidence.
- A counted score can be missing, scored or awaiting rescore. A close can be absent, published, held through an incomplete refresh, or restated with a correction.
- Session evidence and report caches can be absent, reusable, stale or unreadable. Alias rows bind a path to a collected session and can be replaced or removed.

## Transitions

| From | Event | Guard | Action | To |
|---|---|---|---|---|
| Absent | Read decision | Writer available | Insert signed rows and any retry receipt together | Booked |
| Absent | Read publication fails before commit | Event supplied and fallback write succeeds | Rename private temp file to JSON | Staged |
| Staged | Later Read | Valid ticket still exists under writer lock | Claim ticket and insert its rows, then commit | Booked |
| Staged | Later Read | Invalid payload or replay data error | Quarantine ticket | Invalid |
| Absent | Standalone compression log | Schema and insert available | Insert tier-tagged row and optional delivery proof in one commit | Booked |
| WRITING | Lever enqueue | Temp write succeeds | Flush and replace with pending job | PENDING |
| PENDING | Lever drain | Lock acquired, no existing receipt | Materialize and write receipt in same transaction | APPLIED or CANCELED |
| PENDING | Lever drain | SQLite busy or locked | Leave job for a later drain | PENDING |
| PENDING | Lever drain | Invalid envelope or fifth non-lock processing failure, with writable storage | Publish diagnostic and remove pending file | FAILED |
| PENDING | Lever drain | Diagnostic publication fails | Keep pending file and log failure | PENDING |
| APPLIED or CANCELED | Cleanup or replay | Committed receipt | Remove pending file | CLEANED |
| Absent or observed | Mod record | Verified boundary and valid measured cost | Book removal where needed, debit and receipt together | Priced |
| Absent | Mod record | Confirmed action with eligible missing evidence | Save observation and reason | Observed |
| Priced | Canonical mod retry | Observation missing | Retry observation write | Priced and observed |
| Pending | Collect nudge | Qualifying manual boundary, clear or successor | Classify and, when priced and unclaimed, insert saving and link it | Followed |
| Pending | Collect nudge | Automatic compaction or over 20 replies before action | Set status | Ignored |
| Pending proof | Verify archive | Matching transcript result can be judged | Save verdict | Judged |
| Stale or absent proof | Scan archive transcript | Unique full result and usable file proof | Record matching evidence and scan completion | Current proof |
| Missing or stale score | Collect or backfill | Candidate and usable transcript proof | Write by event key or mark incomplete when evidence fails | Scored or awaiting rescore |
| Missing or published close | Refresh | Eligible selected evidence, with decrease policy satisfied | Write balance and any correction together | Published |
| Published close | Refresh | Decrease awaiting evidence or recount | Hold prior balance | Held |
| Held or published close | Recount or explicit correction | Decrease accepted or existing day explicitly restated | Write balance and correction together | Published |
| Missing or stale cache | Collection or report | Source available and within work budget | Scan and publish derived evidence | Reusable |

An unexplained decrease greater than half a cent can be held for seven calendar days before recount. A settled pricing-version change can release it earlier. Missing source evidence preserves closes. The overall close also handles verified net debits and the first complete scan of optimizer costs, and clamps its day to the latest stored day if the clock rolls back.

## State Diagram

```mermaid
stateDiagram-v2
    [*] --> ReadDecision
    ReadDecision --> ReadBooked: "direct commit"
    ReadDecision --> ReadStaged: "database write fails and ticket is published"
    ReadStaged --> ReadBooked: "replay commits receipt and rows"
    ReadStaged --> ReadInvalid: "quarantine invalid ticket"
    ReadBooked --> [*]: "commit, then remove replay ticket if present"
    ReadInvalid --> [*]: "quarantine ends automatic replay"
```

```mermaid
stateDiagram-v2
    [*] --> Writing
    Writing --> Pending: "publish durable job"
    Writing --> [*]: "orphan removed after writer exits"
    Pending --> Applied: "commit job receipts and credits"
    Pending --> Canceled: "commit cancellation receipt"
    Pending --> Failed: "publish terminal diagnostic"
    Pending --> Pending: "retry after lock or processing failure"
    Applied --> Cleaned: "unlink after commit or on receipt replay"
    Canceled --> Cleaned: "unlink after commit or on receipt replay"
    Cleaned --> [*]: "receipt remains"
    Failed --> [*]: "diagnostic remains"
```

```mermaid
stateDiagram-v2
    [*] --> NudgePending
    NudgePending --> Followed: "observed action, with at most one credit per session and action timestamp"
    NudgePending --> Ignored: "automatic boundary or reply limit"
    Followed --> [*]: "classifies this observation"
    Ignored --> [*]: "stops resolving this observation"
    [*] --> CloseMissing
    CloseMissing --> Published: "refresh commits eligible evidence"
    Published --> Held: "lower result awaits evidence or recount"
    Held --> Published: "recount or correction"
    Published --> Published: "refresh or correction replaces balance"
    Published --> [*]: "committed snapshot remains readable between runs"
```

```mermaid
stateDiagram-v2
    [*] --> ModObserved: "record confirmed unpriced action"
    [*] --> ModPriced: "commit verified boundary, receipt and ledger entries"
    ModObserved --> ModPriced: "retry with complete proof"
    ModPriced --> ModRecorded: "record observation or repair it on retry"
    ModRecorded --> [*]: "receipt fences future retries"
    [*] --> ArchivePending: "track delivered archive pointer"
    ArchivePending --> ArchiveJudged: "observe pointer or full result"
    ArchivePending --> ArchivePending: "inconclusive bounded transcript scan"
    ArchiveJudged --> [*]: "committed verdict remains"
    [*] --> EvidenceMissing
    EvidenceMissing --> EvidenceCurrent: "scan and publish evidence or derived cache"
    EvidenceCurrent --> EvidenceStale: "source or format changes, or cache ages out"
    EvidenceStale --> EvidenceCurrent: "recompute on a later pass"
    EvidenceCurrent --> [*]: "pass ends with reusable evidence"
```

## Invariants

- Read replay claims the ticket in the same transaction as its signed rows. See `tests/test_read_cache_delivery.py::test_busy_read_savings_replay_once`.
- Lever replay with a committed receipt adds no duplicate rows, and SQLite congestion keeps the pending job. See `tests/test_lever_materialize.py::test_crash_consistency_at_every_write_step_and_replay_twice` and `tests/test_lever_materialize.py::test_sqlite_locked_retry_liveness_and_terminal_cancel_and_fail_loudly`.
- Lever quarantine removes the pending file only after publishing its diagnostic. See `tests/test_state_machine_savings_ledger.py::test_failed_lever_job_survives_full_disk_until_quarantined`.
- A verified mod compaction has one receipt per session and compaction. Its cost and any removal commit together. See `tests/test_mod_compaction_booking.py::test_manual_compaction_receipt_and_cost_are_atomic_and_deduplicated`.
- A settled nudge credit fences a later observation of the same session and action timestamp. See `tests/test_state_machine_savings_ledger.py::test_late_nudge_does_not_book_an_already_credited_boundary`.
- A correction failure rolls back the balance refresh. See `tests/test_counted_closes.py::test_failed_correction_rolls_back_the_whole_refresh`.
- Full-result archive proof can exclude a saving while preserving its source row. See `tests/test_archive_verify.py::test_full_verdict_leaves_counted_totals_and_keeps_the_ledger_row` and `tests/test_archive_void_evidence.py::test_only_unique_full_original_is_voided`.
- Session effect can reuse evidence from the last supported format after transcript deletion. Weekly estimates invalidate cached values on reset change or expiry. See `tests/test_session_effect.py::test_a_scan_of_the_last_format_stands_in_for_a_deleted_transcript` and `tests/test_weekly_full_savings.py::test_weekly_cache_expires_and_reset_change_invalidates`.

## Crash Behavior at Each Write Step

- Read direct commit and each replay batch roll back together before commit. A failure handled with a live process can publish a fallback ticket. Death before the direct commit or fallback rename can lose an event. After commit and before unlink, the receipt prevents replay. Death between unlink and receipt cleanup can leave an unused spool receipt.
- Lever enqueue writes a temp file, flushes it and the directory around publication. A dead producer's writing file is swept. Death before job commit leaves the pending job. Death after commit and before unlink leaves a replayable ticket guarded by its receipt. After unlink, the receipt still fences a re-enqueue. TTL launch marking and recent skill-use recording occur after commit.
- Standalone compression commit includes delivery tracking when supplied. Fail-open logging has no general spool. Mod commits its receipt and ledger rows before the observation. The canonical retry repairs a missing observation. Nudge resolution commits the status, action timestamp and any credit together.
- Archive fetch recording and archive verdict updates each commit independently. Archive void scans commit their evidence with scan markers. Counted scoring commits by session. A close refresh commits the balance and correction together, or rolls back to a savepoint under a caller-owned transaction.
- Session effect caches each completed scan in SQLite. Alias mutations follow the collector transaction. Weekly and headline JSON, subagent pool, compaction sizes and verbosity study publish by replacement. Before replacement the old file can remain. Abrupt death can leave a temporary file.

## Concurrency Behavior

- Read replay, lever processing, nudge resolution and mod crediting use SQLite writer serialization. Read checks ticket existence after acquiring the writer transaction. Mod receipts enforce unique compaction identity. Nudge resolution rechecks pending status and prior credit under the lock after scanning transcripts outside it.
- Lever request claims use first ownership by digest. Concurrent drainers check the receipt and pending file under the writer transaction. A lock does not spend the retry budget.
- Close refresh runs in one SQLite snapshot. Failure keeps the previous committed balance available. Locks and savepoints are released by rollback or connection exit.
- Report JSON is derived. Independent replacements can overwrite another writer's cache update. Subagent pool and headline history merge from a previously read snapshot. Verbosity study uses a shared temp pathname. The compaction-size cache uses a per-PID temp pathname.

## Lifecycle Events

- `/clear` can supply a nudge boundary. Ledger history and prior closes remain available.
- Compaction changes the transcript evidence used for reread scoring, and manual mod compaction can book a removal and a cost. Automatic compaction does not credit nudge follow-through.
- SessionEnd can enqueue materialization for the detached flush worker. Collection and spool drains also process pending jobs.
- Uninstall cleanup and explicit data purge are separate lifecycle paths. These owners contain no teardown hook for historical ledger rows.
- Plugin update can change pricing or evidence versions and trigger re-evaluation. The weekly cache checks plugin version, and verbosity and compaction-size caches check format versions.

## Recovery

A later Read replays valid Read tickets. A later worker retries pending lever jobs and removes tickets with committed receipts. Invalid Read tickets and failed lever diagnostics require inspection. A mod retry can repair an observation after the receipt committed. Pending nudges are reconsidered during collection. Counted and session-effect evidence recomputes when source proof or applicable version changes. Derived cache misses can be rebuilt by the owning collection or report path.

## Defects & Verification

- A nudge arriving in a later batch could credit an already credited boundary. The resolver now consults the committed credit under its writer transaction.
- If a lever failure diagnostic cannot be written, preserve the input ticket so quarantine can retry when storage is writable.
