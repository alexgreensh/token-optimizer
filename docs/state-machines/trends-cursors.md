# Trends DB Usage Accounting, Upgrade-Drain Cursors & Holdout Fallback (`trends-cursors`)

## Overview & Storage
- **Owner modules**: `skills/token-optimizer/scripts/_measure/sessions.py`, `skills/token-optimizer/scripts/_measure/trends.py`, `skills/token-optimizer/scripts/_measure/upgrade_drain_control.py`, `skills/token-optimizer/scripts/_measure/compression_scan_checkpoint.py`, `skills/token-optimizer/scripts/_measure/holdout_fallback.py`, `skills/token-optimizer/scripts/holdout.py`, `skills/token-optimizer/scripts/codemap_ledger.py`, `skills/token-optimizer/scripts/_measure/connector_cache.py`.
- **File path patterns**:
  - Primary analytics DB: `<SNAPSHOT_DIR>/trends.db` (WAL SQLite). Tables: `session_log`, `usage_request_claims`, `daily_stats`, `model_daily`, `skill_daily`, `subagent_daily`, `token_optimizer_meta` (cursors: `messages_unshared_cursor`, `_COUNTED_META_MARKER_CURSOR`, retry backoff stamps), `schema_migrations`, `transcript_backfill_progress`, `compression_fixture_scan_progress`, `holdout_sessions`, `codemap_events`, `codemap_reads`, `codemap_failures`, `savings_events`.
  - Upgrade-drain singleton lock: `<SNAPSHOT_DIR>/upgrade-drain.lock` (PID marker), `upgrade-drain.lock.claim` (OS flock), `upgrade-drain.lock.running` (OS flock).
  - Holdout pending fallback queue: `<SNAPSHOT_DIR>/.holdout-pending/<uuid>.json`, `.guard-<0..f>`, `.sweep.guard`, temp `.candidate-<pid>-<32hex>.tmp`.
  - Codemap lookup follow-up sidecar & ticket queue: `<SNAPSHOT_DIR>/codemap/pending.json` (temp: `pending.tmp`), `<SNAPSHOT_DIR>/codemap/followups/*.json`.
  - Derived connector cache: `<SNAPSHOT_DIR>/connector-records-v1.db`.
  - The transcript companion `.meta.json` is read by session collection and usage evidence for subagent attribution.
- **Writers**: `collect_sessions`, `upgrade_drain_control.claim/publish_child/release/commit_transcript/commit_marker_cursor/stamp_unshared_messages`, `FixtureScan.calls`, `holdout_fallback.claim/sweep`, `codemap_ledger.log_lookup/note_read/resolve_pending`.
- **Readers**: `dashboard`, `savings`, `holdout_fallback.read`, `codemap_ledger.note_read/summary`, `upgrade_drain_control.transcript_progress/retry_ready`.
- **Hooks touching it**: `PreToolUse:Read` (`codemap_ledger.note_read`), `SessionStart` (`setup_budget_monitor`), `Stop` / `SessionEnd` flush (`collect_sessions`, upgrade drain, codemap resolution), `module_runner` (`prepare_holdout`).

## States
### 1. Upgrade-Drain Claim (`upgrade_drain_control.py`)
`IDLE` -> `CLAIMED_BY_PARENT` (`os.link` exclusive PID marker) -> `PUBLISHED_CHILD` (`os.replace` child PID if still owned by parent) -> `RUNNING` (`upgrade-drain.lock.running` OS flock) -> `RELEASED` (unlinked only if marker matches own PID).

### 2. Monotonic Backfill & Migration Cursors
- `transcript_backfill_progress(session_uuid -> size, mtime_ns)`: `UNSCANNED` -> `RECORDED` -> `RE_SCANNED` (on transcript growth).
- `token_optimizer_meta` marker cursor (`commit_marker_cursor`): `EMPTY` -> `CURSOR_C` (only advances when `excluded.value > existing.value`).
- `messages_unshared_v1` migration (`stamp_unshared_messages`): `PENDING` -> `IN_PROGRESS` (cursor `rowid` descending in `token_optimizer_meta.messages_unshared_cursor`) -> `DONE` (`schema_migrations` row inserted + cursor deleted in one commit).
- `compression_fixture_scan_progress` (`FixtureScan`): `UNSCANNED` -> `HASHED_CACHED` (validated against `(size, mtime_ns, sha256)` before and after scan; returns `None` if transcript mutated mid-scan).

