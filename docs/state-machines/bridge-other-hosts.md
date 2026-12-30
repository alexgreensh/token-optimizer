# Other Per-Host Bridges: Copilot, Grok, Hermes & Devin (`bridge-other-hosts`)

## Overview & Storage
- **Owner modules**:
  - **Copilot**: `copilot_hook_bridge.py`, `copilot_install.py`, `copilot_state.py`, `copilot_doctor.py`.
  - **Grok**: `grok_hook_bridge.py`, `grok_install.py`, `grok_state.py`, `grok_doctor.py`.
  - **Hermes**: `hermes_hook_bridge.py`, `hermes_install.py`, `hermes_desktop_bar.py`, `hermes_state.py`, `hermes_doctor.py`.
  - **Devin**: `devin_state.py`, `devin_install.py`, `devin_hooks.py`, `devin_compress.py`, `devin_doctor.py`.
- **File path patterns**:
  - **Copilot** (`<copilot_home>/token-optimizer/`): `capabilities.json`, `sessions/inflight-<sid>.json`, `.locks/inflight-<sid>.lock`, `restore-context.md`, `<plugin>/measure-path`.
  - **Grok** (`<grok_home>/token-optimizer/`): `sessions/inflight-<sid>.json`, `.locks/inflight-<sid>.lock`, `.locks/.stop-rollup.lock`, `.stop-rollup-last.json`, `observed-events.jsonl`, `<plugin>/measure-path`.
  - **Hermes** (`<hermes_home>/token-optimizer/`): `hook-delivery.json` (fallback `.token-optimizer-hook-delivery.json`), `desktop-bar-owned.json`, `<plugin>/measure-path`.
  - **Devin** (`<devin_data>/`): `install.lock` (OS flock), `install.json`, `pending-install.json` (crash-recovery journal), `consent.json`, `complete.json`, `session-salt`, `auto-captures.json` (+ `.lock`), `metrics.db` (WAL SQLite).
- **Writers**: Respective bridge handlers (`handle_session_start`, `handle_pre_tool_use`, `handle_post_tool_use`, `handle_stop`, `handle_session_end`) and installers.
- **Readers**: Respective bridges, doctors, and `measure.py` rollup subcommands.
- **Hooks touching it**: Copilot (`sessionStart`, `preToolUse`, `postToolUse`, `sessionEnd`), Grok (`sessionStart`, `userPromptSubmit`, `preToolUse`, `postToolUse`, `stop`), Hermes (`on_session_start`, `on_session_end`, tool hooks), Devin (`devin_compress`, `devin_hooks`).

### Additional host inputs and bridge records

- Copilot writes `events.jsonl`, `messages.json` and `checkpoint.json` under its per-session state directory. `copilot_state.py` uses shutdown events for usage, message content as estimate input and the optional checkpoint token estimate. Missing or malformed sources degrade independently. The bridge also stats the event stream as a context-growth proxy.
- Devin's `devin_state.py` appends estimated metrics to `events` in `metrics.db` and prunes within the same SQLite transaction to 30 days and at most 10,000 records. Its read-only summary aggregates the retained window.
- `devin_hooks.py` tracks delivery bindings in `hook-bindings.json` and coordinates updates with an exclusive file lock. `devin_compress.py` takes an exclusive flock on `auto-captures.json.lock` for capture-index updates. The index trims entries older than 7 days and keeps at most 200. Installer cleanup removes the lock leaf. It stages `devin-config-backup.json` before rewiring the user's config and removes the backup after unwiring. The doctor checks the project's `hooks.v1.json` under `.devin/` for policy that may affect hook delivery.
- The Hermes desktop bar installer copies the shipped dashboard `manifest.json` with the bar payload. Cowork doctor only probes host `bridge-state.json` and `audit.jsonl` under the session tree. A bridge marker is evidence of local VM sessions and an audit file's absence generates a warning.

