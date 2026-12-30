# Trial state

This map follows the cohort and measurement state that survives hook processes.

## Overview & Storage

The cohort store includes `jobs`, `paused`, and `requests`. Lean receiver tracking uses
`lean_receiver_candidates`, `lean_receiver_generations`, `lean_receiver_scans`, and
`lean_receiver_state`. First-read tracking uses `first_read_confirmations`,
`first_read_confirmation_scopes`, and `first_read_pending.jsonl`. Periphery
exposures are stored in `periphery_exposures.jsonl`. Cohort tripwire writers use
`.cohort_tripwire.lock`.

`holdout.py` and `_measure/pilot_report.py` own explicit jobs in the install-local
trial SQLite DB. The offline report reads scored evidence. The dispatcher reads
the pause hint and DB before interventions. `_measure/lean_resume_receivers.py`
writes receiver evidence into the trends DB during collection and report builds.
`_measure/first_read_revive.py` writes pending outlines after a PreToolUse denial
and confirms them against indexed session transcripts during reconciliation.
`_measure/periphery_exposure.py` appends privacy-preserving rows to the diagnostics
directory. `_measure/first_read_outcomes.py` reads the rows with a transcript
manifest to compute offline comparisons. `_measure/trends.py` owns the tripwire
sidecar and uses the base name above to form `.cohort_tripwire.lock.lease`.

## States

A job runs, stops or becomes scored. A pause has its own active flag. Receiver proof depends on transcript coverage, and an outline estimate remains pending until delivery is confirmed. Diagnostic exposures can be compared, censored or unmatched.

## Transitions

| From | Event | Guard | Action | To |
|---|---|---|---|---|
| Unassigned | Start job | Valid match labels, unpaused scope and open pair window | Randomize first arm or fill complementary arm | Running |
| Running | Dispatcher | Enabled job and eligible scoped observation | Bind hashed session, record eligibility, MCP counts or crossover | Running |
| Running | End run | Running row exists | Accumulate elapsed time and clear running flag | Stopped |
| Stopped | Start same job | Same cohort, unscored and unpaused | Preserve arm and resume | Running |
| Stopped | Finish job | Valid evidence and exclusively owned requests | Seal score and debit requests together | Scored |
| Clear | Score treatment | Pause reason established | Publish hint, upsert active pause | Paused |
| Paused | Restore | Unique active pause matches trial ID | Clear active flag and retain evidence | Clear |
| Unsearched | Collect | Transcript in scope, valid delivery within 180 seconds, unchanged signature | Store candidates, scan and generation coverage | Searched |
| Searched | Resolve | One receiver, no competing or potentially competing delivery | Return receiver for attribution | Proven |
| Proven | Later resolution | Competing delivery or invalidated transcript proof | Withhold attribution | Searched |
| Unrecorded | Read denial or map observation | Outline enabled, adequate savings and archive available for denial | Emit outline, append exposure and pending estimate when identified | Pending or exposure logged |
| Pending | Reconcile | Unique transcript and confirmed delivery with positive savings | Insert measured event and confirmation, plus tool scope for subagent | Confirmed |
| Exposure logged | Replay | Confirmed and complete, exact cohort/project/task match | Match independent sessions without reuse | Compared |
| Demoted | Explicit promotion | Cohort present in demotion set | Remove demotion and stamp both cohort and outline permission | Promoted |

The recent receiver scan has a default budget of 8 files shared with the older
scan. Older report proof is refreshed after 86,400 seconds and brisk builds
have 10 seconds. Resolution can inspect up to 16 files and 256 MiB inline.
A scan miss or work deferred by budget is distinct from a proven delivery.
The outcome replay defaults to 10 follow-up assistant turns and accepts windows
of 1 to 100 via CLI. Explicit cancellation can end follow-up early.

## State Diagram

