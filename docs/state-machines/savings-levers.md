# Savings levers

This map follows the policies that change Claude Code prompts and the evidence used to credit their savings. It also covers setup changes that are measured from transcripts and routing intervals that limit credit.

## Overview & Storage

| Store | Writer and trigger | Reader and purpose |
|---|---|---|
| `tool-loading.json`, `tool_loading_sessions`, `tool-loading-receipts` | `_measure/tool_loading.py` materializes session facts and refreshes the policy after an applied queue drain. The desktop tool hooks publish per-session receipts. | `src/tool-loading.ts` parses the policy for tool placement and deferred-name grouping. Python matches receipts to transcript request shapes, usage and loads. |
| `listing-trim.json`, `listing_trim_sessions`, `listing-trim-receipts` | `_measure/listing_trim.py` materializes facts and refreshes after a drain. Desktop hooks save shortened server instructions and which ones were handed back. | `src/listing-trim.ts` parses the policy and restores instructions on use. Python counts only observed shortening and charges observed restoration. |
| `skill-bodies.json`, `skill_bodies_opened`, `skill-bodies-receipts` | `_measure/skill_bodies.py` records skills reopened after shortening and refreshes after a drain. Desktop hooks record shortened bodies. | `src/skill-bodies.ts` uses the policy when skills return after compaction. Python matches sent text and charges reopen costs. |
| `policy.json`, `.policy.lock`, `settings.<time>.<random>.json` backups, `opt_in.json`, `opt_out.json`, `baseline_listing.json` | `skill_listing_policy.py` (locking in `skill_listing_lock.py`) and `skill_listing_apply.py` own policy and consent under the snapshot directory's `skill-listing-policy` directory. Explicit commands and the daily post-drain path apply or revert settings. SessionStart records active policy metadata. Transcript materialization captures a full pre-policy listing when available via `_measure/skill_listing_savings.py`. | The active-policy reader, apply/revert, cleanup and the savings materializer read ownership, intent, session evidence and the full-listing baseline. The host sees overrides through `settings.json`. |
| `autocompact_receipts` | `_measure/autocompact_advice.py` refreshes on explicit reports or standalone dashboard builds, using applications and observed automatic boundaries. | Refresh looks up boundary ownership and existing `savings_events` IDs. Reports use the signed booked amount. |
| `setup_budget_observations` | `_measure/setup_budget_monitor.py` records local SessionStart samples into an existing trends DB. | Its diagnostic and savings readers compare values in the same project and measure actual calls against a prior transcript. |
| `setup_connector_actions` | `_measure/setup_connector_ledger.py` registers explicit, owner-confirmed disconnects with evidence of targets before the change. | Its savings reader matches project sessions from `session_log` and measures target-specific attachment changes. |
| `routing_intervals.jsonl`, `once-audit-offer.json`, `routing_injected_at`, `routing_removed_at` | `_measure/routing_default.py` handles SessionStart plus manual injection and removal commands. | SessionStart reads markers for injection and advice. Savings readers consume open and closed routing intervals. |
| `structural_listing_checks.json` | `_measure/structural_listing.py` caches observed reductions by global trim timestamp on the reporting path. | The same code scales structural listing credit against transcript medians. |

The three desktop policies live beside the quality cache. Receipt directories hold session-named `<session>.json` files. The desktop selects the newest regular policy file by mtime across data directories, then parses it. Invalid or empty policy at that path yields stock behavior for its lever. Tool grouping can run with no deferred tools. Tool and server policies are on by default. Body shortening requires `TOKEN_OPTIMIZER_SKILL_BODIES=1` (also true, on or yes).

## States

