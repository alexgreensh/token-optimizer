# Dashboard daemon and published snapshots

This map covers daemon supervision, dashboard publication, and the locks and sidecars that coordinate these operations.

## Overview & Storage

`SNAPSHOT_DIR`, `RUNTIME_DIR`, `CONFIG_DIR` and `DAEMON_LOG_DIR` are resolved by the active runtime. The facade in `measure.py` binds the implementations under `_measure/`.

| Store | Location and access |
|---|---|
| `.dashboard-restart-state.json` | Snapshot directory. `dashboard_restart.py` records unresolved health checks and a restart that is owed after an update. It clears them when the right version is seen serving. |
| `dashboard-restarts.jsonl` | Daemon log directory. Restart gate appends actions and reasons, consults the last timestamp for grace, and rotates above 64 KiB to the newest 100 lines. |
| `daemon-consent.json` | Snapshot directory. `cli.py` reads and sets bookmarkable URL consent, and unsets it by unlinking. |
| `.daemon-install-failed` | Snapshot directory. `daemon.py` writes a sticky text breadcrumb for definitive installer failures. Worker retry gates check presence. Doctor and `hook_lifecycle.py` surface the reason. `daemon-install-failed.json` was a read-only name in the fast health hook prior to the fix. |
| `daemon-revive-last.json` | Snapshot directory. `cli.py` overwrites the last detached revive status and timestamp for inspection. |
| `.setup-daemon.lock` | Snapshot-directory mutex directory with a `pid` child. `daemon.py` uses it around setup. |
| `dashboard-history.json` | Runtime home under `token-optimizer`. `dashboard_history.py` saves and loads the selected date window. CLI and daemon builds consume it. |
| `dashboard.html`, `dashboard.json`, `dashboard_data.json` | `dashboard.py` publishes HTML to the snapshot and runtime backup locations. `daemon.py` serves the page. `next_actions.py` reads its embedded data and checks the two optional snapshot JSON names for compatible summaries. The audited code has no writer for either JSON name. |
| `global-pending-<random>.json` | Snapshot `status-bar` directory. `status_bar_refresh.py` writes one when `global.json` cannot be replaced (a reader holds it open on Windows). The status bar takes the newest by `computed_at`; recommendations read `global.json` only; the next good publish removes those no newer than it. |
| `compactions-<key>.json` | Snapshot `status-bar` directory. `dashboard.py` keeps the compaction count of one transcript and the size it read to, and resumes there. Another path, a smaller transcript or a bad file recounts from the top. |
| `global.json`, `global.refresh.lock` | Snapshot `status-bar` directory. `dashboard.py` exposes paths. `status_bar_refresh.py` reads and publishes the shared cache. `status_bar_lock.py` manages the refresh claim. `next_actions.py` also reads the primary cache. |
| `.skill-mgmt.lock`, `.apply-safe.lock` | The first is the path stem for `.skill-mgmt.lease` under Claude home `_backups`, used by `dashboard.py` for skill archive/restore. The second is the snapshot kernel-lock file used by `cleanup_targets.py` for apply-safe receipts. |
| `.settings.lock`, `.config.lock`, `.codex-config.lock` | The active locks are `.settings.lease` beside settings, `.config.lease` under the optimizer config directory, and `.codex-config.lease` under the runtime home. `lifecycle.py` and `dashboard.py` guard read-modify-write mutations. |
| `last_healthy.json`, `tombstones.json` | `CONFIG_DIR/settings_heal`. `lifecycle.py` records healthy sightings and the keys removed after a prior restore. The restore path excludes tombstoned keys. |
| `usage_recommendations.json`, `usage_recommendations_history.jsonl`, `usage_recommendations_refresh.lock` | Snapshot directory. `measure.py` supplies names and policy. `cache_policy.py` claims, writes measurements and reads results for the recommendations CLI, audit, doctor, quick and dashboard surfaces. |
| `.current-overhead-cache.json` | Snapshot directory. `savings.py` reads or refreshes measured current prefix overhead in the dashboard structural savings calculation. |

SessionStart and UserPromptSubmit route through fast health or the daemon pulse. Stop and SessionEnd workers can refresh snapshots. CLI setup, daemon-revive, dashboard, status-bar and recommendations can also drive changes independently of hooks.

## States

