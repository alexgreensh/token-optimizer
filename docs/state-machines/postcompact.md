# Post-compaction advice and savings

This map follows advice delivery and the receipts used to measure its effect.

## Overview & Storage

- Owners: `postcompact_note.py`, `postcompact_reread.py`, `postcompact_reread_savings.py`, `postcompact_reread_steer.py`, `postcompact_restore.py`, `postcompact_savings.py`.
- Receipts: `postcompact_reread_receipts`, `postcompact_restore_receipts`.
- Advice: `postcompact-reread`, `postcompact-note`, `postcompact-restore`.

All three directories live under the snapshot directory. The reread and restore ledgers use one `<session-hash>.json` per session and persistent `.locks/<session-hash>.lock` files for per-session OS locks. The note uses a safe session ID with `.pending`, `.claimed`, or `.claimed.again` suffixes. Receipt tables and `savings_events` live in the trends database.

- **Reread:** The read cache snapshots pre-compaction read entries before clearing them. Compact SessionStart can merge host-restored paths and checkpoint ranges. PreToolUse(Read) consults the ledger and records its decision. `postcompact_reread_steer.py` builds bounded advice without owning storage. The savings resolver reads the ledger and transcript, writes receipts and updates file states.
- **Restore:** Compact SessionStart writes lean or passthrough measurements, using host transcript material to deduplicate the restore. The savings resolver reads markers and request usage. The dashboard reads saved events.
- **Note:** Claude compact SessionStart can set aside missing essentials when lean restore is on, reread steering is off and the transcript qualifies. PostToolUse can deliver on the first main-session tool result. UserPromptSubmit can deliver and recover abandoned claims. Notes carry a checkpoint pointer when available and have no separate receipt table.

## States

- The reread ledger is absent, active, or fails closed on an invalid read. Active file entries begin eligible and can be steered, ranged, insisted, widened, changed or too small to steer. Resolution ends the individual file observation at estimated or zero. A new snapshot can replace the ledger.
- A restore marker is absent, restored lean, restored passthrough, or resolved as measured, estimated or zero delta. A corrupt read is failed closed. Passthrough ends accounting for that boundary. A new boundary can publish another marker.
- A note is absent, pending, claimed, or claimed again. A claim can be retried or removed. A retained note ends when delivered, redundant, unreadable as JSON, superseded or swept.

## Transitions

| From | Event | Guard | Action | To |
|---|---|---|---|---|
| Absent or active ledger | Compaction snapshot or checkpoint merge | Eligible file evidence or changed hints | Write next generation | Active |
| Eligible | Ranged Read | File metadata matches | Record slice size and tool ID | Ranged followed |
| Eligible | Full Read | Steering enabled, blocking-capable mode, payload below 45% of file estimate | Persist steer before returning it | Steered once |
| Eligible | Full Read | Steering attempted but payload unsuitable | Allow and mark small | Passthrough small |
| Eligible, steered, ranged, insisted or widened | Read | Metadata changed | Allow and mark changed | Passthrough changed |
| Steered once or ranged followed | Ranged Read | Matching metadata and fresh tool ID | Accumulate slice estimate | Ranged followed |
| Steered once or ranged followed | Full Read | Matching metadata and fresh tool ID | Allow full read | Insisted full or widened full, respectively |
| Steered or ranged | Savings refresh | Evidence and age permit pricing | Book estimate, settle matching boundary and file | Resolved estimated or zero |
| Insisted, widened, changed or small | Savings refresh | Any priced stop overhead can be booked | Settle matching boundary and file | Resolved zero |
| Absent or previous restore | Compact SessionStart | New boundary key and valid transition | Write token counts and hashes | Restored lean or passthrough |
| Restored lean | Savings refresh | Usage and pricing available, or estimate eligible | Record receipt and event, settle matching boundary | Resolved measured or estimated |
| Restored lean | Savings refresh | Zero delta, or transcript with no billable follow-up after 86,400 seconds | Settle marker | Resolved zero delta |
| Absent or old note | Compact SessionStart | Essentials remain | Replace pending note | Pending |
| Pending | Tool or prompt hook | Exclusive claim succeeds | Move and compare with latest host summary and retained messages | Claimed |
| Claimed or claimed again | Prompt | Claim older than 30 seconds | Move to alternate claim | Claimed again or claimed |
| Claimed or claimed again | Delivery or filtering | Output flushed, or nothing useful remains | Unlink claim | Absent |