- **Desktop policy**. ABSENT, FRESH, LOSING, or effectively EXPIRED at the reader. Version 1 files are refreshed on payload changes or at 7 days, including when the clock moves behind the file's build timestamp. The desktop rejects files older than 45 days or more than 1 day into the future. The body writer also returns OFF without touching disk when disabled. A failed drain refresh returns ERROR and leaves policy recovery to a later successful drain.
- **Tool and server eligibility**. Enter after zero uses in at least 10 sessions that carried or offered the name, or use in at most 5% of at least 20 such sessions. Stay while at least 10 remain and use is at most 10%. Observations use session start within the last 30 days through 1 day ahead. Both tables replace one row per main session on resume, check a weekly full-pass marker for bounded backfill, and delete rows last observed more than 90 days ago. Subagent tool savings can be booked separately and contribute no policy observations.
- **Body eligibility**. A skill with a recorded reopen is kept whole for 30 days from its latest reopen. The policy retains up to 500 names. The feature-wide pause uses the same savings rule as tools and server instructions.
- **Skill listing policy**. Persisted states are absent, idle, applying, applied, reverting, reverted, opted_out and quarantined. Applying and reverting hold recovery intent while settings and ownership change. Only a valid applied snapshot delivers owned overrides. Consent defaults off. Environment opt-out, an active opt-out marker, a nonregular opt-out path or the disable flag in config takes precedence over opt-in.
- **Evidence and reports**. Automatic compactions advance from unproved to booked, with repricing of an existing booking. Budget observations form comparison chains. Connector registrations are append-only with no reconnect transition. Routing intervals open on installation and close on removal. The audit offer is a one-time claim. Structural listing measurements stay pending until both cohorts have at least 3 usable sizes. They become reusable from disk at 20 or more after samples.

## Transitions

| From | Event | Guard | Action | To |
|---|---|---|---|---|
| Absent, expired, fresh | Applied queue drain | Claude host and lever enabled | Refresh evidence and publish eligible names or body keep-whole list | Fresh |
| Absent, expired, fresh | Applied queue drain | At least 5 booked rows for this event at or after the 30-day cutoff, signed USD sum below zero | Return LOSING. Publish empty tools while keeping grouping, empty servers while keeping known names, or body `off: true` | Losing |
| Losing | Applied queue drain | Under 5 rows in the window or sum at least zero | Recompute from current observations and publish active policy | Fresh |
| Fresh, losing | Time passes | File exceeds reader age limit | Ignore file for this process | Expired |
| Fresh, losing | Refresh while disabled | Tool/server file already exists | Publish empty policy, with grouping false or known list empty | Fresh stock policy |
| Idle, absent, reverted, opted out, quarantined | Apply | Claude, consent, eligible owned keys and applicable settings checks | Save backup where needed, publish applying intent, mutate settings, publish owned keys | Applied via applying |
| Applying | Write refused or retry | Reconcile ownership against current settings | Publish effective ownership | Applied or idle |
| Applied | Revert, opt-out or tripwire | Ownership can be reconciled | Publish reverting intent before settings mutation and finish with no owned keys | Reverted, opted out or quarantined via reverting |
| Reverting | Subsequent apply | Prior revert still pending | Finish the previously requested revert | Prior target |
| No baseline | Initial full listing observed | Positive sizes; usable entries required on read | Publish baseline and use as comparison evidence | Baseline present |
| No booking | Report refresh | Automatic boundary tied to an applied setting, no overlapping manual receipt, eligible continuation | Insert savings and boundary-ID link together | Booked |
| Booked | Report refresh | Same session and boundary | Update changed estimate in place | Booked |
| No sample or previous sample | Local budget observation | Valid identity, existing DB | Insert by identity; unknown or conflicting values break comparison | Observed or chain broken |
| Observed | Lower numeric sample | Same project, intact comparison chain | Measure observed calls for lower-budget segment | Candidate until the value changes |
| Unregistered | Confirmed disconnect | Baseline contains all targets; no prior overlapping targets | Commit verified action | Registered |
| Routing off | Successful injection | First install or explicit re-enable | Append open interval and stamp marker | Routing on |
| Routing on | Remove routing | Removal marker verified | Append closing date | Routing off |
| Offer unseen | SessionStart | Supported host, no trims, exclusive marker create succeeds | Reserve offer before returning notice | Offer claimed |
| Offer unseen | SessionStart | Trims exist | Stamp marker without returning notice | Offer claimed |
| Listing check pending | Report | Before cohort in 7 days preceding trim, after cohort at or after trim, 3 observations each | Credit observed shrink scaled against estimate, capped at full credit | Measured |
| Measured | Report | At least 20 after observations | Store result by trim timestamp for reuse | Frozen |

