# Codex Bridge State (`bridge-codex`)

## Overview & Storage
- **Owner modules**: `skills/token-optimizer/scripts/codex_hook_bridge.py`, `skills/token-optimizer/scripts/codex_io.py`, `skills/token-optimizer/scripts/codex_install.py`, `skills/token-optimizer/scripts/codex_compact_prompt.py`, `skills/token-optimizer/scripts/codex_state.py`, `skills/token-optimizer/scripts/codex_log_index.py`, `skills/token-optimizer/scripts/codex_statusline.py`.
- **File path patterns**:
  - Subagent open-count log: `<QUALITY_CACHE_DIR>/codex-subagents-<safe_sid>.jsonl` (0o600, `O_WRONLY|O_CREAT|O_APPEND`, JSONL `{"event": "start"|"stop", "ts": ...}`).
  - Codex config & lock: `<CODEX_HOME>/config.toml`, `<CODEX_HOME>/.codex-config.lease` (`LeaseLock`, `acquire_timeout=0.05`, `cohort_throttle=False`, `reclaim_released=True`).
  - Codex hooks & provenance: `<CODEX_HOME>/hooks.json`, `<CODEX_HOME>/token-optimizer/hook_provenance.json`.
  - Compact prompt file: `<CODEX_HOME>/token-optimizer/codex-compact-prompt.md`.
  - Log index DB: `<SNAPSHOT_DIR>/codex-log-index.db`.
  - Diagnostics: `<SNAPSHOT_DIR>/hook-status.json`.
- **Writers**: `codex_hook_bridge._record_subagent_event`, `codex_io.edit_install_config`, `codex_install`, `codex_log_index`.
- **Readers**: `codex_hook_bridge._open_subagent_count`, `codex_doctor`, `codex_state`.
- **Hooks touching it**: Codex `SessionStart`, `UserPromptSubmit`, `SubagentStart`, `SubagentStop`.

### Subagent count cache

The bridge and fast dispatcher use `hook_state_markers.subagent_count_incremental` with a `.state.json` sidecar derived from the subagent log path. It atomically caches the file identity, byte offset through the last complete line and start/stop totals. Rotation, truncation or unreadable cache state triggers a rescan. The bridge falls back to recounting start and stop rows when the incremental path fails.

## States
### 1. Subagent Sprawl Tracker (`codex-subagents-<sid>.jsonl`)
1. `ZERO_OPEN`: File absent or `max(0, starts - stops) == 0`.
2. `BELOW_THRESHOLD`: `0 < open_count < 8` (`_SUBAGENT_SPRAWL_THRESHOLD = 8`); hooks stay silent.
3. `SPRAWL_ALERTING`: `open_count >= 8`; every `SubagentStart` emits a sprawl nudge in `hookSpecificOutput.additionalContext`.

### 2. Managed `config.toml` Edit (`codex_io.edit_install_config`)
1. `UNCONFIGURED`: `config.toml` absent or lacks Token Optimizer managed blocks.
2. `LOCKED_VERIFIED`: `.codex-config.lease` held, `read_install_config` parsed valid UTF-8 TOML (refuses symlinks), `check_managed_edit` proved zero unrelated keys changed, `before_replace=unchanged` identity check passed.
3. `INSTALLED`: Managed compact-prompt and/or `[tui]` status-line blocks present and verified by readback.
4. `REFUSED`: Symlinked `config.toml`, unparseable TOML, lock busy, concurrent identity drift, or unrelated key mutation -> raises `ValueError` and rolls back newly staged prompt file if unchanged.

## Transitions

| From | Event / Trigger | Guard | Action | To |
|---|---|---|---|---|
| `ZERO_OPEN` / `BELOW_THRESHOLD` | `SubagentStart` | `O_APPEND` write succeeds | Append `{"event": "start", "ts": now}` | `BELOW_THRESHOLD` or `SPRAWL_ALERTING` |
| `SPRAWL_ALERTING` | `SubagentStart` | `open_count >= 8` | Append `start`, emit `SubagentStart` `additionalContext` nudge | `SPRAWL_ALERTING` |
| `BELOW_THRESHOLD` / `SPRAWL_ALERTING` | `SubagentStop` | `O_APPEND` write succeeds | Append `{"event": "stop", "ts": now}`, emit nothing | `ZERO_OPEN` / `BELOW_THRESHOLD` / `SPRAWL_ALERTING` |
| `UNCONFIGURED` | `codex-install` (`edit_install_config`) | Lease held, valid TOML, `check_managed_edit` passes, `unchanged()` holds | `atomic_write` preserving mode + CRLF, verify readback | `INSTALLED` |
| `INSTALLED` | `codex-install --uninstall` | Lease held, `check_managed_edit(..., uninstall=True)` passes | Strip managed blocks, restore commented user `[tui]` keys | `UNCONFIGURED` |