## State Diagram

```mermaid
stateDiagram-v2
    [*] --> ELIGIBLE
    ELIGIBLE --> STEERED_ONCE: "unchanged full Read, committed steer"
    ELIGIBLE --> RANGED_FOLLOWED: "ranged Read"
    ELIGIBLE --> PASSTHROUGH_SMALL: "unsuitable steer"
    ELIGIBLE --> PASSTHROUGH_CHANGED: "metadata changed"
    STEERED_ONCE --> RANGED_FOLLOWED: "ranged Read"
    STEERED_ONCE --> INSISTED_FULL: "full Read retry"
    RANGED_FOLLOWED --> WIDENED_FULL: "full Read after slice"
    RANGED_FOLLOWED --> RANGED_FOLLOWED: "accumulate slice"
    STEERED_ONCE --> PASSTHROUGH_CHANGED: "metadata changed"
    RANGED_FOLLOWED --> PASSTHROUGH_CHANGED: "metadata changed"
    STEERED_ONCE --> RESOLVED_ESTIMATED: "priced outcome"
    RANGED_FOLLOWED --> RESOLVED_ESTIMATED: "priced outcome"
    STEERED_ONCE --> RESOLVED_ZERO: "no credit"
    RANGED_FOLLOWED --> RESOLVED_ZERO: "no credit"
    INSISTED_FULL --> PASSTHROUGH_CHANGED: "metadata changed"
    WIDENED_FULL --> PASSTHROUGH_CHANGED: "metadata changed"
    INSISTED_FULL --> RESOLVED_ZERO: "settle stop cost"
    WIDENED_FULL --> RESOLVED_ZERO: "settle stop cost"
    PASSTHROUGH_CHANGED --> RESOLVED_ZERO: "settle"
    PASSTHROUGH_SMALL --> RESOLVED_ZERO: "settle"
    ELIGIBLE --> [*]: "ledger replaced"
    RESOLVED_ESTIMATED --> [*]: "file accounting complete"
    RESOLVED_ZERO --> [*]: "file accounting complete"
```

```mermaid
stateDiagram-v2
    [*] --> RESTORED_LEAN: "enabled restore"
    [*] --> RESTORED_PASSTHROUGH: "disabled restore"
    RESTORED_LEAN --> RESOLVED_MEASURED: "price transcript usage"
    RESTORED_LEAN --> RESOLVED_ESTIMATED: "price fallback"
    RESTORED_LEAN --> RESOLVED_ZERO_DELTA: "zero delta or no billed follow-up"
    RESTORED_LEAN --> [*]: "replaced by a new boundary"
    RESTORED_PASSTHROUGH --> [*]: "no accounting for this boundary"
    RESOLVED_MEASURED --> [*]: "accounting complete"
    RESOLVED_ESTIMATED --> [*]: "accounting complete"
    RESOLVED_ZERO_DELTA --> [*]: "accounting complete"
```

```mermaid
stateDiagram-v2
    [*] --> PENDING: "stage essentials"
    PENDING --> CLAIMED: "exclusive claim"
    PENDING --> [*]: "cleared or swept"
    CLAIMED --> CLAIMED_AGAIN: "prompt recovers old claim"
    CLAIMED_AGAIN --> CLAIMED: "prompt recovers old retry"
    CLAIMED --> [*]: "settled, superseded or swept"
    CLAIMED_AGAIN --> [*]: "settled, superseded or swept"
```

## Invariants

