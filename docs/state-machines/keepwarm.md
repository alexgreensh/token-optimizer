# Keep-Warm Consent, Tripwire, Arm Records, Safety & Budget (`keepwarm`)

## Overview & Storage
- **Owner modules**: `skills/token-optimizer/scripts/_measure/cache_policy.py`, `skills/token-optimizer/scripts/_measure/keepwarm_rearm.py`, `skills/token-optimizer/scripts/_measure/keepwarm_safety.py`, `skills/token-optimizer/scripts/_measure/keepwarm_budget.py`, `skills/token-optimizer/scripts/_measure/keepwarm_auto.py`, `skills/token-optimizer/scripts/_measure/keepwarm_economics.py`, `skills/token-optimizer/scripts/_measure/keepwarm_linux.py`.
- **File path patterns**:
  - Consent & budget config (`config.json`): `keepwarm_consent` (`unasked|asked|declined|enabled`), `keepwarm_auto`, `keepwarm_notice_usd`, `keepwarm_daily_usd`.
  - Tripwire sidecar & lease (the base name `.keepwarm_tripwire.lock` is expanded with `.lease`): `<SNAPSHOT_DIR>/keepwarm_tripwire.json` (0o600), `.keepwarm_tripwire.lock.lease`.
  - Arm records sidecar & lock: `<SNAPSHOT_DIR>/keepwarm_pauses_v2.jsonl`, `.keepwarm-pauses-v2.lock` (OS flock), legacy import cursor `.kw2-imported`. The spending lock uses `.keepwarm_state.lock` (OS flock) and the compatibility lease `.keepwarm_state.lock.lease`.
  - Staged Stop & SessionEnd queues: `<SNAPSHOT_DIR>/kw2-stop-*`, `<SNAPSHOT_DIR>/kw2-ended-<sha256(sid)>`, `<SNAPSHOT_DIR>/kw2-ends/kw2-ended-<sha256>.<16hex>`.
  - Interactive owner cache: `<SNAPSHOT_DIR>/kw2-owner-<sha256(sid)>` (300s negative TTL).
  - Spend & realization ledger: `<SNAPSHOT_DIR>/keepwarm_ledger.jsonl`, `keepwarm_return_history.json` (+ `.keepwarm-history.lease`).
  - Scheduler markers & logs: `.keepwarm-tick-stamp.json`, `.keepwarm-tick-v2.lock`, `.keepwarm-scheduler.lock`, `keepwarm-tick.log`.
  - Additional snapshot files: `keepwarm_calibration.json` is written by `keepwarm_auto.write_calibration` and read by the automatic decision path. `keepwarm_promotion.json` is written by backfill when fence publication is requested and read by keepwarm rollup. `keepwarm_meter_samples.jsonl` is appended by the ping path and read by meter cost reporting. The legacy writer's `keepwarm_state.jsonl` is read by `keepwarm_rearm._import_legacy`.
- **Writers**: `keepwarm_mark_asked/disable`, `evaluate_keepwarm_tripwire`, `keepwarm_tripwire_repromote`, `write_keepwarm_arm_record`, `keepwarm_rearm.publish_arm/recover_pending`, `keepwarm_safety.mark_ended/session_owner`, `keepwarm_tick`.
- **Readers**: `keepwarm_consent`, `keepwarm_tripwire_mode`, `classify_keepwarm_record`, `keepwarm_policy_decision`, `keepwarm_safety.session_ended`, `keepwarm_budget.notice`.
- **Hooks touching it**: `SessionStart` (`keepwarm-notice`), `Stop` (`stop_runner` -> flush worker arm), `SessionEnd` (`session_end.py` / `stop_runner.py` -> `keepwarm_safety.mark_ended`), detached scheduler tick.

## States
### 1. Consent (`config.json: keepwarm_consent`)
`unasked` -> `asked` -> `declined` (terminal for prompts; cleared only by explicit `keepwarm-decide set on`) | `enabled` (paused in `keepwarm-enable`). Unreadable file or unknown value fails closed (`settings-unknown`).

### 2. Tripwire (`keepwarm_tripwire.json`)
- `ABSENT` -> reads as `sustain` (most permissive, 0 strikes).
- `SUSTAIN` (0 strikes) -> strike 1 (`ratio_7d <= 1.0`) -> `PROBE_ONLY` (1 strike).
- `PROBE_ONLY` -> strike 2 (`>= 24h` after strike 1 AND `pings >= MIN_PINGS`) -> `OFF` (terminal, sticky).
- `CORRUPT` -> reads as `off` (fail-closed; never walks back up to `sustain` without explicit `keepwarm_tripwire_repromote`).

