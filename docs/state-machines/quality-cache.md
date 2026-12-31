# Quality-Cache Throttle, Score Sidecar & Once-Per-Session Markers (`quality-cache`)

## Overview & Storage
- **Owner modules**: `skills/token-optimizer/scripts/quality_cache_gate.py`, `skills/token-optimizer/scripts/_measure/quality_archive.py` (`quality_cache`, `_quality_cache_throttle_marker`, `_acquire_quality_lock`, `maybe_sweep_stale_leases`), `skills/token-optimizer/scripts/_measure/continuity.py` (`_once_per_session_marker`, `_ran_once_this_session`, `_mark_ran_this_session`), `skills/token-optimizer/scripts/context_pressure.py`, `skills/token-optimizer/scripts/quality_silence.py`.
- **File path patterns**:
  - Score sidecar: `<QUALITY_CACHE_DIR>/quality-cache-<sid>.json` (and legacy `quality-cache.json`).
  - Throttle marker: `<QUALITY_CACHE_DIR>/.quality-cache-throttle-<identity>` (where `identity` is `Path(transcript_path).stem` or sanitized `session_id`, fallback `.quality-cache-throttle`).
  - Per-cache lease lock: `<QUALITY_CACHE_DIR>/quality-cache-<sid>.qlease`. A tick that comes due while another holds it serves the old score.
  - Stale-lease sweep marker: `<QUALITY_CACHE_DIR>/.qlease-sweep-last` (24h).
  - Run-once-per-session markers: `<QUALITY_CACHE_DIR>/once-<safe_tag>-<safe_sid>.json` (tags: `ensure-health`, `quality-cache-force`, `compact-restore-new-session`).
  - Live fill, rate-limit, prompt-cache & advice sidecars: `<QUALITY_CACHE_DIR>/live-fill.json`, `<QUALITY_CACHE_DIR>/rate-limits.json`, `<QUALITY_CACHE_DIR>/prompt-cache-<sid>.json` (all atomically temp-written + renamed by `statusline.js`), `<SNAPSHOT_DIR>/compact_advice_cache.json`.
- **Writers**: `quality_archive.quality_cache`, `continuity._ran_once_this_session`, `_mark_ran_this_session`, `userpromptsubmit_runner` (unlinks `once-ensure-health-*` on failure), `statusline.js`.
- **Readers**: `quality_cache_gate._tick_due`, `posttooluse_runner`, `sessionstart_runner`, `userpromptsubmit_runner`, `stop_runner`, `statusline.js`, `context_pressure`.
- **Hooks touching it**: `SessionStart`, `UserPromptSubmit`, `PostToolUse`, `PostCompact`, `Stop`.

## States
### Throttle Gate (`quality_cache_gate.py`)
1. `MISSING_NOT_DUE`: Throttle marker absent -> `_tick_due` returns `False` (`OSError -> False`). PostToolUse exits 0 without importing `measure.py` and without parsing any transcript.
2. `THROTTLED_FRESH`: Marker mtime `< throttle_seconds` (default 120s) -> `_tick_due` returns `False`.
3. `EXPIRED_DUE`: Marker mtime `>= throttle_seconds` -> falls through to `measure.quality_cache(...)`, updates score + touches marker + piggybacks `evaluate_cohort_tripwire()`.
4. `FORCED`: `--force` (used by `SessionStart`, `PostCompact`, `UserPromptSubmit` recovery, `Stop` bootstrap) bypasses throttle and writes initial cache + throttle marker.

### Once-Per-Session Marker (`once-<tag>-<sid>.json`)
1. `UNCLAIMED`: Marker absent.
2. `CLAIMED_ATOMIC` (`--once-per-session`): Created via `O_CREAT|O_EXCL` before work (`ensure-health`, `compact-restore-new-session`), or CHECK-ONLY before work and written after non-None score (`quality-cache-force` in `userpromptsubmit_runner`/`stop_runner`).
3. `MARKED_SESSION_START` (`--once-mark`): `SessionStart` overwrites/refreshes marker without checking it, so `SessionStart` always runs on resume/compact while keeping `UserPromptSubmit` copies latched out.
4. `UNUSABLE_SID_OPEN`: Missing or `< 6`-char sanitized `session_id` maps to `None` -> fail-open (runs unguarded, preventing degenerate-ID collisions).

## Transitions

| From | Event / Trigger | Guard | Action | To |
|---|---|---|---|---|
| `MISSING_NOT_DUE` | `PostToolUse` (`--throttle-only`) | `not force` | `stat()` raises `FileNotFoundError` -> return `False`, exit 0 | `MISSING_NOT_DUE` |
| `MISSING_NOT_DUE` | `SessionStart` / `UserPromptSubmit` / `Stop` (`--force`) | Transcript exists | Acquire `.qlease`, compute score, write `quality-cache-<sid>.json` + touch throttle marker | `THROTTLED_FRESH` |
| `THROTTLED_FRESH` | `PostToolUse` within 120s | `age < throttle_seconds` | Exit 0 without importing `measure.py` | `THROTTLED_FRESH` |
| `THROTTLED_FRESH` | Clock passes 120s | `age >= throttle_seconds` | `_tick_due` returns `True` | `EXPIRED_DUE` |
| `EXPIRED_DUE` | `PostToolUse` | Acquires `.qlease` | Recompute score, update sidecar + marker, `evaluate_cohort_tripwire()` | `THROTTLED_FRESH` |
| `UNCLAIMED` | `UserPromptSubmit` (`_ran_once_this_session`) | `O_CREAT\|O_EXCL` succeeds | Write `{"ts": ms}`, return `False` (go ahead) | `CLAIMED_ATOMIC` |
| `CLAIMED_ATOMIC` | Subsequent `UserPromptSubmit` | `FileExistsError` | Return `True` (skip) | `CLAIMED_ATOMIC` |
| `CLAIMED_ATOMIC` | `ensure-health` throws in `userpromptsubmit_runner` | Exception or `< 0.1s` budget | `marker.unlink(missing_ok=True)` so next prompt retries | `UNCLAIMED` |

