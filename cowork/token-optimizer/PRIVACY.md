# Privacy Policy

**Token Optimizer** is a source-available developer tool that runs entirely on your local machine. It optimizes AI coding assistant context windows across Claude Code, Codex, OpenClaw, OpenCode, Hermes, and Google Antigravity.

## No External Data Transmission

- **No telemetry**: No usage data, analytics, or metrics are sent anywhere.
- **Network use**: Measurement sends nothing. The dashboard server listens on loopback (127.0.0.1) unless you set a LAN host. An open dashboard page asks Google Fonts for its fonts and GitHub for the star count. Install and update checks contact GitHub (`api.github.com`) to verify release integrity, and the Claude cloud kit's installer downloads its package from the npm registry; no product data is sent. One request you can turn off: Keep-Warm, on by default in Claude Code after a one-line notice in the terminal, asks your own Claude Code to send a short request that resumes the paused session, so that session goes to your model provider again and spends plan limits or API credits. Turn it off with `measure.py keepwarm-decide set off`.
- **No third-party data processors**: No tracking pixels or analytics services.
- **No accounts required**: No sign-up, login, or registration.

## What Token Optimizer Reads

To perform its analysis, Token Optimizer reads files that already exist on your machine:

- Host platform session transcripts (JSONL files under `~/.claude/projects/`)
- `~/.claude/settings.json` and project-level `.claude/settings.json`
- `~/.claude/CLAUDE.md`, project-level `CLAUDE.md`, and `~/.claude/MEMORY.md`
- Skill and command directories under `~/.claude/`
- MCP server configurations
- Google Antigravity's `~/.gemini/{antigravity-cli,antigravity,antigravity-ide}/`
  conversation stores: only `gen_metadata.data`, `steps.step_type` and step
  timestamps, and a fixed set of summaries columns (`title`, `workspace_uris`,
  `killed`, `not_fully_idle`, `last_modified_time`, `nesting_depth`). Prompt
  text (`history.jsonl` `display`, summaries `preview`), tool arguments in step
  metadata, and `trajectory_metadata_blob` are never read or stored.

These files are read locally and never transmitted.

## What Token Optimizer Stores

Token Optimizer writes several local data stores. On macOS and Linux, the stores that hold text, file paths or tool output from your sessions are readable only by you (`0o600` files). Small bookkeeping files (timers, counters, version marks) and the shared parent folders get your system's default permissions. On Windows, Python cannot apply these POSIX modes (`os.chmod` only toggles the read-only flag), so the stores inherit the access rules of your user profile folder, which by default grants access only to your account, Administrators, and SYSTEM.

### Session Metrics Database (trends.db)

SQLite database containing per-session aggregates: token counts, model usage, cost estimates, session UUIDs, JSONL file paths, and a session topic (up to 120 characters of your first message, credential-redacted). Used for the dashboard and savings tracking.

- **Path:** `<plugin-data>/data/trends.db`
- **Retention:** Configurable via `TOKEN_OPTIMIZER_TRENDS_RETENTION_DAYS` (default: unlimited)
- **Sensitive content:** The session topics, and JSONL file paths which embed the local username as a path component

### Connector Records (connector-records-v1.db)

SQLite database that saves the dashboard from reading every transcript again. For each recent transcript it holds connector and tool names, timestamps, sizes and hashed tool-call ids. It holds no transcript text, tool arguments or results, and transcript paths are hashed. A transcript whose records are anything but names and sizes is not stored.

- **Path:** `<plugin-data>/data/connector-records-v1.db` (owner-only, mode 0600)
- **Retention:** Capped at 32 MB of records; the oldest transcripts are dropped first. After a complete scan, records of transcripts outside the dashboard's window are removed; a scan that was incomplete (for example, an unreadable line) removes nothing else. A corrupt or foreign file is deleted and rebuilt. `purge` and `cleanup` delete it, and it can be deleted at any time
- **Sensitive content:** Names of the connectors you use

### Report Cache (report-inputs.db)

SQLite database that saves reports from reading every transcript again. For each transcript it holds the results of parsing it: token counts, costs, times, models, tool, skill and connector names, the session topic, and the start (up to 300 characters, credential-redacted) of that session's most expensive prompts. It also holds the process ids and versions of running sessions. Transcript paths are hashed.

