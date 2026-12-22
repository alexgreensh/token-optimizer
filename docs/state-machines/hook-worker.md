# Warm Hook Worker (`hook-worker`)

A hook spends most of its time starting Python and loading modules. On macOS and Linux a small
client hands each firing to a child process that has already done both. The child runs the same
entry point as the ordinary path. No hook has a second implementation.

## Overview & Storage
- **Owner modules**: `hooks/hook_client.pl` (client, one per firing), `hooks/hook_worker.py` (worker parent and its single-use children). `process_identity.process_parent` answers for the adopted parent.
- **Folder**: `$XDG_CACHE_HOME/token-optimizer/hook-worker/`, else `~/.cache/token-optimizer/hook-worker/`. Mode `0700`, owned by the user, not a symlink. Anything else means the ordinary path.
- **Files** (`<name>` = `w` + 8 hex digits, a hash of plugin root, process priority, the Pythons on `PATH`, the variables that change how Python starts, and on macOS the app the session runs in):
  - `<name>`: the Unix socket. Published by `rename` after `listen`, so a visible socket always accepts.
  - `<name>.lock`: held with `flock` by the one owner for its whole life. Contains its process id.
  - `<name>.try`: time of the last start attempt. At most one attempt per 20 s.
  - `<name>.slow`: time a hook last gave up waiting for this worker. Hooks take the ordinary path at once while it is under 180 s old.
  - `off`: created by a person. Every hook takes the ordinary path while it exists.
- **Writers**: client (`.try`, `.slow`), worker parent (socket, `.lock`; it removes `.slow`). Children write nothing here.
- **Hooks touching it**: every command in `hooks/hooks.json`. Installs for other hosts write their own commands and stay on the ordinary path.
- **Off switches**: `TOKEN_OPTIMIZER_HOOK_WORKER=0`, or the `off` file. Any Perl setting that changes how Perl starts (`PERL5OPT`, `PERL5LIB`, `PERLLIB`, `PERL_UNICODE`, `PERLIO`, `PERL_HASH_SEED`, `PERL_HASH_SEED_DEBUG`, `PERL_BADLANG`) being set, no `/usr/bin/perl`, and Windows also mean the ordinary path.
- **Files being replaced by an update**: `hooks.json` never hands a file name to Perl or to the direct Python start, because both end in 2 (a block) when it is gone. A few words of code read the file whole instead. The client runs only with its last line present, otherwise the ordinary path starts. `fast_dispatch.py` missing or half written means `run.py`, and without that exit 0. An exit code our own Python returns is passed on unchanged.

## Client States
1. `CONNECTING`: looks for the socket. Nothing has run.
2. `ASKED`: sent root, directory, process ids, umask, priority, arguments and environment. Nothing has run.
3. `OFFERED`: a child answered `R`: it has taken on all of that and waits. Nothing has run.
4. `COMMITTED`: one `sendmsg` carried the byte `G` with descriptors 0, 1 and 2.
5. `DONE`: the socket closed. Exit 0.
6. `ORDINARY`: `exec` of `python-launcher.sh run.py ...`, the path every hook took before.

## Child States
`IDLE` (blocked in `accept`), `ASKED`, `OFFERED`, `COMMITTED`, `EXITED`. A child serves one connection, then exits.

## Transitions

| From | Event / Trigger | Guard | Action | To |
|---|---|---|---|---|
| `CONNECTING` | Connect succeeds | Folder is private | Send the request | `ASKED` |
| `CONNECTING` | No socket, refused, queue full, unsafe folder, off | none | Start a worker if none was tried in 20 s (never when off or unsafe) | `ORDINARY` |
| `ASKED` | Child answers `R` | Within 100 ms of silence | Turn SIGTERM and SIGINT into a clean exit | `OFFERED` |
| `ASKED` | `N`, close or garbage | none | Close | `ORDINARY` |
| `ASKED` | 100 ms of silence | none | Write `.slow`, close | `ORDINARY` |
| `ASKED` | The request is not taken whole within 100 ms | Any size, also when it is taken slowly | Write `.slow`, close | `ORDINARY` |
| `OFFERED` | `sendmsg` takes the byte | none | Wait for the socket to close | `COMMITTED` |
| `OFFERED` | `sendmsg` fails | none | Nothing was sent | `ORDINARY` |
| `COMMITTED` | Child sends `X` | The descriptors did not arrive, or the entry file is being replaced, so it ran nothing and read nothing | none | `ORDINARY` |
| `COMMITTED` | Socket closes | none | Exit 0 | `DONE` |
| `COMMITTED` | Host signals or kills the client | none | Child sees the close, signals itself, and `run.py` cancels as it always did | `DONE` |

The child answers `N` when it cannot stand in exactly: another user, plugin root, priority, macOS app,
choice of Python or Python start setting, a script outside the plugin, a directory it cannot enter, or a Python
installation that was replaced.

## State Diagram