## State Diagram

```mermaid
stateDiagram-v2
    [*] --> MISSING_NOT_DUE
    MISSING_NOT_DUE --> MISSING_NOT_DUE: "PostToolUse --throttle-only [no import, no parse]"
    MISSING_NOT_DUE --> THROTTLED_FRESH: "SessionStart / UPS / Stop --force [write cache + marker]"
    THROTTLED_FRESH --> THROTTLED_FRESH: "PostToolUse [age < 120s]"
    THROTTLED_FRESH --> EXPIRED_DUE: "age >= 120s"
    EXPIRED_DUE --> THROTTLED_FRESH: "PostToolUse recompute + touch marker"
    THROTTLED_FRESH --> FORCED: "PostCompact or SessionStart --force"
    FORCED --> THROTTLED_FRESH: "recompute + touch marker"
```

## Invariants
- **I-QC1 (Throttle-only cache miss never parses a transcript)**: Missing marker always evaluates to `_tick_due() == False` and `measure.quality_cache(pure_time_throttle=True, force=False)` returns `None` if cache file does not exist.
- **I-QC2 (Path parity between fast gate and canonical engine)**: `quality_cache_gate._throttle_marker` computes the exact same path as `measure._quality_cache_throttle_marker`.
- **I-QC3 (Single-winner `--once-per-session` claim)**: `O_CREAT|O_EXCL` ensures at most one concurrent caller wins `_ran_once_this_session` for a valid `>= 6`-char `session_id`.
- **I-QC4 (No hard-kill deadlock for `quality-cache-force`)**: `userpromptsubmit_runner` and `stop_runner` use CHECK-ONLY before calling `quality_cache` and write `once-quality-cache-force-<sid>.json` ONLY after `score is not None`, so an `os._exit(0)` deadline kill never latches recovery dead.
- **I-QC5 (Fail-open on malformed stdin payload)**: Non-string `transcript_path`/`session_id` coerced via `_coerce_str` so `quality_cache_gate` never crashes.
- **I-QC6 (Bounded transcript scan on UserPromptSubmit)**: `_bounded_quality_cache` caps refresh scans at 48 MiB (`_SCAN_MAX_BYTES_DEFAULT`) and remaining deadline minus 1.5s; bootstrap scans (missing cache) are time-bounded only, never byte-capped.
- **I-QC7 (A refresh remembers)**: A refresh builds a new record, then carries every field in `hook_state_markers.QUALITY_CARRY_KEYS` from the old one: warning and nudge counts, and what each automatic save leaves (bands, thresholds, milestones, edit marker, cooldown clock). So each quality, progressive and milestone save happens once per session, an edit batch once per batch, and any two are a cooldown apart (`TOKEN_OPTIMIZER_CHECKPOINT_COOLDOWN_SECONDS`, 90). A compaction restarts the edit count, and the marker with it. See `tests/test_state_machine_quality_cache.py::test_every_field_a_save_leaves_is_carried`.
- **I-QC8 (A session only touches its own cache)**: `_current_jsonl_for_hook` answers a session id with that session's transcript or with nothing. A new session without a transcript refreshes, warns about and saves nothing. Only a call without a usable id takes the newest transcript (on Codex the invoking thread's). `tests/test_hook_routes_agree.py::test_a_prompt_in_a_new_session_leaves_the_other_sessions_alone`

## Crash Behavior at Each Write Step
1. **Crash during `quality_cache` computation under `.qlease`**: Lease expires after deadline/10s and is reclaimed or swept after 1h by `_sweep_stale_leases`.
2. **Crash during `_ran_once_this_session` after `O_CREAT|O_EXCL`, before JSON write**: Empty file still exists (blocks duplicate run); `ensure-health` unlinks on caught failure; `quality-cache-force` writes only after success.
3. **Crash during `quality-cache-<sid>.json` atomic write**: Temp file unlinked or orphaned; prior valid score remains readable by `statusline.js`.

## Concurrency Behavior
- **Two sessions**: Separate `quality-cache-<sid>.json`, `.quality-cache-throttle-<id>`, `.qlease`, and `once-*-<sid>.json` files.
- **Two hooks in same session** (e.g., `verbosity-steer` and `quality-cache`): Share `.qlease` (`verbosity-steer` acquires with `acquire_timeout=0, reclaim_released=True` and skips if busy).

## Lifecycle Events
- **`/clear`**: `SessionStart(source=clear)` refreshes quality cache and `--once-mark` markers.
- **Compaction**: `PostCompact` and `SessionStart(source=compact)` run `quality-cache --force`.
- **`SessionEnd`**: Flush worker runs `_cleanup_quality_cache()` for retention enforcement.
- **`uninstall`**: `cleanup` preserves quality-cache files by design; full wipe removes `~/.claude/token-optimizer` and `plugins/data/token-optimizer-*`.

## Recovery
Missing cache self-bootstraps on next `SessionStart`, `UserPromptSubmit`, or `Stop`. Stale `.qlease` tombstones are swept every 24h by `maybe_sweep_stale_leases`. Deleting `quality-cache-<sid>.json` and `.quality-cache-throttle-<id>` forces a clean rebuild on the next `--force` event.

## Defects & Verification
- Verified by [test_state_machine_quality_cache.py](../../tests/test_state_machine_quality_cache.py).