- Daemon health is down, busy, identified as ours, or responding with unknown identity. A sticky failure breadcrumb suppresses automatic reinstall attempts. A separately recorded unresolved check tracks the first timestamp and count.
- Consent is unset or a persisted decision. History preference is absent/default 30 days, an integer from 1 through 365,000, or `all`. All resolves from the oldest recorded activity where available.
- Snapshots are absent, current, stale, or invalid. The global cache can preserve its last successful savings while recording a failed refresh and can publish via a pending file on a replace permission error. Recommendations can be absent, provisional, incomplete or complete.
- Locks are available, held or reclaimable. Kernel ownership is separate from the existence of the sentinel file. Settings tombstones persist independently of the live settings file.

## Transitions

| From | Event | Guard | Action | To |
|---|---|---|---|---|
| Down | Revive or restart decision | Outside 60-second start grace | Request service start and log reason | Starting |
| Starting or busy | Another unresolved probe | Fewer than three checks or less than 15 minutes, or caller is outside daemon-revive | Persist first check time and increment count | Unresolved |
| Unresolved | Later identified reply | Reply supplies a version | Remove unresolved record, attempt restart if served version is older | Identified |
| Identified | An update is about to replace the script | A script on disk is older and none ranks above it | Write the owed restart first, then the script | Restart owed |
| Restart owed | The hook is stopped before the job restarts | None | The note stays | Restart owed |
| Restart owed | A later session gets a version from the job | The served version is older | Restart, and keep the note until the new version is seen | Starting |
| Restart owed | A later session gets a version from the job | The served version is current, or a newer install owns the job | Remove the note | Identified |
| Unresolved | Detached revive confirms hang | At least three prior checks over at least 15 minutes, three probes agree | Enter replacement path | Starting |
| Identified | Restart request | Existing installation outranks caller, or same version is already served | Leave job running | Identified |
| Identified or unknown identity | Restart gate selects replacement | Version and ownership checks permit | Attempt replacement through service manager, record actions | Starting |
| Unmarked | Installation definitively fails | Marker creation available | Write timestamp and reason | Sticky failure |
| Sticky failure | Successful explicit setup or verified healthy daemon | Marker can be removed | Unlink marker and verify absence | Unmarked |
| Any consent | Explicit set yes or no | Accepted value | Write temporary JSON and replace | Decision |
| Decision | Explicit unset | Unlink succeeds | Remove consent file | Unset |
| Default or selected window | Explicit selection | Valid selection and CLI build succeeds, or daemon preference write succeeds | Replace preference JSON | Selected |
| Available setup lock | Setup | Exclusive mkdir succeeds | Write owner pid | Held |
| Held setup lock | Exit or subsequent acquisition | Owner exits, pid appears dead, or lock exceeds 600 seconds | Remove pid and lock directory | Available |
| Missing or stale recommendations | Start refresh | Exclusive claim or matching handoff token | Write provisional record only if no valid record exists | Measuring |
| Measuring | Builders finish | Refresh still executing | Append history, calculate observed wins, replace schema-1 record | Complete or incomplete |
| Fresh savings cache | Refresh fails | Prior savings exist | Preserve savings timestamp and add failure metadata | Stale |
| Stale or missing cache | Successful recomputation | Refresh publishes | Replace global cache, or write pending fallback | Fresh |
| Healthy settings | Previously restored key is removed | Live settings still contain user keys | Persist tombstone and healthy sighting | Healthy with exclusions |

## State Diagram

```mermaid
stateDiagram-v2
    [*] --> Down
    Down --> Starting: "start request outside grace"
    Starting --> Unresolved: "inconclusive probe"
    Starting --> Identified: "daemon reports identity"
    Unresolved --> Identified: "later usable version reply"
    Unresolved --> Starting: "detached revive confirms hang"
    Identified --> Starting: "eligible version replacement"
    Identified --> Down: "service exits"
    Starting --> StickyFailure: "definitive installer failure"
    StickyFailure --> Starting: "explicit successful setup clears breadcrumb"
    StickyFailure --> Identified: "verified healthy daemon clears breadcrumb"
```

