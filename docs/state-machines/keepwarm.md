# Keep-Warm Consent, Tripwire, Arm Records, Safety & Budget (`keepwarm`)

## Overview & Storage
- **Owner modules**: `skills/token-optimizer/scripts/_measure/cache_policy.py`, `skills/token-optimizer/scripts/_measure/keepwarm_rearm.py`, `skills/token-optimizer/scripts/_measure/keepwarm_safety.py`, `skills/token-optimizer/scripts/_measure/keepwarm_budget.py`, `skills/token-optimizer/scripts/_measure/keepwarm_auto.py`, `skills/token-optimizer/scripts/_measure/keepwarm_economics.py`, `skills/token-optimizer/scripts/_measure/keepwarm_linux.py`.
- **File path patterns**:
  - Consent & budget config (`config.json`): `keepwarm_consent` (`unasked|asked|declined|enabled`), `keepwarm_auto`, `keepwarm_notice_usd`, `keepwarm_daily_usd`.
  - Tripwire sidecar & lease: `<SNAPSHOT_DIR>/keepwarm_tripwire.json` (0o600), `.keepwarm_tripwire.lock.lease`.
  - Arm records sidecar & lock: `<SNAPSHOT_DIR>/keepwarm_pauses_v2.jsonl`, `.keepwarm-pauses-v2.lock` (OS flock), legacy `.keepwarm_state.lock.lease`, `.kw2-imported`.
  - Staged Stop & SessionEnd queues: `<SNAPSHOT_DIR>/kw2-stop-*`, `<SNAPSHOT_DIR>/kw2-ended-<sha256(sid)>`, `<SNAPSHOT_DIR>/kw2-ends/kw2-ended-<sha256>.<16hex>`.
  - Interactive owner cache: `<SNAPSHOT_DIR>/kw2-owner-<sha256(sid)>` (300s negative TTL).
  - Spend & realization ledger: `<SNAPSHOT_DIR>/keepwarm_ledger.jsonl`, `keepwarm_return_history.json` (+ `.keepwarm-history.lease`).
  - Scheduler markers & logs: `.keepwarm-tick-stamp.json`, `.keepwarm-tick-v2.lock`, `.keepwarm-scheduler.lock`, `keepwarm-tick.log`.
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

## Crash Behavior at Each Write Step
1. **Crash after writing `kw2-stop-*`, before `_publish_stop`**: Staged file persists; `recover_pending` picks it up under `_keepwarm_lock()` on the next tick.
2. **Crash during `_write_keepwarm_tripwire_sidecar` before `os.replace`**: Temp `.keepwarm_tripwire.*.tmp` unlinked in `except` (no `fsync`; see **D14**).
3. **Crash holding writer lock**: OS flock `.keepwarm-pauses-v2.lock` releases immediately on process exit; companion `.lease` is reclaimed via `_legacy_writer_alive`.

## Concurrency Behavior
- **Two concurrent Stop hooks / tick vs. Stop**: Serialized by `keepwarm_rearm.writer_lock` (OS flock + legacy LeaseLock bridge). If Stop loses the lock, its staged `kw2-stop-*` file is recovered by `recover_pending` or `retry_due_stop`.
- **`SessionEnd` vs. tick**: `mark_ended` never blocks; falls back to `kw2-ends/` immutable event file, checked by `session_ended` before any ping fires.

## Lifecycle Events
- **`/clear`**: Fires `SessionEnd` on the old session context -> `mark_ended` halts pings.
- **Compaction**: Transcript grows -> prior pause classifies `resumed`.
- **`SessionEnd`**: Synchronously runs `keepwarm_safety.mark_ended` in `session_end.py` before spawning flush worker.
- **`uninstall`**: `cleanup` stops/removes keepwarm scheduler plist/unit/task and leaves user ledger/config intact unless purged.

## Recovery
Corrupt `keepwarm_tripwire.json` fails closed to `"off"`; run explicit re-enable or delete it to reset. Orphan `kw2-stop-*` files are drained by `recover_pending` and expire after `_KEEPWARM_MAX_AGE_SECONDS`.

## Defects & Verification
- Verified by [test_state_machine_keepwarm.py](../../tests/test_state_machine_keepwarm.py).
- Note: `_write_keepwarm_tripwire_sidecar` omits `os.fsync` before `os.replace` (tracked under **D14**).
