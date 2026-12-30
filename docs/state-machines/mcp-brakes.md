# MCP Cache and Archive Brakes

This map covers MCP cache stability, live refetch history, and the archive economics brake.

## Overview & Storage

| Store | Function |
|---|---|
| `mcp_stability_state.json`, `cache_instability_mcp_state.json` | Stability evidence and detector state |
| `live` in `mcp-live.sqlite3` | Live MCP refetch history |
| `mcp_archive_expand_calls`, `mcp_archive_net_demotions`, `mcp_archive_net_observations` | Expansion costs, durable demotions and archive savings |

`mcp_cache_stability.py` writes and reads the transcript fingerprint cache under the snapshot root for planning and manual analysis. `detectors/cache_instability.py` compares configured server names during Claude or Hermes measurement and saves a separate baseline per resolved working directory. These are independent views of stability.

PostToolUse observation and the refetch guard share the local database via `refetch_fingerprint.py`. Its `seen` table stores the first digest per tool and argument fingerprint. The neighboring `mcp-pending-<tool hash>/` directories stage digest pairs after a failed write. The archive tables live in the trends database. `archive_result.py` and `_measure/mcp_archive_tripwire.py` record successful archived replacements, expand CLI output and the brake decision. The archive hook reads the brake before replacing results.

## States

- The fingerprint cache is absent or `READY`. Analysis derives server labels from evidence in this priority order: late connect, flapping set, tool drift, instructions drift, reordered only, stable. A fresh analysis can change the label.
- The configuration detector has no usable baseline or a saved server set for a working directory.
- Live refetch learning progresses from unseen to one or more observed fingerprints to tool-wide live. Pending digests or read uncertainty conservatively allow a refetch.
- An archive tool has insufficient mature evidence, a positive sample, uncertain accounting, or a sticky demotion. Shadow mode still evaluates and can persist demotion, while only active mode suppresses replacement.

## Transitions

| From | Event | Guard | Action | To |
|---|---|---|---|---|
| Absent or ready | Analyze | Eligible transcript files | Reuse entries matching size and nanosecond mtime, rebuild others, publish up to 200 inputs by default | Ready |
| Baseline missing or invalid | Measure | Claude or Hermes | Store current server names without a churn finding | Baselined |
| Baselined | Measure | Server set changed | Emit add/remove finding and update baseline | Baselined |
| Unseen | Observe tool result | Immediate transaction starts | Insert digest for arguments | Seen |
| Seen | Observe or replay | Same arguments, different digest | Insert live marker, delete the tool's seen rows | Live |
| Any learning state | Observation fails | Digest available and fingerprint valid | Stage digest pair, allow refetch | Replay pending |
| Retained result | Archive replacement | Replacement committed | Insert unique session and archive observation | Immature |
| Immature or mature | Expand CLI returns | Matching observation exists | Record call, including output estimate if available | Sample includes cost |
| Immature | Evaluate | At least 300s since replacement | Consider up to newest 20 own observations | Mature |
| Mature | Judge | 20 own, or at least 3 own and 20 server observations, and each required sample loses or breaks even | Insert one tool demotion | Demoted |

## State Diagram

```mermaid
stateDiagram-v2
    [*] --> Unseen
    Unseen --> Seen: "commit first digest"
    Seen --> Live: "different digest for same arguments"
    Live --> [*]: "learning ends with sticky tool marker"
```

```mermaid
stateDiagram-v2
    [*] --> Immature: "archive replacement recorded"
    Immature --> Mature: "300s window elapsed"
    Mature --> Demoted: "sample rules met and net is nonpositive"
    Mature --> [*]: "observation falls outside the selected recent sample"
    Demoted --> [*]: "no automatic promotion"
```

## Invariants

- Fingerprint cache hits preserve analysis results. `tests/test_mcp_cache_stability.py::test_per_user_analyzer_states_cache_parity_and_fail_closed`.
- Server-set changes report additions or removals, while changing environment values does not constitute server-set churn. `tests/test_cache_instability_surfaces.py::test_mcp_server_added_fires` and `tests/test_cache_instability_surfaces.py::test_mcp_env_values_are_not_scanned`.
- Demotion is per tool, uses mature net economics, and shadow mode passes full results through the brake. `tests/test_mcp_archive_tripwire.py::test_demotes_per_tool_after_completed_window_and_shadow_is_nonblocking`.

## Crash Behavior at Each Write Step

- Both analysis files replace from unique temp files. Stability analysis syncs its file and attempts directory sync, while detector snapshots are replace-only. A crash before replacement leaves the old snapshot, and the next analysis can recompute.
- Live observation transaction commits the digest or live marker before deleting staged pairs. A crash before commit leaves staged work for replay. A crash after commit before cleanup can replay the same digest without double counting. A failed staging write leaves the current call allowed, with no durable replay for that digest.
- Archive observation insertion deduplicates using the session/archive primary key. Expansion cost and demotion are separate SQLite commits. A crash before cost commit leaves that call absent from the expansion table. A crash before demotion commit allows a future evaluation to rejudge.

## Concurrency Behavior

The live database uses `BEGIN IMMEDIATE` and zero busy timeout. A contender can stage a digest without waiting. Each observation replays up to eight pending entries and treats remaining backlog as uncertainty. Archive inserts deduplicate observations and demotions by key. Expansion calls count separately, including repeated expansions. A contended read or uncertain accounting can suppress active archive replacement. The two analysis files publish whole snapshots, so overlapping writers can drop a cache entry or detector baseline from another writer's snapshot.

## Lifecycle Events

- `/clear` and SessionEnd change which transcript and session records future work sees. Tool-wide live and demotion markers survive those boundaries.
- Compaction can change transcript fingerprints and cause analysis to reparse the file. It does not reset the live or demotion rows.
- Uninstall and plugin update have no per-row transitions in these owners. Legacy expansion tables acquire `output_tokens` on the next recorded expand, and the judge can read old rows.

## Recovery

Missing or malformed analysis files rebuild from available transcript or config data. A malformed server list reseeds that working directory without raising or reporting churn. A missing live database has no learned tools. Busy or unreadable DB state allows refetch until reads recover. Archive shadow mode provides a nonblocking path while preserving demotions. There is no automatic expiry for a persisted live marker or demotion, and the sample limit does not itself prune archive accounting rows.

## Defects & Verification

`tests/test_state_machine_mcp_brakes.py::test_malformed_server_baseline_reseeds_on_measure` exercises a corrupt server list through measurement and checks the repaired baseline.