```mermaid
stateDiagram-v2
    [*] --> CacheMissing
    CacheMissing --> CacheFresh: "first successful publish"
    CacheFresh --> CacheStale: "age or failed recomputation"
    CacheStale --> CacheFresh: "successful recomputation"
    CacheStale --> CacheMissing: "retention sweep"
    [*] --> RecommendationsAbsent
    RecommendationsAbsent --> Measuring: "refresh claims"
    Measuring --> Published: "history and final record written"
    Published --> Measuring: "refresh becomes due"
```

## Invariants

- A busy probe alone never proves a hang. Install rank prevents an older active session from replacing a higher-ranked script. See `tests/test_dashboard_restart_gate.py::test_a_slow_dashboard_is_not_killed` and `tests/test_dashboard_restart_gate.py::test_an_older_session_leaves_a_newer_dashboard_alone`.
- A CLI build failure preserves the saved history window. See `tests/test_dashboard_history.py::test_failed_build_does_not_save_explicit_window`.
- Removing a previously restored settings key excludes it from later repair. See `tests/test_settings_self_heal.py::test_tombstone_prevents_restoring_a_deliberately_removed_key`.
- A killed recommendation refresh preserves a valid previous record. With no prior record, it leaves a provisional incomplete one. See `tests/test_usage_recommendations.py::test_killed_refresh_keeps_the_previous_good_record` and `tests/test_usage_recommendations.py::test_killed_refresh_leaves_a_provisional_incomplete_record`.
- The global refresh claim rejects release by another token. See `tests/test_status_bar_lock_concurrency.py::test_wrong_owner_release_never_opens_acquisition_gap`.

## Crash Behavior at Each Write Step

- Setup may die between mkdir and owner publication. The next claimant treats a missing or invalid pid as dead. A published claim is reclaimable by pid liveness or age. The apply-safe sentinel survives exit, with kernel ownership released.
- Direct overwrite of the unresolved check, revive result, install-failure breadcrumb or overhead cache can leave partial content. Unresolved checks reset on unreadable state. An empty failure marker still suppresses retry because presence is authoritative. Revive status is diagnostic. Overhead data can be recomputed.
- A crash during restart log append may leave the last line unreadable, disabling the grace inferred from that line. A crash before rotation replace leaves the older log and can leave a temporary file.
- Consent and history preferences become visible at replace. Both writers use unique temporary files. Consent syncs its staging file and attempts to sync the parent directory. Removal and replace are independent events.
- Dashboard publication across mirror paths is independent. Readers can see different generations until a later rebuild. A failed global cache replace can leave the previous primary and a pending result. Global readers compare publication timestamps.
- Settings healing writes the tombstones, high-water snapshot and healthy sighting independently. Each secure replacement publishes one whole file. A crash between steps preserves only the steps already published.
- Recommendation lock creation precedes token publication; a crash leaves a claim reclaimable after 300 seconds. History is committed before the final record. A crash between these steps can leave a new sample beside the old record. History retention is 180 lines after trimming. There is no multi-file transaction.

## Concurrency Behavior

- Setup uses atomic mkdir and one stale-reclaim retry. The pid write and stale removal are separate operations. Launch policy and version checks guard daemon actions beyond the mutex.
- Settings automation skips a contended lease on a hook deadline, or waits up to 75 ms outside hooks. User commands may wait up to two seconds, bounded by the hook deadline when present. Config and skill leases wait up to 75 ms and the Codex config lease up to 50 ms. See [lease-lock](lease-lock.md) and [settings-write](settings-write.md).
- Global refresh claims age out at 120 seconds. Its cache is fresh for 60 seconds and the writer sweeps cache artifacts older than 30 days. Each recommendation refresh uses a separate 300-second claim and hands the child an owner token. Measurements cover 30 days and usually refresh every 86,400 seconds. A provisional result retries on the claim window.
- The restart counter and restart log rotation are best effort. Their multiple writers do not share a read-modify-write transaction.

## Lifecycle Events

- `/clear` and compaction start new context handling. Dashboard sidecars are runtime-wide and carry across both.
- SessionEnd can schedule deferred rebuild and accounting. It does not reset daemon consent, preference or diagnostic state.
- Uninstall removes the affected service registrations and generated scripts through the platform cleanup paths. The daemon uninstall tombstone is distinct from the install failure and the settings tombstones. Broad data purge can remove saved sidecars.
- Plugin update ranks the current installation ahead of an orphaned one, then ranks versions. Existing sessions may still invoke the old code. A newer eligible install can replace the served version.

## Recovery

