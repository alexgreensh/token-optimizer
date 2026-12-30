# OpenCode session signals and legacy migration

## Overview & Storage

`opencode/src/index.ts` opens project-scoped `sessions/<project-slug>/<sanitized-session-id>.db` through `storage/session-store.ts`. The store also supports the legacy unscoped directory when no slug is passed.

| Store | Writer | Reader |
|---|---|---|
| `messages` | Chat message and after-tool hooks record role, length and substantive flag | Quality signals and fill estimation |
| `reads` | Before-tool hook records read paths after redaction | Quality signals and pre-compaction active-file selection |
| `tool_results` | After-tool hook records name, size and failure flag | Quality signals |
| `agent_dispatches` | After-tool hook records dispatch prompt and result sizes when a prompt was identified | Quality signals |
| `.migrate.lock` | `util/migrate.ts` claims a directory under the resolved data root on plugin initialization | Other initializers use directory presence and age to decide whether to skip or reclaim |

## States

Signal tables are empty after creation or reset, populated after hook commits, and pruned periodically by insertion ID. The cumulative `fill_chars` in `session_meta` survives pruning. A legacy store without the key uses the sum of retained user and tool-result messages.

Migration is eligible when the project has a real legacy directory, the source and target differ and the target has no `.migrated-from-project-dir`. It is claimed while the lock directory is owned, and marked complete after the copy loop. The marker is target-wide.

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

Migration copies the WAL, the shared-memory file and then the main database, publishing each via a same-directory PID-suffixed temporary file and rename. A crash during copy can leave a temp file. The main database goes last because a retry skips any set that already has one, so a crash before it leaves a set that is copied again in full. A crash before release leaves the claim directory behind, even if the marker has already been published.

## Concurrency Behavior

SQLite uses WAL and a 3,000 ms busy timeout. Each batch, cap and reset has its own transaction. Replayed hook calls can append new rows because the signal tables have no event identity constraint. Migration claims via atomic directory creation and reclaims an empty claim directory at age 5 minutes. Age serves as the stale test, so a slow live copy can outlast its claim.

## Lifecycle Events

Compaction captures recent paths before autocontinue clears the signals. Idle and deletion handle session reporting, and deletion closes the live store. There is no dedicated `/clear`, SessionEnd or uninstall transition for these tables. Plugin startup reopens the stored layout and performs the migration check on update as on any initialization.

## Recovery

The next eligible initializer can reclaim a stale empty claim. The legacy directory survives a failed migration and can be selected through `TOKEN_OPTIMIZER_DATA_DIR`. A set an older version left without its WAL still needs recovery from the original, because a retry preserves an existing destination database that is a real one. One that is empty, has no full header, or holds fewer pages than its header counts (with no WAL beside it to supply them) is set aside as `<name>.damaged-<time>` and copied again. A process that slept past the five minutes checks before each change that the lock is still its own, and stops if not; a real database it moved aside goes back. If a copy fails and the plugin then starts its own database there, that one is kept, and the older history stays in the project folder.

## Defects & Verification

The main database used to be copied first, so a crash before its WAL lost the newest rows for good. See “a migration cut short before its WAL is retried, not taken as done” in `opencode/src/util/env.datadir.test.ts`.
