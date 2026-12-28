# Token Optimizer state machines

This is the single source of truth for every explicit and implicit state machine in
Token Optimizer: the states, the invariants, and the transition tables. It lives next to
`docs/METHODOLOGY.md` (which owns every savings number) and follows the same rule:

**If code and this document disagree, one of them is a bug. Change both in the same commit.**

Function names point into `skills/token-optimizer/scripts/` (the canonical tree; the
`plugins/` and `cowork/` mirrors are byte-identical copies enforced by
`scripts/check-mirror-sync.sh`). State machines are listed with the storage that carries
their state, because in this codebase the state usually *is* a file, a marker, or a
database row observed by the next short-lived hook process.

Grounding: every machine below was read at pin `86d9374b` (v5.13.66). Reachability claims
about invalid states are backed by an executable reproduction or an existing test; anything
else is labeled *hypothesis*.

---

## 0. Coverage and limits

Inventoried in full (states, invariants, transitions below):

| # | Machine | Primary code | State storage |
|---|---------|--------------|---------------|
| 1 | Hook process lifetime | `hook_runtime.py` (`HookDeadline`, entry budgets) | process + watchdog thread |
| 2 | LeaseLock pathname machine | `hook_runtime.py` (`LeaseLock`) | `<name>` hard link + `.<name>.candidate-*` + `.<name>.reclaim-*` |
| 3 | Stale-lease sweeper | `hook_runtime.py` (`_sweep_stale_leases`) | quality-cache dir |
| 4 | Tool-result archive | `archive_result.py` | `tool-archive/<sid>/`, `.locks/`, `manifest.jsonl`, `.active` |
| 5 | Session-end flush | `_measure/lifecycle.py` | `.session-end-flush.lock/`, `.last-session-end-refresh`, `.initial-backfill-*` |
| 6 | Dashboard regeneration | `_measure/lifecycle.py`, `_measure/dashboard.py` | `dashboard.hook.backoff`, heal-pid marker, build flock |
| 7 | Checkpoint capture/restore | `_measure/continuity.py`, `checkpoint_state.py` | `checkpoints/<sid>-<ts>[-trigger].md(.json)`, `resumable-<sid>.json`, `once-<tag>-<sid>.json` |
| 8 | Context-reset coordination | `session_store.py`, `read_cache.py`, `refetch_guard.py` | session DB + `.context-reset-<sid>` marker |
| 9 | Session store | `session_store.py` | per-session SQLite (WAL) |
| 10 | Read cache | `read_cache.py` | `file_reads`, `cached_content`, mode config |
| 11 | Re-fetch guard | `refetch_guard.py`, `refetch_fingerprint.py` | archive manifest + reset marker |
| 12 | Thrash guard | `thrash_guard.py` | `command_run_streaks` rows |
| 13 | Quality-cache throttle | `quality_cache_gate.py`, `_measure/quality_archive.py` | throttle marker, `.qlease`, sweep markers |
| 14 | Keep-warm consent | `_measure/cache_policy.py` | `config.json` flag |
| 15 | Keep-warm tripwire | `_measure/cache_policy.py` | tripwire sidecar + lease |
| 16 | Keep-warm arm records | `_measure/cache_policy.py` | keepwarm sidecar JSONL |
| 17 | Settings.json writes | `_measure/lifecycle.py` | `.settings.lease` + file identity |
| 18 | Usage accounting | `_measure/sessions.py` | trends.db request map, rebuild flags |
| 19 | Facade initialization | `_measure/_compat.py`, `measure.py` | `sys.modules['measure']`, provider bindings |
| 20 | Desktop cache clock | `desktop/token-optimizer-desktop/src/clock.ts` | in-memory `ClockState` |
| 20a | Tools loaded on demand | `_measure/tool_loading.py`, `desktop/token-optimizer-desktop/src/tool-loading.ts` | `tool-loading.json`, `tool-loading-receipts/`, trends.db `tool_loading_sessions` + savings rows |
| 20b | Shared session listings | `desktop/token-optimizer-desktop/src/prefix.ts`, `_measure/shared_prefix_savings.py` | module store `shared-prefix`, savings rows |
| 20c | Prompt-guess pause | `desktop/token-optimizer-desktop/src/suggestions.ts`, `_measure/suggestion_savings.py` | module store, savings rows |
| 20d | Skill-list hold | `desktop/token-optimizer-desktop/src/skill-hold.ts` | module store `skill-hold`; reads `skill-listing-policy/policy.json` |
| 20e | Shell startup errors | `shell_noise.py` | `shell-noise/<hash>.json`, savings rows |
| 20f | Lines already shown | `carry_result_shrink.py`, `carry_block_shrink.py`, `shown_lines.py` | one index file per context |
| 20g | Bash saving check | `compression_verify.py` | trends.db `compression_deliveries` |
| 20h | Skill-list policy | `skill_listing_apply.py`, `skill_listing_policy.py`, `skill_listing_settings.py` | `skill-listing-policy/policy.json`, `opt_out.json`, `skillOverrides` in `~/.claude/settings.json` |
| 20i | Upgrade correction of booked savings | `_measure/booked_correction.py`, `_measure/trim_truth.py` | trends.db `savings_voids` + `token_optimizer_meta`, `structural_trims.jsonl` |
| 20j | Shorter MCP guides | `_measure/listing_trim.py`, `desktop/token-optimizer-desktop/src/listing-trim.ts` | `listing-trim.json`, `listing-trim-receipts/`, trends.db `listing_trim_sessions` + savings rows |
| 20k | Lean restore after a compaction | `postcompact_restore.py`, `postcompact_savings.py` | `<SNAPSHOT_DIR>/postcompact-restore/<hash>.json` |
| 20k-2 | Short note after a compaction (Claude Code) | `postcompact_note.py` | `<SNAPSHOT_DIR>/postcompact-note/<session>.pending`, `.claimed` |
| 20l | Re-read ranges after a compaction | `postcompact_reread.py` | `<SNAPSHOT_DIR>/postcompact-reread/<hash>.json` |
| 20m | Queue that books session savings | `_measure/lever_materialize.py` | `session-store/lever-materialize.queue/`, trends.db `lever_materialize_receipts` |
| 20n | Cache lifetime per kind of session | `cache_ttl_cohorts.py`, `cache_ttl_launch.py` | `cache-ttl-cohorts/state.json`, `cache-ttl-cohorts/launches.json` |
| 20o | MCP cache stability | `mcp_cache_stability.py` | `mcp_stability_state.json`, savings rows |
| 20p | Setup trims | `_measure/structural_ledger.py`, `_measure/trim_truth.py` | `structural_trims.jsonl`, `prefix_history.jsonl`, `structural_baseline.json` |
| 20q | Duplicate-rule offers | `prefix_instruction_levers.py`, `instruction_audit.py`, `_measure/apply_safe.py` | `apply_safe_receipts.jsonl`, `apply-safe-backups/`, `structural_trims.jsonl` |
| 20r | Warm hook worker | `hooks/hook_client.pl`, `hooks/hook_worker.py` | `~/.cache/token-optimizer/hook-worker/`: socket, `.lock`, `.try`, `off` |
| 20s | Rows already sent | `desktop/token-optimizer-desktop/hooks/sent-rows.ts` | in memory, read from the conversation |
| 20u | Resumes logged by 5.11.4 to 5.13.0 | `_measure/lean_resume_receivers.py`, `lean_resume_carry.py` | `trends.db`: `lean_receiver_candidates`, `lean_receiver_scans`, `lean_receiver_generations` |

Inventory-only (states listed, transitions not yet tabulated here):

* Per-harness rollup bridges (`cursor_hook_bridge.py`, `grok_hook_bridge.py`,
  `antigravity_hook_bridge.py`, `hermes_hook_bridge.py`): each keeps a per-session state
  DB and a "stop rollup due" check under a stale-swept lock. Same lock family as #2.
* TS-native plugins (`openclaw/`, `opencode/`, `pi/`, `vscode-extension/`): plugin
  lifecycle and rate-window readers. Regression tests for the VS Code companion are owned
  by a separate workstream; this document records their machines but does not change them.
* `desktop/` beyond `clock.ts`: inventoried from public source only. Fixes that would
  overlap the paused desktop diagnosis workstream are out of scope here and held.

---

## 1. Hook process lifetime (`HookDeadline`)

Every hook entry point is a fresh short-lived process. `run.py` arms a `HookDeadline`
per entry from `resolve_entry_budget(module, argv)`; `arm_entry_budget` is the silent
variant. A daemon watchdog thread owns the only guaranteed-exit path.

**States:** `armed -> (completed | timed-out)`

| Event | Guard | Action | Next |
|---|---|---|---|
| `start()` | not started | records previous thread-local deadline, starts watchdog | armed |
| work finishes in budget | - | `cancel()`: sets event, joins watchdog (0.1s), restores previous deadline | completed |
| deadline fires | not cancelled | runs `on_timeout` callbacks on bounded side threads (1.0s total), emits diagnostic on a bounded thread (0.05s join), `os._exit(0)` | timed-out |
| `TOKEN_OPTIMIZER_HOOK_BUDGET_MS <= 0` | env override | no deadline armed | (unbounded) |

**Invariants**

* I1.1 The watchdog always terminates the process after the budget; the diagnostic write
  can never delay it (bounded side thread; losing the message is acceptable).