### 3. Arm Record Lifecycle (`keepwarm_pauses_v2.jsonl`, `kw2-stop-*`, `kw2-ended-*`)
1. `STAGED_STOP`: `publish_arm` writes `kw2-stop-*` before acquiring writer lock; if lock is busy, stays staged for `recover_pending` or `retry_due_stop`.
2. `ARMED_STILL_PAUSED`: Committed to `keepwarm_pauses_v2.jsonl` under writer lock (deduped on same pause `(session_id, owner, same_pause)`). Derived live class is `still_paused` while transcript `mtime` and `byte_size` remain unchanged.
3. `RESUMED`: Transcript `mtime` moved AND `byte_size` grew past armed snapshot (or arm older than 14d); compaction drops record and realized savings re-reads real usage.
4. `ENDED`: `SessionEnd` wrote `kw2-ended-<hash>` (or `kw2-ends/<hash>.<rand>` when lock busy) with `stamp >= armed_at`; `session_ended` returns `True`, stopping pings immediately.
5. `GONE`: Transcript missing/unreadable; compaction drops record.

### 4. Terminal ping (`desktop/token-optimizer-desktop/hooks/terminal-warm.ts`, one per open terminal session)
`off` (not an interactive terminal) | `idle` (main turn ended, one timer for 55 minutes) -> `asking` (`status-bar`, then `keepwarm-decide`) -> `warming` (`warm-prepare` reserved, one `$.model.fork`) -> `off` until the next main turn ends | `stopped` (this session, after a failed proof or a lost receipt).
Invariants: at most one timer and one fork; a new main turn, a compaction, another session or another model (`/model`) drops what is waiting; no fork without a reservation; every fork is booked as `warm` or `warm-unproved`. A subagent's turn changes nothing.

### 5. Calibration, promotion and legacy input

- Calibration absent uses the history-only estimate. Present calibration must be readable, dated from now through seven days ago and have a positive causal replay. It can lower the eligible return estimate and the 0.73 rewrite share.
- The promotion fence stores allow or deny. Rollup labels sustain only when the fence allows it and tripwire mode is sustain. A missing or unreadable fence defaults to probe-only when the other gates allow pings.
- The legacy import uses inode, size, mtime and ctime to detect new input. Eligible rows are deduplicated by session and timestamp before the import cursor is published. Parsed meter rows feed cost estimates. Invalid JSON lines are skipped.

## Transitions

| From | Event / Trigger | Guard | Action | To |
|---|---|---|---|---|
| `unasked` | `keepwarm_mark_asked()` | Valid consent state | Persist `keepwarm_consent="asked"` | `asked` |
| Any consent | `keepwarm_disable()` | Always | Persist `keepwarm_consent="declined"`, `keepwarm_auto=False` | `declined` |
| `SUSTAIN` | `evaluate_keepwarm_tripwire` | `spend > 0`, `ratio <= 1.0`, first strike | Acquire `.keepwarm_tripwire.lock.lease`, write `mode="probe-only", strikes=1` | `PROBE_ONLY` |
| `PROBE_ONLY` | `evaluate_keepwarm_tripwire` | `ratio <= 1.0`, `now - last_strike_ts >= 24h`, `pings >= MIN_PINGS` | Write `mode="off", strikes=2` | `OFF` |
| `OFF` / `PROBE_ONLY` | `keepwarm_tripwire_repromote` | Explicit re-enable | Reset `strikes=0`, write `mode="sustain"` | `SUSTAIN` |
| `STAGED_STOP` | `_publish_stop` under writer lock | Not expired, `not session_ended`, `terminal_turn` matches | Dedup-append to `keepwarm_pauses_v2.jsonl`, unlink `kw2-stop-*` | `ARMED_STILL_PAUSED` |
| `ARMED_STILL_PAUSED` | `SessionEnd` (`mark_ended`) | Always (falls back to `kw2-ends/` if lock busy) | Atomic write timestamp `>= armed_at` | `ENDED` |
| `ARMED_STILL_PAUSED` | User resumes (`mtime` + `byte_size` grow) | `classify_keepwarm_record` | Compaction drops record, books realized usage | `RESUMED` |
| Calibration absent or present | Write calibration | Successful atomic publication | Replace decision inputs and build timestamp | Calibration present |
| Promotion missing, allowed or denied | Backfill with fence publication | Replay gate evaluated | Persist allow or deny | Promotion allowed or denied |
| Legacy input changed | Recover pending | Pause lock held, row within retention and new to current store | Append eligible rows, then publish import cursor | Legacy input imported |
| Meter history | Ping sample | Append succeeds | Store before/after meter observation | Meter history |

## State Diagram

```mermaid
stateDiagram-v2
    [*] --> SUSTAIN
    SUSTAIN --> PROBE_ONLY: "breach strike 1 [ratio <= 1.0, spend > 0]"
    PROBE_ONLY --> OFF: "breach strike 2 [>= 24h later, pings >= MIN_PINGS]"
    OFF --> SUSTAIN: "explicit keepwarm_tripwire_repromote()"
    PROBE_ONLY --> SUSTAIN: "explicit keepwarm_tripwire_repromote()"
```

