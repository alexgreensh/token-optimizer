# Enterprise Consent Gate & Bootstrap (`consent-gate`)

## Overview & Storage
- **Owner modules**: `hooks/run.py` (`_check_consent`, `_own_runtime_choice`, `_plugin_disabled_by_host`, `_cowork_copy_should_stand_down`), `hooks/sessionstart_runner.py`, `hooks/userpromptsubmit_runner.py`, `skills/token-optimizer/scripts/plugin_env.py` (`runtime_opted_out`), `skills/token-optimizer/scripts/_measure/lifecycle.py` (`run_ensure_health`), `skills/token-optimizer/scripts/_measure/cli.py` (`consent`).
- **File path patterns**:
  - Claude plugin data config: `<plugin_data>/config/config.json` (keys: `enterprise_consent_shown`, `v5_welcome_shown`).
  - Legacy / Codex / runtime config: `<runtime_home>/token-optimizer/config.json`.
  - Host plugin disable map: `<claude_home>/settings.json` (`enabledPlugins[<name>@<marketplace>]`).
  - Unexpected error diagnostics: `<SNAPSHOT_DIR>/consent_diagnostics.log` (capped at 256 KB).
- **Writers**: `measure.py consent --grant|--reset`, `ensure-health` bootstrap, `run._check_consent` (legacy `v5_welcome_shown` -> `enterprise_consent_shown` backfill).
- **Readers**: `hooks/run.py`, `sessionstart_runner.py`, `userpromptsubmit_runner.py`, `plugin_env.runtime_opted_out`.
- **Hooks touching it**: Every hook dispatched through `hooks/run.py`.

- **Yes stamp for the shell check**: `<cache home>/token-optimizer/mcp-preflight/allow-v1-<key>.stamp`. Only `hooks/run.py` writes it, when it goes ahead with a command (`hooks/mcp_preflight_cache.py`); commands exempt from the consent check write it too. It holds the identity, size and times of every file that answer came from. Any change to one makes `hooks/mcp-preflight.sh` ask Python again, so withdrawing consent ends it at the next call. The files are read just after the check, so a change in that instant is seen one change later.

## States
1. `UNINITIALIZED_NO_FILE`: `config.json` does not exist yet (or is a symlink). Fail-open (`True`) so bootstrap and hooks work out of the box.
2. `BOOTSTRAP_RACE_WINDOW`: `config.json` exists (written by another flag such as `last_hook_heal_check`), with neither `enterprise_consent_shown` nor `v5_welcome_shown` present. Fail-open (`True`) so non-exempt hooks do not silently no-op before `ensure-health` runs.
3. `LEGACY_V5_WELCOME`: `v5_welcome_shown` is truthy and `enterprise_consent_shown` is absent. `_check_consent` backfills `enterprise_consent_shown: true` atomically under `.config.lease` when available. During holdout sampling it allows the hook and leaves the file alone.
4. `CONSENTED`: `enterprise_consent_shown` is truthy. All hooks run.
5. `OPTED_OUT`: `enterprise_consent_shown` is explicitly `false` (or `v5_welcome_shown` is `false` with `enterprise_consent_shown` absent). All non-exempt hooks exit 0 silently; only exempt bootstrap commands (`ensure-health`, `consent`, `v5`) and bootstrap runners (`sessionstart_runner`, `userpromptsubmit_runner` in harness mode) are allowed past `run.py` so the user can re-enable or bootstrap cleanly.
6. `HOST_DISABLED`: `settings.json` has `enabledPlugins["<name>@<marketplace>"] === false`. `run.py` returns 0 before consent or dispatch.
7. `COWORK_STAND_DOWN`: Cowork plugin copy running on desktop host where standard plugin or script-install hooks are present. `run.py` returns 0 immediately.
8. `CORRUPT_UNREADABLE`: `config.json` fails `OSError` or `JSONDecodeError`. Fail-open (`True`).

## Transitions

| From | Event / Trigger | Guard | Action | To |
|---|---|---|---|---|
| `UNINITIALIZED_NO_FILE` | `ensure-health` (`SessionStart` / `UserPromptSubmit`) | Not opted out | Writes `v5_welcome_shown` and `enterprise_consent_shown: true` | `CONSENTED` |
| `UNINITIALIZED_NO_FILE` | Any non-consent config writer | Flag written before bootstrap | Creates `config.json` without consent keys | `BOOTSTRAP_RACE_WINDOW` |
| `BOOTSTRAP_RACE_WINDOW` | `ensure-health` or `consent --grant` | - | Writes `enterprise_consent_shown: true` | `CONSENTED` |
| `LEGACY_V5_WELCOME` | Any hook through `run.py` | Outside holdout, lease acquired, and fresh read still shows legacy consent | Atomically publish `enterprise_consent_shown: true` | `CONSENTED` |
| `CONSENTED` / `LEGACY_V5_WELCOME` / `BOOTSTRAP_RACE_WINDOW` | `measure.py consent --reset` | User CLI | Writes `enterprise_consent_shown: false` | `OPTED_OUT` |
| `OPTED_OUT` | Any non-exempt hook | `not is_exempt` | `run.py` returns 0 immediately | `OPTED_OUT` |
| `OPTED_OUT` | `measure.py consent --grant` | User CLI | Writes `enterprise_consent_shown: true` | `CONSENTED` |
| Any | Host sets `enabledPlugins[key] = false` | `_plugin_disabled_by_host() == True` | `run.py` returns 0 before consent check | `HOST_DISABLED` |

