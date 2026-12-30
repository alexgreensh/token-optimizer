# Cold-Compile Bytecode Gate (`cold-compile-gate`)

## Overview & Storage
- **Owner modules**: `hooks/module_runner.py` (`_measure_bytecode_ready`, `_take_compile_lock`, `_start_background_compile`, `_compile_failed_for`, `_warn_readonly_scripts_dir_once`), `hooks/run.py` (`_bytecode_prefix_for`, `_apply_bytecode_prefix`).
- **File path patterns**:
  - `<pycache_dir>/.token-optimizer-compile.lock` (exclusive compile lock holding `<pid> <wall_ts>\n`).
  - `<pycache_dir>/.token-optimizer-compile.failed` (stores `_source_set_key(measure.py)` when detached compile fails).
  - `<pycache_dir>/*.pyc` (CPython bytecode for `measure.py` and the closed set `_MEASURE_PACKAGE_SOURCES`).
  - `<tmp>/.token-optimizer-ro-pyc-<sha1[:12]>` (once-per-day read-only scripts dir warning marker, 0o600 `O_CREAT|O_EXCL|O_NOFOLLOW|O_NONBLOCK`).
- **Writers**: `module_runner._take_compile_lock`, detached `_COMPILER_SOURCE` subprocess, `_warn_readonly_scripts_dir_once`.
- **Readers**: `module_runner._measure_bytecode_ready`, `_bytecode_fresh`, `_compile_failed_for`.
- **Hooks touching it**: `SessionStart`, `UserPromptSubmit`, `Stop`, `PreCompact` (`compact-capture`), `StopFailure`, `PostCompact`, and Codex hooks (any entry in `_COLD_COMPILE_WAIT_S`).

## States
1. `WARM`: Every source in `_runtime_sources(measure.py)` has a matching `.pyc` header (magic + mtime + size, or hash-based bit).
2. `COLD`: At least one runtime source lacks a fresh `.pyc`, and neither `.lock` nor matching `.failed` exists.
3. `COMPILING`: `.token-optimizer-compile.lock` exists with age `< 120s`, owned by a detached compiler warming `_runtime_sources`.
4. `LOCK_STALE`: `.token-optimizer-compile.lock` exists with age `>= 120s`.
5. `FAILED_FOR_SOURCE`: `.token-optimizer-compile.failed` exists and matches `_source_set_key(measure.py)`.
6. `DEGRADED_INLINE`: Cache directory unwritable or detached spawn failed; hook compiles inline.

## Transitions

| From | Event / Trigger | Guard | Action | To |
|---|---|---|---|---|
| `WARM` | Any gated hook | `ready()` returns True | Proceed immediately to `runpy.run_module` | `WARM` |
| `WARM` | Upgrade / source edit | Any source mtime or size changes | `ready()` returns False | `COLD` |
| `COLD` | Gated hook | `_take_compile_lock` succeeds + `spawn_detached` succeeds | Poll `ready()` up to `wait_s` (1.5s to 12s) | `COMPILING` |
| `COLD` | Gated hook | Lock creation fails (`OSError`) or spawn returns `None` | Return `True` (inline compile fallback) | `DEGRADED_INLINE` |
| `COMPILING` | Compiler finishes all `_runtime_sources` | No exception | Unlink `.lock`; waiting hook sees `ready() == True` | `WARM` |
| `COMPILING` | Compiler raises `BaseException` | Any compile error | Write `_source_set_key` to `.failed`, unlink `.lock` | `FAILED_FOR_SOURCE` |
| `COMPILING` | Hook wait expires | `monotonic() >= end` | Return `False`; hook exits 0 silently while compiler finishes | `COMPILING` |
| `COMPILING` | Compiler dies silently | `age >= 120s` | Lock ages past `_COLD_COMPILE_LOCK_STALE_S` | `LOCK_STALE` |
| `LOCK_STALE` | Next gated hook | `age >= 120s` | Unlink `.lock`, retry `O_CREAT\|O_EXCL` | `COMPILING` |
| `FAILED_FOR_SOURCE` | Gated hook | `_compile_failed_for` matches current source key | Return `True` (inline compile fallback) | `FAILED_FOR_SOURCE` |
| `FAILED_FOR_SOURCE` | Upgrade / source edit | `_source_set_key` changes | Stale `.failed` ignored | `COLD` |

