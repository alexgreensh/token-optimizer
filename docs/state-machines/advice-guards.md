# Advice guards and deterministic candidates

This map follows guard receipts, coordination files and cached candidate evidence.

## Overview & Storage

- Owners: `attachment_guard.py`, `task_boundary_guard.py`, `deterministic_candidates.py`, `read_cache.py`.
- Receipts: `attachment_guard_receipts`, `task_boundary_receipts`.
- Files: `.guard.lease`, `unexpected_tool_invocations.jsonl`, `deterministic-candidates-cache.json`.

| Store | Writers | Readers |
|---|---|---|
| Snapshot `attachment-guard/<session-hash>.json` | Stop or refresh transcript scan, UserPromptSubmit, explicit apply/undo, refresh resolver | Prompt evaluator, action commands and resolver |
| Snapshot `attachment-guard/dedup-<session-hash-prefix>.json` | Hook additional-context deduplication and refresh drain | Same writers under the shared `.guard.lease`, plus the resolver's initial unlocked read |
| Snapshot `task-boundary/<session-hash>.json` | UserPromptSubmit evaluator and refresh resolver | Same writers, backed by `.markers.lease` |
| Trends `attachment_guard_receipts`, `task_boundary_receipts`, `savings_events` | Refresh resolvers | Receipt replay checks and savings reports |
| Snapshot `diagnostics/unexpected_tool_invocations.jsonl` | Read-cache entry point when invoked for a non-Read tool | External diagnostics. The owner only appends. |
| `deterministic-candidates-cache.json` in the caller's cache directory | Candidate analysis on a cache miss | Candidate analysis invoked by coach or standalone CLI |

The attachment and task-boundary config keys are managed by their respective mode commands. Read-cache state outside the diagnostic log is described in [Read cache](read-cache.md).

## States

- **Attachment finding:** Clean, detected, suggested, applied, resolved saved, resolved no change, or resolved undone. Clean is implicit without a valid marker.
- **Attachment dedup:** Unseen text, seen text for the current epoch, queued receipt, committed receipt, and drained queue. The queue keeps at most 128 pending receipts and the ledger retains the last 64 hashes.
- **Task boundary:** Clean, warned, held, or resolved as fresh, compact, continue, overlap skipped, or unknown. Held prevents a second hold until resolution. The resolver's outcome describes observed activity within a 600-second choice window.
- **Candidates:** Absent, hit, partial hit, expired partial, or miss. Full results have no time-based expiry. Partial hits expire after 600 seconds. Eviction keeps the 6 newest entries by save time.
- **Diagnostic log:** Absent, appendable or at its 1 MiB budget. A write that would exceed the budget is dropped, as is a write to an inaccessible destination. Tool names are capped at 256 characters.

## Transitions

| From | Event | Guard | Action | To |
|---|---|---|---|---|
| Clean, detected or resolved finding | Attachment scan | Different qualifying finding, at least 3 repeats or 2,000 tokens | Write top candidate and baseline | Detected |
| Detected | UserPromptSubmit | Enabled main-session hook, lock and fresh marker | Persist suggestion before warning | Suggested |
| Clean, detected, suggested or resolved finding | Explicit apply | Controllable class and positive baseline | Write action and baseline | Applied |
| Applied or resolved saved | Explicit undo | Valid generation | Mark undone | Resolved undone |
| Applied | Refresh | At least 300 seconds, at least 2 observed turns, positive priced drop | Book estimated event, settle current generation | Resolved saved |
| Applied or suggested | Refresh | At least 300 seconds and no credit | Settle current generation | Resolved no change |
| Unseen text | Hook context | Valid session and epoch ledger | Persist hash, emit text | Seen |
| Seen text | Hook context | Same normalized hash and epoch | Suppress text and queue receipt if space remains | Seen and queued |
| Seen text | Epoch changes | First eligible context in new epoch | Replace seen hashes, preserve pending receipts | Seen in new epoch |
| Queued | Refresh | Receipt can be priced and SQLite write succeeds or was already committed | Book observed event, drain matching generation when batch completes | Drained |
| Clean, warned or resolved boundary | UserPromptSubmit | New repo switch with at least 60,000 tokens, or idle at least 3,600 seconds and context from configured floor (default 100,000) up to but excluding 300,000 | Persist warning, or hold in ask mode after verified checkpoint and a prompt eligible for replay | Warned or held |
| Warned or held | Refresh | At least 600 seconds since advice | Classify old-session usage or match a unique sibling, price supported fresh outcomes, skip overlap, persist settlement | Resolved boundary |
| Resolved guard marker | Refresh | Anchor older than 14 days | Unlink marker | Clean |
| Miss or expired candidate entry | Coach or analysis CLI | Supported runtime and cache enabled | Scan newest transcripts within budget, sanitize examples, replace cache file | Full or partial entry |
| Candidate entry | Cache store | Entry beyond 6 newest save times | Evict | Absent |
| Absent or appendable diagnostic log | Unexpected tool dispatch | Filesystem permits write and record fits in 1 MiB | Append timestamp, tool name and event | Appendable |

## State Diagram