```mermaid
stateDiagram-v2
    [*] --> Running: "valid explicit job"
    Running --> Stopped: "end run"
    Stopped --> Running: "same unscored job resumes"
    Stopped --> Scored: "seal evidence and request debits"
    Scored --> [*]: "scoring is final"
    [*] --> Paused: "score with pause reason"
    Paused --> [*]: "restore scope while retaining evidence"
    [*] --> Unsearched: "receiver proof needed"
    Unsearched --> Searched: "collect signature and coverage"
    Searched --> Proven: "one provable receiver"
    Proven --> Searched: "proof no longer unique or valid"
    Searched --> [*]: "scan pass ends with or without attribution"
    [*] --> Pending: "append target outline estimate"
    Pending --> Confirmed: "transcript proves matching denial"
    Confirmed --> [*]: "receipt deduplicates later passes"
    [*] --> Exposure: "append diagnostic observation"
    Exposure --> Compared: "complete matched transcript replay"
    Exposure --> [*]: "replay excludes censored or unmatched observation"
    Compared --> [*]: "replay returns aggregate"
    [*] --> Demoted: "preserved sidecar verdict"
    Demoted --> Promoted: "explicit promotion"
    Promoted --> [*]: "sidecar verdict persists"
```

## Invariants

- Existing session assignment wins over share changes, covered by
  `test_first_assignment_is_stored_and_wins_over_a_changed_share` in `test_holdout.py`.
- Receiver credit requires unique delivered evidence, covered by
  `test_historical_receiver_requires_unique_delivered_hook` and
  `test_a_second_receiver_makes_the_event_ambiguous` in `test_lean_resume_receivers.py`.
- Only confirmed, complete, matched outcomes count, covered by
  `test_matched_comparison_excludes_unknowns_and_never_reuses_controls` and
  `test_legacy_skeleton_requires_denial_reason_and_hook_marker` in `test_first_read_outcomes.py`.
- Scoring uses the request key as a unique debit. Confirmation uses the exposure ID
  as a unique receipt. The transcript evidence and delivery scope determine attribution.

## Crash Behavior at Each Write Step

Job creation, end and scoring are separate commits. A crash before scoring commit
rolls back request debits, score and pause together. A pause hint created before that
commit can survive and cause an extra lookup. A hard kill after starting but before
ending leaves the job running until its owner names it again (see Recovery). A dispatcher DB failure tries to leave a partial marker
and skips intervention. Receiver scans committed by report builds survive interruption
per file, covered by `test_killed_receiver_scan_keeps_completed_sessions`. A denial
before the diagnostic append can leave an archived outline without measurement.
A partial JSONL line can be skipped during replay. Event, receipt and subagent scope
share a savepoint. Tripwire replacement publishes a whole sidecar after staging.

## Concurrency Behavior

Job start and scoring use immediate transactions. Dispatcher opens an existing
DB with a 3 ms timeout. Append writers use append mode, and replay deduplicates
exposures. SQLite keys deduplicate candidate, scan and confirmation records.
Tripwire evaluation acquires a lease with a 75 ms acquisition timeout and rereads
under that lease. Explicit promotion uses the same lease and asks the operator to retry if busy.

## Lifecycle Events

- **/clear and compaction:** There is no explicit cleanup of these stores. Receiver
  coverage follows changed transcripts, and the dispatcher binds observed sessions.
- **SessionEnd:** Ending a trial run is the pilot wrapper's responsibility. A host
  SessionEnd does not score it or discard diagnostic rows.
- **Uninstall and plugin update:** There is no store-local reset for these events.
  Receiver replay understands both shipped attachment wordings and scans older
  evidence separately. Old promotions lack the new outline marker.

## Recovery

Rerun collection to finish deferred scans and replay diagnostics once transcripts
are present. Busy dispatch records are excluded from trustworthy scoring when
the partial marker lands. Explicit restore clears a persisted trial pause.
A running job keeps its runner's pid in its own row (`jobs.owner`), set and cleared in the same commit as `running`. Once that process is gone, `--finish` scores the job
and `--run` starts it again, and both mark it partial. A live runner still blocks both. A run started by 5.13.90 or earlier has no pid in its row and counts as ended, so let it finish before updating.
A corrupt tripwire is eligible for recomputation and cannot enable an outline
without the matching promotion markers. The exposure log keeps two files of 5 MB
(`structure_funnel.make_room`); pending outlines are never trimmed, because each still awaits its proof.

## Defects & Verification

Promotion previously wrote while evaluation held the lease, risking a lost verdict.
`test_promotion_cannot_write_while_tripwire_lease_is_busy` verifies that the
public promotion entry point leaves the verdict alone while the lease is busy.
A hard kill used to leave a job running with no way out: it could be neither scored nor rerun.
See `tests/test_state_machine_trials.py::test_a_killed_trial_can_be_scored_or_run_again_but_never_counts_as_clean`.