### 3. Holdout Fallback (`holdout_fallback.py`)
`UNASSIGNED` -> `PENDING_FILE` (`.holdout-pending/<uuid>.json` written under striped flock with `fsync` + `os.replace`) -> `COMMITTED_AND_SWEPT` (`sweep` unlinks only after age `>= 30d` AND `trends.db:holdout_sessions` confirms matching arm).

### 4. Codemap Lookup Resolution (`codemap_ledger.py`)
`PENDING` (`codemap_events.status='pending'` + `codemap/pending.json` active) -> `FOLLOWUP_TICKET` (`note_read` enqueues `codemap/followups/*.json`) -> `RESOLVED` (`resolve_pending` replays tickets, updates `avoided_tokens`, books net `codemap_lookup` savings in one `BEGIN IMMEDIATE` transaction). A late read can debit up to previously booked positive net while the row stays `RESOLVED`.

## Transitions

| From | Event / Trigger | Guard | Action | To |
|---|---|---|---|---|
| `IDLE` | `upgrade_drain_control.claim` | `.claim` flock acquired; no marker or (`age >= 1s` and `owner_is_gone(pid)`) | Unlink stale marker if any, `os.link` new PID marker with `fsync` | `CLAIMED_BY_PARENT` |
| `CLAIMED_BY_PARENT` | `publish_child(child_pid)` | `.claim` flock acquired and marker == `os.getpid()` | Atomic `os.replace` with `child_pid` | `PUBLISHED_CHILD` |
| `PENDING` (cursor) | `commit_marker_cursor(conn, key, cursor)` | `ON CONFLICT DO UPDATE WHERE old < excluded` | Monotonically advance cursor | `CURSOR_C` |
| `UNASSIGNED` | `holdout_fallback.claim(dir, sid, arm, share)` | Striped `.guard-<0..f>` flock | If absent, `O_EXCL` temp + `fsync` + `os.replace` -> `<sid>.json`; if present, return existing arm | `PENDING_FILE` |
| `PENDING` (codemap) | `log_lookup` | Insert into `codemap_events` | Update `codemap/pending.json` with covered paths + `until = now + 600` | `PENDING` |
| `PENDING` (codemap) | `note_read` (`PreToolUse:Read`) | Path in `pending.json` and `now <= until` | Enqueue private ticket in `codemap/followups/` | `FOLLOWUP_TICKET` |
| `FOLLOWUP_TICKET` | `resolve_pending` | `now - ts_epoch > 600s` | `BEGIN IMMEDIATE`, replay tickets idempotently, update status=`resolved`, book net savings, commit, unlink tickets | `RESOLVED` |

## State Diagram

```mermaid
stateDiagram-v2
    [*] --> IDLE
    IDLE --> CLAIMED_BY_PARENT: "upgrade_drain_control.claim()"
    CLAIMED_BY_PARENT --> PUBLISHED_CHILD: "publish_child(child_pid)"
    PUBLISHED_CHILD --> IDLE: "release() or dead pid reclaimed"
    CLAIMED_BY_PARENT --> IDLE: "release() or dead pid reclaimed"
```

```mermaid
stateDiagram-v2
    [*] --> PENDING
    PENDING --> FOLLOWUP_TICKET: "PreToolUse:Read -> note_read()"
    FOLLOWUP_TICKET --> RESOLVED: "resolve_pending() [>600s, atomic commit + book]"
    PENDING --> RESOLVED: "resolve_pending() [>600s, no reads -> full credit]"
    RESOLVED --> [*]: "resolution commits; later correction leaves the stored status resolved"
```

