# Cache TTL Cohorts and Subagent Cache

This map covers persisted cohort decisions, launch attribution, cache measurements, and the subagent cache setting and evidence.

## Overview & Storage

| Store | Function |
|---|---|
| `state.json`, `.cohort.lease` | Cohort experiment state and writer lease |
| `launches.json`, `.launches.lease` | Launch attribution and writer lease |
| `cache_health.json`, `cache_break_baseline.json` | Cache health and cache-break baseline |
| `subagent_cache_state.json`, `subagent_cache_verdict.json`, `subagent_cache_scan.lock` | Setting ownership, scan evidence and scan claim |

`cache_ttl_cohorts.py` and `cache_ttl_launch.py` keep the first two pairs under `<SNAPSHOT_DIR>/cache-ttl-cohorts/`. The launcher reads the cohort recommendation before starting a child. The launcher and SessionStart bind receipts, and savings rollup records completed segments and credits verified launches. `cache_ttl_policy.py` resolves host controls and computes cache economics.

The other files live at the snapshot root. `_measure/ttl_period.py` reads and refreshes cache health for the period report. `_measure/lever_savings.py` writes a pre-fix baseline for apply and reads it for attribution. The `_SUBAGENT_CACHE` facade in `measure.py` binds `_measure/cache_policy.py`, which reads the marker and verdict for status, advice and tripwire decisions. SessionStart can claim and spawn a scan, the worker publishes the verdict, and explicit commands can change the host setting and marker.

## States

- Cohort selection is `COLD_START`, `PROBING_1H`, `ACTIVE_5M` or sticky `SHUTOFF`. `OVERRIDDEN` is a launch decision only. The four cohorts are bounded automated jobs, interactive, resumed, and tool-heavy bursts.
- An observation is pending until segment end plus 3,600 seconds. Mature history retains 200 entries per cohort and the recent segment ID ring retains 512 IDs. Both cohort and launch JSON readers cap input at 2,000,000 bytes.
- A receipt is `LAUNCHED`, `BOUND`, `CREDITED` or `CANCELED`. Bound and credited receipts can prove attribution.
- Health refreshes by period and runtime. An engine-2 record is reusable for 900 seconds unless a fresh report was requested. Baseline attribution requires a readable baseline with positive rebuilt tokens per session and an ID and application time.
- The subagent marker tracks who set the host key and sticky off decisions (`user-declined`, `auto-reverted`, `opted-out`, `removed`). The verdict is missing, fresh or stale per scan window. A fresh incomplete verdict still supplies no economic evidence.

## Transitions

| From | Event | Guard | Action | To |
|---|---|---|---|---|
| Missing cohort store | Read or record | File absent | Start at generation zero | Cold start |
| Cold or probing | Mature observation | At least 5 samples, positive lower surplus bound, gross passes 1.5× loss and pause-risk bounds | Advance generation with new evidence | Active |
| Cold or active | Mature observation | Enough samples, economics insufficient | Keep or return to 1h | Probing |
| Cold, probing or active | Mature 5m result | Cumulative realized 5m net below zero | Stamp sticky shutoff | Shutoff |
| Shutoff | Explicit reset | Valid cohort under lease | Reset cohort entry and advance generation | Cold start |
| No receipt | Launch prepared | Eligible bounded Claude surface, 5m applied and receipt persisted | Record receipt before exposing launch env | Launched or bound with known session |
| Launched | Bind or failed child start | Matching unused session or cancelable receipt | Update receipt and session index on bind | Bound or canceled |
| Bound | Credit | Verified matching receipt and savings readback in caller | Stamp credit | Credited |
| Missing or stale health | Report | Recomputed result ready | Replace the sidecar, retaining other entries read by this writer | Fresh |
| Missing baseline or existing baseline | Apply | Positive pre-fix evidence | Publish new baseline | Available |
| Missing or stale verdict | Scan requested | Exclusive claim | Run last-30-days or post-enable scan, 120s and 20,000-file defaults | Fresh complete or incomplete |
| Unowned setting | Advice, explicit enable or force | Host, settings and ownership guards | Default path advises. Explicit or forced enable can set 1h and record ownership | Unowned or owned |
| Owned setting | Tripwire or explicit disable | Matching host key and ownership, or explicit user action | Remove owned key and publish off marker | Sticky off |

## State Diagram

```mermaid
stateDiagram-v2
    [*] --> COLD_START
    COLD_START --> PROBING_1H: "mature sample remains uncertain"
    COLD_START --> ACTIVE_5M: "mature sample clears bounds"
    PROBING_1H --> ACTIVE_5M: "new evidence clears bounds"
    ACTIVE_5M --> PROBING_1H: "new evidence falls below bounds"
    COLD_START --> SHUTOFF: "negative realized 5m net"
    PROBING_1H --> SHUTOFF: "negative realized 5m net"
    ACTIVE_5M --> SHUTOFF: "negative realized 5m net"
    SHUTOFF --> COLD_START: "explicit reset"
```