```mermaid
stateDiagram-v2
    [*] --> STAGED_STOP
    STAGED_STOP --> ARMED_STILL_PAUSED: "_publish_stop [not ended, turn matches, dedup]"
    ARMED_STILL_PAUSED --> ENDED: "SessionEnd -> mark_ended()"
    ARMED_STILL_PAUSED --> RESUMED: "transcript mtime + byte_size grew"
    ARMED_STILL_PAUSED --> GONE: "transcript missing/unreadable"
    ENDED --> [*]
    RESUMED --> [*]
    GONE --> [*]
```

## Invariants
- **I-KW1 (Zero-spend never demotes)**: When 7d `spend_usd == 0`, `evaluate_keepwarm_tripwire` never counts a strike or demotes.
- **I-KW2 (Sticky downward tripwire + fail-closed corruption)**: `evaluate_keepwarm_tripwire` never promotes; a corrupt `keepwarm_tripwire.json` reads as `"off"` and stays `"off"`.
- **I-KW3 (Distinct-day strikes)**: Two breaches within 24h count as one strike, not two.
- **I-KW4 (Pause deduplication)**: Duplicate Stop hooks for the same `(session_id, owner, same_pause)` collapse to one arm record under writer lock (K1).
- **I-KW5 (Unlosable `SessionEnd` fence)**: If `.keepwarm-pauses-v2.lock` is busy during `SessionEnd`, `mark_ended` writes an immutable `kw2-ends/<hash>.<rand>` file that `session_ended()` always consults.
- **I-KW6 (Spend pre-logging before ping subprocess)**: A `'firing'` ledger row is written before spawning any ping subprocess so a crash cannot hide spend; anti-recursion env `TOKEN_OPTIMIZER_KEEPWARM_PING` suppresses arming inside ping subprocesses.
- **I-KW7 (Unknown consent rejected)**: `_keepwarm_set_consent` rejects unknown values so typos never reset consent to `unasked`.

- **Legacy replay**: A late legacy write is picked up by recovery. `tests/test_keepwarm_late_stops.py::test_import_finds_late_legacy_writes`.
- **Writer exclusion**: Spending and pause writers hold their respective OS locks until close or process exit. `tests/test_keepwarm_writer_races.py::test_each_lock_excludes_its_writers_until_process_exit`.

## Crash Behavior at Each Write Step
1. **Crash after writing `kw2-stop-*`, before `_publish_stop`**: Staged file persists; `recover_pending` picks it up under `_keepwarm_lock()` on the next tick.
2. **Crash during `_write_keepwarm_tripwire_sidecar` before `os.replace`**: The old record remains visible. The writer attempts file and directory sync and removes the temp file on a caught failure.
3. **Crash holding writer lock**: OS flock `.keepwarm-pauses-v2.lock` releases immediately on process exit; companion `.lease` is used by the separate spending lock and checks legacy writer liveness.

4. **Calibration or promotion replacement**: Until replace, readers see the prior record. The writers sync the temp file and attempt to sync the parent directory.
5. **Legacy import or meter append**: Import publishes the cursor after append, so interrupted imports retry against already imported keys. Meter append does not fsync and can lose a sample or leave an invalid line.

## Concurrency Behavior
- **Two concurrent Stop hooks / tick vs. Stop**: Pause publication is serialized by `keepwarm_rearm.state_lock`. Spending is serialized separately by `keepwarm_rearm.writer_lock`, which combines the spending flock with the legacy lease. If Stop loses the lock, its staged `kw2-stop-*` file is recovered by `recover_pending` or `retry_due_stop`.
- **`SessionEnd` vs. tick**: `mark_ended` never blocks; falls back to `kw2-ends/` immutable event file, checked by `session_ended` before any ping fires.

## Lifecycle Events
- **`/clear`**: Fires `SessionEnd` on the old session context -> `mark_ended` halts pings.
- **Compaction**: Transcript grows -> prior pause classifies `resumed`.
- **`SessionEnd`**: Synchronously runs `keepwarm_safety.mark_ended` in `session_end.py` before spawning flush worker.
- **`uninstall`**: `cleanup` stops/removes keepwarm scheduler plist/unit/task and leaves user ledger/config intact unless purged.

- **Plugin update**: Recovery imports eligible legacy arm rows while the spending lease still coordinates with legacy writers.

## Recovery
Corrupt `keepwarm_tripwire.json` fails closed to `"off"`; run explicit re-enable or delete it to reset. Orphan `kw2-stop-*` files are drained by `recover_pending` and expire after `_KEEPWARM_MAX_AGE_SECONDS`.

## Defects & Verification
- Verified by [test_state_machine_keepwarm.py](../../tests/test_state_machine_keepwarm.py).
