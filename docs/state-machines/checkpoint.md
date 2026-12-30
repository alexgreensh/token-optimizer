# Checkpoint Capture, Restore & Retention (`checkpoint`)

## Overview & Storage
- **Owner modules**: `skills/token-optimizer/scripts/_measure/continuity.py` (`compact_capture`, `compact_restore`, `checkpoint_trigger`, `_order_checkpoints_for_restore`, `_checkpoint_has_restorable_body`, `_write_resumable_flag`, `_clear_resumable_flag`, `_resume_block_already_injected`, `_clear_resume_dedup_markers`, `_cleanup_checkpoints`, `_rotate_checkpoint_events`), `skills/token-optimizer/scripts/_measure/quality_archive.py` (`_write_checkpoint_atomic`, `_append_checkpoint_event`), `skills/token-optimizer/scripts/_measure/checkpoint_retention.py`, `skills/token-optimizer/scripts/checkpoint_state.py`.
- **File path patterns**:
  - Markdown checkpoint: `<CHECKPOINT_DIR>/<sid>-<YYYYMMDD-HHMMSS>[-<trigger>].md` (0o600, atomic `mkstemp` + `os.replace`).
  - Launch project pin: `<QUALITY_CACHE_DIR>/session-project-<safe_sid>.json` (`context_delivery`). Unbound, then pinned to the folder the session began in. Never rewritten, so a later `cd` cannot move the session to another project. With an unreadable pin the transcript's own folder is used, then the one in the hook's input.
  - Hint window: `<QUALITY_CACHE_DIR>/hint-window-<safe_sid>.json` (`context_delivery`). Absent, open for the first prompts (2 by default, 5 at most), then closed. `/clear` and compaction open it again under a higher epoch. A damaged file counts as closed. Asking to resume works with the window closed.
  - Hints already shown: `<QUALITY_CACHE_DIR>/continuity-hints-<safe_sid>.json` (`hook_continuity`). One entry per earlier session and kind; `/clear` and compaction clear it.
  - Broken pattern warning: `redact-warning-<hash>.flag` (`credential_patterns`). Set when the warning about one version of the user's pattern file was shown; a changed file has a new hash and warns again. A file that cannot be read is named by its path and error instead.
  - JSON sidecar: `<CHECKPOINT_DIR>/<sid>-<YYYYMMDD-HHMMSS>[-<trigger>].json`.
  - Resumable UI flag: `<QUALITY_CACHE_DIR>/resumable-<safe_sid>.json` (temp: `.json.tmp`).
  - Telemetry ledger: `<SNAPSHOT_DIR>/checkpoint-events.jsonl` (rotated by `_rotate_checkpoint_events`).
  - Resume dedup markers: `<QUALITY_CACHE_DIR>/resume-dedup-<safe_sid>.json` and `once-resume-<hash>-<safe_sid>.json` (cleared on `/clear` and compaction).
  - Run-once new-session pointer marker: `<QUALITY_CACHE_DIR>/once-compact-restore-new-session-<safe_sid>.json`.
  - Fast capture cursor `<SNAPSHOT_DIR>/session-store/<safe_sid>.cp_cursor.json` (suffix `.cp_cursor.json`) stores incremental transcript state redacted before publication by `hook_checkpoint_fast`.
  - `quality_archive` checks the existence of `durable-memory.json` (or `TO_EXTERNAL_MEMORY_MARKER`) for external memory ownership. Its explicit `jsonl_trim --apply` path writes `.trimmed.jsonl` with original trimmed content.
  - `credential_patterns` manages `redact-patterns.json`, `redact-patterns-status.json` and `redact-probe-cache.json`. Fast checkpoint capture reads the custom patterns before persisting transcript-derived state.
- **Writers**: `compact_capture`, `checkpoint_trigger`, `_write_resumable_flag`, `_clear_resumable_flag`, `_clear_resume_dedup_markers`, `_cleanup_checkpoints`, `_rotate_checkpoint_events`.
- **Readers**: `compact_restore`, `_continuity_prompt_hint`, `list_checkpoints`, `_best_checkpoint_for_session`, `cold_guard._checkpoint_saved`, dashboard band.
- **Hooks touching it**: `PreToolUse:Agent|Task` (`pre-fanout`), `PreCompact` (`--trigger auto`), `Stop` (`--trigger stop`), `StopFailure` (`--trigger stop-failure`), `SessionStart` (`--compact`, `--new-session-only`), `UserPromptSubmit` (`prompt-continuity`, `--new-session-only`).

