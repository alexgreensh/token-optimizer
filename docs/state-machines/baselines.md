# Baselines and observation stores

This map follows saved measurement inputs from capture through reuse and expiry.

## Overview & Storage

Install and workload captures use `baseline_state.json`, `baseline_state.candidate.json`,
`snapshot_before.json`, `snapshot_after.json`, `workload_anchor.json`,
`workload_anchor_pretool.json`, and `pretool_baseline.json`. The structural ledger
uses `structural_baseline.json`, `.structural_baseline.lock`, `structural_trims.jsonl`, and `prefix_history.jsonl`.
The spelling `structural-trims.jsonl` was used by the SessionStart audit-offer gate. The stream
index stores `records` in `transcript-index.db`. Setup observations use
`setup-observations-v1.json`, `setup-sessions-v1.json`, and `setup-subagents-v1.json`.

`_measure/install_baseline.py` computes and reads the frozen session baseline
from the install trends DB. `_measure/baseline_provenance.py` derives install
evidence and report labels. `_measure/audit.py` captures setup before and after
an audit, and reports and routing read the before snapshot. `_measure/savings.py`
freezes workload metrics and delegates resumable pre-install anchoring to
`_measure/own_price_card.py`. `_measure/pricing.py` reads and captures the
per-install pre-tool routing mix. `_measure/structural_ledger.py` writes setup
history and trims on a session tick, audit or explicit action, consumed by
savings reports and the SessionStart offer gate in `hook_lifecycle.py`.

`_measure/transcript_stream.py` indexes large transcripts by path and byte offset,
with checkpoints in `files` and projected rows in `records`.
`_measure/setup_observation_cache.py` caches report observations keyed by hashed
transcript path. `_measure/setup_subagents.py` specializes this cache for main
session writes and subagent observations. `_measure/connector_cache.py` caches
private connector measurements in a different `records` table in
`connector-records-v1.db`, with code, file signature and digest validation.

`_measure/audit.py` keeps the last 30 audits as `auto-snapshots/snap_<YYYYmmdd_HHMMSS>.json` for drift
detection. The oldest goes just before a new one is saved, and two in the same second share a name, so the later one stays. A lost one only makes a drift comparison shorter.

## States

Captured inputs are reusable while their ownership and version checks pass. In-progress calculations and partial indexes can advance. Structural events open, close, reopen or void a trim. Observation caches can be cold, buffered or published.

## Transitions

| From | Event | Guard | Action | To |
|---|---|---|---|---|
| Missing | Audit capture | Before capture allowed or audit explicitly snapshots | Save before state, then after state on audit comparison | Captured |
| Missing | Baseline computation | Enough own activity, elapsed window for freeze | Return a working result or publish frozen baseline | Building or frozen |
| Frozen | Read or upgrade | Runtime and schema valid | Reuse, or keep verified prior copy before replacing | Frozen |
| Frozen | Material shrink on recompute | Credible incumbent | Save rejected candidate beside it | Frozen with candidate |
| Frozen | Leak proven | Verified backup and unchanged original bytes | Remove tainted baseline or workload anchor from active path | Missing |
| Missing | Workload pricing | Sufficient sessions, positive request count and flat cost | Freeze metrics with rate and runtime basis | Anchored |
| Anchored | Backfill | Earlier eligible month | Re-anchor | Anchored |
| Missing | Pre-tool anchor build | Eligible pre-install transcripts | Advance resumable step and publish after coverage | Building or anchored |
| Missing | Pre-tool mix capture | Usage available in requested window | Write mix for pricing fallback | Captured |
| Missing | Structural tick | Immutable destination absent | Stage complete JSON and link into place | Captured |
| Captured | Structural tick | Six hours elapsed or forced, prefix hash changed | Append new prefix snapshot and record observed trim transitions | Captured |
| Absent trim | Detected or explicit shrink | Eligible scope, distinct ID | Append trim | Open |
| Open | Restore or void batch | Relevant item regrew or matching batch | Append close or void | Closed or voided |
| Closed | Reopen | Matching trim ID | Append reopen | Open |
| Cold index | Scan | Large transcript selected for indexing | Store projected rows and checkpoint in one transaction | Partial or complete |
| Partial index | Resume | Same identity and valid boundary | Continue at saved offset | Partial or complete |
| Complete index | Append or rewrite | Signature changed | Continue after verified append, otherwise discard old rows and rebuild | Partial or complete |
| Cache miss | Observe transcript | Stable signature and mtime at least 2 seconds old | Buffer observation, publish JSON or connector rows | Cached |
| Cached | Reuse | Version, signature and payload valid | Read observation | Cached |
| Cached | Missing source or stale proof | Cache-specific retention policy | Retain historical subagent evidence, recompute or evict | Cached or miss |

The session baseline prefers the 30 days before a proven installation if there are
at least 30 distinct sessions there. Otherwise it selects the early activity window
after onboarding. It requires at least 30 sessions or the configured stability
threshold, whichever is greater. Installation proof prefers a snapshot and first
recorded event over the earliest transcript date alone. The structural estimator
ignores detected shrinks below 20 tokens. The stream normally budgets one second
and 64 MiB per scan, starts indexing above its 96 MiB large-file threshold, drains
lines above 16 MiB, and leaves incomplete final lines at their starting offset.

## State Diagram