```mermaid
stateDiagram-v2
    [*] --> LAUNCHED
    [*] --> BOUND: "session known at launch"
    LAUNCHED --> BOUND: "bind verified session"
    LAUNCHED --> CANCELED: "cancel"
    BOUND --> CREDITED: "record verified savings"
    CREDITED --> [*]
    CANCELED --> [*]
```

```mermaid
stateDiagram-v2
    [*] --> Unclaimed
    Unclaimed --> Scanning: "exclusive create"
    Scanning --> Unclaimed: "publish and release, spawn failure, or stale claim reclaimed"
```

## Invariants

- Shutoff requires explicit reset, and recent duplicate observations leave the generation unchanged. `tests/test_cache_ttl_causal_cohorts.py::test_cohort_state_machine_transitions_shutoff_idempotency_and_fail_closed`.
- Matching bound receipts gate attribution. `tests/test_cache_ttl_launch_delivery.py::test_credit_only_for_verified_applied_sessions_and_removes_unapplied_credit`.
- SessionStart advice leaves the setting alone by default. `tests/test_subagent_cache_ttl.py::test_session_start_with_fresh_positive_verdict_only_advises`. Tripwire waits 14 days and requires adequate post-enable evidence. `tests/test_subagent_cache_ttl.py::test_tripwire_needs_14_days` and `tests/test_subagent_cache_ttl.py::test_tripwire_minimum_sample_guard`.
- A partial scan supplies no payoff. `tests/test_subagent_cache_ttl.py::test_scan_run_partial_on_time_budget_is_no_verdict`.

## Crash Behavior at Each Write Step

- Cohort and launch writers acquire the lease, reread, write a unique temp file, fsync, then replace and sync the directory. A process death before replacement leaves the prior generation. An interruption after replacement can leave the receipt or segment committed even if the caller never saw success.
- Launch receipt, child spawn and savings booking are separate steps. Spawn failure can cancel a launched receipt. A crash before binding leaves a launched receipt. Terminal credit and cancel end the receipt's transitions, with bounded store pruning on further launches.
- Baseline replacement uses a synced temp file and directory sync. Health replacement uses a unique temp file without fsync, so a power loss can require another refresh. A refresh pending result leaves the previous cache untouched.
- Settings and subagent marker publication are separate. A crash between them can leave a host key without an ownership marker. A caught scan error writes an incomplete verdict. A killed worker may leave the prior verdict and its claim. Verdict publication uses a unique temporary file with best-effort sync before replacement.

## Concurrency Behavior

Cohort and launch transactions take their own leases. Duplicate binds to the same receipt are idempotent, and competing receipts cannot bind the same session through the locked path. Health and baseline replacements are individually atomic. Concurrent health recomputations can lose another writer's cache entry, which can be recomputed. The scan claim uses exclusive create and token-checked release. The worker receives the parent's token and a claim is reclaimable after 300 seconds. See `tests/test_subagent_cache_ttl.py::test_scan_lock_prevents_two_scans_at_once` and `tests/test_subagent_cache_ttl.py::test_failed_spawn_releases_the_lock`.

## Lifecycle Events

- `/clear` starts a new session identity. Existing launch bindings remain tied to their original identity.
- Compaction affects runtime break classification and segment evidence. Policy distinguishes compaction, expiry and model switches. `tests/test_cache_ttl_policy.py::test_runtime_cache_breaks_distinguish_compaction_expiry_and_model_switch`.
- SessionEnd rollup can submit completed evidence and credit an applied receipt. Settlement can also run later when evidence matures.
- Uninstall cleanup can undo an optimizer-owned subagent setting. `tests/test_subagent_cache_ttl.py::test_cleanup_undo_removes_to_set_key`. There is no update transition in the owners. Health reads legacy single-entry records, and receipt and cohort validation still applies after update.

## Recovery

Absent cohort state defaults to 1h, and corrupt or oversized state blocks cohort changes until restored. Missing, corrupt or mismatched receipts cannot prove attribution. Missing or stale scan evidence can trigger a detached refresh. A verdict older than 86,400 seconds, or dated more than 3,600 seconds in the future, is stale. The health cache recomputes on a miss, and missing baseline evidence cannot substantiate baseline-based credit.

The baseline reader and writer are covered by `tests/test_lever_savings.py::test_cache_break_baseline_atomic_and_fail_closed`.

## Defects & Verification

`tests/test_state_machine_cache_cohorts.py::test_malformed_cohort_state_defaults_to_one_hour` covers malformed state fallback. `tests/test_state_machine_cache_cohorts.py::test_oversize_cohort_state_closes_read_descriptor` covers descriptor cleanup on size rejection.

`tests/test_state_machine_cache_cohorts.py::test_malformed_launch_receipt_cannot_prove_attribution` and `tests/test_state_machine_cache_cohorts.py::test_oversize_launch_store_closes_read_descriptor` cover the corresponding launch store failures.
