# Cold-Session Guard (`cold-guard`)

## Overview & Storage
- **Owner modules**: `skills/token-optimizer/scripts/_measure/cold_guard.py`, `hooks/userpromptsubmit_runner.py` (`_sub_cold_guard`).
- **File path patterns**:
  - Per-session marker: `<SNAPSHOT_DIR>/cold-guard/<sha256(session_id)>.json` (0o700 dir, atomic temp + `fsync(file)` + `os.replace` + `fsync(dir)`).
  - Marker lease lock: `<SNAPSHOT_DIR>/cold-guard/.markers.lease` (`LeaseLock`, `acquire_timeout=0.025`, `reclaim_released=True`).
  - Temp file: `<SNAPSHOT_DIR>/cold-guard/.marker-<rand>`.
  - Mode config: `config.json` key `cold_guard_mode` (`off | warn | ask`, default `warn`), overridden by `TOKEN_OPTIMIZER_COLD_GUARD`.
  - Downstream accounting: `trends.db` (`savings_events`, `mod_fresh_receipts`).
- **Writers**: `cold_guard.evaluate`, `_late_decision`, `_publish`, `resolve`, `_prune`.
- **Readers**: `cold_guard.evaluate`, `resolve`, `estimate`, `on_savings_refresh`.
- **Hooks touching it**: `UserPromptSubmit` (`_sub_cold_guard` under 2.0s `bounded_evaluate`), `SessionEnd` / savings refresh (`resolve` + `estimate`).

## States
Per `(session_id, gap_key)` where `gap_key = str(last_assistant_ts)`:
1. `PASS`: Mode is `off`, slash command, subagent (`agent_id`), keepwarm ping, context `< 300,000` tokens, idle `< max(1h, ttl_lifetime)`, transcript outside confinement, or `gap_key` already told.
2. `WARNED`: Mode is `warn` (or `ask` downgraded due to recent block `< 1h`, attachments/images/pasted text, non-interactive owner, or checkpoint failure/timeout). Marker written with `kind="warn"`; host emits `{"systemMessage": ...}`.
3. `HELD_PENDING_CHOICE`: Mode is `ask`, checkpoint saved with restorable body, no block within 1h; marker written with `kind="block"` and keyed `blake2b` `prompt_fingerprint` (`<32hex_salt>:<64hex_digest>`). Host emits `{"decision": "block", "reason": ...}` and retains no raw prompt text.
4. `RESOLVED_CONTINUE`: After `_CHOICE_WINDOW` (600s), `resolve()` sees assistant usage in original transcript without a `compact_boundary`.
5. `RESOLVED_COMPACT`: After 600s, `resolve()` sees a `compact_boundary` before assistant usage in original transcript.
6. `RESOLVED_FRESH`: After 600s, no continuation in original transcript and a unique sibling transcript in the same project matches `prompt_fingerprint` within `[told_at, told_at + 600]`; records `fresh_session_id` and `handover` usage.
7. `RESOLVED_UNKNOWN`: After 600s, neither original continuation nor unique fresh match found (including ambiguous two-session match).
8. `PRUNED`: Marker mtime older than 14 days (`_RETENTION`); unlinked under `.markers.lease` (up to 50 per pass).
9. `CORRUPT_MARKER`: Existing `<sha256>.json` contains invalid JSON, invalid UTF-8, or non-dict; `_maybe_marker` catches `(OSError, ValueError, UnicodeError)` and degrades cleanly to `{}` (**Fixed in D8**).

## Transitions

| From | Event / Trigger | Guard | Action | To |
|---|---|---|---|---|
| `PASS` | `UserPromptSubmit` (`bounded_evaluate`) | `context >= 300k`, `idle >= 1h`, `gap_key` unseen, `mode == warn` (or `ask` downgrade) | `_publish` under `.markers.lease` with `fsync(file)` + `os.replace` + `fsync(dir)` | `WARNED` |
| `PASS` | `UserPromptSubmit` (`bounded_evaluate`) | `mode == ask`, no block in 1h, no attachments/pasted/image, interactive `session_owner`, restorable checkpoint saved in budget | `_publish` with `kind="block"` + salted `prompt_fingerprint` | `HELD_PENDING_CHOICE` |
| `HELD_PENDING_CHOICE` | User retries same prompt for same pause | `current.get("gap_key") == str(ts)` | Return `PASS` (never stops user twice for the same pause) | `PASS` |
| `PASS` / `WARNED` | Checkpoint capture hits 2.0s `BudgetExceeded` | `pending["tried"] == True` | `_late_decision` downgrades to `kind="warn"` (never holds without verified checkpoint) | `WARNED` |
| `HELD_PENDING_CHOICE` | Savings refresh `resolve(facade, now)` | `now - told_at >= 600s` | Inspect original + project transcripts, CAS-write choice under `.markers.lease` | `RESOLVED_CONTINUE` / `RESOLVED_COMPACT` / `RESOLVED_FRESH` / `RESOLVED_UNKNOWN` |
| Any | `_prune(facade, dir, now)` | `st_mtime < now - 14d` | Re-stat under `.markers.lease` and unlink | `PRUNED` |