## States
### 1. Copilot & Grok Inflight Session Tally (`inflight-<sid>.json`)
1. `ABSENT`: No inflight tally.
2. `ACTIVE`: Updated under `_session_lock` (`LeaseLock`, `acquire_timeout=0.075`, `cohort_throttle=False`, `reclaim_released=True`) via `codex_io.atomic_write_json`. Tracks `tool_calls`, `nudge_level`, `cwd`, `updated_at`.
3. `FINAL`: `sessionEnd` (Copilot) marks `final=True` and spawns detached rollup + dashboard; Grok throttles `stop` via `.stop-rollup-last.json` under `.stop-rollup.lock` (fail-closed on write error).

### 2. Copilot Capabilities Cache (`capabilities.json`)
`ABSENT` -> `SEEDED_FOR_VERSION` (version-keyed JSON capability probe, re-seeded when CLI version changes).

### 3. Hermes Measure Locator & Hook Delivery (`hook-delivery.json`, `measure-path`)
- Locator: `UNRESOLVED` -> `RESOLVED_CACHED` (caches only positive `Path` hits, re-stats `is_file()` on every call so a deleted/moved `measure.py` invalidates immediately and re-resolves).
- Delivery probe: `ABSENT` -> `RECORDED` (atomic temp + `os.replace` + `O_DIRECTORY` `fsync`).

### 4. Devin Install & Consent State (`devin_state.py` / `devin_install.py`)
1. `UNINSTALLED`: Neither `install.json`, `pending-install.json`, nor `complete.json` exists.
2. `INSTALL_PENDING_RECOVERY`: `pending-install.json` exists (a prior install/uninstall crashed mid-flight); `dry-run` refuses until real install/uninstall completes recovery, and `devin_doctor` reports recovery pending.
3. `INSTALLED_NO_CONSENT`: `install.json` + `complete.json` exist, `consent.json` absent -> `consent_ok() == False`, `devin_compress` no-ops.
4. `INSTALLED_CONSENTED`: `install.json`, `complete.json`, and `consent.json` all present (verified private non-symlink regular files under `install.lock`). `devin_state.record()` logs compression events into `metrics.db`.

## Transitions

| From | Event / Trigger | Guard | Action | To |
|---|---|---|---|---|
| `ABSENT` (Copilot/Grok) | `sessionStart` / `postToolUse` | `_session_lock` acquired | Atomic write `inflight-<sid>.json` | `ACTIVE` |
| `ACTIVE` (Grok) | `stop` | `.stop-rollup.lock` acquired, not recent, `_atomic_write_json` succeeds | Update `.stop-rollup-last.json`, spawn rollup + dashboard | `ACTIVE` (throttled 120s) |
| `ACTIVE` (Copilot) | `sessionEnd` | - | Set `final=True`, spawn refresh | `FINAL` |
| `UNRESOLVED` (Hermes) | `_locate_measure_py()` | Sibling, locator, or fallback file exists | Cache `Path` | `RESOLVED_CACHED` |
| `RESOLVED_CACHED` (Hermes) | Target file removed | `not cached.is_file()` | Reset cache to `_SENTINEL` and re-probe | `UNRESOLVED` |
| `UNINSTALLED` (Devin) | `devin-install` | `install.lock` OS flock acquired | Write `pending-install.json`, stage hooks/files, write `install.json` + `complete.json`, remove `pending-install.json` | `INSTALLED_NO_CONSENT` or `INSTALLED_CONSENTED` |
| `INSTALL_PENDING_RECOVERY` (Devin) | `devin-install` / `devin-uninstall` | `install.lock` acquired | Reconcile or roll back journaled files, remove `pending-install.json` | `INSTALLED_*` or `UNINSTALLED` |

## State Diagram

```mermaid
stateDiagram-v2
    [*] --> UNINSTALLED
    UNINSTALLED --> INSTALL_PENDING_RECOVERY: "install starts -> write pending-install.json"
    INSTALL_PENDING_RECOVERY --> INSTALLED_NO_CONSENT: "commit install.json + complete.json -> remove pending"
    INSTALLED_NO_CONSENT --> INSTALLED_CONSENTED: "enable_consent() -> write consent.json"
    INSTALLED_CONSENTED --> UNINSTALLED: "uninstall completes"
    INSTALL_PENDING_RECOVERY --> UNINSTALLED: "crash recovery rollback"
```