## State Diagram

```mermaid
stateDiagram-v2
    [*] --> ABSENT
    ABSENT --> FRESH: "enabled refresh"
    ABSENT --> LOSING: "refresh with recent net loss"
    FRESH --> LOSING: "refresh with recent net loss"
    LOSING --> FRESH: "refresh when the loss guard clears"
    FRESH --> EXPIRED: "reader age limit"
    LOSING --> EXPIRED: "reader age limit"
    EXPIRED --> FRESH: "enabled refresh"
    EXPIRED --> LOSING: "refresh with recent net loss"
```

```mermaid
stateDiagram-v2
    [*] --> Absent
    Absent --> Idle: "publish without owned keys"
    Absent --> Applying: "apply changes"
    Absent --> OptedOut: "disabled policy"
    Absent --> Quarantined: "quarantine"
    Idle --> Applying: "apply changes"
    Applying --> Applied: "publish ownership after settings"
    Applying --> Idle: "no effective ownership"
    Applied --> Applying: "update owned settings"
    Applied --> Reverting: "publish removal intent"
    Reverting --> Reverted: "finish removal"
    Reverting --> OptedOut: "finish opt-out"
    Reverting --> Quarantined: "finish quarantine"
    Reverted --> Applying: "explicit apply"
    OptedOut --> Applying: "opt in and apply"
    Quarantined --> Applying: "explicit apply"
```

```mermaid
stateDiagram-v2
    [*] --> Unproved
    Unproved --> Booked: "automatic boundary and application evidence"
    Booked --> Booked: "update changed estimate"
    Booked --> [*]: "one durable receipt for this boundary"
    [*] --> Unregistered
    Unregistered --> Registered: "confirmed and proved disconnect"
    Registered --> [*]: "registration has no reconnect operation"
    [*] --> RoutingOff
    RoutingOff --> RoutingOn: "successful injection"
    RoutingOn --> RoutingOff: "record removal"
    [*] --> OfferUnseen
    OfferUnseen --> OfferClaimed: "create marker"
    OfferClaimed --> [*]: "this installation claimed the offer"
    [*] --> Pending
    Pending --> Measured: "enough transcript evidence"
    Measured --> Frozen: "20 after observations"
    Frozen --> Pending: "cache missing or unreadable"
```

```mermaid
stateDiagram-v2
    [*] --> Unlocked
    Unlocked --> Locked: "create the lock file, exclusively"
    Locked --> Unlocked: "remove it, or reclaim it from a dead or silent owner"
    [*] --> NoSample
    NoSample --> Observed: "record a numeric budget"
    NoSample --> ChainBroken: "record an unknown budget"
    Observed --> ChainBroken: "unknown or conflicting sample"
    Observed --> Candidate: "lower numeric budget in the same project"
    Candidate --> Observed: "numeric budget changes again"
    Candidate --> ChainBroken: "unknown or conflicting sample"
    ChainBroken --> Observed: "start a new numeric comparison"
```

## Invariants