## State Diagram

```mermaid
stateDiagram-v2
    [*] --> COLD
    COLD --> COMPILING: "take_lock + spawn_detached"
    COLD --> DEGRADED_INLINE: "ro cache dir or spawn fails"
    DEGRADED_INLINE --> [*]: "gate returns True and caller proceeds to normal import"
    COMPILING --> WARM: "all .pyc fresh + unlink lock"
    COMPILING --> FAILED_FOR_SOURCE: "compile error -> write .failed"
    COMPILING --> LOCK_STALE: "compiler killed, age >= 120s"
    LOCK_STALE --> COMPILING: "unlink stale lock + acquire"
    WARM --> COLD: "source mtime/size changes"
    FAILED_FOR_SOURCE --> COLD: "source key changes"
```

## Invariants
- **I-CCG1 (Complete readiness)**: `_measure_bytecode_ready` never returns `ready() == True` until every file in `_runtime_sources(measure.py)` has a valid `.pyc` header.
- **I-CCG2 (Bounded hook wait)**: A hook never waits longer than `wait_s` (overridable via `TOKEN_OPTIMIZER_COLD_COMPILE_WAIT_S`; negative disables gate).
- **I-CCG3 (Single compiler under stale takeover)**: At most one detached compiler is spawned when taking over a stale lock, enforced by inode-verified hardlink-pin + rename + `os.samestat` verification. (**Fixed in D9.**)
- **I-CCG4 (No retry loop on broken source)**: Once `.failed` records the exact `_source_set_key`, hooks stop spawning failing background compilers until sources change.
- **I-CCG5 (Symlink/FIFO safety on temp marker)**: `_warn_readonly_scripts_dir_once` uses `unlink` + `O_CREAT|O_EXCL|O_NOFOLLOW|O_NONBLOCK` and 0o600 permissions.

## Crash Behavior at Each Write Step
1. **Crash after `O_CREAT|O_EXCL` `.lock`, before spawning compiler**: `_start_background_compile` unlinks lock on spawn exception; if process is SIGKILLed between lock and spawn, `.lock` lingers for 120s (`LOCK_STALE`) before takeover.
2. **Crash mid-compile**: Python `py_compile` writes `.pyc` atomically via temp+rename, so no corrupt `.pyc` is left; `.lock` is unlinked in `finally` unless SIGKILLed (120s stale recovery).
3. **Crash while writing `.failed`**: Direct `open(failed, "w")` without temp+replace can leave a truncated key; `_compile_failed_for` sees a mismatch and treats it as not-failed (fail-open, retries compile).

## Concurrency Behavior
- **Two sessions / two hooks on cold cache**: First hook acquires `.lock` via `O_CREAT|O_EXCL` and spawns compiler; second hook sees `FileExistsError` with `age < 120s` and polls `ready()` without spawning.
- **Race on stale lock takeover**: `_take_compile_lock` pins the stale inode via hardlink and verifies `os.samestat` after `os.rename(lock, victim)`, restoring a racing winner's fresh lock via `os.link` if moved (**Fixed in D9**).

## Lifecycle Events
- **`/clear`, compaction, `SessionEnd`**: Untouched; cache is per-install and per-interpreter.
- **`uninstall`**: `rm -rf ~/.cache/token-optimizer` purges the relocated bytecode prefix (`PYTHONPYCACHEPREFIX`); plugin uninstall removes `<plugin>/__pycache__`.

## Recovery
Self-heals within 120s if a compiler is hard-killed. Setting `TOKEN_OPTIMIZER_COLD_COMPILE_WAIT_S=-1` bypasses the gate and compiles inline. Deleting `.token-optimizer-compile.lock` and `.token-optimizer-compile.failed` resets the gate immediately.

## Defects & Verification
- **D9 (FIXED)**: `_take_compile_lock` now uses hardlink-pin + unique rename + `os.samestat` verification (restoring a racing winner's lock if moved). Verified by passing regression tests `test_defect_d9_concurrent_stale_lock_takeover_single_winner` and `test_d9_rename_interleaving_restores_winner_fresh_lock` in [test_state_machine_cold_compile_gate.py](../../tests/test_state_machine_cold_compile_gate.py).