## Invariants
- **I-BO1 (Devin fail-closed consent & private-path confinement)**: `devin_state.private_path` enforces `no_symlinks` on every path component; `consent_ok()` requires a regular non-symlink `consent.json` and `install_settled()` fails closed (`InstallBusy`) when `pending-install.json` exists or `install.lock` is held.
- **I-BO2 (Grok fail-closed stop rollup throttle)**: `_stop_rollup_due_locked` spawns only if `_atomic_write_json` succeeds.
- **I-BO3 (Hermes non-sticky negative locator cache & live re-stat)**: `_locate_measure_py` never caches `None` and re-verifies `is_file()` on cached paths; multi-profile `active_hermes_home()` isolates profile state.
- **I-BO4 (Complete Grok stale lock sweep)**: `grok_hook_bridge._sweep_stale_locks` sweeps all LeaseLock artifacts (`*.lock`, `.*.lock.candidate-*`, `.*.lock.reclaim-*`, `.*.lock.stale-*`). (**Fixed in D12.**)
- **I-BO5 (Copilot/Grok fail-open exit 0)**: All bridge handlers catch unexpected exceptions and exit 0 so host tool loops never wedge.

## Crash Behavior at Each Write Step
1. **Devin crash mid-install**: `pending-install.json` stays on disk; `devin_state.install_settled()` blocks normal capture until recovery runs, and `devin_install` recovers cleanly on re-run.
2. **Copilot/Grok crash during `inflight-<sid>.json` write**: Atomic `os.replace` via `codex_io.atomic_write` with `os.fsync` on temp file and parent dir preserves prior tally (**Fixed in D14**).
3. **Hermes crash during `hook-delivery.json`**: Uses temp + `os.replace` + `O_DIRECTORY` `fsync`.

## Concurrency Behavior
- **Devin**: `install.lock` OS flock serializes install/uninstall/capture settlement; `metrics.db` uses WAL SQLite.
- **Grok**: `.stop-rollup.lock` LeaseLock serializes concurrent stops across windows; `.locks/inflight-<sid>.lock` serializes per-session tally updates.
- **Copilot**: `.locks/inflight-<sid>.lock` serializes per-session tally updates.
- **Hermes**: `active_hermes_home()` isolates concurrent multiplexed profiles inside one Hermes process.

## Lifecycle Events
- **`/clear` & compaction**: Per-session tallies track new conversation IDs; Hermes delegates to canonical `measure.py` checkpoints/read-cache.
- **`SessionEnd`**: Copilot/Grok/Hermes spawn detached rollups; Devin records per-capture rows in `metrics.db`.
- **`uninstall`**: `copilot-uninstall`, `grok-uninstall`, `install.sh --hermes --uninstall`, `devin-uninstall` remove host hook entries and payloads while preserving user session/metrics data unless `--purge` / manual wipe.

## Recovery
For Devin `INSTALL_PENDING_RECOVERY`, re-run `devin-install` or `devin-uninstall` (or `devin-uninstall --purge`). For Copilot/Grok, corrupt `inflight-*.json` or `capabilities.json` self-recovers on next event.

## Defects & Verification
- **D12 (FIXED)**: `grok_hook_bridge._sweep_stale_locks` now sweeps `*.lock`, `.*.lock.candidate-*`, `.*.lock.reclaim-*`, and `.*.lock.stale-*`. Verified by passing regression test `test_defect_d12_grok_sweep_stale_locks_misses_reclaim_artifacts` in [test_state_machine_bridge_other_hosts.py](../../tests/test_state_machine_bridge_other_hosts.py).
- **D14 (FIXED)**: `codex_io.atomic_write` now `os.fsync`s temp files and parent dirs around `os.replace`.