## State Diagram

```mermaid
stateDiagram-v2
    [*] --> ZERO_OPEN
    ZERO_OPEN --> BELOW_THRESHOLD: "SubagentStart [1..7 open]"
    BELOW_THRESHOLD --> SPRAWL_ALERTING: "SubagentStart [open >= 8 -> nudge]"
    SPRAWL_ALERTING --> SPRAWL_ALERTING: "SubagentStart [nudge]"
    SPRAWL_ALERTING --> BELOW_THRESHOLD: "SubagentStop [open < 8]"
    BELOW_THRESHOLD --> ZERO_OPEN: "SubagentStop [open == 0]"
```

## Invariants
- **I-BX1 (Non-negative open count)**: `_open_subagent_count` clamps at `max(0, starts - stops)` so extra or replayed `SubagentStop` events never drive the count negative.
- **I-BX2 (Torn-line resilience)**: `_open_subagent_count` skips malformed JSON lines rather than crashing.
- **I-BX3 (Filename length and character safety)**: `_subagent_log_path` sanitizes `session_id` and caps at 128 chars, preventing OS `ENAMETOOLONG` or path traversal.
- **I-BX4 (Zero unrelated `config.toml` drift)**: `codex_io.check_managed_edit` parses `before` and `after` TOML and raises `ValueError` if any key outside `expected` changed.
- **I-BX5 (Symlink confinement)**: `validate_codex_path` and `ensure_codex_child` reject paths escaping `CODEX_HOME` and symlinks pointing outside `$HOME`; `read_install_config` refuses symlinked `config.toml`.
- **I-BX6 (CRLF preservation)**: `read_config_text` + `atomic_write(..., crlf=crlf)` preserves Windows `\r\n` line endings across install/uninstall.
- **I-BX7 (Codex SessionStart envelope contract)**: `_emit_additional_context` never double-wraps an existing `hookSpecificOutput` JSON object.

## Crash Behavior at Each Write Step
1. **Crash during `_record_subagent_event`**: Single small `O_APPEND` `os.write` is atomic on local POSIX filesystems; any partial line is ignored by `_open_subagent_count`.
2. **Crash during `codex_io.atomic_write` before `os.replace`**: Temp `.config.toml.<rand>` is unlinked in `except BaseException` (or orphaned on SIGKILL); `config.toml` untouched. `codex_io.atomic_write` flushes and `os.fsync`s the temp file before `os.replace` and `os.fsync`s the parent directory after rename (**Fixed in D14**).
3. **Crash during `edit_install_config` after `prepare()` creates prompt file, before `config.toml` replace**: `rollback()` removes the prepared file only if `unchanged()` still holds and no competing config references it.

## Concurrency Behavior
- **Two concurrent `SubagentStart`/`SubagentStop` hooks**: `O_APPEND` writes serialize in the kernel inode lock without lost updates (unlike read-modify-write counters).
- **Concurrent `config.toml` edits (installer vs. dashboard toggle)**: Serialized by `.codex-config.lease` plus pre-replace `before_replace=unchanged` identity verification.

## Lifecycle Events
- **`/clear`**: Codex `SessionStart(source=clear)` calls `compact_restore(new_session_only=True)`.
- **Compaction / Resume**: Codex `SessionStart(source=resume)` calls `compact_restore(is_compact=True)` when a matching 24h checkpoint exists.
- **`SessionEnd`**: Subagent log ages out with `QUALITY_CACHE_DIR`; `codex_state.subagent_costs()` reads authoritative `thread_spawn_edges` SQLite table.
- **`uninstall`**: `TOKEN_OPTIMIZER_RUNTIME=codex python3 measure.py codex-install --uninstall` strips hooks from `hooks.json`, removes managed blocks from `config.toml`, and removes `codex-compact-prompt.md`; `~/.codex/token-optimizer` data is preserved until manual purge.

## Recovery
Delete `codex-subagents-<sid>.jsonl` to reset the live sprawl counter. Corrupt `config.toml` is left untouched with a loud `ValueError` for manual repair.

## Defects & Verification
- Verified by [test_state_machine_bridge_codex.py](../../tests/test_state_machine_bridge_codex.py).
- **D14 (FIXED)**: `codex_io.atomic_write` now `os.fsync`s the temp file and parent directory around `os.replace`.
