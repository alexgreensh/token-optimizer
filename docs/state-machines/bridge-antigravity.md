# Antigravity Bridge State (`bridge-antigravity`)

## Overview & Storage
- **Owner modules**: `skills/token-optimizer/scripts/antigravity_hook_bridge.py`, `skills/token-optimizer/scripts/antigravity_install.py`, `skills/token-optimizer/scripts/antigravity_state.py`, `skills/token-optimizer/scripts/antigravity_doctor.py`.
- **File path patterns**:
  - Consent & install config: `<antigravity_home>/token-optimizer/config.json` (`antigravity_consent`, `enterprise_consent_shown`, `antigravity_session_start_hook_installed`).
  - Per-conversation nudge dedup state: `<antigravity_home>/token-optimizer/nudge-state/<conversation_id>.json` + sidecar lock `.<conversation_id>.json.lock` (7d TTL sweep).
  - Stop rollup throttle marker: `<antigravity_home>/token-optimizer/rollup.lease` (30s TTL).
  - Workspace crash-restore marker: `<antigravity_home>/token-optimizer/restore-context.md` (16 KB cap, stores SHA-256 `workspace_id`, never raw paths).
  - Measure locator: `<plugin_dir>/measure-path`.
  - Host conversation DB (read-only): `<antigravity_home>/<surface>/conversations/<cid>.db`, `conversation_summaries.db`.
- **Writers**: `antigravity_hook_bridge._record_nudge`, `_sweep_nudge_state`, `_touch_rollup_lease`, `antigravity_install`, `antigravity-rollup` (writes `restore-context.md`).
- **Readers**: `antigravity_hook_bridge._consent_ok`, `_nudge_already_sent`, `_rollup_lease_held`, `_read_restore_text`, `antigravity_doctor`.
- **Hooks touching it**: Antigravity `session-start`, `pre-invocation`, `pre-tool-use`, `stop`.

## States
### 1. Consent Gate (`config.json`)
- `NO_CONSENT`: File missing, unreadable, `antigravity_consent` falsy, or `enterprise_consent_shown is False`. Every event returns `{}` (or `{"decision": "ask"}` on `pre-tool-use`).
- `CONSENTED`: `antigravity_consent` truthy and `enterprise_consent_shown is not False`.

### 2. Per-Conversation Nudge State (`nudge-state/<cid>.json`)
1. `UNSENT`: File absent (or missing key).
2. `RESTORE_SENT`: `{"restore": true}` (legacy fallback when `antigravity_session_start_hook_installed` is False).
3. `NUDGED_70`: `{"70": true}` emitted once when live fill `>= 0.70` and `< 0.85`.
4. `NUDGED_85`: `{"85": true}` emitted once when live fill `>= 0.85`.
5. `EXPIRED_SWEPT`: File mtime `< now - 7d`; unlinked by `_sweep_nudge_state`.

### 3. Stop Rollup Lease (`rollup.lease`)
1. `FREE`: File absent or `now - mtime >= 30s`.
2. `HELD`: File exists and `now - mtime < 30s` (future mtime -> negative age -> treated as `HELD`, clock-skew safe).
3. `DEGRADED_FAIL_CLOSED`: Data dir read-only/unwritable -> `_touch_rollup_lease` returns `False` -> 0 spawns (fixes K3 storm).

### 4. Crash Restore Context (`restore-context.md`)
- `ABSENT_OR_CLEAN`: File missing, >16 KB, or lacks exact `_INCOMPLETE_LINE`. Emits `{}`.
- `INCOMPLETE_MATCH`: Exact `_INCOMPLETE_LINE` present AND `workspace_id` (or legacy `working_dir`) matches current workspace (never matches broad dirs `/` or `$HOME` as ancestors). Emits fixed sentence `_RESTORE_INCOMPLETE_TEXT` (never echoes free text from file).

## Transitions

| From | Event / Trigger | Guard | Action | To |
|---|---|---|---|---|
| `NO_CONSENT` | `antigravity-install` | User consent | Write `config.json` with `antigravity_consent: true` | `CONSENTED` |
| `CONSENTED` | `measure.py consent --reset` | User CLI | Set `enterprise_consent_shown: false` | `NO_CONSENT` |
| `UNSENT` | `pre-invocation` (`0.70 <= fill < 0.85`) | `not _nudge_already_sent(cid, "70")` | `_record_nudge(cid, "70")`, emit 70% systemMessage | `NUDGED_70` |
| `UNSENT` / `NUDGED_70` | `pre-invocation` (`fill >= 0.85`) | `not _nudge_already_sent(cid, "85")` | `_record_nudge(cid, "85")`, emit 85% systemMessage | `NUDGED_85` |
| `FREE` | `stop` (`handle_stop`) | `_locate_measure_py()` found and `_touch_rollup_lease()` returns `True` | Touch `rollup.lease`, spawn detached `antigravity-rollup` + `dashboard` | `HELD` |
| `FREE` | `stop` on read-only dir | `_touch_rollup_lease()` returns `False` | Skip spawns (fail closed) | `DEGRADED_FAIL_CLOSED` |
| `HELD` | `30s` elapse | `now - mtime >= 30` | Lease expires | `FREE` |

