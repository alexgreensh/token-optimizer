# LeaseLock & Stale-Lease Sweeper (`lease-lock`)

## Overview & Storage
- **Owner modules**: `skills/token-optimizer/scripts/hook_runtime.py` (`LeaseLock`, `lease_lock`, `_sweep_stale_leases`), `skills/token-optimizer/scripts/_measure/lease_candidate_cleanup.py`, `skills/token-optimizer/scripts/_measure/quality_archive.py` (`maybe_sweep_stale_leases`), `skills/token-optimizer/scripts/archive_retention.py` (`sweep_stale_lock_candidates`).
- **File path patterns**:
  - Canonical lease pathname: `<dir>/<name>` (for example `.settings.lease`, `.config.lease`, `quality-cache-<sid>.qlease`, `tool-archive/.locks/.<sid>.lease`, `.markers.lease`).
  - Candidate hard-link source: `<dir>/.<name>.candidate-<32hex>`.
  - Deterministic reclaim claim: `<dir>/.<name>.reclaim-<sha256[:32]>`.
  - Temporary victim during reclaim rename: `<dir>/.<name>.stale-<16hex>`.
  - Sweep throttle marker: `<qdir>/.qlease-sweep-last` (24h).
  - `injection` coordinates routing writes with the non-durable `.<target-name>.token-optimizer.lease` (suffix `.token-optimizer.lease`).
- **Writers**: `LeaseLock.acquire`, `LeaseLock.release`, `LeaseLock._reclaim_path`, `_sweep_stale_leases`, `sweep_stale_lock_candidates`.
- **Readers**: `LeaseLock._read_owner`, `LeaseLock._reclaim_if_expired`, `_sweep_qlease_is_stale`.
- **Hooks touching it**: Every hook mutating `settings.json`, `config.json`, `tool-archive`, `quality-cache`, `cold-guard`, `keepwarm`, or Cursor/Codex/Copilot/Grok state.

## States
1. `FREE`: Canonical pathname does not exist.
2. `HELD`: Canonical pathname exists, parses as valid JSON `{pid, nonce, released: 0, created_wall, expires_wall, reuse_wall}`, and `now <= expires_wall + reclaim_grace`.
3. `EXPIRED`: Canonical pathname exists with `released: 0` and `now > expires_wall + reclaim_grace` (or `may_reclaim_active(owner)` returns True).
4. `RELEASED_RESERVED`: Canonical pathname exists as tombstone with `released: 1`, `now <= reuse_wall`, and caller has different PID with `reclaim_released=False`.
5. `RELEASED_RECLAIMABLE`: Canonical pathname exists with `released: 1` and (`now > reuse_wall` or same PID or `reclaim_released=True`).
6. `MALFORMED`: Canonical pathname exists, unparseable, non-object JSON, or invalid bounds (`expires < created`, missing nonce, truncated direct write).
7. `CLOCK_SKEWED`: Canonical pathname exists with `created_wall > now + reclaim_grace`.

## Transitions

| From | Event / Trigger | Guard | Action | To |
|---|---|---|---|---|
| `FREE` | `acquire()` | `O_CREAT\|O_EXCL` candidate + `fsync` (if `durable`) + `os.link` succeeds | Publish canonical hard link | `HELD` |
| `FREE` | `acquire()` | `os.link` returns `EPERM/ENOTSUP/ENOSYS/EINVAL` | Fallback `_create_direct` (`O_CREAT\|O_EXCL`) | `HELD` (direct) |
| `HELD` | `release()` | `owner.nonce == self.nonce` (hard-link mode) | Flip single byte `"released":0` -> `1` on `_owner_path`, `fsync` if durable, unlink candidate | `RELEASED_RESERVED` or `RELEASED_RECLAIMABLE` |
| `HELD` (direct) | `release()` | `owner.nonce == self.nonce` | Unlink canonical path | `FREE` |
| `HELD` | Wall clock advances | `now > expires_wall + reclaim_grace` | Lease expires | `EXPIRED` |
| `EXPIRED` | `acquire()` by contender | Deterministic `os.link(path, reclaim-<hash>)` + `samestat` + nonce check + `rename` to `.stale-*` + unlink | Reclaim generation, then `_try_create()` | `FREE` -> `HELD` |
| `RELEASED_RESERVED` | `acquire()` by different PID | `reclaim_released=False` and `now <= reuse_wall` | Return `False` early (cohort throttle) | `RELEASED_RESERVED` |
| `RELEASED_RECLAIMABLE` | `acquire()` | Claim-by-generation wins | Reclaim tombstone, then `_try_create()` | `FREE` -> `HELD` |
| `MALFORMED` | `acquire()` | Stable across two `lstat`s and `age > max(reclaim_grace, 0.25)` | Reclaim malformed inode | `FREE` -> `HELD` |
| `EXPIRED` / `RELEASED_RECLAIMABLE` / `MALFORMED` | `acquire()` finds a claim for this generation | Claim made 300 s ago or less | Return `False`: another contender is reclaiming | unchanged |
| `EXPIRED` / `RELEASED_RECLAIMABLE` / `MALFORMED` | `acquire()` finds a claim for this generation | Claim older than 300 s (its owner died) | `clear_dead_claim` renames and removes the claim, then reclaims as above | `FREE` -> `HELD` |
| `CLOCK_SKEWED` | `acquire()` | `created_wall > now + reclaim_grace` | Fail open without stealing | `CLOCK_SKEWED` |
| `CLOCK_SKEWED` | Later acquire | Unreleased time-based lease and wall time passes expiry plus grace | Apply the usual expiry check | `EXPIRED` |
| `EXPIRED` / `RELEASED_*` / `MALFORMED` | `_sweep_stale_leases()` (24h) | `expires_wall < now - 3600` (valid) or `mtime < now - 86400` (corrupt/candidate/reclaim) | Unlink stale artifact | `FREE` |