```mermaid
stateDiagram-v2
    [*] --> Missing
    Missing --> Building: "compute or advance eligible baseline"
    Building --> Frozen: "elapsed window or completed anchor"
    Missing --> Frozen: "capture qualified baseline or immutable snapshot"
    Frozen --> Building: "tainted baseline moved aside or earlier history qualifies"
    Frozen --> [*]: "consumer uses captured input"
    [*] --> OpenTrim: "append eligible shrink"
    OpenTrim --> ClosedTrim: "append close"
    ClosedTrim --> OpenTrim: "append reopen"
    OpenTrim --> Voided: "void batch"
    ClosedTrim --> Voided: "void batch"
    Voided --> [*]: "excluded from attribution"
    [*] --> Cold: "cache or index miss"
    Cold --> Partial: "stage observation or checkpoint partial scan"
    Partial --> Ready: "publish cache or finish scan"
    Ready --> Partial: "advance changed transcript"
    Ready --> Cold: "invalidate or evict"
    Ready --> [*]: "reader ends"
```

## Invariants

- Preserve valid frozen own-runtime inputs and distinguish post-install history
  from a proven before period. See `test_routing_never_reads_another_runtimes_shares_or_window`,
  `test_a_retaken_snapshot_does_not_move_the_install_date_later` and
  `test_frozen_session_anchor_uses_the_baseline_window` in `test_baseline_provenance.py`.
- Preserve an incumbent when its backup fails, covered by
  `test_a_failed_copy_stops_the_replacement` in `test_baseline_copies.py`.
- Preserve the first structural capture and deduplicate serial trim retries,
  covered by `test_install_baseline_is_captured_once_and_never_recaptured` and
  `test_record_is_idempotent_and_close_void_resolve` in `test_structural_ledger.py`.
- Keep cached historical subagent evidence after transcript expiry, covered by
  `test_a_transcript_is_read_once_and_what_it_showed_outlives_it` in `test_setup_subagents.py`.
- Do not reuse damaged connector records or retain unbounded payload bytes. See
  `test_an_altered_row_is_read_again_from_the_transcript` and
  `test_the_file_is_capped_and_drops_the_oldest` in `test_connector_cache_rules.py`.

## Crash Behavior at Each Write Step

- **Audit:** Before and after are separate captures. An interrupted audit can
  leave before evidence without an after comparison.
- **Frozen baseline and workload:** Backup precedes destructive replacement when
  needed. A candidate write cannot replace the active baseline. Atomic replacement
  publishes one complete JSON version. Pre-tool anchor work can resume across passes.
- **Structural:** A failed stage or link leaves the canonical baseline absent and
  retryable. A process kill can leave a staging file. After link, the canonical file
  is complete even before staging cleanup. Trim events and prefix history are
  separate appends. A crash between them may leave trim events with prior history.
- **Stream:** Records and the checkpoint commit together. An interrupted SQLite
  transaction rolls back both. Ordinary readers can fall back to raw transcript data.
- **Setup and connector caches:** Before JSON replace or SQLite batch commit, old
  published data survives. Unpublished in-memory observations can be recomputed.
  Setup staging files older than 86,400 seconds are eligible for cleanup. The
  connector cache writes batches of 200 and caps estimated stored rows at 32 MiB.

## Concurrency Behavior

The structural baseline link elects one publisher, and `.structural_baseline.lock` lets one process at a
time repair a damaged one. Structural JSONL append uses
append mode, but its read-before-append deduplication is not a cross-process
transaction. The stream uses SQLite WAL and an immediate write transaction.
Setup JSON replacement is whole-file, with last writer winning. Connector SQLite
batches are transactional and file ownership checks protect foreign files.

## Lifecycle Events

- **/clear and compaction:** No blanket baseline reset. Transcript changes can
  invalidate caches by identity, boundary or signature. Subagent setup accounting
  stops carrying a list across a compaction until it is announced again.
- **SessionEnd:** These stores have no separate end transition. Subsequent scans
  observe the final transcript signature.
- **Plugin update:** Schema, activity basis, runtime ownership and code hashes
  govern reuse. Unknown frozen versions are refused. Valid old input can remain
  available while compatible replacements are built.
- **Uninstall:** Connector removal checks ownership and can remove the DB and
  sidecars. Baselines and structural history have no store-local uninstall
  deletion. Verified backups preserve evidence when an active anchor is moved aside.

## Recovery

Recompute stale derived observations from transcripts. The connector cache
rebuilds an owned corrupt DB once and leaves foreign files alone. The structural
baseline can retry a failed new capture. A damaged file left by an
older build is rebuilt from the first history row, or from the current setup when there is none. Append readers tolerate malformed JSON lines but
cannot recreate evidence lost in an interrupted append.

## Defects & Verification

- SessionStart looked for the hyphenated spelling and offered an audit after a
  trim was already recorded. `test_session_start_skips_audit_offer_after_recorded_trim`
  exercises the ledger writer and SessionStart handler together.
- A failed structural baseline write occupied the immutable filename permanently.
  `test_failed_structural_capture_can_retry` injects a partial write and verifies
  that the next capture publishes readable JSON.
- A baseline an older version left half-written used to stay damaged. It is now rebuilt from the
  first history row, which the same tick wrote. A drive without hard links falls back to a rename.
  See `tests/test_state_machine_baselines.py::test_a_damaged_baseline_is_rebuilt_from_the_first_history_row`.