## States
### Checkpoint Artifact
1. `NONE`: No checkpoint exists for session.
2. `SKIPPED_UNSAFE`: `transcript_path` failed confinement (`_confine_transcript_path` returned `None`) OR redaction config is broken (`None` returned, nothing written, skip notice emitted).
3. `PLACEHOLDER`: Non-Codex capture with no transcript writes minimal placeholder ("No transcript data available"); never passes `_checkpoint_has_restorable_body`. (Codex writes NO file and records reason in `hook-status.json`.)
4. `CAPTURED_RESTORABLE`: Valid redacted markdown with `## ` sections and/or non-empty JSON sidecar; passes `_checkpoint_has_restorable_body`.
5. `RESTORED_INJECTED`: Selected by `_order_checkpoints_for_restore`, merged with earlier context (`_merge_earlier_checkpoint_context`), emitted in `SessionStart` (`compact` or `startup`) or `UserPromptSubmit`, and dedup-marked.
6. `PRUNED`: Removed by `_cleanup_checkpoints` under age (`days`), total count (`total_max`), or per-session cap (`per_session`).

### Resumable UI Flag (`resumable-<sid>.json`)
- `ABSENT` <-> `PRESENT_RELEVANT` (`{"checkpoint": ..., "ts": ..., "relevant": true|false}`) -> `CLEARED`.

## Transitions

| From | Event / Trigger | Guard | Action | To |
|---|---|---|---|---|
| `NONE` | `compact_capture(transcript_path, sid, trigger)` | Path fails confinement or redactor broken | Write nothing, return `None` | `SKIPPED_UNSAFE` |
| `NONE` | `compact_capture` (non-Codex, no transcript) | `detect_runtime() != "codex"` | Write placeholder atomically | `PLACEHOLDER` |
| `NONE` / `CAPTURED_RESTORABLE` | `compact_capture` (valid transcript) | Redaction succeeds, `_sanitize_trigger` applied | Drain session-store spool (`drain_for_read`), build redacted sections, atomic write `.md` + `.json`, append `checkpoint-events.jsonl` | `CAPTURED_RESTORABLE` |
| `CAPTURED_RESTORABLE` | `SessionStart(source=compact)` | `_checkpoint_has_restorable_body == True` | Emit merged checkpoint into `additionalContext` (runs on EVERY compaction, no once-marker) | `RESTORED_INJECTED` |
| `CAPTURED_RESTORABLE` | `SessionStart(source=startup)` | Relevant checkpoint for cwd/project | Emit cross-session pointer once (`once-compact-restore-new-session-<sid>.json`), update `resumable-<sid>.json` | `RESTORED_INJECTED` |
| `RESTORED_INJECTED` | `/clear` or compaction (`_clear_resume_dedup_markers`) | `SessionStart(clear\|compact)` | Unlink resume dedup markers so post-reset prompt can re-receive relevant continuity | `CAPTURED_RESTORABLE` |
| `CAPTURED_RESTORABLE` / `PLACEHOLDER` | `_cleanup_checkpoints()` | Exceeds age, per-session, or total cap | Unlink oldest `.md` + paired `.json` | `PRUNED` |

## State Diagram

```mermaid
stateDiagram-v2
    [*] --> NONE
    NONE --> SKIPPED_UNSAFE: "unconfined path or broken redactor"
    NONE --> PLACEHOLDER: "non-Codex without transcript"
    NONE --> CAPTURED_RESTORABLE: "compact_capture [redacted atomic write]"
    CAPTURED_RESTORABLE --> CAPTURED_RESTORABLE: "subsequent capture [new ts or trigger]"
    CAPTURED_RESTORABLE --> RESTORED_INJECTED: "compact_restore [restorable body verified]"
    RESTORED_INJECTED --> CAPTURED_RESTORABLE: "/clear or compact clears resume dedup"
    CAPTURED_RESTORABLE --> PRUNED: "_cleanup_checkpoints [age/count cap]"
    PLACEHOLDER --> PRUNED: "_cleanup_checkpoints"
    PRUNED --> [*]: "checkpoint removed"
    SKIPPED_UNSAFE --> [*]: "capture returns without publication"
```

