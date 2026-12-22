# Hook Architecture

This document describes Token Optimizer's hook system for security reviewers and pen testers. It covers what hooks fire, what data they access, what they write, and the security boundaries that constrain them.

## Execution Model

```
Host platform tool call
  -> Hook event (PreToolUse, PostToolUse, SessionStart, etc.)
    -> python-launcher.sh (shebang resolver)
      -> hooks/run.py (stdlib-only dispatcher)
        -> Consent check (fail-open, inline config read)
          -> Target script (measure.py, read_cache.py, etc.)
            -> Local file write (SQLite / JSON / markdown)
```

**Key properties:**
- `run.py` always exits 0 (never blocks a tool call, even on errors)
- 120-second timeout per hook invocation (child process killed on timeout to prevent SQLite lock starvation)
- Subprocess isolation: each hook script runs as a subprocess, not imported
- `run.py` is stdlib-only Python (~600 lines, no imports from the skills tree)

## Hook Inventory

| Event | Target Script | Purpose | Data Read | Data Written |
|-------|--------------|---------|-----------|-------------|
| **PreToolUse[Read]** | `read_cache.py --quiet` | Detect redundant file reads, serve structure maps | Session store SQLite, target file | Session store (file entry, cached content) |
| **PreToolUse[Agent\|Task]** | `measure.py checkpoint-trigger --milestone pre-fanout` | Checkpoint before sub-agent fan-out | Session transcript | Checkpoint markdown file |
| **PreToolUse[mcp__.*]** | `refetch_guard.py --quiet` | Deny an exact duplicate MCP call after a large result was archived, and hand back the `expand` command | Session archive manifest (session store) | None |
| **PreCompact** (x3) | `measure.py dynamic-compact-instructions` | Generate context-aware compaction instructions | Session transcript, trends.db | Compact instructions (stdout) |
| | `measure.py compact-capture --trigger auto` | Capture checkpoint before compaction | Session transcript | Checkpoint markdown + events JSONL |
| | `read_cache.py --clear` | Clear read cache (context is about to compact) | None | Session store (cleared) |
| **SessionStart** (x1) | `sessionstart_runner.py` | Consolidated dispatcher: ensure-health, forced quality-cache warm, and (on a `compact` start) compact-restore, and (on a `compact` or `clear` start) a reset of the session's already-in-context records, then the new-session checkpoint pointer | Session transcript, checkpoint files, settings.json, config.json, session store | settings.json (cleanupPeriodDays; subagentPromptCacheTtl only under the `TOKEN_OPTIMIZER_SUBAGENT_CACHE_1H=1` opt-in, when the cached verdict says it pays), config.json (consent backfill), quality-cache-*.json, session store (read ledger, delta baselines, command outputs and streaks cleared), stdout injection |
| **StopFailure** | `measure.py compact-capture --trigger stop-failure` | Checkpoint on failure | Session transcript | Checkpoint markdown |
| **UserPromptSubmit** (x1) | `userpromptsubmit_runner.py` | Consolidated dispatcher: prompt-continuity, verbosity steer, quality-cache warn, and (gated to remote/container/Cowork or Codex sessions) ensure-health, forced cache warm, compact-restore | quality-cache-*.json, checkpoint files, config.json, settings.json | None (stdout injection) |
| **PostToolUse** (x1, consolidated) | `posttooluse_runner.py` | Consolidated dispatcher, one process per tool call: bash output compression (Bash), result archiving (Bash, Read, Glob, Grep, Agent, mcp__.*), context-intel scoring (Bash, Read, Grep, Glob, mcp__.*), read-cache invalidation (Edit, Write, MultiEdit, NotebookEdit), throttled quality-cache update | Tool output (stdin), session transcript | Session store (activity log, invalidated entries), tool-archive JSON (credential-redacted), quality-cache-*.json |
| **PostToolUseFailure[Bash]** | `posttooluse_runner.py` | Same consolidated dispatcher, failure-event branch (failed Bash output archived, not compressed) | Tool output (stdin) | As PostToolUse |
| **Stop** | `stop_runner.py` | Consolidated dispatcher: compact-capture (checkpoint on stop), session-end-flush (deferred metrics), keepwarm-arm | Session transcript | Checkpoint markdown + events JSONL, trends.db (session metrics) |
| **SessionEnd** | `stop_runner.py` (async, 60s) | Same consolidated runner, branching on the event name: full session flush (session-end-flush --trigger end --defer) | Session transcript, trends.db | trends.db, dashboard.html, checkpoint |
| **PostCompact** | `measure.py quality-cache --force` | Re-warm quality cache after compaction | Session transcript | quality-cache-*.json |
| **CwdChanged** | `read_cache.py --clear` | Clear read cache on directory change | None | Session store (cleared) |

