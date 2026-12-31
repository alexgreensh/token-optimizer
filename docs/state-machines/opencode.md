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
| `.migrate.lock` | The same move claims this directory inside the guard, and puts the file `.migrate.lock.owned` beside it, which names that one directory | Versions up to 1.2.2 use directory presence and age to decide whether to skip or reclaim |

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
| Claimed | A copy fails, or an empty, cut-short or log-only leftover is in its place | Error caught, the other databases are still copied | Leave what is there, warn and release claim | Eligible |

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

Migration copies each database and its WAL to a temporary name in the new folder, lets SQLite merge the two, and then gives the finished file its name in one step (a hard link), only if that name is free. Nothing that is already at the new place is renamed, removed or written over. A crash before the last step leaves a temp file and no database, so the set is copied again. On a disk without hard links the last step is an exclusive copy: a crash inside it leaves a cut-short file, which later starts report and leave alone. A crash before release leaves `.migrate.lock` and `.migrate.lock.owned` behind, even if the marker has already been published.

## Concurrency Behavior

SQLite uses WAL and a 3,000 ms busy timeout. Each batch, cap and reset has its own transaction. Replayed hook calls can append new rows because the signal tables have no event identity constraint. Migration holds a SQLite write lock on `.migrate.guard` for as long as it runs. The system frees it when the process dies, and a slow process keeps it. Another session waits up to 5 seconds, then goes on without moving anything. The file itself stays. Inside that lock it also holds the directory `.migrate.lock` for versions up to 1.2.2, which skip the move while it is there and take it over after 5 minutes, also after a rollback. The file `.migrate.lock.owned` beside it holds the inode and time of that directory. If they still match, its owner had the guard, so one left by a dead process is taken over at once. If not, an older version has taken it over since, and only its age counts. A session that gave up waiting, or a 1.2.2 session that is still running, can start its own database in the middle of the move: that one is kept, with its log. **Known limits:** the older history then stays in the project folder and is not merged in. And if a move takes longer than 5 minutes while a session of 1.2.2 starts, that version copies the old data itself, as it always did, and can replace a database that appears during its last step. The same can happen when a lock older than 5 minutes is taken over by 1.2.2 in the instant between this version reading its age and removing it. Versions up to 1.2.2 do not know the guard, so neither can be closed from here.

## Lifecycle Events

Compaction captures recent paths before autocontinue clears the signals. Idle and deletion handle session reporting, and deletion closes the live store. There is no dedicated `/clear`, SessionEnd or uninstall transition for these tables. Plugin startup reopens the stored layout and performs the migration check on update as on any initialization.

## Recovery

The next eligible initializer takes over from a move whose process died. The legacy directory survives a failed migration and can be selected through `TOKEN_OPTIMIZER_DATA_DIR`. A set an older version left without its WAL still needs recovery from the original, because a retry preserves an existing destination database that is a real one. One that is empty, has no full header, or holds fewer pages than its header counts (with no WAL beside it to supply them) may also be another session's database in its first moment. It is left alone, named in a warning, and looked at again at the next start. So is a WAL without its database. If a copy fails and the plugin then starts its own database there, that one is kept, and the older history stays in the project folder.

## Defects & Verification

The main database used to be copied first, so a crash before its WAL lost the newest rows for good. See “rows still in the log migrate with their database” in `opencode/src/util/env.datadir.test.ts`.