- **Path:** `<plugin-data>/data/report-inputs.db` (owner-only, mode 0600)
- **Retention:** No time limit. A transcript that changes replaces its own entry. `purge` deletes the file, and it can be deleted at any time; the next report rebuilds it
- **Sensitive content:** The session topics and the prompt excerpts

### Per-Session File Cache (session stores)

SQLite databases with file read records, content hashes, token estimates, and cached file content (up to 50KB per file). **Cached content is credential-redacted before storage** (see [Credential Handling](#credential-handling)).

- **Path:** `<plugin-data>/data/session-store/<session-id>.db`
- **Retention:** Expires after 48 hours without use, configurable via `TOKEN_OPTIMIZER_CACHE_RETENTION_HOURS` (1 to 720). Expired stores are removed when the read cache of all sessions is cleared (`measure.py read-cache-clear`); `measure.py purge` removes all of them
- **Sensitive content:** Cached source code content (credential-redacted). Activity log with tool call summaries.

### Checkpoints

Truncated conversation context for session continuity. Each checkpoint is two files with the same name: a Markdown file that can be restored into a session, and a JSON file with the full details. **Both are credential-redacted before storage**; if that fails, no checkpoint is written. A checkpoint can include:

- your last message (up to 4,000 characters) and the assistant's last message (up to 500 characters)
- the message that started the task (up to 1,500 characters), your recent messages (the newest up to 1,500 characters, older ones up to 400) and rules you stated
- decisions, open questions, error snippets, todo items, checks that were run with their commands, and descriptions of subagents
- file paths, the project folder, the git branch and short commit id, the session id

- **Path:** `~/.claude/token-optimizer/checkpoints/`
- **Retention:** Configurable via `TOKEN_OPTIMIZER_CHECKPOINT_RETENTION_DAYS` (default: 7 days), `TOKEN_OPTIMIZER_CHECKPOINT_PER_SESSION` (default: the newest 5 per session, plus the newest of each trigger) and `TOKEN_OPTIMIZER_CHECKPOINT_RETENTION_MAX` (default: 400 checkpoints in total). **The newest checkpoint of each session is kept whatever its age**, also past these limits, so an old session can still be resumed; `purge` removes it
- **Sensitive content:** The conversation snippets may contain PII or sensitive information the user typed into the coding assistant

### Tool Archives

JSON files containing the full output of large tool calls (over 4KB), used to get the output back later (`measure.py expand`). **Content is credential-redacted before storage.**

- **Path:** `<plugin-data>/data/tool-archive/<session-id>/`
- **Retention:** Configurable via `TOKEN_OPTIMIZER_ARCHIVE_RETENTION_HOURS` (default: up to 7 days). A copy goes sooner when all sessions together pass 1,000 files or 100 MiB: then the oldest copies of sessions that have been idle for a day are removed first
- **Sensitive content:** Tool output (credential-redacted) which may include file contents, command output, or API responses

### Quality Cache

JSON files with per-session quality score snapshots (6-signal metric).

- **Path:** `~/.claude/token-optimizer/quality-cache-*.json`
- **Retention:** Configurable via `TOKEN_OPTIMIZER_QUALITY_CACHE_RETENTION_DAYS` (default: 7 days)
- **Sensitive content:** None

### Configuration and Auxiliary Files

- **Config:** `~/.claude/token-optimizer/config.json` (feature flags, consent status, timestamps)
- **Savings policies:** `tool-loading.json`, `listing-trim.json` and, only when that feature is switched on, `skill-bodies.json`, next to the config file. They hold a date and names of built-in tools, connectors or skills, no conversation text
- **Savings receipts:** one file per session in `tool-loading-receipts/`, `listing-trim-receipts/` and `skill-bodies-receipts/`, next to the policies. They hold what was shortened: names, sizes and, for `listing-trim-receipts/`, the shortened descriptions of your skills and tools. Deleted after 60 days
- **Skill list policy:** `<plugin-data>/data/skill-listing-policy/` (off by default): names of skills shown by name only, and copies of `settings.json` made before a change
- **Quality resume state:** `~/.claude/token-optimizer/quality-resume-*.json` (paths of files read and changed, sizes of tool results, no contents), same retention as the quality cache
- **Dashboard restart log:** `dashboard-restarts.jsonl` in the daemon's log folder (times and reasons, at most 64 KB)
- **Checkpoint event log:** `~/.claude/token-optimizer/checkpoint-events.jsonl` (rotated at 1000 entries)
- **Live fill cache:** `~/.claude/token-optimizer/live-fill.json`
- **Dashboard:** `<plugin-data>/data/dashboard.html` (generated visualization; includes session topics and the credential-redacted start of your most expensive prompts, up to 300 characters each)
- **Daemon token:** `<plugin-data>/data/daemon-token` (32-byte random secret, 0600 permissions on macOS and Linux)
- **Daemon logs:** `<plugin-data>/data/logs/` (stdout/stderr from dashboard server)

### Antigravity adapter data

The Google Antigravity adapter keeps its own minimal state under
`~/.gemini/token-optimizer/`:

- **Consent record:** `config.json` with the `antigravity_consent` flag (R20)
- **Continuity restore:** `restore-context.md`, a header plus, for the most
  recently active session, a one-way hash of its normalized workspace folder
  and, if it ended without a clean shutdown, a fixed crash note. No title,
  workspace path or model name is written to it. None of this file's text is
  sent to the model. The hook sends one fixed sentence, only when the previous
  session in the same folder ended without a clean shutdown, and uses the hash
  only for that folder check.

The installed plugin payload lives at `~/.gemini/config/plugins/token-optimizer/`
and is removed by `antigravity-uninstall`.

## Credential Handling

Token Optimizer scans for 35 credential patterns (AWS keys, API tokens, GitHub PATs, database URIs, JWTs, PEM keys, URL query/fragment auth params, and more) and replaces them with `[CREDENTIAL REDACTED: <type>]` before writing to the per-session file cache, tool archives, checkpoints, session topics and the prompt excerpts on the dashboard. File names and paths are stored as they are, so a secret used as a file name is not removed. This redaction is one-way and permanent in stored content.

**Known tradeoff:** Credential redaction in the read cache means delta reads against files containing credentials will produce non-empty diffs on every re-read (the stored version has the redacted placeholder, the live file has the actual credential). This is a deliberate security-over-efficiency tradeoff.

Bash compression output preserves credential-containing lines verbatim (not redacted) to ensure compressed output returned to the coding assistant doesn't mangle secrets.

### Custom redaction patterns

You can add your own secret shapes (internal API keys, service tokens, record identifiers) to the built-in list without editing code. Put them in `~/.claude/token-optimizer/redact-patterns.json` (on other platforms, `token-optimizer/redact-patterns.json` under that platform's home, e.g. `~/.codex/`), or set `TOKEN_OPTIMIZER_REDACT_PATTERNS_FILE` to the path of the file, either in your environment or in the `env` block of your global `settings.json` (`~/.claude/settings.json`; hooks do not read project-level settings):

```json
{
  "patterns": [
    "acme_[A-Za-z0-9]{32}",
    {"label": "Acme service token", "regex": "(?P<keep>ACME_TOKEN=)\\S+", "ignore_case": true}
  ]
}
```

- Each entry is a Python regular expression, either as a plain string or as an object with `regex`, an optional `label` (shown in the placeholder, default `custom pattern`), and an optional `ignore_case`. JSON strings need doubled backslashes (`\\d` for `\d`).
- Text matched by a named group `keep` stays in place and only the rest of the match is replaced, the same way the built-in `?token=` pattern keeps the parameter name.
- `TOKEN_OPTIMIZER_REDACT_PATTERNS_FILE` must be an absolute path after `~` and environment-variable expansion (surrounding quotes are stripped first). A relative value would resolve against whatever directory the hook launched in, so it is treated as a configuration error — see fail-closed behavior below.
- Custom patterns are additive and run BEFORE the built-ins, so an org pattern can claim a composite secret (e.g. `MEDX-123456-<jwt>`) whole instead of leaving a readable prefix beside a built-in placeholder. Neither custom nor built-in patterns touch `[CREDENTIAL REDACTED: ...]` placeholders already in the text, so re-running redaction is idempotent. Custom patterns apply everywhere the built-in redaction applies; when scanning rather than rewriting, they are matched per line. They do not change which lines Bash compression keeps verbatim.
- The file is read once per process. Invalid entries (bad regex, empty regex, a regex that matches empty text, wrong types, unsafe or over-broad shapes) are skipped with a warning on stderr; the rest still load. A missing file at the default location is ignored. Limits: 200 entries, 1,000 characters per regex, 1 MB per file.
- **Fail closed:** if the configured file — or a file present at the default location — cannot be trusted (unreadable, invalid JSON, wrong shape, or a relative env path), custom redaction is considered broken rather than absent. Every write that redacts (archives, caches, checkpoints) is then skipped so content your own patterns were meant to cover never reaches disk unredacted, and a one-time warning is shown through the hook's normal output channel. Fix or remove the file to resume writes. Checkpoints are written by the PreCompact, Stop and SessionEnd hooks, so with a broken file they stop too; the first skipped checkpoint of each session says so in one `systemMessage` line naming the file, and later hooks in that session stay quiet. `measure.py doctor` shows the same status ("CUSTOM REDACTION INACTIVE").
- Unsafe patterns are rejected before they can run: the loader statically rejects nested unbounded quantifiers and ambiguous repeated alternations (the classic "regex hangs forever" shapes), then runs each remaining pattern once against a battery of adversarial strings in a separate process with a hard time limit — a pattern that cannot finish in time is rejected. Verdicts are cached per file content, so this costs nothing on steady-state hook runs.
- `measure.py security-report` shows whether custom redaction is active, how many patterns loaded, from which file, and any rejections; the same status is persisted under the runtime's `token-optimizer/` directory.
- This is pattern-based redaction of known shapes. It is not a general PII or PHI scrubber, and it cannot catch values that have no recognizable shape.

## Consent

On first activation, Token Optimizer shows a data notice describing what is stored locally and requires acknowledgment before data collection begins. Hooks exit early (no data collection, no blocking tool calls) until consent is granted.

- Check consent status: `python3 measure.py consent --show`
- Reset consent: `python3 measure.py consent --reset` (the notice appears again at the next session start; hooks and on-by-default keep-warm stay off until you grant consent)
- Grant consent: `python3 measure.py consent --grant`

Existing users who already saw the v5 welcome notice are automatically considered consented (backward compatible).

## Transcript Preservation

Token Optimizer sets `cleanupPeriodDays=99999` once in the host platform's `settings.json` to preserve session transcripts for trend analysis. This is the host platform's cleanup setting, not Token Optimizer's data.

- Transcripts are the host platform's data (JSONL files), not Token Optimizer's
- You can change this setting in your `settings.json`. It is written once: if you remove it, it stays removed
- The `purge` command does NOT delete transcripts (they belong to the host platform)

## Settings Self-Heal

Token Optimizer keeps a secret-free backup of your `settings.json` (`~/.claude/token-optimizer/settings_heal/`, owner-only) so it can undo an accidental wipe. It is never stored: `env`, `apiKeyHelper` and the other credential helpers, any key named like a token, secret, key, password or auth, MCP server `env` and `headers`, and any value the credential detector flags. Restores only fill in what is missing, never write back a removed secret, print one line saying what was restored and what was not (for example "env was not restored"), and show in `doctor`/`health`. Backups made by older versions are cleaned the same way on the first run of 5.13.70. Set `TOKEN_OPTIMIZER_SETTINGS_HEAL=0` to turn the backup and restore off.

## Subagent Prompt-Cache Setting

On Claude Code 2.1.243+, Token Optimizer measures whether `subagentPromptCacheTtl: "1h"` would pay on your own transcripts and recommends it -- it never sets the key for you. `subagent-cache enable` applies the recommendation (setting it once in the user `settings.json` so subagents keep their prompt cache for an hour instead of five minutes). This is the host platform's billing setting, not Token Optimizer data.

- Never overrides a value you set yourself, an env override, or a managed/project/local settings file
- Undone by `python3 measure.py subagent-cache disable` (final) or by `TOKEN_OPTIMIZER_SUBAGENT_CACHE_1H=0`
- `TOKEN_OPTIMIZER_SUBAGENT_CACHE_1H=1` is the only automatic write -- an explicit opt-in that also keeps a 14-day tripwire which reverts the change if it costs more than it saves
- The payoff check reads your own session transcripts locally, in a background process, and keeps one small verdict file and a marker in Token Optimizer's data directory; nothing leaves the machine

## Usage Recommendations

On Claude Code, a daily background measurement reads your own session transcripts and writes two local files in Token Optimizer's data directory: `usage_recommendations.json` (the current record -- one item each for the compact window and the subagent cache lifetime) and `usage_recommendations_history.jsonl` (one compact line per measurement, capped at 180 lines, used to show measured "wins" after you change a setting yourself). They feed the `recommendations` command and the dashboard's "From your own usage" section. Nothing leaves the machine unless you open the dashboard to your network with a LAN host, and this measurement never writes `autoCompactWindow` or `subagentPromptCacheTtl`. They change only when you approve that change (a compact-window item in the savings plan, or `subagent-cache enable`).

### Hermes hook-delivery heartbeat

When the Hermes plugin's hooks are called, it records that they ran in
`<hermes-home>/token-optimizer/hook-delivery.json` (0600 on macOS and Linux) so
`hermes-doctor` can tell real hook delivery from registration alone. It holds
only per-hook call counts and last-call times, the Python version, and a
12-character hash of the Hermes home key: no path, user name, session, tool
input or output. It is rewritten at most once per hook and every 15 seconds,
and is removed by `hermes-install` (stale evidence), `hermes-install --uninstall`
(when the plugin is installed) and `measure.py purge`.

## Data Deletion

To delete all Token Optimizer data across all platforms:

```
python3 measure.py purge            # dry-run: shows what would be deleted
python3 measure.py purge --confirm  # actually delete
```

Manual deletion: remove the following directories:
- `~/.claude/token-optimizer/`
- `~/.claude/plugins/data/token-optimizer-*/`
- `~/.claude/_backups/token-optimizer/`
- For Codex: `~/.codex/token-optimizer/`
- For OpenCode: `~/.local/share/opencode/token-optimizer/`
- For Cursor: `~/.cursor/token-optimizer/`
- For Hermes: `~/.hermes/token-optimizer/` (per profile: `<hermes-home>/token-optimizer/`)
- For Antigravity: `~/.gemini/token-optimizer/` (and, to also remove the hook wiring, `~/.gemini/config/plugins/token-optimizer/`)

## Claude Code Cloud Sessions

The cloud setup script (`measure.py cloud-setup-script`) runs inside your cloud environment's VM, not on your machine. It makes one download, the `@alexgreensh/token-optimizer` package from registry.npmjs.org, and checks its sha512 before running anything in it. No product data is sent, then or later.

- **Where data lives**: Token Optimizer itself goes to `~/.cache/token-optimizer-cloud/` in the VM, and its hooks are merged into the VM's `~/.claude/settings.json`. Session data (trends, archives, checkpoints) goes to the usual `~/.claude` paths in the VM.
- **Nothing in your repository**: nothing is written to the working tree, including Python bytecode (redirected to the cache directory).
- **Nothing persists**: all of it is deleted with the VM. Nothing is carried to the next session or to your machine.

## Cross-Platform

Locally installed extensions (see `docs/local-extensions.md`) may run inside the session-end flush worker; Token Optimizer ships none by default.

The same privacy guarantees apply across all supported platforms (Claude Code, Codex, OpenCode, Hermes, Copilot, Cursor, Google Antigravity). Data paths vary by platform but the architecture is identical: local measurement, no telemetry, credential-redacted storage.

Consent is tracked per-runtime. A user running both Claude Code and Codex must acknowledge consent separately in each runtime. Antigravity collection is additionally gated by the bridge itself (R20): the Antigravity hooks and rollup no-op until `~/.gemini/token-optimizer/config.json` records `antigravity_consent: true`.

## Source Available

Token Optimizer is licensed under [PolyForm Noncommercial 1.0.0](LICENSE). The full source code is published at [github.com/alexgreensh/token-optimizer](https://github.com/alexgreensh/token-optimizer) and can be audited by anyone. Non-commercial use (personal, research, education) requires no license purchase. Commercial use requires a separate license.

## Contact

For privacy-related questions, reach out to [Alex Greenshpun](https://linkedin.com/in/alexgreensh) or open an issue on the [GitHub repository](https://github.com/alexgreensh/token-optimizer/issues).