## Security Boundaries

### No Shell Execution

- `run.py` uses `subprocess.Popen(cmd)` with a list of arguments, never `shell=True`
- `bash_compress.py` and the host bridges reject commands containing shell metacharacters: `;|&$(){}><\n\r\x00`
- Only a whitelist of safe environment variables (`HOME`, `PATH`, `LANG`, `TERM`, `USER`, `SHELL`, `TMPDIR`) can be passed through command rewrites
- **No hook approves a command for you.** On Claude Code, Token Optimizer never returns a permission `allow`. Bash output is compressed after the command has run, so permission prompts, `ask` and `deny` rules and auto mode checks all apply to the exact command Claude sent.

### Path Traversal Protection

- Session IDs are sanitized to `[a-zA-Z0-9_-]` with UUID fallback
- Plugin data directory resolution rejects symlinks and requires all paths to resolve inside the runtime home
- Checkpoint trigger names are sanitized to prevent path injection in filenames

### Consent Gate

The consent check runs in `run.py` before any script is dispatched:

1. Read `config.json` from the env-derived config path (inline, no imports from skills tree)
2. If `enterprise_consent_shown` is True: proceed
3. If `enterprise_consent_shown` is False (`consent --reset`): exit 0 until `consent --grant`; showing the notice again does not grant it
4. If absent but `v5_welcome_shown` is True: backfill consent atomically, proceed
5. If neither key is present: proceed (first-run window, before the notice is recorded)
6. On any error: exit 0 (fail-open)

### Data Isolation

- Each hook receives input via stdin (the host platform's hook payload)
- Hooks cannot access other hooks' stdin or intercept each other's output
- File writes are scoped to Token Optimizer's own data directories
- No hook reads or writes to the user's project source code (except reading files for the read cache, which is the host platform's Read tool operation being intercepted)

## What Hooks Modify in Host Platform Config

`ensure-health` (SessionStart) writes to the host platform's `settings.json`:

- `cleanupPeriodDays: 99999` (preserves transcripts for trend analysis; written once, and if you remove it, it stays removed)
- `subagentPromptCacheTtl: "1h"` (Claude Code 2.1.243+ only; advise-only by default -- the verdict is a recommendation in `subagent-cache status`/doctor/quick/coach, never a write; only `TOKEN_OPTIMIZER_SUBAGENT_CACHE_1H=1` opts in to the automatic write + its 14-day payoff tripwire, `=0` never; skipped when the user, an env var, or a managed/project/local settings file already answers; the session-start hook only reads a cached verdict, and a detached background scan produces it; `measure.py subagent-cache enable` applies the recommendation, `disable` undoes what Token Optimizer set, finally)
- Daemon-related config (dashboard server plist registration on macOS)

These are the only modifications to host platform configuration. All other writes go to Token Optimizer's own data directories.

## Attack Surface Analysis