A reachable daemon can clear a stale install failure. Explicit successful setup also clears the marker. Missing or invalid history falls back to 30 days. Missing or invalid consent reads as unrecorded. Failed dashboard regeneration can be retried. A valid prior recommendations record remains readable while a stale refresh is retried. Current overhead is reused for one hour while positive, then measured again.

## Defects & Verification

- Fixed the fast health hook reading a JSON name that the daemon installer never writes. `tests/test_state_machine_dashboard_daemon.py::test_fast_health_surfaces_sticky_daemon_install_failure`.
- Fixed invalid UTF-8 aborting consent reads before the existing JSON fallback. `tests/test_state_machine_dashboard_daemon.py::test_daemon_consent_get_recovers_from_invalid_utf8`.
- Fixed concurrent consent writes sharing one staging file. The final successful replacement determines the decision. `tests/test_state_machine_dashboard_daemon.py::test_overlapping_daemon_consent_writes_keep_separate_staging_files`.
- Fixed consent unset reporting success when removal failed. `tests/test_state_machine_dashboard_daemon.py::test_daemon_consent_unset_reports_failed_removal`.

## Rebuild publication and recovery

| State | Event | Next state |
|---|---|---|
| Running | The shared report lock is busy when a person asks for a page | Requested. The days, the time and who asked go into `<snap>/dashboard.report-wait.json`. A waiter is started unless one holds `<snap>/dashboard.report-wait.lock`. A button on the page counts as a person. The chosen days are saved, and the open page says that it has to wait. |
| Running | The shared report lock is busy when a background rebuild arrives | Requested only if the page is missing or its savings are out of date, and only while background builds are not resting after a stopped one. |
| Requested | Another request arrives | Requested. A person's days replace the earlier ones. A background request has its own file, `<snap>/dashboard.report-wait.quiet.json`, and is served only if no person asked. |
| Requested | The report holder exits, crashes, or unwinds | Taken. The waiter frees its own lock first and then moves the request away before it reads it, so a later request stays and gets a waiter of its own. A request stays good for as long as its waiter waits. |
| Requested or taken | A newer version that uses this data folder was installed meanwhile | Requested. The old waiter puts back what it took, unless somebody asked again, and starts the waiter of the newer version, which counts the age from when the first one began. This happens once: after a second update the request stays for the next busy rebuild. An entry that points at the running files is not a newer version. |
| Requested | The waiter dies, or no lock can be used | Requested. The next busy rebuild starts a waiter, which ignores a request more than an hour older than itself. |
| Taken | A full, current page for the same days is newer than the request | Answered. Nothing is built. |
| Taken | Another background build holds the self-heal build lock | Taken. The waiter tries again each second for up to an hour, then gives up. |
| Taken | A background request, and a build was stopped meanwhile | Dropped. Background builds rest. |
| Taken | The build lock is free | Running. The waiter holds the build lock, then the report lock, in the order every background build uses, and only then starts the build watchdog. |
| Running | A step of the page build sees a newer Claude Code install that uses this data folder, or publication finds a newer page | Superseded. Only the page build ends. A session that ends still saves its notes. A person is told to restart the session, and the days they chose are not saved. |
| Running | The version or shape is stale, the savings calculation succeeds, and a complete previous page exists | Published partial. Replace its savings payload atomically and label the other sections as previous data. Mark the sidecar refreshing so the page remains eligible for rebuild. The page carries its renewal note from the first moment, so an open tab moves to the full page or says that the renewal stopped. |
| Running or published partial | The full render succeeds | Published full. Replace the entire page and write the normal freshness sidecar with the days it covers. |
| Running or published partial | The process exits unexpectedly or the build watchdog reaches its time limit | Crashed or timed out. The report lock is released and the last complete document remains readable. |
| Crashed or timed out | The next eligible self-heal or explicit rebuild claims the report lock | Retried. A provisional sidecar still makes the snapshot stale. |

Publication takes a per-path kernel lock (`<page>.publish.lock`) from the version check through the sidecar write. The HTML and sidecar are separate atomic replacements. A crash between replacements leaves the sidecar from the earlier publication. The new HTML also identifies its writer so the next publication can reject a downgrade even if the sidecar is stale. Already released rebuilds still follow the rules they shipped with. A queued child can start as soon as those rebuilds release their report lock.