## State Diagram

```mermaid
stateDiagram-v2
    [*] --> UNINITIALIZED_NO_FILE
    [*] --> LEGACY_V5_WELCOME: "existing config from v5 has only the welcome flag"
    UNINITIALIZED_NO_FILE --> BOOTSTRAP_RACE_WINDOW: "non-consent flag write"
    UNINITIALIZED_NO_FILE --> CONSENTED: "ensure-health or consent --grant"
    BOOTSTRAP_RACE_WINDOW --> CONSENTED: "ensure-health or consent --grant"
    LEGACY_V5_WELCOME --> CONSENTED: "run._check_consent backfill"
    LEGACY_V5_WELCOME --> LEGACY_V5_WELCOME: "sampling, contention or write failure leaves legacy config intact"
    LEGACY_V5_WELCOME --> OPTED_OUT: "consent --reset"
    CONSENTED --> OPTED_OUT: "consent --reset"
    BOOTSTRAP_RACE_WINDOW --> OPTED_OUT: "consent --reset"
    OPTED_OUT --> CONSENTED: "consent --grant"
    CONSENTED --> HOST_DISABLED: "enabledPlugins[key]=false"
    HOST_DISABLED --> CONSENTED: "enabledPlugins[key]=true"
```

## Invariants
- **I-CG1 (Explicit opt-out never backfilled away)**: If `enterprise_consent_shown` is present and `false`, `v5_welcome_shown: true` must NEVER overwrite it back to `true`.
- **I-CG2 (No bootstrap deadlock)**: `ensure-health`, `consent`, `v5`, `sessionstart_runner.py`, and `userpromptsubmit_runner.py` remain exempt at `run.py` (except holdout passive recording), and the runners isolate per-subcommand consent internally.
- **I-CG3 (Identity-checked `CLAUDE_PLUGIN_DATA`)**: `run._check_consent` validates `CLAUDE_PLUGIN_DATA` via `plugin_env.resolve_claude_plugin_data_env()`; a foreign plugin's leaked env value falls through to the legacy chain and is never trusted raw.
- **I-CG4 (Symlink refusal)**: A symlinked `config.json` is never read or written by `_check_consent` or `_own_runtime_choice`.
- **I-CG5 (Holdout purity)**: When `_sampling()` is True, `_check_consent` performs no legacy backfill write to `config.json`.
- **I-CG6 (No stderr pollution)**: Unexpected errors in `_check_consent` append to `consent_diagnostics.log` (256 KB cap), never stderr.

## Crash Behavior at Each Write Step
1. **Crash during legacy backfill temp write in `run._check_consent`**: `codex_io.atomic_write` attempts file sync before replacement and directory sync afterward (**D14**). On caught failure it removes its temp file. If the legacy file survives, the next eligible hook can retry.
2. **Crash during `consent_diagnostics.log` truncation**: Truncation reads last 256 KB and calls `path.write_bytes(data)` directly (non-atomic, diagnostic log only).
3. **Crash during `ensure-health` bootstrap**: In `userpromptsubmit_runner.py`, `_sub_ensure_health` unlinks its `once-ensure-health-<sid>.json` marker on exception so the next prompt retries.

## Concurrency Behavior
- **Concurrent legacy backfill and config writer**: Backfill attempts the same `.config.lease` as flag writers with zero wait. A fresh read honors an opt-out that committed after the initial read. Backfill publishes only with the lease, and checks the input bytes again before replacement.
- **Two sessions**: Consent is per-install (`config.json`), shared across all sessions under that runtime/plugin identity.

## Lifecycle Events
- **`/clear` & compaction**: Untouched; consent persists across sessions.
- **`SessionEnd`**: Untouched; when `OPTED_OUT`, `stop_runner.py` is blocked by `run.py`.
- **`uninstall`**: `cleanup` leaves `config.json` in place by design; manual purge deletes `config.json` and returns to `UNINITIALIZED_NO_FILE`.

## Recovery
Run `python3 measure.py consent --grant` to restore `CONSENTED`, or `python3 measure.py consent --reset` to opt out cleanly. Corrupt `config.json` fails open on read.

## Defects & Verification
- Verified by [test_state_machine_consent_gate.py](../../tests/test_state_machine_consent_gate.py).
- **Concurrent opt-out**: `test_legacy_backfill_preserves_concurrent_opt_out` verifies that an opt-out published after the initial read blocks the hook and stays on disk.
- **D5 (FIXED)**: `_write_config_flag` fails closed on corrupt JSON / invalid UTF-8 without clobbering `config.json`.
- **D14 (FIXED)**: `run._check_consent` legacy backfill now `os.fsync`s the temp file and parent directory around `os.replace`.
