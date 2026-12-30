# OpenCode session signals and legacy migration

## Overview & Storage

`opencode/src/index.ts` opens project-scoped `sessions/<project-slug>/<sanitized-session-id>.db` through `storage/session-store.ts`. The store also supports the legacy unscoped directory when no slug is passed.

| Store | Writer | Reader |
|---|---|---|
| `messages` | Chat message and after-tool hooks record role, length and substantive flag | Quality signals and fill estimation |
| `reads` | Before-tool hook records read paths after redaction | Quality signals and pre-compaction active-file selection |
| `tool_results` | After-tool hook records name, size and failure flag | Quality signals |
| `agent_dispatches` | After-tool hook records dispatch prompt and result sizes when a prompt was identified | Quality signals |
| `.migrate.guard` | `util/migrate.ts` holds a SQLite write lock on it under the resolved data root while it moves old data | Other initializers wait for it, then skip the move |
| `.migrate.lock` | The same move claims this directory, with a file `owned` in it, inside the guard | Versions up to 1.2.2 use directory presence and age to decide whether to skip or reclaim |

## States

Signal tables are empty after creation or reset, populated after hook commits, and pruned periodically by insertion ID. The cumulative `fill_chars` in `session_meta` survives pruning. A legacy store without the key uses the sum of retained user and tool-result messages.

Migration is eligible when the project has a real legacy directory, the source and target differ and the target has no `.migrated-from-project-dir`. It is claimed while the write lock on `.migrate.guard` is held, and marked complete after the copy loop. The marker is target-wide.

## Transitions

| From | Event | Guard | Action | To |
|---|---|---|---|---|
| Empty or populated | Chat or tool hook | Session and relevant input available | Append a signal row or commit a batch | Populated |
| Populated | After-tool pruning cadence | Every 200 after-tool calls in the current live session state | Keep newest 2,000 rows per signal table | Populated |
| Populated | Compaction autocontinue | Store available | Delete signal rows and fill key in one transaction | Empty |
| Eligible | Plugin initialization | Directory claim succeeds or stale claim reclaimed | Recheck completion marker under claim | Claimed |
| Claimed | Copy loop finishes | Destination database absent for each copied set | Copy real files, attempt marker, release claim | Marked, or eligible if marker write fails |
| Claimed | Copy throws | Error caught | Warn and release claim | Eligible |

## State Diagram

```mermaid
stateDiagram-v2
    [*] --> Empty: "create store"
    Empty --> Populated: "commit signals"
    Populated --> Populated: "append or prune signals"
    Populated --> Empty: "compaction autocontinue"
```

```mermaid
stateDiagram-v2
    [*] --> Eligible: "legacy directory and no marker"
    Eligible --> Claimed: "claim directory"
    Claimed --> Marked: "publish completion marker"
    Claimed --> Eligible: "copy or marker failure"
    Marked --> [*]: "future initializers skip this target"
```

## Invariants

- Session databases are project-scoped when a slug is supplied. See `opencode/src/storage/session-scoping.test.ts`, “two projects never share a session directory.”
- A failed message insert leaves the fill counter unchanged, and pruning does not shrink the accumulated fill. See “a failed insert leaves the counter unchanged, also inside an outer transaction” and “row-cap pruning does not shrink cumulative fill” in `opencode/src/fill-estimate.test.ts`.
- Migration leaves source files in place, skips existing target databases and rejects symlinked source leaves. See “legacy project-local data is copied, not moved,” “migration runs at most once and never clobbers newer data,” and “SECURITY: a symlinked database is skipped, not read through” in `opencode/src/util/env.datadir.test.ts`.

## Crash Behavior at Each Write Step

The after-tool transaction groups the index, call count, result, optional write and dispatch, and message plus fill update. A failed transaction rolls back that batch. Before-tool reads already committed can survive independently. Compaction increments its counter before the separate reset transaction, so interruption can preserve old signal rows alongside the incremented count.

Migration copies the WAL, the shared-memory file and then the main database, publishing each via a same-directory PID-suffixed temporary file and rename. A crash during copy can leave a temp file. The main database goes last because a retry skips any set that already has one, so a crash before it leaves a set that is copied again in full. A crash before release leaves `.migrate.lock` behind, even if the marker has already been published.

## Concurrency Behavior

SQLite uses WAL and a 3,000 ms busy timeout. Each batch, cap and reset has its own transaction. Replayed hook calls can append new rows because the signal tables have no event identity constraint. Migration holds a SQLite write lock on `.migrate.guard` for as long as it runs. The system frees it when the process dies, and a slow process keeps it. Another session waits up to 5 seconds, then goes on without moving anything. The file itself stays. Inside that lock it also holds the directory `.migrate.lock` with a file `owned` in it, for versions up to 1.2.2: they cannot remove it, and an empty one left by them is taken over after 5 minutes. **Known limit:** a session that gave up waiting, or a 1.2.2 session that is still running, can start its own database in the middle of the move. That database is never replaced, but the log files put beside it may not be its own.

## Lifecycle Events

Compaction captures recent paths before autocontinue clears the signals. Idle and deletion handle session reporting, and deletion closes the live store. There is no dedicated `/clear`, SessionEnd or uninstall transition for these tables. Plugin startup reopens the stored layout and performs the migration check on update as on any initialization.

## Recovery

The next eligible initializer takes over from a move whose process died. The legacy directory survives a failed migration and can be selected through `TOKEN_OPTIMIZER_DATA_DIR`. A set an older version left without its WAL still needs recovery from the original, because a retry preserves an existing destination database that is a real one. One that is empty, has no full header, or holds fewer pages than its header counts (with no WAL beside it to supply them) is set aside as `<name>.damaged-<time>` and copied again. If a copy fails and the plugin then starts its own database there, that one is kept, and the older history stays in the project folder.

## Defects & Verification

The main database used to be copied first, so a crash before its WAL lost the newest rows for good. See “a migration cut short before its WAL is retried, not taken as done” in `opencode/src/util/env.datadir.test.ts`.