**Can hooks exfiltrate data?**
No telemetry. The hooks send nothing to us or to any analytics service. Keep-warm, when on, has the host send the paused session to its model provider. Dashboard checks stay on localhost, and the Claude cloud kit's installer downloads its package. The separate Cowork diagnostics (`cowork/to-hook-probe`, which optionally POSTs a redacted env dump to a collector URL you configure, and `cowork/collector/`) do touch the network, but they ship only in the Cowork payload, not in this hook tree.

**Can hooks execute arbitrary code?**
No. No `eval()`, `exec()`, `importlib.import_module(variable)`, or dynamic code loading from external sources. All subprocess calls use static command lists.

**Can hooks modify user source code?**
No. Hooks only write to Token Optimizer's own data directories. The read cache reads project files but writes are to session store SQLite, not back to the source.

**Can a malicious actor register rogue hooks?**
The host platform's `settings.json` is user-writable. An attacker with local filesystem access could add malicious hook entries. Token Optimizer does not perform integrity verification on hook registrations. This is a documented limitation (see SECURITY.md).

**Can hook output influence the AI assistant?**
Yes, by design. Several hooks inject content into the conversation via stdout (checkpoint restore, quality warnings, compaction instructions). This content is controlled by Token Optimizer's own code, not by external input. The injected content is derived from locally stored data (checkpoints, quality scores) that was written by previous Token Optimizer hook invocations.

## Antigravity hooks

The Google Antigravity adapter (`agy` CLI, Antigravity 2.0 app, IDE) registers
a user-level plugin at `~/.gemini/config/plugins/token-optimizer/` with four
events:

| Event | Handler | Purpose |
|-------|---------|---------|
| `SessionStart` | `antigravity_hook_bridge.py session-start` | Crash notice via `systemMessage`: one fixed sentence, only when the previous session in the same folder ended without a clean shutdown |
| `PreInvocation` | `antigravity_hook_bridge.py pre-invocation` | Context nudge via `systemMessage`, deduplicated per conversation and threshold; on installs whose `hooks.json` predates `SessionStart`, also that one-time crash notice on the first invocation (`invocationNum` 0, or 1 on older builds) |
| `PreToolUse[run_command]` | `antigravity_hook_bridge.py pre-tool-use` | Bash output compression via `bash_compress.py` (R13a re-validates argv) |
| `Stop` | `antigravity_hook_bridge.py stop` | Detached, lease-debounced rollup + dashboard regeneration |

Two disclosures specific to this adapter:

- **Consent gate lives in the bridge.** Unlike the Claude `run.py` consent
  check, the Antigravity bridge reads `~/.gemini/token-optimizer/config.json`
  itself; every handler no-ops to `{}` until the installer records
  `antigravity_consent: true` (R20). It fails open and never blocks a turn.
- **No restore-file text reaches the model.** The restore file records the
  previous session's model, token totals, topic, and workspace
  (topic/workspace originate from Antigravity's `conversation_summaries.db`,
  filtered to printable characters and capped at 200 characters per field,
  R22). The bridge injects none of it: a clean previous session injects
  nothing, and an incomplete one in the same folder injects one fixed
  sentence. The workspace is used only for that folder check.

## Desktop status bar

The plugin's `hooks/hooks.json` also names one hooks module under `modules`: `desktop/token-optimizer-desktop/hooks/register.tsx`. It is not a hook runner: it uses Claude Code's mods feature (2.1.287+) to draw a status bar above the prompt in the Claude desktop app, and to load rarely used built-in tools on demand and shorten rarely used MCP instructions in every kind of session (next two sections). It adds no entries to the hook inventory above. The status bar is drawn in the desktop app alone; **Shared session listings** below runs on every surface and **Unused prompt guesses** in the terminal. Older Claude Code versions skip the module and run every hook above as before. The Codex and Cowork builds leave it out.