- A normal concurrent note claim has one winner. See `tests/test_postcompact_note.py::test_side_by_side_hooks_deliver_once`.
- A full-read retry is allowed, and changed files pass through. See `tests/test_postcompact_reread.py::test_quality_guarantees_insist_change_widen_and_small_files`.
- Resolution replay earns one event per session, boundary and path for reread, or per session and boundary for restore. See `tests/test_postcompact_reread.py::test_savings_resolution_estimated_tier_honest_zero_on_widen_and_idempotent` and `tests/test_postcompact_restore.py::test_savings_dashboard_and_pilot_line_end_to_end`.
- Unbilled follow-up earns zero. See `tests/test_postcompact_integration_review.py::test_a_compaction_nobody_continued_earns_nothing`.
- A stale reread resolution cannot settle a different boundary or a revised file entry. See `tests/test_state_machine_postcompact.py::test_old_resolver_cannot_settle_the_next_compactions_reread`.

## Crash Behavior at Each Write Step

1. Ledger and marker publication writes a private temp file, flushes and syncs it, replaces the destination, then attempts parent-directory sync. Before replacement, readers see the previous version. A killed writer can leave a temp file.
2. Note publication removes old claim suffixes before publishing a PID-suffixed temp file with replace. A crash between those operations can lose the previous claim. Claiming reserves the target then moves the source, with a copy fallback on Windows permission errors. A crash after the move leaves a recoverable claim. A crash after output and before unlink can replay unless the transcript already shows delivery.
3. Receipt insert, event insert and receipt linkage use the same SQLite transaction on the normal database path. The resolver commits its own connection before settling the marker. A crash in that gap replays the same receipt key. Callers supplying a connection own its transaction and must commit it. Marker settlement can precede their commit.
4. An interrupted marker replacement during settlement leaves the prior state available for retry.

## Concurrency Behavior

Per-session OS locks serialize JSON updates and release on exit. Reread settlement checks the boundary and the file entry, books the saving and marks the file, all under the lock; the database lock is taken first and the booking is committed last. A crash in between can leave a file settled without its saving, never a saving booked for a claim that was lost. Restore settlement checks the boundary and pending state under lock. Receipt keys deduplicate DB writes independently of marker locking. Note claim uses exclusive target creation, including on Windows. Note publication and claim delivery have separate filesystem operations.

## Lifecycle Events

- **Compaction:** The read cache freezes up to 32 ranked candidates before reset. Checkpoint merge can add files and publishes at most 6 range hints within 750 characters. The latest note can replace an older note. Host transcript evidence supplies the boundary when available.
- **`/clear` and SessionEnd:** A new session ID addresses different state. These owners have no dedicated receipt deletion on either event. A note for a session that ended can age out on later staging.
- **Uninstall and plugin update:** These owners have no uninstall or update handler. The files live under the configured snapshot directory and are read by the next process using that directory.

## Recovery

A prompt can reclaim a note older than 30 seconds. Staging sweeps entries older than 2 days. Invalid or inaccessible ledgers disable advice for that invocation. Range hints default on and Read steering defaults off. Working-range hints require at least 2,000 estimated tokens, or 1,000 for a host-restored hint. Steering floors are 2,500 for the working-range and code-outline strategies and 1,000 for host-restored files. The working-range strategy pads ranges by 40 lines and caps the padded coverage at 60% of the file. The standalone outline strategy caps context at 33% of estimated file tokens. Savings refresh retries pending receipt work. Missing transcript fallback starts at 300 seconds. With a transcript, reread uses at least 300 seconds after acting for follow-up evidence and waits up to 86,400 seconds before treating absent evidence as stale.

## Defects & Verification

- Malformed hook context formerly raised during note merge. The wrapper now preserves the handler output and leaves the claim for prompt recovery. See `tests/test_state_machine_postcompact.py::test_invalid_hook_context_leaves_note_recoverable`.
- An old reread resolver could settle an identically named file state in the next compaction. Settlement now checks the boundary and entry, and counts only successful state writes.