```mermaid
stateDiagram-v2
    [*] --> CONNECTING
    CONNECTING --> ASKED: "connected, folder private"
    CONNECTING --> ORDINARY: "no worker, unsafe or off"
    ASKED --> OFFERED: "child answers R"
    ASKED --> ORDINARY: "N, close or 100 ms silence"
    OFFERED --> COMMITTED: "one sendmsg with 3 descriptors"
    OFFERED --> ORDINARY: "sendmsg failed"
    COMMITTED --> ORDINARY: "X: child ran nothing"
    COMMITTED --> DONE: "socket closed"
    DONE --> [*]
    ORDINARY --> [*]
```

## Worker Lifetime
- **Start**: the first hook that finds no worker runs the ordinary way and starts one in the background, through the same launcher and interpreter choice.
- **Warm**: before loading anything heavy it queues at the compile gate in `module_runner.py`, up to 180 s, so a cold machine still compiles `measure.py` once. Hooks take the ordinary path meanwhile.
- **Ready**: three idle children. The parent forks a replacement when one takes a request, up to 16 busy.
- **Stop**: 30 minutes without a request (90 s if fewer than three ever came), SIGTERM, a replaced Python, or its socket, folder or plugin version disappearing (checked every 15 s). Running hooks finish.
- **At most four in use**: the socket's modification time is the time of the last firing. A worker leaves once it has been idle for a minute and four others were used after it. A new one does not start while four others were used within the last minute; its hooks take the ordinary path.

## Invariants
- **I-HW1 (At most once)**: a hook never runs on both paths. The ordinary path starts only before the commit, or after an `X`.
- **I-HW2 (No lost input)**: neither side reads stdin before the commit. Afterwards only the hook does, from the host's own descriptor, at any size.
- **I-HW3 (Same view)**: the hook sees the host's arguments, environment, directory, umask, priority, parent process and streams.
- **I-HW4 (No memory between firings)**: no plugin module survives into a child, and a child serves one firing. Module bodies run fresh each time.
- **I-HW5 (Current code)**: cached code is used only while the source file has the same device, inode, size, mtime and ctime. An upgrade or edit applies from the next firing.
- **I-HW6 (Single owner)**: one parent per name, held by `flock`, which the kernel releases on any death.
- **I-HW7 (Fails open)**: a missing, dead, hung, broken or foreign worker costs at most 100 ms to hand over the request plus 100 ms to wait for the answer before the ordinary path starts. The client's socket never blocks, so the size of the request does not matter. Only hooks already running then pay that: the first to give up leaves `.slow`, and later ones do not ask. After 180 s one hook asks again. A worker that is awake removes `.slow` when it has had 15 quiet seconds, so one that was only busy is used again soon.
- **I-HW8 (No answers for strangers)**: the kernel reports the peer's user id, and only our own is served. Only scripts inside the plugin root run.
- **I-HW9 (The user's Python)**: a worker serves only firings for which the launcher would choose among the same Pythons: the same `PATH` folders holding one, with the same files in them. If one is a version manager's stand-in (pyenv, mise, asdf), only firings from the same project folder. A relative `PATH` folder holding one means the ordinary path.

## Crash Behavior at Each Step
1. **Client dies before the commit**: the child sees the close and exits. Nothing ran.
2. **Client dies after the commit**: treated as a cancel. The ordinary path reacts the same way to a signal.
3. **Child dies before answering**: the client takes the ordinary path.
4. **Child dies after the commit**: that firing is lost, as when a hook process is killed. It is not repeated, because its effects are unknown.
5. **Parent dies**: idle children see their pipe close and exit. Busy ones finish. The next hook takes the ordinary path and starts a successor.
6. **Crash between `bind` and `rename`**: a `<name>.<pid>` file remains, which nobody connects to.
7. **Crash with the socket in place**: connecting is refused, so hooks take the ordinary path until a successor renames its socket over it.

## Concurrency Behavior
- **Many hooks at once**: each connection gets its own child. When all are busy the client stops waiting after 100 ms.
- **Many starts at once**: `flock` leaves one owner. The rest exit before opening a socket.
- **Two plugin versions**: different roots have different names, so both can run. The old one leaves with its folder.

## Lifecycle Events
- **`/clear`, compaction, `SessionEnd`**: no effect. The worker holds no session state.
- **`uninstall`**: removing `~/.cache/token-optimizer` or the plugin folder stops the worker within 15 s.

## Known Limits
- A version manager told to switch versions inside one project (an edited `.python-version`) applies to a running worker only after it leaves, at most 30 idle minutes later. The hooks need Python 3.9 or newer and behave the same on each.
- The worker keeps the resource limits and login session of the program whose hook started it. On macOS each app has its own worker, because privacy permissions belong to the app. That relies on the app id in the environment, so a `tmux` server shared between two terminal apps counts as the first one.
- Anything that can connect to the socket as the same user can run this plugin's hooks with its own environment. A sandbox that shares the home folder should block Unix sockets, as it must for other agents that listen there.
- A hook that relies on `_` or `SHLVL` in its environment sees the client's values.

## Recovery
Nothing needs repair. `touch ~/.cache/token-optimizer/hook-worker/off` turns it off for every hook
at once, and removing that file turns it back on.