- Tool schemas still on the wire earn no deferral credit. The hysteresis thresholds preserve eligible tools until use or sample size crosses the exit threshold. See `tests/test_tool_loading.py::test_receipt_but_schema_still_on_the_wire_is_no_saving` and `tests/test_tool_loading.py::test_rule_at_its_thresholds`.
- Listing trim requires the shorter text in host records. A restoration can turn a booking negative. Body shortening requires matching names and sent length, and charges reopened content plus the extra request. See `tests/test_listing_trim.py::test_a_receipt_the_record_does_not_bear_out_saves_nothing`, `tests/test_listing_trim.py::test_a_text_handed_over_is_charged_and_can_lose` and `tests/test_skill_bodies.py::test_opening_it_again_is_charged_with_its_own_request`.
- Each loss check filters by event and uses signed dollar totals. Four losing bookings or five net profitable bookings continue. The 30-day boundary is inclusive. See the three pause-and-retry tests in `tests/test_state_machine_savings_levers.py`.
- Listing-policy edits are limited to owned settings. A user edit or addition stays theirs. Generations track policy changes. Observed listing reductions must occur in the applicable project and usage stretch. See `tests/test_skill_listing_delivery.py::test_to_never_edits_or_removes_user_modified_or_user_added_entry`, `tests/test_skill_listing_delivery.py::test_state_machine_non_vacuous_all_named_states_and_monotonic_generation` and `tests/test_skill_listing_integration_review.py::test_smaller_listing_in_another_project_is_not_credited`.
- Compaction bookings deduplicate and defer to manual receipts. See `tests/test_autocompact_advice.py::test_auto_booking_is_deduplicated_and_manual_receipts_take_precedence`.
- An estimated compaction saving is the difference between two full bills. It may be neither too high nor too low: charges come from measurements, a scaled or borrowed one is named, both sessions pay for the same moments, a request only one of them makes is never credited to it as a saving, and gains compound over later requests and later compactions. A worst case is a defect here, not caution. See `tests/test_savings_both_ways.py::test_the_amount_is_the_difference_between_the_two_bills` and `tests/test_savings_both_ways.py::test_every_charge_is_the_measured_value`.
- Conflicting budget samples break the chain. Overlapping credited listing or MCP trims suppress the corresponding setup evidence. See `tests/test_setup_budget_monitor.py::test_simultaneous_conflicting_budgets_break_the_comparison_chain`, `tests/test_setup_budget_booking.py::test_budget_credit_is_suppressed_when_existing_listing_trims_may_overlap` and `tests/test_setup_connector_booking.py::test_mcp_trim_overlap_prevents_double_credit`.
- An approaching host listing cap can absorb a per-file trim. Only median observed shrink can earn structural credit. See `tests/test_structural_ledger.py::test_listing_check_credits_only_the_observed_shrink`.
- Only the exclusive marker creator returns the one-time audit offer. Explicit routing re-enable starts a new window. See `tests/test_state_machine_savings_levers.py::test_audit_offer_requires_winning_the_marker_claim` and `tests/test_routing_default.py::test_uninstall_then_manual_inject_reenables`.

## Crash Behavior at Each Write Step

1. **Desktop policy**. A unique exclusive temp file is written and synced before rename, followed by best-effort directory sync. Before rename the old complete policy remains. A process kill can leave a temp file. Receipt sweep follows publication and removes receipt JSON files more than 60 days old.
2. **Session accounting**. Fact and booking writes run under savepoints and the drain transaction. A failed read rolls the lever's work back. DB failures can retry through the queue. A crash after accounting commits but before refresh can leave the old policy until the next applied drain. Unreadable or missing receipt evidence earns no credit.
3. **Skill listing**. Backup precedes intent. Intent precedes settings mutation. A crash between intent and final policy publish leaves an intermediate state for reconciliation against the observable settings. A failed revert write leaves reverting intent. Policy, consent and baseline publication use synced temp files and replace. Opt-in first unlinks the opt-out marker and then writes the opt-in marker, so an interrupted opt-in is evaluated against whatever prior opt-in, environment and config are present.
4. **Automatic compaction, budget and connector evidence**. Automatic compaction commits the receipt link and the booking together. Budget observations and connector actions verify the row after commit. An interrupted uncommitted transaction rolls back. A retry after commit uses the existing identity or target overlap.
5. **Routing**. A claim is created before notice delivery, so a crash can consume the notice. History append and marker updates are separate writes. On injection the history precedes marker changes. On removal the marker precedes interval close. Older installations without history derive one interval from markers. The reader skips torn lines, and each append starts with a newline so a torn tail cannot absorb a later event.
6. **Structural listing cache**. Direct JSON overwrite can leave a partial file on interruption. A subsequent reader discards unreadable JSON or invalid cached observations and recomputes from transcripts.

## Concurrency Behavior