* I1.2 The "budget exceeded" diagnostic is emitted only on the timeout path.
* I1.3 `os._exit(0)` skips `finally` blocks and `LeaseLock.release()` — every lock used
  under a deadline must be reclaimable by generation (machine #2) and every leaked
  candidate must be sweepable (machine #3).
* I1.4 `remaining()` never exceeds the original budget (Windows clock granularity).
* I1.5 On-timeout callbacks are bounded and abandoned if they hang.

---

## 2. The LeaseLock pathname machine

`LeaseLock` is the one mutual-exclusion primitive: portable exclusive-create, no
platform advisory locking. Used by the settings writer, the quality cache, the tripwire,
the archive store, and the harness bridges.

**Per-pathname states:** `FREE -> HELD -> RELEASED -> (reclaimed) FREE`, plus
`MALFORMED` (unparseable owner file) handled by a parallel grace path.

Owner metadata (`_metadata`): `pid`, `nonce`, `released` (0/1), `reuse_wall`,
`created_wall`, `expires_wall` (deadline wall time, else `now + lease_seconds`).

| From | Event | Guard | Next |
|---|---|---|---|
| FREE | `acquire()` | `O_CREAT|O_EXCL` candidate write + atomic `os.link` publish | HELD (self) |
| any | `acquire()` find existing | `_reclaim_if_expired()` below, else wait with jittered backoff until `acquire_timeout` | unchanged |
| HELD | `release()` | owner nonce matches | RELEASED (single-byte `released:0->1` flip on the shared inode, candidate unlinked; canonical tombstone stays) |
| HELD | `acquire()` by other | `now > expires_wall + reclaim_grace` and claim-by-generation wins | reclaimed -> FREE |
| RELEASED | `acquire()` by other | different pid, `now <= reuse_wall`, `reclaim_released=False` | stays RELEASED (cohort throttle absorbs the herd) |
| RELEASED | `acquire()` by other | `now > reuse_wall` or caller passed `reclaim_released=True` (distinct mutation) | reclaimed -> FREE |
| MALFORMED | `acquire()` | stable across two lstats + older than `max(reclaim_grace, 0.25)` | reclaimed -> FREE |
| any | owner `created_wall > now + grace` | clock rollback: fail open, never steal | unchanged |

Reclaim is `_reclaim_path(generation, validate)`: hard-link the observed generation to a
**deterministic** claim name (`sha256(generation)[:32]`), re-validate under the pin, then
`rename` the pathname aside (a successor linked meanwhile is moved, not deleted, and is
linked back). Exactly one same-generation reclaimer wins; a process killed mid-reclaim
leaves its claim behind and future contenders fail open.

**Invariants**

* I2.1 At most one process believes it holds a given generation.
* I2.2 A lease still within `expires_wall + grace` is never taken.
* I2.3 A released lease stays reserved until `reuse_wall` for waiting-cohort callers
  (`cohort_throttle=True`, the default with `acquire_timeout>0`); writers of distinct
  mutations opt out (`cohort_throttle=False`, e.g. `archive_original`).
* I2.4 `release()` never deletes the canonical pathname (tombstone); only reclaim and
  the sweeper remove pathnames.
* I2.5 Validation failures and OS errors always resolve to "not acquired" (fail open);
  callers skip their mutation.

---

## 3. Stale-lease sweeper

`_sweep_stale_leases(directory)` is the self-healing backstop for I1.3 leaks (one-shot
sessions leave tombstones with no future contender). Throttled to once per 24h by
`_qlease_sweep_due` (`_QLEASE_SWEEP_MARKER`).

| Artifact | Removed when |
|---|---|
| `*.qlease` | parseable and `expires_wall < now - 3600s`; corrupt and `mtime < now - 86400s` |
| `.*.candidate-*`, `.*.reclaim-*`, legacy `*.qlock` | `mtime < now - 86400s` |

Archive-store-local variant (`archive_result._sweep_stale_lock_candidates`): candidates
older than 10.25s (`lease_seconds + reclaim_grace` bound), reclaim claims older than
300s. The asymmetry is load-bearing: reaping a live *candidate* is harmless (acquirer
fails open); reaping a live *claim* can let a second reclaimer win the same generation.

**Invariant** I3.1: the sweeper can never remove anything a live locker still needs;
worse case is an unnecessary failed acquire.

---

## 4. Tool-result archive (`archive_result.py`)

Per-session directory `tool-archive/<sid>/` with `<key>.json` entries, a
`manifest.jsonl` index, and an `.active` heartbeat. Locks live in `tool-archive/.locks/`
as `.{sid}.lease` LeaseLocks (`acquire_timeout=0.075`, `cohort_throttle=False`, no
deadline -> max lease 10.25s).

**Session-dir states:** `active -> inactive -> expired -> pruned`

| Event | Guard | Effect |
|---|---|---|
| any archive write | lock acquired | `.active` touched (0o600) |
| aggregate cleanup (`cleanup_old_archives`) | `.active` mtime older than 24h grace *and* no fresh writes | dir eligible for pruning |
| retention sweep | entry mtime < cutoff, or file/byte caps exceeded | oldest entries unlinked; manifest rewritten under the session lease |
| writer post-write re-check | `archive_entry_exists` | caller verifies its entry survived a concurrent prune |

**Invariants**

* I4.1 Manifest and entry set converge: `_prune_session_entries` rewrites the manifest to
  the retained set in the same lease critical section.
* I4.2 An active session's directory is never removed, only pruned entry-by-entry.
* I4.3 All writes are 0o600, redacted, capped (5MB + overshoot-then-cut after redaction).
* I4.4 Every failure path is fail-open (serve raw); a hook never blocks on the archive.

---

## 5. Session-end flush (`_measure/lifecycle.py`)

`_dispatch_session_end_flush` routes the CLI entry:

| Args / profile | Mode |
|---|---|
| `--no-defer` | inline worker (manual/tests) |
| `_remote_lean_profile()` (cloud VM) | `inline-remote`: worker bounded by the hook deadline's remainder, capped to its fair share |
| default | `_defer_session_end_flush`: detached worker (a legacy fossil hook must never run the flush inline) |

Worker critical section: mkdir lock `.session-end-flush.lock` (stale-steal at 120s) ->
`.last-session-end-refresh` throttle (2 min, touched at *attempt* time) -> initial deep
backfill (`.initial-backfill-attempts` counted *before* the bounded call, marker
`.initial-backfill-done`, max 5 attempts) -> rolling 90-day `collect_sessions` -> bounded
dashboard regen -> `_flush_capture_checkpoint` -> post-flush extensions.

**States:** `idle -> locked -> (ran | skipped-throttle | skipped-lock) -> idle`

**Invariants**

* I5.1 The backfill attempt counter increments even under `_HookTimeout`
  (BaseException), so the deep glob retires unconditionally after 5 attempts.
* I5.2 The inline-remote budget is `min(remaining - margin, cap - margin)`, floor 0.1s:
  a spent share gets a token attempt, never an overrun into the next subcommand's slice.
* I5.3 A second worker can steal a lock older than 120s; concurrent flushes are made
  safe downstream (SQLite WAL + busy timeouts, atomic dashboard writes, per-sid
  checkpoint names), not by the lock alone.
* I5.4 The refresh marker is consumed at attempt time: a timed-out flush still suppresses
  re-runs for 2 minutes (bounded staleness by design).

---

## 6. Dashboard regeneration

Two paths: bounded hook-path regen (20s budget) and detached self-heal
(`_spawn_detached_dashboard_selfheal`, unbounded `TOKEN_OPTIMIZER_INTERACTIVE=1`, fully
detached, quiet).

**Marker states:**

* `dashboard.hook.backoff`: version-stamped; backoff active only while the on-disk
  dashboard is *newer* than the marker and younger than 1h (clock-skew tolerant).
* heal-pid marker (`_DASHBOARD_HEAL_LOCK_NAME`): hook pid -> CAS-replaced by child pid
  (`_replace_dashboard_heal_pid`), so the marker always names the live rebuild owner.
* `_dashboard_selfheal_build_lock`: OS-level flock; `_dashboard_selfheal_inflight()`
  reports a running detached rebuild.

**Invariant** I6.1: a forced heal governs the write throttle only; version precedence
inside `generate_standalone_dashboard` still prevents an older build clobbering a newer
dashboard. I6.2: the detached child never re-spawns (it cannot time out) — no loop.

---

## 7. Checkpoint capture and restore (`_measure/continuity.py`)

`compact_capture` writes `checkpoints/<sid>-<yyyymmdd-hhmmss>[-trigger].md` (+ JSON
sidecar) atomically. Triggers are sanitized to a safe class (`_sanitize_trigger`,
fallback `auto`); filename stamp is local time with offset; selection and age use mtime.

**Capture decision tree:**

| Input | Result |
|---|---|
| `transcript_path` fails confinement | `None` (a forged hook path never falls through to inference) |
| no path + session id | `_current_jsonl_for_hook(session_id)` (identity before inference) |
| Codex, no transcript | no file; `hook_status` records why (#278) |
| non-Codex, no transcript | minimal placeholder ("No transcript data available") |
| redaction config broken | `None` (nothing written) |

**Restore selection:** `_order_checkpoints_for_restore` sorts by recency and keeps only
checkpoints with a restorable body (`## ` sections or a parseable non-empty sidecar) —
placeholders never outrank real state. `_checkpoint_restore_recovery_tokens` floors the
token estimate; older checkpoints merge in via `_merge_earlier_checkpoint_context`.

**Auxiliary per-session flags (quality-cache dir):**

* `resumable-<sid>.json`: a relevance-cleared checkpoint exists; UI nicety, never a
  correctness gate.
* `once-<tag>-<sid>.json`: run-once-per-session guard for SessionStart-equivalent
  features. Unusable/unknown sid -> `None` -> caller fails *open* and runs unguarded
  (a collision would fail *closed* and silently skip a session's work; the sanitizer's
  6-char floor exists so degenerate ids cannot collide).

**Invariants**

* I7.1 Restore never resurrects placeholder content.
* I7.2 A checkpoint's identity (sid + local timestamp + trigger) is unique per capture;
  concurrent captures for one session cannot overwrite each other (second-granularity
  stamp + trigger suffix; atomic write).
* I7.2a What was left out for size is announced (older rules, open items), never dropped silently.
* I7.2b "Finished" and "fixed" come from recorded results, never from wording: an agent without a
  result is `[no result yet]`, an error whose fix was not proved is `tried, not confirmed`.
* I7.2c Another session's save is offered to a session with work of its own only when it is asked for.
* I7.2d A prompt that does not ask for earlier work brings no note about it, on both hook routes, unless
  `TOKEN_OPTIMIZER_PRIOR_SESSION_HINTS=1`. Asking for it never needs that switch.
* I7.3 `_trusted_transcript` (internal callers only) is the only bypass of hook-path
  confinement.

---

**Which save wins.** Hooks save under a generation (`hook_state_markers.claim_capture_generation`),
on both launcher routes and with the same full `compact_capture`:

| From | Event | To |
|---|---|---|
| `none` | hook claims generation N | `claimed(N)` |
| `claimed(N)` | a newer generation is already committed | `dropped`: nothing written, or the files removed again |
| `claimed(N)` | save finished, nothing newer committed | `committed(N)` |
| `claimed(N)` | process killed | stays `claimed`; the next hook claims N+1 |

* I7.4 A save that started earlier never replaces one that started later (an async PreCompact against a Stop).
* I7.5 The launcher's two routes make the same saves and say the same (`tests/test_hook_routes_agree.py`).
  Invalid state: a route with a save or refresh of its own.

---

## 8. Context-reset coordination

`/clear` and compaction empty the model's context while the session id lives on. Two
coordinated mechanisms:

1. `SessionStore.reset_context_state()`: one transaction deletes the context-describing
   ledgers (`file_reads`, `cached_content`, `command_outputs`, `command_run_streaks`,
   `hint_serves`, `shadow_fr:*`/`active_fr:*` meta). The tool-output archive, activity
   log, compaction cursor and decision notes survive — they describe the session, not
   the context window.
2. `mark_context_reset(session_id)`: a plain timestamp file read by the re-fetch guard
   on every MCP call, so archived results from before the reset stop counting as data
   the model still holds.

Trigger points: the read cache's proactive compaction scan (transcript marker), and the
explicit `--clear-compacted` path (5s busy-timeout, loud on failure). Subagents
(`agent_id` present) clear only their own read ledger.

**Invariant** I8.1: after a reset, the first read of a file is judged a first read, and
the re-fetch guard's duplicate window restarts. I8.2: a failed reset is loud, never a
silent exit-0.

---

## 9. Session store (`session_store.py`)

Per-session SQLite, WAL mode, `synchronous=NORMAL`, `busy_timeout=50ms` on the hot path
(fail-fast: shadow work accepts dropped writes rather than stalling a hook), 5s on the
explicit clear path. 50MB cap per session DB (`_is_over_size_cap` refuses writes).
PreToolUse hooks read-only; PostToolUse hooks write.

**States:** `absent -> initialized (schema version N) -> migrated (N+1) -> capped -> cleaned`
(`cleanup_old_stores` age sweep). FTS5 mirror `tool_outputs_fts` is kept in sync by
triggers, with a one-time rebuild for legacy rows and a bounded LIKE fallback when FTS5
is unavailable (`_is_real_fts_absence` distinguishes a real absence from corruption).

**Invariant** I9.1: a lock failure leaves old state intact (single transactions).
I9.2: an invalid session id is rejected before a random fallback UUID can silently
disable accumulation (thrash_guard) — sanitize-then-verify, never sanitize-then-assume.

---

## 10. Read cache (`read_cache.py`)

Modes (`READ_CACHE_MODES`): `shadow -> warn -> soft_block (default) -> block`, from
`TOKEN_OPTIMIZER_READ_CACHE` / `config.json read_cache_enabled`.

**Per-file entry states:** `unread -> read(file_reads row) -> (edited: invalidated | compaction: cleared)`

| Event | Effect |
|---|---|
| PreToolUse:Read, no entry | allow; record entry with `tool_use_id` |
| same `tool_use_id` again (double-fired hook) | allow (F1b idempotency: double registration must not deny the user's first actual read) |
| entry present, unchanged, eligible code file | soft_block: deny + inject structure map |
| `record_file_edit` / PostToolUse invalidate | the stored copy moves on only when the edit alone explains the file on disk; otherwise it is dropped and the next read is whole |
| first full read of a large code file | the file comes whole and alone; maps of related files only with `TOKEN_OPTIMIZER_FIRST_READ_ACTIVE=1`. An outline for a cohort the user promoted stays on unless that is `0` |
| picture, PDF or office file | allow, recorded, no note to the model |
| the turn that held the read was removed by /rewind | same reset as a compaction; the read is allowed |
| compaction scan positive | machine #8 reset |

---

## 11. Re-fetch guard (`refetch_guard.py`)

Self-healing loop-breaker for archived MCP results. Decides on the session's archive
manifest, newest-first.

| Condition | Decision |
|---|---|
| no match for (tool, args fingerprint) | allow (neutral output) |
| newest match outside window (`REFETCH_GUARD_WINDOW_SECONDS` or before `context_reset_at`) | allow — an old identical call is a deliberate re-check, not a loop; every older entry is older still, scan stops |
| match within window, entry file renderable | deny + hand back the exact `expand` command; savings logged once |
| match within window, entry not renderable | keep scanning older entries |
| any error | allow (fail open; the guard can only ever *add* a deny for a proven exact duplicate) |

**Invariant:** the short repeat pointer goes only to the agent whose own earlier call is in the
manifest (`agent` field). An entry of another agent, or one written before the field existed,
is no match.

---

## 12. Thrash guard (`thrash_guard.py`)

Nudge-only; never denies. Three independent signals, priority order, exactly one nudge
per output:

1. **Identical-output streak**: >= 3 consecutive runs of the same command with
   byte-identical output. Any material output change resets the streak to 1.
2. **Burn nudge**: same normalized command fails >= 3 times in a session with different
   output each time.
3. **Inline-script repeat**: normalized heredoc body >= 300 chars, run >= 8 times.

**Streak row states:** `{count, last_output_hash, last_nudge_at_streak, updated_at}`

| Event | Guard | Next |
|---|---|---|
| same command, identical output | - | count+1 |
| same command, different output | - | count=1 |
| nudge fired at streak S | - | next nudge at S+3 |
| streak older than 1800s | staleness | reset (spaced repeats are deliberate re-checks) |

State lives in the per-session store keyed by the agent-scoped id, so streaks never leak
across sessions or between main agent and subagents.

---

## 13. Quality-cache throttle (`quality_cache_gate.py` + `_measure/quality_archive.py`)

The PostToolUse `quality-cache --throttle-only` hook fires on every tool call; the gate
answers the common case with one `stat()` and no measure.py import.

| Marker state | Decision |
|---|---|
| throttle marker fresh (< throttle window) | exit 0, nothing computed |
| marker stale | fall through to the full quality-cache computation |
| marker missing | **not due** (OSError -> False): a cache miss never parses a transcript; UserPromptSubmit creates the first cache and marker |
| force flag | always due |

Long-lived artifacts (`.qlease` tombstones etc.) are reclaimed by machine #3 under the
24h `_QLEASE_SWEEP_MARKER` throttle.

**Where the computation starts reading** (`_measure/quality_resume.py`, `quality-resume-<sid>.json`
beside the cache, written only under the cache's lease):

| State | Event | Guard | To |
|---|---|---|---|
| `none` | scan reaches the end, or its time bound stops it | position is a line end | `stored(offset)` |
| `stored(offset)` | refresh | version, device, inode, size and the 4 KB before `offset` match | reads on from `offset`; stored again after 64 KB of new lines |
| `stored(offset)` | refresh | any of them differs, or the file is damaged | `none`: scan from the start |
| any | cleanup of old session files | age | `none` |

* I13.1 A resumed scan returns what a scan from the start returns.
* I13.2 `offset` is never inside a line. Invalid state: a stored half line, whose rest would be misread.
* Known limit: an edit in place further back than those 4 KB is not noticed. Hosts only append.

---

## 14. Keep-warm consent (`_measure/cache_policy.py`)

Sticky record in `config.json` (`_KEEPWARM_CONSENT_KEY`), one of
`unasked | asked | declined | enabled`; absent reads as `unasked`, which is on by
default after the notice. An unreadable file or unknown value is off (`keepwarm_budget.settings_known`).

| From | Event | Guard | To |
|---|---|---|---|
| unasked | pitch shown (`keepwarm-consent-asked`) | - | asked |
| any | `keepwarm-enable` | paused in this release | unchanged; prints the pause message, nothing written |
| any | `keepwarm-disable` | - | declined, `keepwarm_auto` off (terminal for prompts; a later `keepwarm-decide set on` clears it) |

**Automatic pings need a yes or the notice** (`_headless_preference_disabled`): ping-process marker -> kill
switch -> `TOKEN_OPTIMIZER_KEEPWARM_HEADLESS=off` or `keepwarm_auto` false -> declined ->
`settings-unknown` (saved value or environment switch) -> `budget-off` (daily limit 0) -> then consent `enabled` or `keepwarm_auto` true. The
environment is never a yes. Otherwise the default: `platform-gap` outside Claude Code or in a cloud session,
`notice-needed` until `keepwarm_notice_usd` is saved (by the
session-start runner, after the line went out), else on. `_enabled` applies the same rules in session, and
either yes covers it. The headless path starts with one more guard: `in-session-only` unless the user's own
`config.json` holds `keepwarm_headless` true. Any refusal: no ping, no pause record, no watcher.
`decide` then spends only what is left of `keepwarm_daily_usd` in 24 hours (`cap-money`), on both paths: the
worst case must fit unless a subscription is proven (`bills_dollars`). A receipt above its reservation in
the last 24 hours stops paid pings first (`cap-overrun`): the limit is checked before each ping and one
long reply can pass it once. A paid ping then waits for the receipt of another paid ping, at most 10 minutes
(`paid-in-flight`).

Caps: at most 2 per pause, 4 per session and 8 per day. A miss is a ping that wrote the cache, or a ping that
held while the person's next request (same model, within the kept hour) wrote it anyway: booked as a loss,
`failed-proof` for that session from then on, and `model-stopped` while two sessions of the last 7 days hold a
miss on that model. `MODELS_OFF` (`model-off`) is the one list that switches a model off; it is empty.

The pitch is shown exactly once (`should_ask` only when api + unasked). `_keepwarm_set_consent`
rejects unknown values so a typo can never read back as `unasked` and re-trigger the ask.

`keepwarm_gate` is not a live gate: it always refuses and only supplies the report's reason.
The newest explicit choice wins: `keepwarm-decide set on` clears a decline, and `set off` or
`keepwarm-disable` clears a yes. Kill switches and the env off switch beat any choice.

---

## 15. Keep-warm tripwire (`_measure/cache_policy.py`)

Rolling 7d realized/spend ratio, two-strike sticky demotion ladder
`sustain -> probe-only -> off`, sidecar `{mode, strikes, ratio_7d, health, last_strike_ts}`.

| Condition | Transition |
|---|---|
| missing sidecar | reads `sustain` (no breach yet) |
| corrupt/invalid sidecar | reads `off` (fail closed) |
| ratio <= 1.0, first strike (>= 24h since last strike) | sustain -> probe-only |
| second strike, full window (>= MIN_PINGS) | probe-only -> off |
| no breach | unchanged (sticky; never auto-promotes) |
| `keepwarm-enable` (re-)run | sole sanctioned walk-up: strikes zeroed, mode sustain |

Health side-signal: fraction of pings on never-resumed sessions; `error`/`timeout` pings
count as neither waste nor signal (they spent ~$0 and warmed nothing) — they are an infra
signal surfaced separately.

**Invariants** I15.1: zero-spend windows never demote. I15.2: demotion moves only down.
I15.3: recompute+write is serialized by the tripwire lease; a lost race skips the tick.

---

## 16. Keep-warm arm records (`_measure/cache_policy.py`)

The Stop hook (entry 3 of `hooks/stop_runner.py`, every Stop event) calls
`write_keepwarm_arm_record`, which appends one JSON line to the keepwarm sidecar:
`{session_id, transcript_path, model, prefix_proxy, ttl_kind, last_turn_ts,
transcript_mtime, byte_size, ts, state: "armed"}`. The stored `state` field is never
mutated; the live class is *derived* per tick by `classify_keepwarm_record`:

| Class | Condition | Tick behavior |
|---|---|---|
| `gone` | transcript missing/unreadable, or no path | compaction drops the record |
| `resumed` | transcript mtime moved AND size grew past the armed snapshot, or arm older than 14d | compaction drops; realized-savings booking re-reads the real post-arm usage (never books off the verdict alone) |
| `still_paused` | snapshot unchanged (a bare touch is not a resume) | policy decision below |

Legacy records without `byte_size` stay `still_paused` until the 14d expiry (never
falsely booked off a missing field). Arming is suppressed entirely for cloud sessions,
inside a ping subprocess (anti-recursion marker), and for non-Claude runtimes.

Tick decision per still-paused record (`keepwarm_policy_decision`, pure):
prefix >= 10k and known model -> pause < 12h hard cap -> phase (pings 0-1: probe;
ping 3+: needs predictor AND tripwire allow_sustain) -> per-pause break-even
(cumulative ping cost < expected avoided write) -> cadence (5m or 1h by TTL kind).
`keepwarm_tick` serializes: gate -> singleton tick lock -> detect_realized ->
tripwire recompute -> compaction -> per-record decide/fire -> persist `pings_fired`.
Firing is serialized per session by a pidfile lock, gated by an idle re-check
(120s), pre-logged to the spend ledger before the subprocess (a crash cannot hide
spend), and no ping runs without the explicit yes in section 14.

**Invariants**

* I16.1 At most ONE active arm record per (session, transcript snapshot). Enforced at
  arm time by the (session_id, transcript_mtime, byte_size) dedup under the keep-warm
  lock (finding K1).
* I16.2 The per-pause probe cap (2) and the break-even abort are per *pause*, which
  I16.1 makes equivalent to per record.
* I16.3 A ping never hides its spend: the ledger 'firing' row is written before the
  subprocess exists.
* I16.4 A resume is only ever *detected* by transcript growth; booking always re-reads
  real usage.

---

## 17. Settings.json writes (`_measure/lifecycle.py`)

`_settings_lock` (LeaseLock; user-initiated callers get 2s retries + released-lease
reclaim, hook callers 75ms fail-open) -> fresh read -> `_merge_concurrent_settings` ->
`_write_settings_atomic_locked` with `expect_identity` checked immediately before
`os.replace` (an identity change sets `identity_changed` and nothing is replaced; the
caller re-merges) -> `_settings_write_guard` choke point refuses key-loss writes and
reports the refusal reason. Symlink destinations are written through, never detached;
modes and the file's own line endings are preserved.

**Invariant** I17.1: a hook-context write that loses the lease or the identity check
changes nothing. I17.2: the lock-free body is only ever called with the lease held (the
fossil-reconcile path holds it across read+merge+write as one critical section).

---

## 18. Usage accounting (`_measure/sessions.py`)

Per-request identity (`_usage_request_key`): `requestId`, else the Anthropic `message.id`
for SDK/cloud transcripts, else the record stands alone. Streamed chunks fold to the MAX
usage per request; replayed/duplicated requests fold by key across sessions (`n=0` rows:
"another session already counted this call" — tokens and call count are attributed once).
Requests bucket to their *local* calendar day (#200). `_aggregate_request_usage` is the
single rollup every figure derives from.

Aggregate tables (`daily_stats`, `model_daily`, `skill_daily`, `subagent_daily`) rebuild
behind flags (`_needs_model_daily_rebuild`, `_needs_streaming_dedup_rebuild`) with
migrations (`_migrate_model_daily`, `_migrate_streaming_dedup`).

**Invariant** I18.1: every request counted once (METHODOLOGY R6). I18.2: unparseable
timestamps are excluded from day buckets, never misfiled.

---

## 19. Facade initialization (`_measure/_compat.py`)

Post-split (v5.13.66), `measure.py` is a facade over domain providers. `prepare(module)`
selects the active facade (`sys.modules['measure']`) and either eagerly reloads each
domain module or, only for the UserPromptSubmit runner's import (`HOOK_IMPORT`), defers
the heavy ones.

**Binding states:** `unswept -> pending (PEP 562 __getattr__ installed) -> resolved
(loaded + bound) | caller-assigned (a caller's assignment always wins)`. A deferred
domain that fails `find_spec` fails the facade import, cached or not. A fresh `prepare`
retires the previous initialization's lazy lookups (`__getattr__`/`__dir__` marked
`_measure_lazy` are deleted).

**Invariant** I19.1: ordinary reload creates fresh functions without rebinding names a
previous facade already exported. I19.2: providers carry no business state; all runtime
state lives in the stores above.

---

## 20. Desktop cache clock (`desktop/.../clock.ts`) — inventory only

The one literally-typed FSM in the repo. `ClockState = {anchor, lifetime, contextTokens,
working, warming, lapsed}`; `reduceClock(state, event, now?)` is pure.

| Event | Guard | Effect |
|---|---|---|
| `request-done` | `at >= anchor` | anchor=lifetime=context refreshed, `lapsed=false`; an older request says nothing |
| `warm-start` | `canKeepWarm(state, now)` at press time | `warming=true`, else refused (a button handle can outlive its drawing) |
| `warm-done` | read < 50% of context (or < 1024 tokens when context unknown) | `lapsed=true` — the cache was gone |
| `warm-done` | otherwise | anchor advanced, `lapsed=false` |
| `warm-failed` | - | `warming=false` only |
| `clear` | - | state reset |
| `lifetime-measured` | - | replaces the 300s unmeasured default |
| keep-warm refused | within 15s of expiry (`KEEP_WARM_MARGIN_MS`) | `canKeepWarm` false |

(Recorded from public source; no desktop fixes in this workstream.)

---

## 20a. Tools loaded on demand (`_measure/tool_loading.py` + `desktop/.../tool-loading.ts`)

Python decides and counts, off the hook hot path; the hooks module only acts on the
decision. The policy file goes one way, the receipts go the other.

**Tool, in the policy:** `FRONT <-> MOVED`

| From | Guard | Next |
|---|---|---|
| FRONT | used in at most 5% of 20 or more sessions that carried it, or in none of 10 or more | MOVED |
| MOVED | used in more than 10% of them, or under 10 such sessions left in the 30-day window | FRONT |
| either | in `KEEP`, or an MCP tool | FRONT, always |

**Hooks module, per process:** `IDLE -> (OFF | ARMED -> MOVED)`, never backwards

| From | Guard | Next |
|---|---|---|
| IDLE | switched off, or the policy is absent, malformed, older than 45 days or has nothing to do | OFF: no hook registered |
| IDLE | valid policy, read once at the first start event | ARMED: policy frozen for the process |
| ARMED | a tool was moved or a name list shortened | MOVED: the receipt says which |

**Saving, per session and per subagent:** `NONE -> RECORDED`, one row under a stable key, positive or negative

| Guard | Effect |
|---|---|
| no receipt, or no recorded request without the moved schemas | stays NONE |
| both halves present | RECORDED once; replaying the queue adds nothing |
| shorter name list, but the recorded sent text lacks the grouped names | that list earns nothing |
| a request wrote the list again, and the one before had the same list and model | the moved schemas count at the write price, no charge for the cold list |
| a tool loaded later, then a compaction | its charge ends there; loaded again, it is charged again |
| a request found the list cold in any other case | read price, and the whole rewrite is charged |
| subagent: its own waiting list does not name the tool the parent's receipt moved | stays NONE: it may never have had the tool |
| request copied from another transcript (a fork) | counted only for the first session that claims it |

**Invariants:** a tool is moved behind ToolSearch, never removed; every moved tool is
announced by name; grouping drops no name; both `KEEP` sets are equal; any failure to read,
parse or write leaves Claude Code's own behaviour.
**Kill switch:** `TOKEN_OPTIMIZER_TOOL_LOADING=0`. A running experiment ([holdout.md](holdout.md)) switches it off too.

---

## 20b. Shared session listings (`desktop/.../prefix.ts`)

The skill, agent and MCP listings ride in the system prompt, where the next session can
read them from the cache.

**Conversation, keyed by session id:** `UNDECIDED -> (SHARED | PLAIN)`. PLAIN is final, SHARED too once
the section went out.

| From | Guard | Next |
|---|---|---|
| UNDECIDED | first compose of an empty conversation whose setup was seen before | SHARED |
| UNDECIDED | first compose of a resumed conversation recorded as SHARED, all its texts still held | SHARED |
| UNDECIDED | anything else: unseen setup, switch off, damaged store, any error | PLAIN |
| SHARED, section not sent yet | under 250 ms of hook time left | PLAIN |
| SHARED, section sent, or conversation resumed | any amount of hook time left | SHARED, the section goes out again |

**Saving, per session:** `NONE -> RECORDED`, always `[estimated]`, one row per first request

| First request | Effect |
|---|---|
| no section in the prompt | stays NONE |
| system prompt read from the cache | credited: write price minus read price |
| system prompt written, or unclear | credited nothing |
| a listing went out whole although the section held an older copy | charged, so the row can be negative |

**Invariants:** a listing row is left out only after the section went out, and only when its text equals the section's, character
for character; subagent rows are never touched; one conversation always sends the same section.
**For every meter that reads listings:** in a SHARED conversation the transcript's `skill_listing`
row says "(no content)", and the text is in the `prompt_snapshot` row that follows. Read the
records through `shared_prefix_savings.shared_skills`, or the list looks as if it shrank to nothing.
**Kill switch:** `TOKEN_OPTIMIZER_SHARED_PREFIX=0`. A running experiment ([holdout.md](holdout.md)) switches it off too.

---

## 20c. Prompt-guess pause (`desktop/.../suggestions.ts`)

**Person:** `LEARNING <-> PAUSED`

| From | Guard | Next |
|---|---|---|
| LEARNING | 40 guesses in a row on show while the person typed their own prompt | PAUSED |
| PAUSED | every 20th offer | stays PAUSED, that guess is made |
| any | a guess was used, or nearly so | LEARNING, count back to 0 |

**Skipped guess:** `OWED -> BOOKED`, always `[estimated]`. The module forgets a skip only after
the meter answers ok; one row per session and moment, so a repeated receipt adds nothing.

**Invariants:** unanswered sessions are not evidence; a pause always probes; the store is
edited by compare and swap; a damaged book reads as LEARNING at 0.
**Kill switch:** `TOKEN_OPTIMIZER_SUGGESTION_PAUSE=0`. A running experiment ([holdout.md](holdout.md)) switches it off too.

---

## 20d. Skill-list hold (`desktop/.../skill-hold.ts`)

Claude Code refills the room that name-only skills free. The hold cuts that regrown text back.

**Person:** `EMPTY -> LEARNED`

| From | Guard | Next |
|---|---|---|
| EMPTY | a listing arrives while no name-only entry of ours is in force | LEARNED: size and fingerprint per skill |
| LEARNED | such a listing, at least as long, or any full one after 14 days | LEARNED again |

**Invariants:** a sent entry is the host's own text or, byte for byte, what the book saw; a
skill used lately is never cut; cutting twice changes nothing; a changed list size, a
rewritten description or a damaged book leaves the host's text alone. It books nothing
itself: the skill-list meter reads the shorter text Claude Code recorded.
**Kill switch:** `TOKEN_OPTIMIZER_SKILL_HOLD=0`. A running experiment ([holdout.md](holdout.md)) switches it off too.

---

## 20e. Shell startup errors (`shell_noise.py`)

A broken line in a shell startup file prints the same error above every Bash result. The first
copy is shown whole, later identical ones become one line naming the file and lines.

**Per context (session and agent):** `UNSEEN -> SEEN(block)`

| From | Event and guard | Action | Next |
|---|---|---|---|
| UNSEEN | block at the very top, file in the home folder or `/etc` | result untouched; recorded only if the delivered text still starts with the block | SEEN |
| SEEN | same block, short line is shorter | block replaced by the short line, saving logged | SEEN |
| SEEN | block text differs | shown whole | UNSEEN for the new text |
| SEEN | compaction or tool eviction in this context's transcript, more than 32 MiB unread, another transcript, unreadable state | shown whole, everything forgotten | UNSEEN |

**Invalid:** SEEN without a delivered copy; a cut when the command itself touches a startup file
or starts a login shell; a cut of any line the command printed; a cut with no transcript.
**Crash:** state is replaced atomically, a lost write costs one more full copy.
**Kill switch:** `TOKEN_OPTIMIZER_SHELL_NOISE=0`, or `TOKEN_OPTIMIZER_CARRY_SHRINK=0`.

---

## 20f. Lines already shown (`carry_result_shrink.py`, `carry_block_shrink.py`, `shown_lines.py`)

An index of hashes of line windows that reached one context. Repeats are left out with a notice.

**Per window:** `UNKNOWN -> SHOWN`

| From | Event and guard | Next |
|---|---|---|
| UNKNOWN | the output reached the model whole: at most 30,000 characters and not cut by us afterwards | SHOWN |
| UNKNOWN | the host shows only a stub, or a later step shortens this same output | UNKNOWN (this call's record is undone) |
| SHOWN | same lines in a later result | SHOWN; left out, with a notice |
| SHOWN | compaction found in this context's own transcript (a subagent has its own file) | UNKNOWN |
| SHOWN | cannot tell: transcript missing, shorter or another one, more than 64 MiB unread, index from an older version | UNKNOWN |

**Invariants:** when in doubt, show the lines. The notice gives file line numbers only after the
range was compared with the file, otherwise it says "of this output". A leading number is a line
number only if the command adds it (`cat -n`, `nl`, `bat`). Error lines always stay.
**Kill switch:** `TOKEN_OPTIMIZER_CARRY_SHRINK=0`.

---

## 20g. Bash saving check (`compression_verify.py`)

The hook logs a saving before the host has used the short text. The transcript shows later what
the host really delivered.

| From | Event and guard | Next |
|---|---|---|
| none | saving logged with a call id and a transcript | PENDING (hash of the short text) |
| PENDING | transcript holds the short text | CONFIRMED: row deleted, saving stays |
| PENDING | transcript holds the raw output, or the host's stub of it | VOID: row kept with `raw=1`, left out of every counted view |
| PENDING | neither can be proven within 24 hours | EXPIRED: row deleted, saving stays as logged |

**Invariants:** VOID is final; judging twice changes nothing; no output text is stored; at most
8 transcripts and 16 MiB each per run.

---

## 20h. Skill-list policy (`skill_listing_apply.py`)

Marks unused skills `"name-only"` under `skillOverrides` in the user's settings.json. **Off by
default:** with names only, Claude picked the right skill 23 and 20 times out of 40, against 39 and
40 with the full list. Once the user asks for it, it runs at most once a day after a session. `ALLOWED_TRANSITIONS` is the full table.

**Policy:** `absent -> applying -> (applied | idle) -> reverting -> (reverted | opted_out | quarantined)`

| From | Guard | Action | Next |
|---|---|---|---|
| absent, idle | automatic, and no full listing recorded from before the first change | nothing: the saving could never be shown | same |
| absent, idle, applied | something to add or remove, settings backed up | write the plan (`pending_add_keys`, `pending_remove_keys`) | applying |
| applying | settings unchanged since they were read | replace the file | applied, or idle when we own nothing |
| applying | settings changed meanwhile, or the write was refused | leave the file | back to applied or idle |
| applying | process died | the next run compares plan and file, then finishes | applied or idle |
| any | not asked for (no `opt_in.json`, variable not `1`), automatic | what an earlier version applied is removed; otherwise nothing is written | opted_out, or absent |
| applied, applying | user asks, opts out, or uninstalls | remove only our own `"name-only"` entries | reverting, then the target |
| reverting | process died | finished before anything else may apply | the stored target |
| reverted, opted_out, quarantined | automatic run | nothing | same |
| reverted, opted_out, quarantined | user asks to apply | opt-out file removed, `opt_in.json` written, normal apply | applying |

**Invariants:** the plan is on disk before settings.json changes, under the settings lock and the
policy lock; no backup, no write; an entry the user wrote or changed is never touched or removed;
an entry of ours that the user deleted is not added again by an automatic run; unreadable or linked
settings, here or in a project, stop the run; `skillOverrides` is removed only if we created it.
**Kill switch:** `TOKEN_OPTIMIZER_SKILL_LISTING_POLICY=0`, which also reverts at the next run.

---

## 20i. Upgrade correction of booked savings (`_measure/booked_correction.py`)

Older versions booked savings that were not earned. The first savings summary after the upgrade
checks them again, once per history.

**Correction, per history:** `PENDING -> DONE`

| From | Guard | Next |
|---|---|---|
| PENDING | every row and trim checked | DONE: receipt with rows, dollars, reasons and what could not be checked |
| PENDING | 20 seconds of transcript reading used up | PENDING: what was found is stored. A page or report build goes on at once until DONE, with the usual rests; everything else leaves it to the next summary |
| PENDING | any error, or the database is busy | PENDING: the summary shows the old figure |
| DONE | - | DONE, no further work |

**Invariant:** while PENDING, `costs_pending` is true: the page says "so far" and the short line shows no amount.
What can never be checked, a transcript that cannot be read among it, is counted as unchecked and does not keep it PENDING.

**Booked row:** `COUNTED -> VOID -> RESTORED`

| From | Guard | Next |
|---|---|---|
| COUNTED | followed nudge whose compaction the transcript marks `auto` | VOID |
| COUNTED | setup row for a session that started at or after its trim closed | VOID |
| COUNTED | setup row of a session proven to run in another folder (`shop-old`, not `shop/old`) | VOID |
| COUNTED | shortened Bash output that Claude Code had stored itself: booked as cut at 30,000 characters, exactly one Bash call fits it, and a longer file from that call is still there | VOID |
| COUNTED | transcript gone, trigger not recorded, or session start unknown | COUNTED, reported as unchecked |
| COUNTED | shortened Bash output without that proof | COUNTED |
| VOID | `undo()` | RESTORED: counted again, and no later pass voids it |

**Setup trim:** `OPEN -> CLOSED -> REOPENED`

| From | Guard | Closed as of |
|---|---|---|
| OPEN | its audit backup is more than 7 days older than the change, or holds other text | the day it was booked, so it earns nothing |
| OPEN | archived skill that the model never saw listed | the day it was booked |
| OPEN | memory switched off, or the file is gone | the last write to settings or to the folder, the earlier of the two |
| OPEN, CLOSED | a later session loaded the server that was switched off | the start of the first such session |
| OPEN | removed text or setting is back | the last write to that file |
| CLOSED | `undo()` | REOPENED: automatic checks leave it alone |

**Invariants:** no savings row is deleted or changed; a void names the row by id, type and time,
because ids can be reused; every total reads the counted view, which leaves voids out; the
earliest close wins; running it twice changes nothing.
**Kill switch:** none. It only corrects figures, and `undo()` reverses it.

---

## 20j. Shorter MCP guides (`_measure/listing_trim.py` + `desktop/.../listing-trim.ts`)

A server this person hardly uses is announced with its opening sentence. Its whole guide
arrives with the first of its tools that is loaded or called.

**Server, in the policy:** `WHOLE <-> SHORT`

| From | Guard | Next |
|---|---|---|
| WHOLE | used in at most 5% of 20 or more sessions that offered it, or in none of 10 or more | SHORT |
| SHORT | used in more than 10% of them, or under 10 such sessions left in the window | WHOLE |

**Guide, per session:** `WHOLE -> HELD -> GIVEN`, never backwards

| From | Guard | Next |
|---|---|---|
| WHOLE | the policy names the server, the cut is worth making, the end of its text is certain, and the receipt holding the whole text is written | HELD |
| WHOLE | any of those fails, or the policy is absent, malformed or older than 45 days | stays WHOLE |
| HELD | first load or call of one of its tools | GIVEN: the whole text is handed over, once |
| GIVEN | announced again after a compaction | stays GIVEN, announced whole |

**Saving, per session:** `NONE -> RECORDED`, one row under a stable key, positive or negative

| Guard | Effect |
|---|---|
| no receipt, or the exact short text is not in Claude Code's own record | stays NONE |
| both halves present | RECORDED once; a guide handed over is charged |
| the request's own counters show it wrote the short text | that request counts at the write price, every other at the read price |

**Invalid:** HELD without a receipt; HELD again after GIVEN; a fork earning a saving (it takes the
text from the newest receipts and writes none); a subagent's listing or an agent description cut.
**Invariants:** every line the policy does not name goes through untouched; any failure to read,
parse or write leaves Claude Code's own text.
**Kill switch:** `TOKEN_OPTIMIZER_LISTING_TRIM=0`. A running experiment ([holdout.md](holdout.md)) switches it off too. Texts shortened before it was set still arrive.

---

## 20t. Shorter skills after a compaction (`_measure/skill_bodies.py` + `desktop/.../skill-bodies.ts`)

After a compaction Claude Code sends every skill used so far once more. An older long one goes
out with its opening, headings and rule lines, and the path of the file that holds the rest.
No skill file is ever changed.

**Skill, in one process:** `WHOLE -> SHORT -> REOPENED`, never backwards

| From | Guard | Next |
|---|---|---|
| WHOLE | 6,000 characters or more, not the skill used last (or it came back before), not on the keep list, its file still holds the same text, and the cut is 3,000 characters or more | SHORT |
| WHOLE | any of those fails, or no policy file younger than 45 days | stays WHOLE |
| SHORT | Claude reads the file, shows it in the shell or calls the skill | REOPENED: whole after every later compaction |

**Skill, across sessions:** `OPEN -> WHOLE` when a finished session opened it again; `WHOLE -> OPEN`
after 30 days without another one.

**Feature, per person:** `OFF -> ON` only by the switch. While on, `ON -> PAUSED` when at least 5 sessions were booked in the last 30 days and
together they lost money; `PAUSED -> ON` once those sessions are older than 30 days.

**Saving, per session:** `NONE -> RECORDED`, one row under a stable key, positive or negative

| Guard | Effect |
|---|---|
| no receipt, or Claude Code's own record shows another length, other skills or no note | stays NONE |
| both halves agree | RECORDED once; every skill opened again is charged with its text and one more request |

**Invalid:** a skill missing from the list or under another name; SHORT without the path of a file
that was just compared; anything cut in a subagent; a policy file holding text.
**Invariants:** the same input gives the same output within a process; a list that does not read
as expected goes out untouched; any failure to read or parse leaves Claude Code's own text.
**Switch:** off by default; `TOKEN_OPTIMIZER_SKILL_BODIES=1` turns it on from the next session. Off
means no policy file is written and the module leaves every list alone; what was shortened before
is still counted, losses included.

---

## 20k. Lean restore after a compaction (`postcompact_restore.py`)

**Session:** `ABSENT -> RESTORED_LEAN | RESTORED_PASSTHROUGH -> RESOLVED_*`

| From | Guard | Next |
|---|---|---|
| any | a compaction restores a save, switch on | RESTORED_LEAN, generation + 1 |
| any but RESTORED_LEAN | same, switch off | RESTORED_PASSTHROUGH |
| RESTORED_LEAN | the savings pass finds the requests that followed | RESOLVED_MEASURED or RESOLVED_ESTIMATED |
| RESTORED_LEAN | nothing was shortened, or no request followed | RESOLVED_ZERO_DELTA |
| any | the state file is unreadable, a symlink or malformed | FAILED_CLOSED: no credit |

**Invalid:** a saving without RESTORED_LEAN; a generation that goes down; text of the session in the file.
**Invariants:** a line is summed up only when a recorded result closed it (`[x]`, a passed check, a proven
fix, an agent marked `[finished]`); a continuation is dropped only when the restore or Claude Code's own
summary already says it; failed checks, open items, rules and files stay whole.
**Kill switch:** `TOKEN_OPTIMIZER_POSTCOMPACT_LEAN=off`.

---

## 20k-2. Short note after a compaction, Claude Code (`postcompact_note.py`)

**Session:** `ABSENT -> PENDING -> CLAIMED -> ABSENT`. The state is the file's ending.

| From | Guard | Next |
|---|---|---|
| any | SessionStart after a compaction, the save holds a rule, open work, an unconfirmed fix or a command that ran | PENDING |
| any | the same, but the save holds none of these | ABSENT |
| PENDING | first tool call or prompt of the main session, one rename wins | CLAIMED |
| CLAIMED | the note was written, or the summary already says every line | ABSENT |
| CLAIMED, older than 30 s | next prompt, and the transcript does not show the note | delivered, ABSENT |
| any | older than two days | ABSENT, swept at the next compaction |

**Invalid:** two notes for one compaction; a note in a subagent; a credit for the text no longer sent.
**Invariants:** a rule that neither the summary nor a kept message says is always sent, whatever its length;
when the summary cannot be read, every line that was put aside goes out. The commands come last, so a cut
at the end never takes a rule.
**Kill switch:** `TOKEN_OPTIMIZER_POSTCOMPACT_LEAN=off` brings back the long note at SessionStart. Other
hosts, and Claude Code with `TOKEN_OPTIMIZER_POSTCOMPACT_REREAD_STEER=on`, keep 20k.

---

## 20l. Re-read ranges after a compaction (`postcompact_reread.py`)

**Session:** `ABSENT -> POSTCOMPACT_ACTIVE`, FAILED_CLOSED on any unreadable state.

**File, while active:** `ELIGIBLE -> STEERED_ONCE -> (RANGED_FOLLOWED | INSISTED_FULL) -> RESOLVED_*`

| From | Guard | Next |
|---|---|---|
| ELIGIBLE | the file changed, or is small | PASSTHROUGH_CHANGED or PASSTHROUGH_SMALL: Read untouched |
| ELIGIBLE | steering switched on, whole Read of an unchanged file | STEERED_ONCE |
| ELIGIBLE or STEERED_ONCE | a Read with a range | RANGED_FOLLOWED |
| STEERED_ONCE | a second whole Read | INSISTED_FULL: allowed |
| RANGED_FOLLOWED | a whole Read later | WIDENED_FULL: allowed, earns nothing |

**Invalid:** a second steer of one file in one epoch; a steer of a changed file or a ranged Read.
**Invariants:** the range list costs no extra turn; steering is off by default; no file content is stored.
**Kill switch:** `TOKEN_OPTIMIZER_POSTCOMPACT_REREAD_GUIDE=off` stops the list; `TOKEN_OPTIMIZER_POSTCOMPACT_REREAD_STEER=on` opts in to steering.

---

## 20m. Queue that books session savings (`_measure/lever_materialize.py`)

Session end or a collect drops a small job file. A detached worker or a collect turns it into
savings rows. A session that stays open is counted too: later counts bring its rows up to date.

**Job:** `WRITING -> PENDING -> (APPLIED | CANCELED) -> CLEANED`, or `FAILED`

| From | Guard | Next |
|---|---|---|
| none | session ended, or a collect read a changed session; the job id is a hash of session, transcript path, size and time | WRITING (`.writing` file) |
| WRITING | flushed to disk | PENDING (renamed to `.pending`) |
| WRITING | its process died | file swept by the next drain |
| PENDING | transcript has usage of its own | APPLIED: rows and receipt in one transaction |
| PENDING | transcript missing, empty, or its requests were counted in another session | CANCELED: receipt only |
| PENDING | database locked or busy | PENDING, the attempt is not counted |
| PENDING | any other error | PENDING with one more attempt; FAILED (`.failed`, message on stderr) at the 5th |
| PENDING | file is not a valid job | FAILED |
| APPLIED, CANCELED | committed | CLEANED: `.pending` removed |

**Open session:** `none -> WAITING -> queued`. The collect after a turn reads the session seconds
after its last line and leaves a note (`.waiting`, one per transcript) instead of a job.

| From | Guard | Next |
|---|---|---|
| none | collect after a turn, transcript changed within 5 minutes | WAITING |
| WAITING | another turn | WAITING, the first note's time stays |
| WAITING | any collect: the transcript is quiet for 5 minutes, or the note is 30 minutes old | queued as PENDING, note removed |
| WAITING | a collect that does not follow a turn | queued as PENDING, note removed |
| WAITING | transcript gone or note damaged | note removed |

**Invariants:** a receipt exists for every finished job, so a crash between commit and removal
books nothing twice; rows carry a unique key per session and lever; a request is credited to one
session only; hooks never drain the queue.

---

## 20n. Cache lifetime per kind of session (`cache_ttl_cohorts.py`, `cache_ttl_launch.py`)

Chooses the 5-minute cache for a kind of session only when past sessions of that kind prove it
pays. Off by default. `record_segment_observation` has no caller yet, so in practice every kind
stays in COLD_START.

**Kind of session:** `COLD_START -> (PROBING_1H | ACTIVE_5M) -> SHUTOFF`

| From | Guard | Next |
|---|---|---|
| COLD_START | fewer than 5 finished sessions, each ended over an hour ago | COLD_START: 1 hour |
| COLD_START, PROBING_1H, ACTIVE_5M | the gain clears 1.5 times the loss, also at the unlucky end of both 95% bounds | ACTIVE_5M |
| COLD_START, PROBING_1H, ACTIVE_5M | it does not | PROBING_1H: 1 hour |
| COLD_START, PROBING_1H, ACTIVE_5M | the 5-minute sessions so far lost money in total | SHUTOFF: 1 hour |
| SHUTOFF | `reset_cohort_shutoff` | COLD_START |

OVERRIDDEN is only a reported view, never stored: another host, unreadable settings, a lifetime
the user set, or the switch off. A damaged state file means 1 hour.

**Launch receipt:** `LAUNCHED -> BOUND -> CREDITED`, or `LAUNCHED -> CANCELED`

| From | Guard | Next |
|---|---|---|
| none | kind is ACTIVE_5M and Token Optimizer starts the process itself | LAUNCHED, or BOUND if the session id is known |
| LAUNCHED | the session reports its id | BOUND |
| LAUNCHED | the process never started | CANCELED |
| BOUND | saving booked | CREDITED |

**Invariants:** settings.json is never written; interactive and resumed sessions never get 5
minutes; no BOUND receipt, no credit; every write raises `generation`; a loss always reaches its
kind, also after that kind left ACTIVE_5M.
**Kill switch:** on only with `TOKEN_OPTIMIZER_CACHE_TTL_COHORT=1` or config `cache_ttl_cohort_mode`.

---

## 20o. MCP cache stability (`mcp_cache_stability.py`)

Finds servers that break the shared cache between sessions, and books what turning one off saved.

**Server, recomputed on every run; the first match wins:**

| Guard, over sessions that start within an hour of each other | State |
|---|---|
| connects after the first request | LATE_CONNECT |
| there in some sessions, missing in others | FLAPPING_SET |
| tool list or descriptions differ | TOOL_DRIFT |
| instructions differ | INSTRUCTIONS_DRIFT |
| only the order differs | REORDERED_ONLY |
| none of these | STABLE |

Turning a server off is offered only for LATE_CONNECT, FLAPPING_SET and INSTRUCTIONS_DRIFT, and
only if it was not used in the window.

**Scan cache:** `EMPTY -> READY(generation)`. An entry counts only while file size and time match.
A damaged or linked cache file means a full scan.

**Saving, per session after the change:** `NONE -> MEASURED`

| Guard | Result |
|---|---|
| no approved change, or it was undone | NONE |
| the server is still there, or no follow-on session was seen while it was on | NONE |
| the first request reuses more than such sessions did with the server on | MEASURED: only the extra part, once per session |

The keep-warm verdict in the report (OFF, TRIPPED, COLD_START, PREFIX_UNSTABLE,
CALIBRATED_ABSTAIN, ELIGIBLE_PING) is advice. It is never stored and sends nothing.
**Kill switch:** nothing changes without approval in `apply-safe`; its undo ends the credit.

---

## 20p. Setup trims (`_measure/structural_ledger.py`, `_measure/trim_truth.py`)

One record per thing taken out of the setup. It earns in each later session that would have
loaded it, for as long as it stays out.

**Trim:** `OPEN -> CLOSED -> REOPENED`, or `VOID`

| From | Guard | Next |
|---|---|---|
| none | an approved `apply-safe` change, or an audit change proven by its own backup | OPEN, measured |
| none | an item shrank and nothing proves it was us | OPEN, unattributed: shown, never added up |
| none | the owner states an older change | OPEN, estimated |
| OPEN | the item is back, its file no longer loads, or its backup proves nothing | CLOSED (dates: 20i) |
| CLOSED | undo of the upgrade correction | REOPENED |
| any | the import that brought it in was reverted | VOID: never earns |

**Invariants:** records are only appended; the state is worked out from all of them; a session
that starts on or after the close earns nothing; the first snapshot of an install is never
taken again; growth elsewhere never reduces a trim.

---

## 20q. Duplicate-rule offers (`prefix_instruction_levers.py` + `instruction_audit.py`)

A paragraph that stands in two always-loaded instruction files is paid for twice. The lower
file can give up its copy, only after the person approves.

**Paragraph, per preview:** `(KEEP | FREE | ASK)`

| Guard | State |
|---|---|
| no other copy the model reads: it is in an HTML comment, in a `claudeMdExcludes` file, or missing | KEEP: no offer |
| another live copy, and this file is not shared through git | FREE: offered, preselected |
| another live copy in the same repository, so a clone keeps it | FREE |
| this file is shared through git and every other copy is outside that repository | ASK: offered only when nothing in the file is FREE, never preselected, says who loses the rule |
| git cannot say whether the file is shared | ASK |

**File:** `CLEAN -> PREVIEWED -> BACKUP_WRITTEN -> APPLIED -> UNDONE`

| From | Guard | Next |
|---|---|---|
| CLEAN | preview; writes nothing | PREVIEWED |
| PREVIEWED | approved token matches a fresh plan, and each copy that stays is unchanged | BACKUP_WRITTEN |
| PREVIEWED | the file, a copy that stays, or the sharing changed | CLEAN: nothing is written |
| BACKUP_WRITTEN | atomic replace, read back | APPLIED: one saving row opens |
| BACKUP_WRITTEN | crash after the replace | the pending receipt still undoes it |
| APPLIED | undo, and the file is as we left it | UNDONE: the row closes |
| APPLIED | the paragraph is back in the file | the row closes (`trim_truth.settle`) |

**Invariants:** the plan token covers preselected offers only, so an ASK offer never blocks the
others and is applied only when named with `--only`; text in a comment is never removed;
symlinked files are never written. Tests: `tests/test_dedupe_live_copies.py`,
`tests/test_instruction_audit.py`.

---

## 20r. Warm hook worker (`hook_client.pl` + `hook_worker.py`)

One firing, seen from the client: `CONNECTING -> ASKED -> OFFERED -> COMMITTED -> DONE`. From each of
the first three, any failure goes to `ORDINARY`, the path without a worker. After `COMMITTED` only
an answer that nothing ran leads there.

* I20r.1 A hook never runs on both paths. Invalid transition: `COMMITTED -> ORDINARY` without that answer.
* I20r.2 No module of the plugin survives from one firing into the next.
* I20r.3 The worker starts the entry file the launcher would have started (short or long route).
  Invalid state: a worker that always takes one of them.

Transitions, crash behaviour at each step, the worker's own lifetime and its limits:
[state-machines/hook-worker.md](state-machines/hook-worker.md).

---

## 20s. Rows already sent (`desktop/.../hooks/sent-rows.ts`)

Claude Code asks a mod that is new or was updated about rows of a resumed conversation once more.
A row the model already read must go out as it was sent: a thinking block is bound to
everything before it, and the cache is lost from the first change on.

**Conversation, per process:** `FRESH`, or `SENT -> FRESH`

| From | Guard | Next |
|---|---|---|
| (met) | no answer in it yet | FRESH: tool lists, MCP guides, skill lists and skill texts may go out short |
| (met) | an answer in it (resumed, forked, or this mod loaded, updated or reloaded since), or it cannot be read | SENT: every row goes out as it stands |
| SENT | a compaction of the main conversation | FRESH, for the main conversation |

**Invalid:** SENT after FRESH in one process without a reload; a subagent's compaction freeing any row.
**Cost:** a conversation from before an update saves nothing on these rows until its next compaction.

---

## 20u. Resumes logged by 5.11.4 to 5.13.0 (`_measure/lean_resume_receivers.py`, `lean_resume_carry.py`)

Up to 5.12.4 their note used an older wording, and up to 5.13.0 their row a size that is not usable: every cache write of the old session.

**Row:** `LOGGED -> SEARCHED -> (DELIVERED | AMBIGUOUS | NOT FOUND) -> (COUNTED | NOT COUNTED)`

| From | Guard | Next |
|---|---|---|
| LOGGED | every main transcript that could hold the note was searched for every wording in `NOTES` | SEARCHED |
| SEARCHED | the note is in exactly one other session within three minutes | DELIVERED |
| SEARCHED | in several sessions, or in none | AMBIGUOUS, NOT FOUND: $0 |
| DELIVERED | the old session sent nothing afterwards, its last request has a price, the size is above zero | COUNTED |
| DELIVERED | anything else, or a transcript is gone | NOT COUNTED: $0 |

**Size:** the last context of the old session, less what every session loads, less the note. **Price:** a cache
read within an hour, after that a one hour cache write; later requests as for rows logged today, up to the first compaction.
**Invalid:** the stored size in an amount; a wording taken out of `NOTES`; a note written with other words than `NOTES[0]`.
**Invariants:** older rows and rows logged today keep separate scan records (`older:` in front), so this search never takes back
a receiver already proven; it reads only transcripts from the time of these rows.

**Search:** `OPEN -> SEARCHING -> CLOSED`, once per installation (`older_resumes_searched` in `token_optimizer_meta`)

| From | Guard | Next |
|---|---|---|
| no older row | none | CLOSED, no transcript is looked at |
| OPEN | a page or report build, before it adds anything up | SEARCHING |
| SEARCHING | stopped, or 10 seconds with a person waiting | OPEN; every file already read stays read |
| SEARCHING | through all files | CLOSED, also when some grew, vanished or could not be read |
| CLOSED | a day later, in the next build | looks for files indexed since; the page stays complete meanwhile |

**While OPEN** the page says that older sessions are still being checked and shows no total as final, because the notes
are charged already and their savings are not found yet. A session end only counts what is left and starts the background build.
**Invalid:** this search in a hook, at a session end or while collecting; a ledger locked while the search rests.
**Other side of the same gap:** notes printed as plain text at SessionStart and UserPromptSubmit are charged like
the others (`session_effect.py`, scan format 7); plain text of other events does not reach the model and costs nothing.
**Kill switch:** none, nothing is written into a session.

---

## 21. Invalid states and transitions — findings

Status legend: **confirmed** (executable evidence attached, reachable in the shipped host),
**confirmed-storage-race** (executable two-process evidence at the storage layer;
product-level reachability conditional on harness event ordering, unproven per host),
**reproduced-existing-test** (covered), **hypothesis** (not yet evidenced; do not file),
**cleared** (checked, already handled by the code).

### Cleared (checked during this audit)

* C1. Placeholder checkpoints outranking real state on restore — cleared:
  `_checkpoint_has_restorable_body` filters placeholders in every selection path
  (restore, best-checkpoint, dashboard band). Issue #278's Codex side is covered by the
  no-write + hook-status path.
* C2. Concurrent same-generation lease reclaimers both winning — cleared: deterministic
  claim names serialize same-generation reclaim; validated re-stat under the pin;
  successor-linked-during-reclaim is moved aside and put back. Covered by
  `tests/test_reclaim_sweep_serialization.py` and the 5-minute claim-sweep fuse.
* C3. `HookDeadline` kill leaking lock candidates forever — cleared by design: the
  sweeper (machine #3) plus the archive-local 10.25s candidate fuse.
* U1 -> C4. Flush-lock steal cascading — cleared by construction: the facade binds the
  flush worker's hard budget to 20s (`_run_session_end_flush_worker` defaults=(20,)),
  so a live worker cannot reach the 120s steal age; the steal fires only on a lock
  leaked by a deadline-killed worker, which is the designed recovery. Even under a
  hypothetical deadline failure (e.g. a platform where the wall-clock guard cannot
  interrupt), the cascade's downstream writes are atomic: dashboard rebuilds are
  documented racing `os.replace` publishes (`_measure/lifecycle.py:827`), session
  collection is WAL SQLite, and the throttle marker bounds duplicate work. No
  reachable corrupt state.
* C5. Checkpoint same-second filename collision — cleared: `compact_capture` names
  checkpoints `{sid}-{YYYYMMDD-HHMMSS}{trigger_suffix}.md` and writes via
  `_write_checkpoint_atomic` (mkstemp + os.replace). A double-registered Stop firing
  two captures for one session inside the same second overwrites the first with
  byte-equivalent tail content (same session, same second, same trigger) — atomic,
  no torn file, negligible content difference. Different triggers carry different
  suffixes. No reachable harmful state.

### Under investigation

* U0 (environment note, not a product bug): `tests/test_consent_gate_race_window.py::
  test_race_window_pretooluse_bash_hook_still_fires` fails at HEAD 86d9374b in this
  sandbox because an extra `ps` ancestor-scan spawn is counted (expects exactly one
  spawn). Reproduced identically with and without this workstream's changes; flagged
  for the QA-matrix owner as a test-environment sensitivity, not filed as a product bug.

### Confirmed

* **K4 (candidate, triage pending). Escape hatch is cold in hook-per-process
  hosts.** `consecutive_denials` has no `file_reads` column, so the denial
  counter is in-memory only and reloads as 0 in every fresh hook process; the
  escape hatch (`MAX_CONSECUTIVE_DENIALS = 3`) that exists to bound denial loops
  can never fire, so a file misjudged as redundant in `block` mode is denied
  indefinitely with no automatic recourse. Evidence:
  `tests/repro_escape_hatch_cold.py` — three fresh `handle_read` processes
  against one session, all judged with counter=0, 0 escapes. The K2/F3 epoch
  guard on the hatch write is defense-in-depth on this currently-cold path.
  Fix direction (persist the counter; schema migration) deliberately NOT
  implemented in this packet — held for triage after K2 content clears.

* **K1. Duplicate keep-warm arm records multiply the per-pause probe cap.**
  Reachable invalid state: more than one active arm record for the same
  (session, transcript snapshot), produced by a double-registered Stop hook (the
  settings-fossil state the installer reconciler exists to clean up) or by any two
  Stop events without transcript growth between them. `write_keepwarm_arm_record`
  appended unconditionally, `pings_fired` is tracked per record, and the ping command
  is `--no-session-persistence`, so a fired ping never bumps the transcript mtime
  that would make the duplicate classify `resumed` or fail the idle re-check.
  Evidence (before the fix): `tests/test_keepwarm_arm_dedup.py` —
  one `keepwarm_tick` fired 2 `claude --resume` pings for one paused session
  (assertion failure showed both `fire_status: ok` decisions). Impact: with the
  LLM-ping escape hatch on, probe spend per pause is multiplied by the registration
  count (default product path is safe: pings need an explicit yes, and the
  zero-spend window never trips the tripwire). Fix: arm-time dedup on
  (session_id, transcript_mtime, byte_size) under the keep-warm lock; a genuine
  re-arm after transcript growth still appends (pinned by
  `test_arm_after_real_turn_appends`). Regression tests:
  `tests/test_keepwarm_arm_dedup.py` (6 tests).
* **K3. Antigravity rollup lease fails open on a degraded data dir — spawn storm.**
  Reachable invalid state: on a read-only or full Antigravity data dir,
  `_touch_rollup_lease` swallowed the OSError, so the 30s `rollup.lease` could
  never be observed held and EVERY `stop` event spawned a detached
  `antigravity-rollup` + `dashboard` pair — a process storm under exactly the
  degraded conditions the lease exists to contain (the Cursor bridge's
  throttle-state write fails closed for this documented reason, R12). Evidence
  (before the fix): `tests/test_antigravity_hook_bridge.py::
  test_stop_fails_closed_when_lease_touch_fails` — two `handle_stop` calls
  against a 0o500 data dir produced 4 detached spawns. Fix: `_touch_rollup_lease`
  returns success and `handle_stop` fails closed when the touch fails, matching
  the Cursor rule; healthy-path behavior pinned by
  `test_stop_still_spawns_when_lease_writeable`. Residual, documented: two
  concurrent stops can still both observe a free lease and both spawn (no
  serialization around check+touch); impact is one duplicate idempotent
  rollup+dashboard spawn, not a storm — same exposure class the Cursor bridge
  closed with a lease lock; candidate follow-up, not fixed here.

* **K2. Read-cache post-reset writer race — confirmed-storage-race; product
  reachability conditional, unproven per host.** Storage-layer interleaving
  (executable evidence): a writer process that judged a Read before a context reset
  (`reset_context_state` on /clear or detected compaction, or the subagent-ledger
  `clear_file_entries`) but commits its `file_reads` upsert after the reset's
  transaction leaves a row claiming the file is in context when the model no longer
  holds it; the next Read would then be judged "unchanged and already in context"
  and denied or outline-served (silent-context-loss class). SQLite serializes
  individual statements, so the judge->write window exists for any two processes
  sharing the per-session db. Host reachability: NOT evidenced. In the primary host
  every read_cache and SessionStart hook in `hooks/hooks.json` is `async: false`
  (awaited), and /clear and auto-compact land between turns, so the ordering argues
  the window cannot interleave there; per-bridge event delivery semantics (Cursor,
  Grok, Antigravity, Hermes, Copilot, Codex) are not proven from this repo. The fix
  is therefore defensive hardening at the storage layer, not a confirmed user-facing
  bug in a shipped host. Evidence (storage layer):
  `tests/test_read_cache_reset_epoch_race.py::test_two_process_interleaving`
  (writer/resetter subprocesses over one db; pre-fix shape resurrects the row, pinned
  by `test_unguarded_upsert_still_works`). Fix: `reset_epoch` counter in
  `session_meta`, bumped inside the `reset_context_state`/`clear_file_entries`
  transactions; `handle_read` snapshots the epoch after the compaction scan;
  `upsert_file_entry(..., expected_reset_epoch=...)` checks-and-inserts in one
  IMMEDIATE transaction and drops the write when the epoch moved (failure mode
  parity with the pre-fix unconditional write under the same 50ms busy budget).
  The guard lives in a new sibling module `reset_epoch.py` (a `SessionStore` mixin
  plus `bump_reset_epoch` / `snapshot_reset_epoch` helpers; `SessionStore` public
  method signatures unchanged) so the already-over-limit `session_store.py` and
  `read_cache.py` do not grow under the repo's file-size gate.
  Judge-driven follow-up (F3/F4): the escape-hatch and invalidate writers were
  also unconditional `file_reads` writers that could resurrect a pre-clear row.
  They are now epoch-guarded at the PRODUCTION call sites: both
  `_check_escape_hatch` invocations in `handle_read` (eligible-structure and
  block-mode branches) forward the snapshotted `reset_epoch`, and
  `handle_invalidate` snapshots `_invalidate_epoch` at hook start and passes it
  to its post-edit rewrite — every `file_reads` writer in `read_cache.py` goes
  through the guard. Real-path tests drive `handle_read` / `handle_invalidate`
  with a reset committing inside the judge→write window and pin BOTH hatch
  branches plus the invalidate rewrite (mutation-checked: unwiring any of the
  three call sites fails its test). Corrupt `reset_epoch` values DROP the write
  and return False (never raise, never normalize to 0): "no reset since the
  corruption" and "reset landed, then corruption" are indistinguishable from
  the value alone, and normalizing would accept a stale epoch-0 writer in the
  second case — resurrecting the row this guard exists to drop. Dropping is
  fail-open (the read/edit proceeds; only the ledger write is skipped) and the
  next reset bump CASTs the value to a clean integer, re-engaging the guard.
  Residuals, documented: (a) `cached_content` upserts stay unconditional —
  they cannot flip a Read judgment to redundant on their own (the `file_reads`
  row drives that decision). (b) Corruption ABA: after external corruption of
  the stored epoch, the next reset heals it to '1', which can COLLIDE with a
  stale writer's epoch (1 → 2 → corrupt → heal 1) and accept it — the guard
  bounds resets, not external corruption of `session_meta`, and no product
  writer produces a non-integer value. Regression tests:
  `tests/test_read_cache_reset_epoch_race.py` (13 test functions, 19 pytest cases) +
  `tests/test_read_cache_reset_epoch_integration.py` (6 tests).
---

## 22. Issue grouping

Grouped fix proposals land here once a finding is confirmed. Draft groups are reported
for approval before any public issue is filed.

* **G1 (single-finding group, keep-warm arm integrity) - HELD for trusted-channel
  review, not filed:** K1. Small, self-contained: arm-time dedup + 6 regression
  tests in `tests/test_keepwarm_arm_dedup.py`. No other confirmed keep-warm findings
  group with it yet.

* **G3 (single-finding group, Antigravity rollup lease) - HELD for trusted-channel
  review, not filed:** K3. Draft title: "Antigravity bridge: fail closed when the
  rollup lease can't be written (degraded data dir)". Body draft: impact (detached
  rollup+dashboard spawn per stop on a read-only/full data dir), root cause
  (swallowed OSError in _touch_rollup_lease), repro
  (test_stop_fails_closed_when_lease_touch_fails - 4 spawns from 2 stops pre-fix),
  fix (fail-closed touch mirroring the Cursor R12 rule), residual (concurrent-stop
  duplicate spawn, candidate lease-lock follow-up).

* **G2 (single-finding group, read-cache reset integrity) - HELD for trusted-channel
  review, not filed:** K2. Draft title: "Read cache: harden file_reads writes against
  post-reset resurrection (reset epoch)". Body draft must carry the K2 label verbatim:
  confirmed storage-layer race (two-process repro), product reachability conditional
  and NOT evidenced per host (primary-host hooks are all awaited, async: false); the
  change is defensive hardening, not a confirmed user-facing bug fix. Root cause
  (unconditional upsert outside any reset-aware transaction), repro
  (tests/test_read_cache_reset_epoch_race.py, 13 test functions / 19 pytest cases incl. two-process
  interleaving, corrupt-epoch drop and bad-type coverage;
  tests/test_read_cache_reset_epoch_integration.py, 6 real-path tests),
  fix (reset_epoch guard, one IMMEDIATE transaction; every file_reads writer in
  read_cache.py guarded at its production call site; corrupt stored epoch drops
  fail-open).

---

## 23. Test enforcement

| Machine | Existing coverage |
|---|---|
| LeaseLock | `tests/test_leaselock_acquire_free_retry.py`, `tests/test_reclaim_sweep_serialization.py`, `tests/test_concurrency_perf_hardening.py` |
| Sweeper | `tests/test_reclaim_sweep_serialization.py` |
| Flush/backfill | `tests/test_stuck_session_compact_restore_budget.py`, `tests/test_sessionend_fossil_reconcile.py` |
| Consent gate | `tests/test_consent_gate_race_window.py`, `tests/test_consent_fast_route.py` |
| Keep-warm arm dedup (K1) | `tests/test_keepwarm_arm_dedup.py` |
| Read-cache reset epoch (K2) | `tests/test_read_cache_reset_epoch_race.py`, `tests/test_read_cache_reset_epoch_integration.py` |
| Antigravity rollup lease (K3) | `tests/test_antigravity_hook_bridge.py::test_stop_fails_closed_when_lease_touch_fails`, `::test_stop_fails_closed_when_lease_touch_raises`, `::test_stop_still_spawns_when_lease_writeable` |
| Tools loaded on demand (20a) | `tests/test_tool_loading.py`, `desktop/token-optimizer-desktop/tests/pure/tool-loading.spec.ts`, `desktop/token-optimizer-desktop/tests/engine/tool-loading.test.ts` |
| Rows already sent (20s) | `desktop/token-optimizer-desktop/tests/engine/sent-rows.test.ts`, `desktop/token-optimizer-desktop/tests/engine/skill-hold.test.ts`, `desktop/token-optimizer-desktop/tests/pure/sent-rows.spec.ts` |
| Shared session listings (20b) | `tests/test_shared_prefix_savings.py`, `desktop/token-optimizer-desktop/tests/pure/prefix.spec.ts`, `desktop/token-optimizer-desktop/tests/engine/prefix.test.ts` |
| Prompt-guess pause (20c) | `tests/test_suggestion_savings.py`, `desktop/token-optimizer-desktop/tests/pure/suggestions.spec.ts`, `desktop/token-optimizer-desktop/tests/engine/suggestions.test.ts` |
| Skill-list hold (20d) | `desktop/token-optimizer-desktop/tests/pure/skill-hold.spec.ts`, `desktop/token-optimizer-desktop/tests/engine/skill-hold.test.ts` |
| Shell startup errors (20e) | `tests/test_shell_noise.py` |
| Lines already shown (20f), Bash saving check (20g) | `tests/test_shrink_shown_truth.py`, `tests/test_carry_result_shrink.py` |
| Skill-list policy (20h) | `tests/test_skill_listing_policy.py`, `tests/test_skill_listing_delivery.py`, `tests/test_skill_listing_integration_review.py` |
| Upgrade correction (20i) | `tests/test_booked_correction.py`, `tests/test_meter_review.py` |
| Queue that books session savings (20m) | `tests/test_lever_materialize.py`, `tests/test_every_saving_reaches_the_total.py` |
| Cache lifetime (20n) | `tests/test_cache_ttl_causal_cohorts.py`, `tests/test_cache_ttl_launch_delivery.py`, `tests/test_cache_ttl_integration_review.py` |
| MCP cache stability (20o) | `tests/test_mcp_cache_stability.py`, `tests/test_meter_review.py` |
| Setup trims (20p) | `tests/test_structural_ledger.py`, `tests/test_meter_review.py`, `tests/test_booked_correction.py` |
| Duplicate-rule offers (20q) | `tests/test_dedupe_live_copies.py`, `tests/test_instruction_audit.py` |

New regression tests added by this workstream are listed here as they land.