## Invariants
- **I-CP1 (Placeholders never outrank real state)**: `_order_checkpoints_for_restore` filters out any file failing `_checkpoint_has_restorable_body`, so placeholders are never restored.
- **I-CP2 (Redaction fail-closed)**: If redaction patterns are broken/unusable, `compact_capture` writes nothing and returns `None`.
- **I-CP3 (Confinement of hook-supplied transcript paths)**: An unconfined `transcript_path` returns `None` and never falls through to transcript inference (only internal `_trusted_transcript` bypasses).
- **I-CP4 (Sanitized trigger naming)**: `_sanitize_trigger` constrains trigger suffix to safe characters (fallback `auto`), preventing path traversal.
- **I-CP5 (Atomic checkpoint publish)**: `_write_checkpoint_atomic` writes via `mkstemp` + `os.replace`.
- **I-CP6 (Unique temp file for resumable flag)**: `_write_resumable_flag` stages writes via `tempfile.mkstemp` in `QUALITY_CACHE_DIR` before `Path.replace`, avoiding fixed temp collisions. (**Fixed in D6.**)
- **I-CP7 (Recorded results only)**: An agent is `[finished]` or `[failed]` only from its own result; without one it is `[no result yet]` and is never folded into "completed agents". An error is resolved only when a later result shows it; otherwise it reads `tried, not confirmed`.
- **I-CP8 (Nothing dropped silently)**: Rules and open items that do not fit are counted in the save (`user_constraints_left_out`, `requirements_left_out` in the sidecar) and announced in the restore. A continuation line is dropped only when the restore already says it.
- **I-CP9 (Own work first)**: A resume phrase in a session with work of its own does not bring in another session, unless the prompt names one. Paths outside the project are withheld from a save this project owns; they do not disqualify it.
- **I-CP10 ("continue" stays home)**: Resume wording in a session that already has work of its own (a tool call, a compaction, or more prompts than the hint window) never brings in another session, by resume or by topic hint. It does so only when the prompt names a session id or says "last session" and the like, or when the session is fresh.

## Crash Behavior at Each Write Step
1. **Crash during `_write_checkpoint_atomic` before `os.replace`**: Temp file unlinked or orphaned; no torn `.md` published. Temp file and parent dir are `os.fsync`ed around `os.replace` (**Fixed in D14**).
2. **Crash between `.md` write and `.json` sidecar write**: Restore handles missing/corrupt sidecar gracefully by checking `## ` sections in `.md`.
3. **Crash during `_write_resumable_flag`**: Unique `mkstemp` temp file is unlinked in `finally` (**Fixed in D6**); flag is advisory UI only.

## Concurrency Behavior
- **Two sessions**: Disjoint `<sid>-*` filenames.
- **Two captures for one session in same second with same trigger**: Atomic `os.replace` on `<sid>-<ts>[-trigger].md` leaves one complete file with equivalent tail state; different triggers use distinct suffixes.
- **Concurrent `_write_resumable_flag`**: Each writer stages to its own `mkstemp` temp file before atomic `Path.replace` (**Fixed in D6**).

## Lifecycle Events
- **`/clear`**: `SessionStart(source=clear)` clears resume dedup markers (`_clear_resume_dedup_markers`) and does NOT auto-restore (deliberate fresh start).
- **Compaction**: `PreCompact` runs async `compact-capture --trigger auto`; `SessionStart(source=compact)` restores in-place and clears resume dedup markers.
- **`SessionEnd`**: `Stop` captures `--trigger stop`; flush worker rotates `checkpoint-events.jsonl`.
- **`uninstall`**: `cleanup` preserves `checkpoints/` by design; full wipe removes `~/.claude/token-optimizer`.

## Recovery
Corrupt checkpoints fail `_checkpoint_has_restorable_body` and are skipped in favor of earlier valid checkpoints. `resumable-<sid>.json` is non-authoritative and safe to delete.

## Defects & Verification
- **D6 (FIXED)**: `_write_resumable_flag` now uses `tempfile.mkstemp` + `Path.replace` with `finally` cleanup. Verified by passing regression test `test_defect_d6_resumable_flag_uses_fixed_shared_temp_file` in [test_state_machine_checkpoint.py](../../tests/test_state_machine_checkpoint.py).
- **D14 (FIXED)**: `_write_checkpoint_atomic` now `os.fsync`s temp file and parent dir around `os.replace`.