- Queue sessions use stable booking keys. Policies publish complete snapshots, and desktop consumers select a single newest file. Facts are replaced by session key and reopens merge by maximum timestamp. A reader can still see the previous complete snapshot while publication is pending.
- The listing policy writer lock guards ownership mutations, with the settings lock protecting host settings changes. Consent files publish individually. A writer creates the lock file exclusively, names its process in it and removes it when done, with a 2-second default acquisition timeout and a 0.15-second SessionStart notice timeout. A waiter reclaims a lock whose process is gone or that is over 120 seconds old, readable or not. The file never outlives its writer on purpose: older plugin versions, still running in open sessions, read any lock file as a live writer.
- SQLite serializes booking writes. Connector overlap checks run inside BEGIN IMMEDIATE. Budget grouping resolves same-time disagreement by breaking the chain. Automatic compaction scans transcripts before taking its write transaction and rechecks each session/boundary link in the transaction.
- Routing instruction writes use the injection lease. The offer uses exclusive create. Interval append and marker writes do not create a cross-file transaction. Structural listing snapshots are recomputable and concurrent cache writes can replace each other's cached results.

## Lifecycle Events

- **`/clear`** starts fresh session-local observations and receipts. Person-wide policies, ledgers and listing baselines persist.
- **Compaction** resets the counted stretch for tool grouping, listing trimming and body shortening. Reintroduced text must be observed again. Automatic boundaries can later qualify for auto-compact accounting.
- **SessionEnd** queues eligible transcript materialization. The applied drain books evidence and then refreshes policies. The same drain may invoke daily skill-listing apply.
- **Uninstall** restores owned skill-listing settings before removing its policy directory and preserves the backup outside it. Routing removal closes the current credit interval. Desktop hooks stop consuming these policies when removed.
- **Plugin update**. Readers validate their own version and payload. The listing policy reader treats a legacy schema as idle. Daily apply can restore overrides left by older versions because the feature defaults off. Rolling loss decisions come from existing booked rows and require no database migration.

## Recovery

Refresh desktop policies on the next successful applied drain. Loss state has no separate timer or marker. When the rolling test clears, eligibility uses the observations still in scope. Refresh failures surface as ERROR to the drain caller without aborting other levers.

A valid listing-policy revert or explicit apply reconciles interrupted intent and honors current settings ownership. A missing baseline delays the first automatic apply until a full listing is captured. Structural reports rebuild missing listing checks from transcript evidence. Missing setup evidence contributes no measured amount, and a future eligible report can reassess it.

## Defects & Verification

- The earlier-compaction line was cut to a loss three ways: worst-case charges in place of measured ones, one session charged for a request the other also made, and what earlier compactions had saved left out of the request at the next one. Every guard only looked for amounts that were too high, so nothing failed. The eval now adds up both bills on its own and fails in both directions, and existing bookings are re-priced at the next report while the transcript is on disk and the advised window is still set. An older version sharing the data folder writes its own amounts back until the newer one builds again.
- Tool loading and server listing trim kept spending after recent net losses. Their refresh entry points now use the same rule as body shortening. Both originally returned FRESH when the regression expected LOSING.
- Racing SessionStart processes could both return the audit notice. The losing exclusive-create claimant now returns no notice.
- A structurally invalid listing-check JSON cache could throw during reporting. Invalid roots and unusable observations now fall back to measurement.
- An empty policy lock from an interrupted writer previously caused every later acquisition to time out, for good. Now a lock without a readable owner is reclaimed after 120 seconds, and `.policy.writer.lock`, a system lock that ends with its process, picks one writer of this version first. `.policy.lock` stays because older versions in open sessions look for it. On a disk without system locks it is the only guard.
- An interrupted routing interval append could make every interval unreadable. Valid lines survive a torn line, and subsequent appends start on a new line.

## Savings by feature

The Savings card reads the period headline's booked measured categories and estimates, plus re-reads and realized routing. It uses lever summaries for details such as event counts. Comparison-only figures stay out of the card. Positive lines appear largest first. The card shows any positive balance as other savings and explains deductions in words. Signed entries still flow into the headline before its zero floor.
