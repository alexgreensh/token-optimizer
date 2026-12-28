# CLI Reference

## Core Commands

- `measure.py report` -- Token overhead report with per-component breakdown
- `measure.py snapshot [label]` -- Save a measurement snapshot
- `measure.py compare` -- Compare before/after snapshots
- `measure.py dashboard [--user] [--coord-path PATH]` -- Generate interactive HTML dashboard (`--user` marks a person-initiated run so the 20s hook budget does not apply on piped stdin). Without `--serve`, `--days` or `--coord-path` it opens the last page at once with "As of <time>. Renewing." on it, then builds the new one; the open page switches over by itself, or says that renewing failed
- `measure.py setup-daemon [--uninstall]` -- Bookmarkable dashboard URL (macOS/Windows)
- `measure.py trends [--days N] [--json]` -- Skill adoption, model mix, overhead over time
- `measure.py health` -- Session hygiene: stale/zombie sessions, version checks

## Quality & Compaction

- `measure.py quality [session-id|current]` -- 7-signal quality score (0-100)
- `measure.py setup-smart-compact [--dry-run|--status|--uninstall]` -- Smart Compaction hooks
- `measure.py compact-capture` -- Internal: checkpoint before compaction
- `measure.py compact-restore` -- Internal: restore after compaction
- `measure.py compact-instructions [--json]` -- Generate project-specific compaction guidance
- `measure.py list-checkpoints [--cwd PATH] [--max-age MINUTES]` -- List session checkpoints

## Active Compression (v5)

- `measure.py v5 status` -- Show all features with current state
- `measure.py v5 enable|disable <feature>` -- Toggle a feature
- `measure.py v5 info <feature>` -- Full details for one feature
- `measure.py compression-stats [--days N]` -- Measured savings from local telemetry

## Context Tools

- `measure.py git-context [--json]` -- Suggest files based on git state
- `measure.py read-cache-stats --session ID` -- Cache stats for a session
- `measure.py read-cache-clear` -- Clear all caches
- `measure.py attention-score` -- Score CLAUDE.md attention placement
- `measure.py attention-optimize --dry-run` -- Preview optimized section order
- `measure.py memory-review [--json|--apply|--stale-days N]` -- MEMORY.md structural audit

## Model Routing

- `measure.py inject-routing [--dry-run]` -- Inject model routing block into CLAUDE.md
- `measure.py setup-coach-injection [--uninstall]` -- Inject coaching block

## Deterministic Candidates

- `measure.py deterministic-candidates [--days N] [--json] [--budget SECONDS] [--max-sessions N] [--no-cache]` -- Parts of your workflow that could be plain code instead of model calls: repeated tool-call sequences (3+ calls in 3+ sessions), templated subagent launches (5+), polling loops (the same literal command, or a `sleep`-and-recheck pattern, 4+ times with no edit between), parameter sweeps (one normalised command shape run 4+ times over distinct parameters), and passing test/build/lint turns whose reply was short. Local, read-only, no model calls; every figure is "measured on your transcripts". `tokens` and `cost_usd` are what the turns that ran those calls used (whole-turn input including cache reads, plus output; API-equivalent dollars), not what a script would save: moving a step to code removes those turns, so the saving is at most this much. An inline script (`python3 - <<'EOF'`, `python3 -c`, `bash -c`, `node -e`, `ruby -e`, `perl -e`, here-strings) counts as the same command only when its body matches, examples are credential-redacted command shapes, top 10 by tokens. Default window 30 days; the progress line goes to stderr, at most every 2 s, and only when stderr is a terminal; results are cached in the Token Optimizer data dir keyed by the newest transcript. `measure.py coach --json` carries the same block as `deterministic_candidates` (8 s budget, `"partial": true` if it ran out). Claude Code and Codex are measurable; other runtimes return `not measurable on <runtime>`.

## JSONL Toolkit

- `measure.py jsonl-inspect` -- Stats, record counts, largest records
- `measure.py jsonl-trim --dry-run` -- Preview trimming large tool results
- `measure.py jsonl-dedup --dry-run` -- Preview removing duplicate reminders

## Other