## State Diagram

```mermaid
stateDiagram-v2
    [*] --> FREE
    FREE --> HELD: "stop [_touch_rollup_lease() == True -> spawn 2]"
    FREE --> DEGRADED_FAIL_CLOSED: "stop [_touch_rollup_lease() == False -> 0 spawns]"
    DEGRADED_FAIL_CLOSED --> HELD: "dir becomes writable -> next stop succeeds"
    HELD --> HELD: "stop [age < 30s -> 0 spawns]"
    HELD --> FREE: "age >= 30s"
```

```mermaid
stateDiagram-v2
    [*] --> UNSENT
    UNSENT --> NUDGED_70: "pre-invocation [0.70 <= fill < 0.85]"
    UNSENT --> NUDGED_85: "pre-invocation [fill >= 0.85]"
    NUDGED_70 --> NUDGED_85: "pre-invocation [fill >= 0.85]"
    NUDGED_70 --> EXPIRED_SWEPT: "mtime > 7d"
    NUDGED_85 --> EXPIRED_SWEPT: "mtime > 7d"
    EXPIRED_SWEPT --> [*]
```

## Invariants
- **I-BA1 (Always valid JSON, always exit 0)**: Every event handler emits at most one JSON object and exits 0; `pre-tool-use` always carries `"decision": "ask"` (never omits `"decision"`, which `agy` treats as deny).
- **I-BA2 (At-most-once nudge per threshold per conversation)**: Each threshold (`70`, `85`, `restore`) must emit at most once per conversation, even under concurrent `pre-invocation` hooks or replace failure. **VIOLATED: see Defect D2.**
- **I-BA3 (Single-winner stop rollup per 30s window)**: Concurrent `stop` hooks inside a 30s window must spawn at most one `antigravity-rollup` + `dashboard` pair. **VIOLATED: see Defect D3.**
- **I-BA4 (Fail-closed stop throttle on degraded dir)**: When `rollup.lease` cannot be touched, `handle_stop` spawns 0 processes (K3).
- **I-BA5 (Zero untrusted restore text injection)**: `_restore_reply` emits only the hardcoded constant `_RESTORE_INCOMPLETE_TEXT` and gates on SHA-256 `workspace_id`.

## Crash Behavior at Each Write Step
1. **Crash during `_record_nudge` before `os.replace`**: Temp `.nudge.*.tmp` unlinked on `OSError` (or orphaned on SIGKILL; ignored by `*.json` sweep). If `os.replace` raises `OSError`, `_record_nudge` swallows it silently instead of returning `False` or raising, causing `_fallback_restore` and `handle_pre_invocation` to emit without recording (**Defect D2**).
2. **Crash during `_touch_rollup_lease`**: Returns `False`, failing closed cleanly.

## Concurrency Behavior
- **Two concurrent `pre-invocation` hooks for same conversation (Defect D2)**: `_nudge_already_sent` runs OUTSIDE the flock, and `_record_nudge` only locks the RMW without returning whether the key was newly claimed; both callers emit duplicate nudges.
- **Two concurrent `stop` hooks (Defect D3)**: `_rollup_lease_held` and `_touch_rollup_lease` have no serialization lock; both observe `FREE` and both spawn rollup + dashboard pairs.

## Lifecycle Events
- **`/clear` & compaction**: Fresh conversation gets a new `conversationId` -> fresh `nudge-state/<cid>.json`.
- **`SessionEnd` / `stop`**: `stop` spawns `antigravity-rollup` (updates `trends.db` and `restore-context.md`) + `dashboard`.
- **`uninstall`**: `antigravity-uninstall` removes hooks and plugin copy; `<antigravity_home>/token-optimizer/` data stays preserved until manual purge.

## Recovery
Fail-closed state on degraded dir is non-sticky: restoring directory writability lets the next `stop` succeed immediately. Stale `nudge-state/*.json` files self-sweep after 7 days.

## Defects & Verification
- **D2** (`handle_pre_invocation` check-then-record race outside flock + `_record_nudge` silently swallowing `os.replace` `OSError` causing duplicate/repeating nudges and fallback restores): documented in [DEFECTS.md](DEFECTS.md) and pinned by `xfail(strict=True)` in [test_state_machine_bridge_antigravity.py](../../tests/test_state_machine_bridge_antigravity.py).
- **D3** (`handle_stop` check-then-touch race on `rollup.lease` allows concurrent stops to duplicate-spawn): documented in [DEFECTS.md](DEFECTS.md) and pinned by `xfail(strict=True)` in [test_state_machine_bridge_antigravity.py](../../tests/test_state_machine_bridge_antigravity.py).
