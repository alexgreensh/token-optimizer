# Token Optimizer for Google Antigravity (beta)

Token Optimizer's 7th platform. Three surfaces, one adapter:

- **`agy` CLI** — `~/.gemini/antigravity-cli/`
- **Antigravity 2.0 desktop app** — `~/.gemini/antigravity/`
- **Antigravity IDE** — `~/.gemini/antigravity-ide/`

The value prop leads with **tokens**: Antigravity's own UI shows context fill but
does not surface per-session token totals or a cost figure. Token Optimizer
reads Antigravity's own per-conversation SQLite store (read-only), decodes the
`gen_metadata` protobuf blobs with a zero-dependency decoder, and reports token
totals and — where the model has a known Gemini rate card — a clearly-labelled
list-price estimate.

## Install

Run from any folder:

```bash
git clone --depth 1 https://github.com/alexgreensh/token-optimizer.git
cd token-optimizer
bash install.sh --antigravity
# verify (from inside the token-optimizer folder)
TOKEN_OPTIMIZER_RUNTIME=antigravity python3 skills/token-optimizer/scripts/measure.py antigravity-doctor
```

**Already have Token Optimizer installed**? You don't need a fresh clone;
`install.sh` only lives at the repo root. Run the installer module directly:

```bash
TOKEN_OPTIMIZER_RUNTIME=antigravity python3 ~/.claude/skills/token-optimizer/scripts/measure.py antigravity-install
```

This writes a **user-level plugin directory** at
`~/.gemini/config/plugins/token-optimizer/`. It never touches your own
`~/.gemini/config/hooks.json`, `config.json`, or `settings.json`.

### Consent (R20)

Collection is **opt-in**. The installer records consent in
`~/.gemini/token-optimizer/config.json`; until that record exists the bridge and
rollup short-circuit to `{}` / zero. This matches the consent promise in
`HOOKS.md` and `PRIVACY.md`.

## Where the data comes from

| Signal | Source | Notes |
|---|---|---|
| Token totals | `gen_metadata.data` (one protobuf per generation) | input/output/cache-read/thinking, summed over generations |
| Model | `model_display_name` (field 21) | `.3.7`-style names map to a Gemini rate-card id; unknown names stay unpriced |
| Credit cost | `credit_cost` / `consumed_credits` (fields 13/18) | shown when Antigravity reports a non-zero figure; never mixed with the USD estimate |
| Context fill | `estimated_tokens_used` / `max_context_tokens` | last decoded generation |
| Tool calls / user inputs | `steps` step_type + decoded tool name | step_type 14 = user input |
| Title / workspace | `conversation_summaries.db` | `title`, `workspace_uris`, `killed`, `not_fully_idle`, `last_modified_time`, `nesting_depth` |

The decoder is version-tagged (`ag-v1`, pinned to the Antigravity field mapping
verified in the research snapshot). Every field is sanity-gated; a database row
the decoder cannot parse is counted as `undecodable` and surfaced by
`antigravity-doctor` and `antigravity-summary` — never guessed.

### What is never read (R21)

Prompt text (`history.jsonl` `display`, summaries `preview`), tool arguments in
step metadata, and `trajectory_metadata_blob` are never selected, read, or
persisted. See `PRIVACY.md`.

## Parity