## Invariants
- **I-TC1 (Single-count usage requests)**: Every API request key (`requestId` or `message.id`) is claimed once in `usage_request_claims`; duplicate replays across sessions produce `n=0` rows.
- **I-TC2 (Monotonic cursors)**: `commit_marker_cursor` uses `WHERE token_optimizer_meta.value < excluded.value` so cursors never move backwards.
- **I-TC3 (First-write-wins holdout assignment)**: `holdout_fallback.claim` returns the existing valid arm under striped flock; an assigned session never flips between `control` and `treatment`.
- **I-TC4 (Sweep only committed holdouts)**: `holdout_fallback.sweep` unlinks `<sid>.json` ONLY when `age >= 30d` AND `trends.db` `holdout_sessions` confirms the identical arm.
- **I-TC5 (Codemap replay idempotency)**: `_replay_followups` checks `NOT EXISTS (SELECT 1 FROM codemap_reads WHERE event_id=? AND path=? AND ts_epoch=?)` so crashing between commit and ticket unlink never double-counts reads.
- **I-TC6 (Concurrent-safe `codemap/pending.json` writes)**: Concurrent `log_lookup` calls stage to unique `tempfile.mkstemp` files before `os.replace`, preventing shared temp-file collisions. (**Fixed in D6.**)
- **I-TC7 (FixtureScan tamper/mutation rejection)**: If a transcript's size, mtime, or SHA-256 changes during scanning, `FixtureScan.calls` returns `None` and writes nothing to `compression_fixture_scan_progress`.

## Crash Behavior at Each Write Step
1. **Crash in `upgrade_drain_control._write_marker`**: Uses `mkstemp` + `fsync` + `os.link`/`os.replace`; dead-PID temps older than 24h are cleaned by `_clean_temporaries`.
2. **Crash in `holdout_fallback.claim`**: `O_EXCL` temp + `fsync` + `os.replace`; dead-PID `.candidate-*.tmp` older than 24h swept by `sweep`.
3. **Crash in `codemap_ledger.resolve_pending` after `conn.commit()`, before ticket unlink**: Next `resolve_pending` replays tickets idempotently via `NOT EXISTS` guard and unlinks them cleanly.
4. **Crash in `codemap_ledger._write_pending`**: Uses unique `tempfile.mkstemp` + `os.replace` with `finally` orphan cleanup (**Fixed in D6**).

## Concurrency Behavior
- **Two `collect_sessions` / drain workers**: `SessionLogConnection` uses bounded savepoint retries (`session_write`, 300ms budget) and `CollectionConnection` defers busy writes cleanly to the next pass.
- **Two concurrent `holdout_fallback.claim` calls**: Serialized by 16-stripe `.guard-<0..f>` OS flock.
- **Two concurrent `codemap_ledger.log_lookup` calls**: Each writer uses a unique `mkstemp` temp file before `os.replace` (**Fixed in D6**).

## Lifecycle Events
- **`/clear` & compaction**: Untouched; `trends.db` tracks historical sessions and rollups.
- **`SessionEnd`**: Flush worker runs rolling 90-day `collect_sessions`, `drain_collect`, and `_prune_trends_db`.
- **`uninstall`**: `cleanup` deletes derived `connector-records-v1.db` and preserves `trends.db` (user analytics data); full wipe removes `trends.db`.

## Recovery
`trends.db` uses WAL mode and self-recovers on next open. Corrupt `codemap/followups/*.json` tickets are quarantined automatically by `read_savings._quarantine`. Deleting `connector-records-v1.db` forces clean rebuild.

## Defects & Verification
- **D6 (FIXED)**: `codemap_ledger._write_pending` now uses `tempfile.mkstemp` + `os.replace` with `finally` cleanup. Verified by passing regression test `test_defect_d6_codemap_write_pending_fixed_temp_collision` in [test_state_machine_trends_cursors.py](../../tests/test_state_machine_trends_cursors.py).