- **Install**: comes with the main plugin; nothing extra to install.
- **Reads**: Token Optimizer's local data (its quality cache, the installed-plugins list, and `measure.py status-bar`), the session itself, and the current git branch. No network access of its own.
- **Writes**: one small receipt per session for each of the two when it acted (next two sections), and no other files of its own. `status-bar` keeps a small per-session cache under Token Optimizer's data folder, refreshed in the background, and the plugin keeps its own state in Claude Code (its stored values and a pending Start fresh hand-off). Its three buttons and the **Full dashboard** link (in the unfolded line) act only on a click: Clean up compacts using Token Optimizer's guidance, Start fresh saves a checkpoint and clears after a second click, and Keep warm sends a manual one-click cache refresh that uses a small amount of usage. Full dashboard runs `measure.py dashboard --user` (the same dashboard the `token-dashboard` skill opens) and opens it in your default browser; `--user` marks the run as a person's click, so the 20-second hook budget does not cut off a heavy rebuild.
- **Shared session listings** (`hooks/prefix.ts`): Claude Code announces the available skills, agents and MCP servers in the first message of every session, so each session pays to write them to the prompt cache again. When a setup (model, folder, tools, commands) has announced the same text before, the module places it in the system prompt instead and leaves the message row empty. A session that starts within the cache's life of another then reads it at the cheaper rate. The words Claude receives are the same. A subagent's rows, a changed listing, a resumed conversation that was never shared and an unknown setup are all left as Claude Code sends them. It keeps up to 12 setups' listings in the plugin's own store on this machine. Turn it off with `TOKEN_OPTIMIZER_SHARED_PREFIX=0`; sessions already open keep their prompt until they end. The dashboard line "Shared session listings" shows what it saved or cost, marked estimated.
- **Unused prompt guesses** (`hooks/suggestions.ts`, rules in `src/suggestions.ts`): after a turn, the terminal can ask the main model to guess your next prompt and shows it in grey. That request reads the whole conversation again. When you have typed your own prompt over 40 guesses in a row, the module declines the next ones, says so once, and still lets 1 in 20 through; using a guess, even an edited one, brings them all back. Claude's own work is unchanged. If you turned guesses on by name (`promptSuggestionEnabled` or `CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION`), they are never declined. The words of a guess or a prompt are compared in memory and never stored. Off switch: `TOKEN_OPTIMIZER_SUGGESTION_PAUSE=0`.
- **Skill list size** (`hooks/skill-hold.ts`, rules in `src/skill-hold.ts`): Claude Code gives the skill list a fixed size. When Token Optimizer lists unused skills by name only, the host gives the freed room to other skills' descriptions, which spends most of the saving. The module remembers how long each skill's text was before (a size and a fingerprint, never the text) and cuts only the regrown part, back to the same words. A skill you used lately, a rewritten description and room you made by removing a skill all keep the host's text. It does nothing unless name-only entries of Token Optimizer's own are in force. Off switch: `TOKEN_OPTIMIZER_SKILL_HOLD=0`.
- **Switch**: Anthropic can turn mods off remotely. When off, the bar does not appear and nothing else changes.
- **Settings**: `TOKEN_OPTIMIZER_STATUS_BAR=0` hides the bar and `TOKEN_OPTIMIZER_STATUS_BAR_ANIMATE=0` keeps Clawd still, set in the `env` block of `~/.claude/settings.json` like the other Token Optimizer switches.

## Tools loaded on demand

Claude Code sends the full description of every built-in tool with every request. The same hooks module moves the ones you hardly use behind ToolSearch, Claude Code's own on-demand loader. They stay listed by name and load the first time they are needed. The list of waiting tools also names each MCP server once: `mcp__mail__read` and `mcp__mail__send` become `mcp__mail__{read,send}`. No name is dropped.