## State Diagram

```mermaid
stateDiagram-v2
    [*] --> PASS
    PASS --> WARNED: "UserPromptSubmit [cold >= 300k, warn or ask-downgrade]"
    PASS --> HELD_PENDING_CHOICE: "UserPromptSubmit [mode=ask, owner ok, checkpoint saved]"
    HELD_PENDING_CHOICE --> PASS: "retry same pause [gap_key match -> allow]"
    HELD_PENDING_CHOICE --> RESOLVED_CONTINUE: "resolve() [>=600s, old transcript continued]"
    HELD_PENDING_CHOICE --> RESOLVED_COMPACT: "resolve() [>=600s, compact_boundary + continued]"
    HELD_PENDING_CHOICE --> RESOLVED_FRESH: "resolve() [>=600s, unique fingerprint match in sibling]"
    HELD_PENDING_CHOICE --> RESOLVED_UNKNOWN: "resolve() [>=600s, no unique match]"
    WARNED --> PRUNED: "age >= 14d"
    RESOLVED_CONTINUE --> PRUNED: "age >= 14d"
    RESOLVED_COMPACT --> PRUNED: "age >= 14d"
    RESOLVED_FRESH --> PRUNED: "age >= 14d"
    RESOLVED_UNKNOWN --> PRUNED: "age >= 14d"
    PRUNED --> [*]: "marker unlinked"
```

## Invariants
- **I-CLG1 (No raw prompt persistence)**: Marker JSON stores only salted `blake2b` `prompt_fingerprint` (`salt:digest`), never prompt text.
- **I-CLG2 (At-most-once hold per pause & per hour)**: `_publish` re-checks `gap_key` and `_recent_block(current, now)` (< 1h) inside `.markers.lease`, and rejects clock regressions (`told_at > now`).
- **I-CLG3 (No hold without verified restorable checkpoint)**: `kind="block"` is set ONLY after `compact_capture` returns a checkpoint passing `_checkpoint_has_restorable_body`; timeout falls back to `warn`.
- **I-CLG4 (Full POSIX crash durability)**: `_write_marker` executes temp `mkstemp` -> `json.dump` -> `flush` -> `os.fsync(fd)` -> `os.replace` -> `os.fsync(dir_fd)`.
- **I-CLG5 (No double-counting credits)**: `estimate()` excludes sessions already credited by checkpoint restore, `mod_fresh_receipts`, or lean resume, and deduplicates by `fresh_session_id`.
- **I-CLG6 (Graceful degradation on corrupt marker)**: A corrupt marker file on disk fails open cleanly (`_maybe_marker` returns `{}`) rather than raising unhandled `JSONDecodeError` out of `evaluate()`. (**Fixed in D8.**)

## Crash Behavior at Each Write Step
1. **Crash during `_write_marker` before `os.replace`**: Temp `.marker-*` unlinked in `finally` (or orphaned on SIGKILL, ignored by `_MARKER_NAME` 64-hex regex); previous marker intact.
2. **Crash after `os.replace`, before `fsync(dir)`**: File content already `fsync`ed; directory entry durable on normal OS return.
3. **Crash after `_publish` returns `True`, before `_log_compression_event`**: Marker is already committed so the user is never held twice; only the telemetry event is skipped.
4. **Windows checkpoint timeout**: `_checkpoint_in_worker` spawns an isolated child (`python -I`) killed via `child.kill()` on deadline so no orphan writer survives.

## Concurrency Behavior
- **Two concurrent `UserPromptSubmit` hooks for same session**: Both race into `_publish`, which serializes on `.markers.lease`; the second sees `current.get("gap_key") == state["gap_key"]` and returns `False` (`_PASS`), guaranteeing at-most-once hold/warn.
- **`evaluate()` vs. `resolve()`**: `resolve()` performs a CAS check (`json.dumps(_maybe_marker(path)) == before`) inside `.markers.lease` so it never clobbers a newer `evaluate()` write.

## Lifecycle Events
- **`/clear`**: Starts fresh context (transcript context `< 300k` -> `PASS`); prior block marker stays for 600s so `resolve()` can classify `fresh`.
- **Compaction**: `compact_boundary` in transcript allows `resolve()` to classify `compact`.
- **`SessionEnd`**: Savings refresh runs `resolve()` + `estimate()`.
- **`uninstall`**: Preserved under `SNAPSHOT_DIR/cold-guard/` by `cleanup`; pruned automatically after 14 days or removed on full wipe.

## Recovery
Expired markers self-prune after 14 days. If a marker is corrupt (Defect **D8**), manual deletion of `<SNAPSHOT_DIR>/cold-guard/<sha256>.json` restores guard operation immediately.

## Defects & Verification
- **D8 (FIXED)**: `cold_guard._maybe_marker` now catches `(OSError, ValueError, UnicodeError)` and degrades cleanly to `{}`. Verified by passing regression test `test_defect_d8_corrupt_marker_breaks_evaluate_instead_of_failing_open` in [test_state_machine_cold_guard.py](../../tests/test_state_machine_cold_guard.py).