## State Diagram

```mermaid
stateDiagram-v2
    [*] --> FREE
    [*] --> MALFORMED: "contender finds invalid lease left by an earlier writer"
    [*] --> CLOCK_SKEWED: "contender finds lease created in the future beyond grace"
    FREE --> HELD: "acquire() [link or direct create]"
    HELD --> RELEASED_RESERVED: "release() [cohort_throttle=True, reuse_wall>now]"
    HELD --> RELEASED_RECLAIMABLE: "release() [cohort_throttle=False or reuse_wall<=now]"
    HELD --> FREE: "release() [direct mode]"
    HELD --> EXPIRED: "now > expires_wall + grace"
    RELEASED_RESERVED --> RELEASED_RECLAIMABLE: "now > reuse_wall or reclaim_released=True"
    EXPIRED --> FREE: "reclaim_path() or sweep()"
    RELEASED_RECLAIMABLE --> FREE: "reclaim_path() or sweep()"
    MALFORMED --> FREE: "stable + age > grace -> reclaim_path()"
    CLOCK_SKEWED --> CLOCK_SKEWED: "acquire() fails open"
    CLOCK_SKEWED --> EXPIRED: "wall time passes expiry plus grace for an unreleased time-based lease"
```

## Invariants
- **I-LL1 (Mutual exclusion per generation)**: At most one live caller holds a lease while `now <= expires_wall + reclaim_grace`.
- **I-LL2 (Single reclaimer per generation)**: Deterministic claim name `sha256(generation)[:32]` ensures at most one contender unlinks a given expired or released generation.
- **I-LL3 (Successor preservation)**: If a successor links a new inode between `samestat` and `os.rename`, `reclaim_path` detects `not samestat(victim, claimed)` and links the successor back.
- **I-LL4 (Tombstone non-deletion on release)**: Hard-link `release()` flips `released: 0->1` in place and unlinks only the private candidate, never the canonical pathname.
- **I-LL5 (Fail-open on storage errors)**: Any unrecoverable `OSError` returns `acquired=False` and sets `storage_error=True`.
- **I-LL6 (Clock-rollback safety)**: `created_wall > now + reclaim_grace` is never stolen.

## Crash Behavior at Each Write Step
1. **Crash after `O_CREAT|O_EXCL` candidate, before `os.link`**: Canonical path stays `FREE`; orphan `.candidate-*` is cleaned by `_sweep_stale_leases` (24h) or archive sweeper (10.25s).
2. **Crash after `os.link`, before `release()`** (e.g., `HookDeadline` `os._exit(0)`): Path remains `HELD` until `expires_wall + reclaim_grace`, then transitions to `EXPIRED` and is reclaimed by the next contender or sweeper.
3. **Crash inside `release()` after flipping `1` and before unlinking candidate**: Canonical path is `RELEASED_*`; orphan candidate is swept later.
4. **Crash inside `_reclaim_path` after creating `.reclaim-<digest>` and before unlinking it**: Contenders for the same generation fail open for 300 s, then the next one clears the claim itself (`clear_dead_claim`). No sweeper is needed, so locks outside the swept folders recover too. The age is the later of the modification and change time; Windows has no change time, so there it is the age of the lock file.
5. **No directory `fsync`**: `os.link` and `os.rename` do not `fsync` the parent directory; on sudden power loss, an uncommitted link may vanish, reverting to `FREE`.

## Concurrency Behavior
- **Two sessions**: Independent lock files (for example `.{sid}.lease`) never contend. Shared locks (`.settings.lease`, `.config.lease`, `.archive-cleanup.lease`) serialize via `acquire_timeout` with 4 to 12 ms jittered polling.
- **Two hooks in one session**: `cohort_throttle=True` absorbs thundering herds until `reuse_wall`; distinct-mutation writers set `cohort_throttle=False, reclaim_released=True`.

## Lifecycle Events
- **`/clear` & compaction**: Untouched; leases are short-lived (default 10s).
- **`SessionEnd`**: Flush worker triggers quality-cache and archive cleanups, sweeping aged tombstones.
- **`uninstall`**: `measure.py cleanup --confirm` removes daemons/hooks; full wipe removes `~/.claude/.settings.lease`, `~/.claude/token-optimizer`, and `~/.claude/plugins/data/token-optimizer-*`.

## Recovery
Self-heals via generation-pinned reclaim on the next `acquire()` and periodic sweeping (`_sweep_stale_leases` every 24h, `sweep_stale_lock_candidates` on archive cleanup). Manual recovery: unlink stale `*.lease`, `*.qlease`, `.*.candidate-*`, `.*.reclaim-*` after verifying no live Token Optimizer process is running.

## Defects & Verification
- **Non-object lease records**: `test_non_object_owner_is_reclaimed_after_grace` and `test_sweep_removes_aged_non_object_owner` verify reclaim and sweep of JSON arrays through the existing malformed-record age gates.
- Verified by [test_state_machine_lease_lock.py](../../tests/test_state_machine_lease_lock.py).
- **D12 (FIXED)**: `cursor_bridge_rollup._sweep_stale_locks` and `grok_hook_bridge._sweep_stale_locks` now sweep `.*.lock.reclaim-*` and `.*.lock.stale-*` artifacts alongside `*.lock` and `.*.lock.candidate-*`.
- **Dead claim blocked a lock for good (FIXED, 5.13.93)**: only the archive and quality-cache folders were swept, so a process killed inside `_reclaim_path` on `.config.lease` stopped every later settings save. The same shape in `codemap_hint._claim_building_lock` and `module_runner._take_compile_lock` is fixed too. `tests/test_dead_lock_claim.py`.