- **Which tools**: a built-in tool that came along in at least 20 of your sessions from the last 30 days and was used in 5% of them or fewer, or in at least 10 and never used. It moves back once you use it in more than 10%. Everyday tools (Bash, Read, Edit, Write, Skill, ToolSearch) never move. Neither do MCP tools you chose to keep in front.
- **Where the decision is made**: `_measure/tool_loading.py`, in the background after a session ends. It reads your local transcripts and writes `tool-loading.json` in Token Optimizer's data folder: tool names, a date and an id. The module reads that file once when Claude Code starts and ignores it after 45 days.
- **Receipt**: the module writes `tool-loading-receipts/<session id>.json`, the names and description sizes of the tools it moved and how much shorter the list got. Savings are counted only when a receipt exists and Claude Code's own record agrees. Receipts are removed after 60 days.
- **Cost of a wrong guess**: one ToolSearch call. That cost, the longer name list and any cold cache are subtracted from the saving.
- **Left alone**: with `ENABLE_TOOL_SEARCH=false`, on models without tool search, and for subagents with a fixed tool list, Claude Code keeps the tools in front as usual.
- **Switch**: `TOKEN_OPTIMIZER_TOOL_LOADING=0` in the `env` block of `~/.claude/settings.json` turns both parts off from the next session.

## Shorter MCP guides

Every MCP server can bring instructions, and Claude Code sends all of them with every request. For servers you hardly use, the same hooks module sends the first sentence and a note that the rest is coming. The whole text arrives with the first tool of that server that is loaded or called. Tool names stay listed, so the model still finds them.

- **Which servers**: the same limits as above, counted per server. One you use is never shortened, nor is a text whose end the module cannot tell for certain.
- **Where the decision is made**: `_measure/listing_trim.py`, in the background after a session ends. It writes `listing-trim.json` in Token Optimizer's data folder: server names, a date and an id. The module ignores it after 45 days.
- **Receipt**: `listing-trim-receipts/<session id>.json` holds what was shortened and the whole text still owed, so a resumed session gets it too. It is written before the short text is sent; if it cannot be written, nothing is shortened. A fork has no receipt, so it takes the text from the 20 newest receipts that still hold it, and earns no savings. Receipts are removed after 60 days.
- **Left alone**: agent descriptions, and everything inside subagents.
- **Switch**: `TOKEN_OPTIMIZER_LISTING_TRIM=0` in the `env` block of `~/.claude/settings.json`. Text already promised in a running session still arrives.

## Shorter skills after a compaction

After a compaction, Claude Code sends every skill you used in the session once more and carries it in every request that follows. Off by default. Switched on, the hooks module shortens the older long ones: opening, headings and rule lines stay, and Claude is told which file holds the rest.

- **Which skills**: 6,000 characters or more, and not the one used last. A skill that Claude opened again after it was shortened stays whole for 30 days. A skill whose file is gone or has changed is never shortened. Skills inside subagents are left alone.
- **It stops by itself**: if at least five sessions of the last 30 days had shortened skills and together they lost money, nothing is shortened until those sessions are older than 30 days. Opening a skill again costs one more request, so for some people this does not pay.
- **Your files are never edited**, and neither are a plugin's.
- **Where it is counted**: `_measure/skill_bodies.py`, in the background after a session ends. It writes `skill-bodies.json` in Token Optimizer's data folder: names of skills that stay whole, a date, and whether it stopped. Without that file, or when it is older than 45 days, nothing is shortened.
- **Receipt**: `skill-bodies-receipts/<session id>.json` holds skill names and sizes, never text. Receipts are removed after 60 days.
- **Why it is off**: when Claude needs a shortened skill it opens the file again, and that extra request can cost as much as the shorter text saved. It pays in long sessions with several big skills. In typical sessions it came out between a small loss and a small gain.
- **Switch it on**: `TOKEN_OPTIMIZER_SKILL_BODIES=1` in the `env` block of `~/.claude/settings.json`. It starts working once one session has ended after that.

## Generating a Security Report

```
python3 measure.py security-report        # human-readable report
python3 measure.py security-report --json  # machine-readable for automated assessment
```

The report covers: installed hooks, their target scripts, data store inventory with file permissions, consent status, retention configuration, and credential scanning coverage.
