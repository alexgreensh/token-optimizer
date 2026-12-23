# Token Optimizer Desktop

A status bar for the Claude desktop app. It draws above your prompt and shows session quality, context fill, cache countdown, and your 5-hour and weekly limits, with Clawd acting out what the session is doing.

## Install

It ships inside the Token Optimizer plugin (`hooks/hooks.json` names this folder's `hooks/register.tsx` under `modules`), so there is nothing extra to install. This folder keeps its own manifest only so its tests run on their own with `claude plugin test`. `npm run typecheck` and `npm test` cover the pure modules (CI); `npm run typecheck:engine` checks `hooks/` and `tests/engine/` against Claude Code's plugin API declarations, which only the claude CLI writes, so it runs locally.

Needs Claude Code 2.1.287 or newer and Anthropic's mods feature. Anthropic can switch mods off remotely; when off, nothing breaks and the bar just does not appear. The terminal keeps its existing status line. VS Code is not supported.

To check it is active, open a Claude desktop session with the Token Optimizer plugin enabled. Look for the Token Optimizer band above the prompt, with Clawd and the cache countdown. If it is absent, check that the plugin is enabled, mods are available, and `TOKEN_OPTIMIZER_STATUS_BAR` is not `0`, then restart the session. The plugin's `hooks/hooks.json` registers `desktop/token-optimizer-desktop/hooks/register.tsx`.

To check booking without using your session, run `python3 <plugin>/skills/token-optimizer/scripts/measure.py mod-action --selftest`. It prints `PASS` or `FAIL` and uses a temporary data directory. Failed action diagnostics are recorded in the Token Optimizer data directory as `mod-actions.log`.

## What you get

- One sentence about the most urgent thing, with at most one button.
- Five marks, each opening its explanation when you click its words: quality grade, context fill, cache countdown, 5-hour limit, weekly limit.
- The **▾ button** at the end of the buttons unfolds one more line: branch, session time, tool calls, compactions (when any), and when the last checkpoint was saved (any kind, or a relevant one from an earlier session). When the savings figures cannot be read or are still being counted, it says so there.
- The **headline** shows what you have saved since install when all is calm, and the warning instead when something needs you. **Dashboard ↗** opens the dashboard.
- Buttons: **Clean up** (compacts with Token Optimizer's guidance), **Start fresh** (second click saves a checkpoint, clears, and hands it to your first message), **Keep warm** (manual one-click cache refresh, only while the cache is warm, uses a small amount of usage; the button never presses itself, and automatic keep-warm is a separate feature).
- **Dashboard ↗**: a plain text link with the buttons, folded or unfolded. Clicking it runs `measure.py dashboard`, the same command as the `token-dashboard` skill: it regenerates the dashboard page and opens it in your default browser (`open` on macOS, `xdg-open` on Linux, the file association on Windows). While it runs the band says "Opening the dashboard."; if it fails the band says "Could not open the dashboard." for a few seconds and nothing else happens. A second click while it runs is ignored. The link is a Button drawn with the `plain` style (its prop is on the engine's Button allowlist in Claude Code 2.1.287, 2.1.294 and 2.1.296, read from each build's strings; run on 2.1.294 to 2.1.296). The click runs `measure.py dashboard --user`: `--user` marks it as a person's click so the 20-second hook budget does not cut off a heavy rebuild (about 80 seconds cold on a real, heavy history), and the band waits up to 5 minutes. Only this link waits that long: Clean up and Start fresh still give up after 2 minutes.

The cache countdown is an estimate: 1 hour on Claude plans, 5 minutes on the API, measured from the session itself when possible.

## Settings

`TOKEN_OPTIMIZER_STATUS_BAR=0` hides the bar and `TOKEN_OPTIMIZER_STATUS_BAR_ANIMATE=0` keeps Clawd still, set in the `env` block of `~/.claude/settings.json`. `TOKEN_OPTIMIZER_STATUS_BAR_CARDS=0` turns those explanations off, along with the Clean up and Start fresh buttons inside them. `TOKEN_OPTIMIZER_STATUS_BAR_SAVINGS=0` hides the savings figures on the band; the dashboard and the savings figures are unchanged. `TOKEN_OPTIMIZER_STATUS_BAR_TIME_FORMAT=24h` (or `12h`) forces the clock used for limit renewal times; unset, they follow your locale.

Clawd sits on the left; beside him are a headline with the buttons at its right end and the five marks below, which wrap onto more lines when the window is narrow. The headline shows savings when all is calm (spelled out from 125 text cells) and the warning when something needs you. The arrow unfolds the session facts and the full savings line. The last limits seen are remembered, so they show after a restart until the engine reports new ones. `TOKEN_OPTIMIZER_STATUS_BAR_SIZE` affects only the terminal status line.

The context mark says which window it measures. **Auto window** uses the live session's reported auto-compact window, or an explicit window from the environment or settings when the host does not confirm one. The hover card distinguishes the reported window from a configured fallback. The configured target can differ from the window used by a busy or resumed session, and compaction can start before either window is full. **Model context** shows fill against the model's window when auto-compaction is off or the active auto window is not known. Run `/autocompact` to see the configured target.

## Full docs

See the [Token Optimizer README](../../README.md#desktop-status-bar) and the docs site page "Claude desktop app".

To reserve a Keep warm attempt through the CLI, send a JSON receipt on standard input:

```bash
printf '%s' '{"action":"warm-prepare","action_id":"ATTEMPT_ID","session_id":"SESSION_ID","timestamp":UNIX_SECONDS,"transcript_path":"/path/to/SESSION_ID.jsonl","byte_size":FILE_SIZE,"transcript_mtime":FILE_MTIME}' | python3 <plugin>/skills/token-optimizer/scripts/measure.py mod-action
```

Replace the placeholders with the current transcript's exact file size and modification time, a unique attempt ID, and the current Unix time. The response is JSON. This reserves the booking; the caller must perform the warm request and submit its usage as a `warm` receipt, or send `warm-cancel` if it does not run.