| Surface | Status | Notes |
|---|---|---|
| Per-session tokens (in / out / cache-read / thinking) | 🟢 green | decoded from `gen_metadata` |
| Model + duration + tool-call counts | 🟢 green | |
| Context fill + quality grade | 🟢 green | 3-signal subset, like Hermes/Copilot |
| Trends DB + dashboard (port 24847) | 🟢 green | `platform=antigravity`, keyed per surface |
| Continuity restore | 🟡 partial | Crash notice only. When the previous session in the same folder ended without a clean shutdown, one fixed sentence is injected; a clean previous session injects nothing. No title, path, model or count is ever injected (see [What the restore injects](#what-the-restore-injects)). `SessionStart` injection was observed in CLI `agy 1.5.18`; desktop app and IDE are not live-validated |
| Bash output compression | 🟢 green (macOS/Linux) | `PreToolUse` `run_command` rewrite, wrapper re-validates its argv (R13a). Not registered on native Windows. Existing Windows installs keep the registration until `antigravity-install` is run again |
| Stop-time rollup | 🟢 green | detached, 60s budget, lease-debounced |
| Doctor / install / uninstall | 🟢 green | |
| Context-growth nudges | 🟡 partial | derived from the live conversation's last decoded generation, not hook payload |
| Crash recovery | 🟡 partial | killed/incomplete sessions flagged honestly; no in-flight tally needed (gen rows persist) |
| Compaction steering | 🔴 red | no `PreCompact` hook event |
| Read-interception (Delta / Structure Map) | 🟡 experimental | CLI `PreToolUse` redirected `read_file.Path` to a labeled summary in a disposable probe; no production read hook or automatic fallback is implemented, and `PostToolUse` cannot rewrite output |
| Status line | 🔴 red | Antigravity owns its status-line data model; no hook surface |
| Keep-warm | 🔴 red | no cache-TTL ping surface |

## Live hook-contract observations (2026-11-27)

These are a contributor's observations of the hook contract on one Windows
workstation. They do **not** establish parity with Claude Code, and no token or
timing benchmark is claimed here: an earlier draft's A/B numbers were dropped
because their run logs and harness are not in this repository and cannot be
reproduced from it. The CLI was the only surface exercised live.

### Environment and scope

| Surface | Version observed | Live status | Notes |
|---|---|---|---|
| `agy` CLI | `1.5.18` | **Confirmed** | Hook lifecycle events and payload field names observed |
| Antigravity desktop app | `2.32.2.0` (`44.9.1` wrapper) | **Blocked** | Installed, no headless CLI or non-disruptive targetable window; hooks not exercised live |
| Antigravity VS Code / IDE | `google.google-antigravity 1.13.0` / IDE `2.5.5` | **Blocked** | Installed, no headless automation hook probe without disrupting active user IDE session |

The Token Optimizer plugin was absent from the global Antigravity plugin
directory and was **not installed** during these probes. No global
permissions or settings were changed. Headless command-permission failures
were left in place; `--dangerously-skip-permissions` was not used.

### CLI hook contract observed

The probes persisted event names, payload field names, tool names, argument
field names, invocation indices, and error presence only. They did not persist
prompt text, tool argument values, or tool output. Common lifecycle payload
fields observed: `hookEventName`, `cwd`, `modelName`, `lastUserInput`,
`transcriptPath`, `workspacePaths`, `artifactDirectoryPath`, and
`conversationId`.

Source reference: Antigravity built-in customization guide (`agy-customizations/docs/hooks.md`), `agy changelog` (`1.5.18`), and live CLI probes.

| Event | Additional observed fields | Response/result observed | Status & limits |
|---|---|---|---|
| `SessionStart` | None beyond common fields | `injectSteps.systemMessage` reached the model in live CLI runs | **Confirmed** on CLI; desktop/IDE **not confirmed**. Bridge injects only the fixed crash sentence, only for an incomplete previous session, and gates it by matching `- Working dir:` against `cwd`/`workspacePaths`: same directory or a subfolder of it; `$HOME` and any filesystem root (`/`, a drive root, a UNC share root) never match as ancestors |
| `PreInvocation` | `invocationNum` (`0`, `1`, ...; first turn is `0`), `initialNumSteps` | Single or multiple plain `injectSteps.systemMessage` entries reached the model on `invocationNum=0` (alone and combined with `SessionStart`) | **Confirmed** on CLI; **doc caveat:** adding `metadata.user_markdown` inside `systemMessage` suppressed the `systemMessage` text from reaching the model on `agy 1.5.18` (contrary to `hooks.md`) |
| `PostInvocation` | `invocationNum`, `initialNumSteps` | `{}` accepted for invocations `0` and `1` | **Confirmed** on CLI; no post-result rewrite observed |
| `PreToolUse` | `stepIdx`, `toolCall` (`name`, `args`) | `{"decision":"ask","overwrite":{"Path":"..."}}` redirected reads | **Confirmed** on CLI. Tool names in **historical** DBs differ (`antigravity-cli`/`antigravity` use `read_file`/`edit_file`/`write_file`/`run_command`; legacy `antigravity-ide` rows show `view_file`/`replace_file_content`/`grep_search`/`list_dir`, which do not confirm current IDE extension behavior) |
| `PostToolUse` | `stepIdx`, `toolCall`, `error` | `{}` accepted after reads (including redirected reads) | **Confirmed** on CLI; result rewriting **unsupported** |
| `Stop` | `continuationActive`, `executionNum`, `fullyIdle`, `terminationReason`, `error` | `{}` accepted (`NO_TOOL_CALL`, `fullyIdle=true`, `executionNum=0`) | **Confirmed** on CLI; post-completion only |

The adapter currently registers `PreToolUse` only for `run_command`; read-file
redirection was **not** added to the shipped bridge.

### What the restore injects

`injectSteps.systemMessage` reaches the model at system level, so the bridge
emits no string read from the restore file. The file
(`~/.gemini/token-optimizer/restore-context.md`) is written by Token Optimizer
but read back as untrusted input: the bridge parses only the `- Workspace id:`
line (a one-way hash of the normalized folder; files from older versions carry
a `- Working dir:` line instead, still read) and the writer's exact `- NOTE:`
crash line, and ignores every other line.

- If the previous session ended cleanly, nothing is injected.
- If it ended without a clean shutdown, and the current `cwd`/`workspacePaths`
  is the same folder or a subfolder of it, exactly this sentence is injected:
  `[Token Optimizer] The previous session in this folder ended without a clean shutdown; its work may be unfinished.`
- No title, path, model id, token count or file name is ever injected. The
  workspace id is used only for the folder check.

Token Optimizer has no read command for Antigravity that returns the previous
session's content as tool output, so the restore does not point to one.

What remains of the contributed continuity feature: the rollup still writes
`restore-context.md` on disk, now holding only the workspace id of the most
recently active session and its crash note (no title, path or model); `SessionStart`, or the first `PreInvocation` on installs without
`SessionStart`, still runs the folder check and dedupes per conversation; and
the model is still told when the last session in this folder crashed. It no
longer summarizes the previous session to the model. The context-fill nudges
(70% and 85%) are unchanged fixed strings.

### `ephemeralMessage`: not tested

The bridge sends only `systemMessage` steps and never `ephemeralMessage`. No
probe in this repository tested `ephemeralMessage`. Nothing here shows that it
fails, that it works, or how its text reaches the model. Its absence from the
bridge is a choice, not a finding.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `TOKEN_OPTIMIZER_ANTIGRAVITY_HOME` | `~/.gemini` | Relocated Antigravity home (accepted only under `$HOME`). |
| `TOKEN_OPTIMIZER_ANTIGRAVITY_BIN` | first `agy` on `PATH` | Override the `agy` binary the doctor probes. |
| `TOKEN_OPTIMIZER_BASH_COMPRESS` | `1` (on) | Set `0` to disable command-output compression. |

The approval prompt for a rewritten command shows the **wrapped** command
(`bash_compress.py …`), because that is what the permission system will actually
see. The wrapper re-checks its argv against the same whitelist and
dangerous-character check before executing anything, so a cached "always allow"
on the wrapper prefix never becomes an unguarded command runner (R13 + R13a).

## Uninstall

```bash
TOKEN_OPTIMIZER_RUNTIME=antigravity python3 skills/token-optimizer/scripts/measure.py antigravity-uninstall
```

Removes only `~/.gemini/config/plugins/token-optimizer/`. Your own hooks and
Antigravity conversation data are untouched. Collected data and trends stay in
place by design; to purge Token Optimizer's own data too:

```bash
rm -rf ~/.gemini/token-optimizer
```

## Live-smoke runbook (first run on a machine with Antigravity)

1. Install and authenticate the CLI (`agy`, then sign in).
2. `bash install.sh --antigravity`
3. `agy plugin validate ~/.gemini/config/plugins/token-optimizer` — expect `hooks: 1 processed`.
4. `measure.py antigravity-doctor` — expect zero `fail`.
5. `measure.py antigravity-summary` — expect per-surface sections with real token totals.
6. `measure.py antigravity-rollup` — expect "Collected N new Antigravity sessions".
7. Run one short `agy -p "run <a whitelisted command like git status>"` session and confirm the recorded step wraps the command through `bash_compress.py`; if the non-interactive turn cannot complete (auth/print-mode), record that and mark the live-injection parity rows partial.