- `measure.py savings` -- Cumulative dollar savings report
- `measure.py next [--json] [--all]` -- Every change worth making, its estimated monthly dollars, and a total that counts each dollar once
- `measure.py pilot-report [--json]` -- Weekly pilot report for Slack: capacity since install, all-in savings, routing state, setup trims, nudge follow-through
- `measure.py expand [--list|<tool-use-id>|--search <query>]` -- Retrieve archived tool results, or search by keyword/lineage
- `measure.py setup-hook [--uninstall]` -- SessionEnd tracking hook
- `measure.py setup-quality-bar [--uninstall]` -- Terminal status line
- `measure.py plugin-cleanup` -- Detect duplicate skills and archive overlaps
- `measure.py check-hook` -- Check if SessionEnd hook is installed
- `measure.py recommendations [status|refresh] [--json]` -- The daily-measured usage recommendations record (compact window, subagent cache lifetime): `status` (default) prints it, `refresh` re-measures now in a bounded run. Advice only; never writes either setting (Claude Code)

## Codex Commands

- `measure.py codex-install --project PATH [--profile balanced|quiet|telemetry|aggressive]`
- `measure.py codex-doctor --project PATH [--json]`
- `measure.py codex-compact-prompt [--install|--uninstall|--status]`
- `measure.py codex-skill [enable|disable] NAME`
- `measure.py codex-mcp [enable|disable] NAME`

## Cursor Commands

- `measure.py cursor-install` -- Wire Token Optimizer into `~/.cursor/hooks.json` (read-merge-write)
- `measure.py cursor-uninstall` -- Remove only Token Optimizer's hook entries + payload
- `measure.py cursor-doctor [--json]` -- Readiness report (binary, home, hooks, payload, data planes, daemon port 24846)
- `measure.py cursor-doctor --probe` -- Replay each wired event through the installed command
- `TOKEN_OPTIMIZER_RUNTIME=cursor measure.py cursor-summary` -- Token/quality session summary (no cost headline by design)
- `TOKEN_OPTIMIZER_RUNTIME=cursor measure.py cursor-rollup` -- Ingest Cursor sessions into the trends DB

## Feature Controls

### Read-Cache
- Default ON (warn mode). Disable: `TOKEN_OPTIMIZER_READ_CACHE=0`
- Modes: `TOKEN_OPTIMIZER_READ_CACHE_MODE=warn` (default) or `=block`
- Decisions log: `~/.claude/token-optimizer/read-cache/decisions/`

### Post-Compact Re-Read Guide
- Restore-time range hints (`## Working File Ranges`): default ON (`TOKEN_OPTIMIZER_POSTCOMPACT_REREAD_GUIDE=off` or `config.json` `"postcompact_reread_guide_mode": "off"` to opt out). Costs zero extra turns.
- PreToolUse whole-file Read steer: default OFF, opt-in via `TOKEN_OPTIMIZER_POSTCOMPACT_REREAD_STEER=on` or `config.json` `"postcompact_reread_steer_mode": "on"`. Default is OFF because the corrected post-compaction re-read ceiling is 0.05-0.08% of bill after host-billed media sizing, and a PreToolUse steer/deny can cost an extra model turn when the model needs the full file.

### Efficiency Grading
Grades: S (90-100), A (80-89), B (70-79), C (55-69), D (40-54), F (0-39).
Shown in status line (`Quality A 82`), dashboard, coach, and CLI.

### .contextignore
Create `.contextignore` in project root or `~/.claude/.contextignore` (global). Uses gitignore-style glob patterns. Hard-blocks regardless of read-cache mode.

To reserve a Keep warm attempt through the CLI, send a JSON receipt on standard input:

```bash
printf '%s' '{"action":"warm-prepare","action_id":"ATTEMPT_ID","session_id":"SESSION_ID","timestamp":UNIX_SECONDS,"transcript_path":"/path/to/SESSION_ID.jsonl","byte_size":FILE_SIZE,"transcript_mtime":FILE_MTIME}' | python3 <plugin>/skills/token-optimizer/scripts/measure.py mod-action
```

Replace the placeholders with the current transcript's exact file size and modification time, a unique attempt ID, and the current Unix time. The response is JSON. This reserves the booking; the caller must perform the warm request and submit its usage as a `warm` receipt, or send `warm-cancel` if it does not run.