```mermaid
stateDiagram-v2
    [*] --> CLEAN
    CLEAN --> DETECTED: "qualifying scan"
    CLEAN --> APPLIED: "record action"
    DETECTED --> DETECTED: "changed finding"
    DETECTED --> SUGGESTED: "prompt warning"
    DETECTED --> APPLIED: "record action"
    SUGGESTED --> APPLIED: "record action"
    SUGGESTED --> RESOLVED_NO_CHANGE: "notice alone earns zero"
    APPLIED --> RESOLVED_SAVED: "priced drop"
    APPLIED --> RESOLVED_NO_CHANGE: "no priced drop"
    APPLIED --> RESOLVED_UNDONE: "undo"
    RESOLVED_SAVED --> RESOLVED_UNDONE: "undo"
    RESOLVED_SAVED --> DETECTED: "new finding"
    RESOLVED_NO_CHANGE --> DETECTED: "new finding"
    RESOLVED_UNDONE --> DETECTED: "new finding"
    RESOLVED_SAVED --> APPLIED: "record action"
    RESOLVED_NO_CHANGE --> APPLIED: "record action"
    RESOLVED_UNDONE --> APPLIED: "record action"
    RESOLVED_SAVED --> CLEAN: "retention sweep"
    RESOLVED_NO_CHANGE --> CLEAN: "retention sweep"
    RESOLVED_UNDONE --> CLEAN: "retention sweep"
```

```mermaid
stateDiagram-v2
    [*] --> CLEAN
    CLEAN --> WARNED: "boundary qualifies"
    CLEAN --> HELD: "verified checkpoint in ask mode"
    WARNED --> HELD: "new qualifying boundary in ask mode"
    WARNED --> WARNED: "new qualifying boundary"
    WARNED --> RESOLVED: "classify outcome after choice window"
    HELD --> RESOLVED: "classify outcome after choice window"
    RESOLVED --> WARNED: "new qualifying boundary"
    RESOLVED --> HELD: "new qualifying boundary in ask mode"
    RESOLVED --> CLEAN: "retention sweep"
```

```mermaid
stateDiagram-v2
    [*] --> MISS
    MISS --> PARTIAL: "budget-limited scan cached"
    MISS --> FULL: "complete scan cached"
    PARTIAL --> MISS: "expire or evict"
    FULL --> MISS: "evict"
```

## Invariants

- Attachment warnings alone earn zero, undo stops future accrual, and replay does not duplicate a receipt. See `tests/test_attachment_guard.py::test_no_change_books_zero_and_undo_stops_accrual` and `tests/test_attachment_guard.py::test_scan_evaluate_resolve_savings_and_replay_idempotency`.
- Dedup is exact within an epoch. See `tests/test_attachment_guard.py::test_exact_epoch_additional_context_dedup_and_flush`.
- Repeated task boundary evaluation suppresses the same advice. A fresh outcome overlapping credited restore is skipped. See `tests/test_task_boundary_guard.py::test_idle_100k_to_299k_warn_idempotency_and_privacy` and `tests/test_task_boundary_guard.py::test_overlap_exclusion_prevents_double_credit_with_resume_lean`.
- Candidate cache hits skip scan and partial entries expire. See `tests/test_deterministic_candidates.py::test_cache_hit_skips_reading_and_new_transcript_invalidates` and `tests/test_deterministic_candidates.py::test_partial_results_are_cached_only_briefly`.

## Crash Behavior at Each Write Step

1. The task-boundary checkpoint can survive a crash before the guard marker is published. The prompt verdict follows marker publication.
2. Guard JSON writes use a private temp file, file sync, replace and best-effort directory sync. The previous file remains visible until replacement. A crash after marker publication and before output can consume advice without displaying it.
3. Receipt claim, event insert, verification and receipt linkage commit together. A crash after commit and before advancing the JSON marker or clearing the receipt queue leaves replayable work. Duplicate primary keys prevent duplicate events. A failed dedup receipt write keeps the batch queued.
4. Candidate cache publication uses a private temp file and atomic replacement without durability sync. Losing it causes a rescan. The diagnostic log appends directly and can have a partial last line after an interrupted write.

## Concurrency Behavior

The two guard directories each use a shared lease with a 25 ms acquisition timeout and released-lease reclamation. Writers reread under the lease. Resolvers scan transcripts and book receipts outside the lease, then check marker or ledger generation before updating JSON. The task-boundary overlap query precedes the receipt transaction. Terminal pruning uses an unlocked unlink. Concurrent candidate stores can replace each other's cache additions because publication protects whole-file reads but does not serialize the read-modify-write. Diagnostic appends use `O_APPEND`. Concurrent writers that pass the size check together can each append one bounded record past the budget.

## Lifecycle Events

- **`/clear`:** A changed session ID selects different guard state. Fresh sibling evidence can settle a pending boundary.
- **Compaction:** Task-boundary resolution can classify an old-session request as compacted. The dedup caller's changed epoch resets seen hashes while retaining pending receipts.
- **SessionEnd:** Guard settlement runs on savings refresh and uses observed transcript evidence. These owners have no direct SessionEnd cleanup for the candidate cache or diagnostic file.
- **Uninstall and plugin update:** These owners have no explicit cleanup or migration on uninstall. Candidate cache keys include the algorithm version, so an algorithm version change makes older entries miss.

## Recovery

Invalid marker JSON or a symlink is treated as absent by guard readers. Busy leases make prompt advice pass through. A malformed dedup ledger passes the original text through. A SQLite failure retains the affected dedup batch and the next refresh can resume it. A cache miss or unreadable cache triggers analysis. The diagnostic log has no owner-side sweep. Removing or archiving a full log lets the next unexpected invocation start a new one.

## Defects & Verification

- A malformed dedup ledger could raise while building advice. See `tests/test_state_machine_advice_guards.py::test_malformed_dedup_ledger_fails_open`.
- An inaccessible SQLite destination could abort a dedup flush and the rest of attachment resolution. See `tests/test_state_machine_advice_guards.py::test_failed_receipt_write_retries_without_crashing_resolver`.
- Different transcript selections with identical counts and newest timestamps could reuse the same candidate result. See `tests/test_state_machine_advice_guards.py::test_candidate_cache_misses_when_transcript_selection_changes`.
- The unexpected-tool log could grow indefinitely. See `tests/test_state_machine_advice_guards.py::test_unexpected_tool_diagnostic_stops_at_size_budget`.
