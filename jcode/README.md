# Token Optimizer for JCode

**Beta, accounting only.** Per-turn and per-session token accounting for
[JCode](https://github.com/1jehuang/jcode), read from JCode's own token fields.

Native Python. No dependencies, no network, no telemetry, no process spawns in
the hook. Issue [#304](https://github.com/alexgreensh/token-optimizer/issues/304).

Built against JCode's source at commit
`fad78080851796461cea6d4a497d249612e8db4f`, which was read but never built or
run. Re-check the contract below against a live JCode before trusting it on a
newer JCode.

## What JCode exposes (checked in its source)

| Surface | Exists | Where in JCode | Used here |
|---|---|---|---|
| `turn_end` observer hook with token fields | yes | `agent/turn_execution.rs` `fire_turn_end_hook` | **yes**: turn ledger |
| `session_start` / `session_end` observers | yes | `agent.rs`, `agent/session_restore.rs` | **yes**: proves the hooks fire |
| Session store with per-request `token_usage` | yes | `~/.jcode/sessions/<id>.json` + `<id>.journal.jsonl` | **yes**: session summary |
| `turn_start`, `post_tool` observers | yes | same | no (nothing to record) |
| `pre_tool` gate (exit 2 / JSON deny, `updatedInput`) | yes | `jcode-base/src/hooks.rs` | no |
| `pre_tool_transform` (rewrite tool input, 500 ms) | yes | `tool/mod.rs` | no, see below |
| `post_tool_feedback` (append to tool result) | yes | `tool/registry_lifecycle.rs` | no |
| Context injection at session start or prompt submit | **no** | observers' output is discarded | — |
| A pre-compaction hook | **no** | — | — |
| A price or cost per request | **no** | — | — |

Token fields JCode records, and the only ones this adapter reads:

- **Hook (`turn_end`)**: `JCODE_HOOK_INPUT_TOKENS`, `JCODE_HOOK_OUTPUT_TOKENS`,
  and when the provider reported them `JCODE_HOOK_PROMPT_TOKENS`,
  `JCODE_HOOK_CACHE_READ_TOKENS`, `JCODE_HOOK_CACHE_WRITE_TOKENS`. Each is
  summed over the assistant messages of that turn. A turn with no provider
  response has no token fields.
- **Session store**: each assistant message's `token_usage`
  (`input_tokens`, `output_tokens`, optional `prompt_tokens`,
  `cache_read_input_tokens`, `cache_creation_input_tokens`). One such message is
  one provider request.

## What it does

- **Turn ledger.** The `turn_end` hook appends one row to
  `~/.jcode/token-optimizer/turns.jsonl` with exactly the fields JCode sent. A
  missing or malformed field is left out, never set to zero or estimated. The
  assistant text and error text are not stored.
- **Session summary.** `jcode_session.py summary` sums `token_usage` across
  snapshot and journal, counting each message id once. Optional fields carry a
  coverage count ("cache read reported on 2 of 3 requests").
- **Doctor.** `jcode_doctor.py` checks the config, the three hook commands,
  shell overrides (`JCODE_HOOK_*` env vars win over `config.toml` in JCode), and
  whether turns are being recorded.

What it does not do, and why:

- **No dollars.** JCode records no price. The summary shows tokens only.
- **No "total tokens".** JCode does not normalise `input_tokens` across
  providers: OpenAI counts cached input inside it, Anthropic reports it apart.
  Input and cache fields are shown side by side, never added.
- **The ledger and the session store are never added together.** The ledger
  counts turns since install. The session store counts what is still on disk;
  a rewind that rewrites the snapshot drops the usage of removed messages.
  With `--days`, a request whose message carries a timestamp counts only
  inside the window; a request without one is counted over the session's
  whole life and reported as `undated_requests`, and the summary says so.
  A ledger that exists but cannot be read is reported as unreadable (exit 1),
  never as zero turns.
- **No savings headline.** Nothing here reduces tokens yet, so there is no
  saving to report. JCode is not wired into the Claude Code dashboard or its
  savings figures.

## Not shipped yet

- **Bash output compression.** JCode's `pre_tool_transform` can rewrite a
  `bash` command the same way the Grok and Cursor adapters do. It is left out
  because the compressor logs its savings into the default (Claude Code)
  trends database: until JCode is a registered Token Optimizer runtime with its
  own data directory, JCode savings would land in Claude Code's numbers.
- **Dashboard and trends rollup.** Needs the same runtime registration.
- **A live capture.** The test fixtures are source-derived, with synthetic
  values (`tests/fixtures/jcode/README.md`). Replace them with a capture from a
  real JCode turn.

## Install

```bash
python3 skills/token-optimizer/scripts/jcode_install.py install     # add --dry-run to preview
python3 skills/token-optimizer/scripts/jcode_doctor.py
python3 skills/token-optimizer/scripts/jcode_session.py summary --days 30
python3 skills/token-optimizer/scripts/jcode_install.py uninstall
```

Install copies three modules to `~/.jcode/token-optimizer/plugin/` and adds one
command to each of `turn_end`, `session_start` and `session_end` under
`[hooks]` in `~/.jcode/config.toml`. Existing hooks stay: JCode accepts an
array per key and runs every entry. The edit keeps comments and other tables,
is checked by parsing the result before writing, and refuses (printing the
lines to add by hand) when `hooks` is written as an inline table or dotted
keys. The previous config is copied to a new, uniquely named file in
`~/.jcode/token-optimizer/backups/`, and if `config.toml` changes while the
install runs, it is left alone and the run stops.

The hook command is an absolute python, the bridge path and the event name.
JCode runs it directly, without a shell. `JCODE_HOME` and
`TOKEN_OPTIMIZER_JCODE_HOME` are honoured when they point inside your home
directory; use `--home DIR` otherwise. The bridge records into the home it was
installed in, so a `--home` install keeps its profile when JCode runs the hook
without `JCODE_HOME`.

Uninstall removes only this home's own bridge commands (another profile's
bridge is left alone) and keeps any hook line it did not need to change
exactly as written. It then removes the three installed modules by name, and
the plugin folder only if nothing else is in it. On platforms where that
removal cannot be done without a link race (Windows), the files are left in
place and the command says so. The turn ledger stays.
