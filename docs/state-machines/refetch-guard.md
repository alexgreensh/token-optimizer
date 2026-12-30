# MCP Re-Fetch Guard & Repeat Pointer (`refetch-guard`)

## Overview & Storage
- **Owner modules**: `skills/token-optimizer/scripts/refetch_guard.py` (`refetch_guard`, `repeat_pointer`, `repeat_or`, `_lookup_archived`, `_within_window`), `skills/token-optimizer/scripts/refetch_fingerprint.py`, `skills/token-optimizer/scripts/_measure/mcp_archive_tripwire.py`.
- **File path patterns** (read-only consumer of state owned by `tool-archive`, `context-reset`, and `trends-cursors`):
  - `<SNAPSHOT_DIR>/tool-archive/<sid>/manifest.jsonl` (tailed up to 1 MiB / newest 5,000 lines).
  - `<SNAPSHOT_DIR>/tool-archive/<sid>/<tool_use_id>.json` (read capped at 8 MiB).
  - `<SNAPSHOT_DIR>/tool-archive/.context-reset-<sid>` (+ `.pending/*.reset`).
  - `<SNAPSHOT_DIR>/trends.db` (`mcp_archive_tripwire` demotion table and learned live-state tools).
- **Writers**: `archive_result` (writes manifest & entries), `context_reset_marker` (writes reset boundary), `mcp_archive_tripwire` (demotes volatile tools).
- **Readers**: `refetch_guard.repeat_pointer`, `repeat_or`, `_lookup_archived`, `refetch_guard`.
- **Hooks touching it**: `PreToolUse:mcp__.*` (`refetch_guard.py --quiet`, always neutral allow), `PostToolUse:mcp__.*` (`archive_result` -> `refetch_guard.repeat_or`), Hermes adapter (`_lookup_archived`).

## States
### PreToolUse Decision (`refetch_guard()`)
- `NEUTRAL_ALLOW`: PreToolUse drains stdin (1 MiB cap) and always emits `{"hookSpecificOutput": {"hookEventName": "PreToolUse"}}` (never denies pre-call because a pre-call hook cannot know whether live data changed).

### PostToolUse Repeat Decision (`repeat_pointer`)
1. `UNGUARDED_BYPASS`: Tool is exempt, live-state, demoted in `trends.db`, no fingerprint, or archive/manifest missing or symlinked -> returns `None` (normal preview stands).
2. `NO_PRIOR_MATCH`: No earlier manifest entry matches `(tool_name, args_hash)` -> returns `None`.
3. `OUTSIDE_WINDOW_OR_PRE_RESET`: Newest matching entry has `timestamp <= context_reset_at` or `now - ts > window` (default `REFETCH_GUARD_WINDOW_SECONDS`) -> stops scan and returns `None`. The same goes for a call that `/rewind` took out of the conversation (`read_evidence.rewound` on the payload's `transcript_path`; Claude Code's main conversation only).
4. `CONTENT_CHANGED_OR_UNVERIFIED`: Prior entry's response differs byte-for-byte from fresh `response`, or entry fails `matches_archive`/`unique_location`/corruption check, or duplicate `tool_use_id` ambiguity -> returns `None`.
5. `REPEAT_POINTER_DELIVERED`: Fresh `response` is byte-identical to the newest prior archive inside the window; returns short repeat pointer referencing `current` (the freshly archived, verified key) and credits the extra preview-minus-pointer saving.

### Hermes Two-Archive Lookup (`_lookup_archived`)
- Requires TWO distinct, verified, byte-identical archives inside the window (`newest` and an older matching entry) for an immutable tool before redirecting.

## Transitions

| From | Event / Trigger | Guard | Action | To |
|---|---|---|---|---|
| Any | `PreToolUse:mcp__.*` | Always | Drain stdin, print `_NEUTRAL` | `NEUTRAL_ALLOW` |
| `NO_PRIOR_MATCH` | `PostToolUse:mcp__.*` (`repeat_pointer`) | Matching `(tool, fingerprint)` inside window, `ts > reset_at`, byte-identical response, `unique_location` | Emit compact repeat pointer pointing at `current` | `REPEAT_POINTER_DELIVERED` |
| `REPEAT_POINTER_DELIVERED` | `/clear` or compaction (`publish(.context-reset-<sid>)`) | `entry.ts <= reset_at` | Next identical call sees `_within_window == False` | `OUTSIDE_WINDOW_OR_PRE_RESET` |
| `REPEAT_POINTER_DELIVERED` | `/rewind` to before the earlier call | A later prompt in the transcript hangs off a row older than that call's result | Normal preview delivered | `OUTSIDE_WINDOW_OR_PRE_RESET` |
| `REPEAT_POINTER_DELIVERED` | Underlying MCP data changes | `prior_response != response` | Normal preview delivered | `CONTENT_CHANGED_OR_UNVERIFIED` |
| `REPEAT_POINTER_DELIVERED` | `mcp_archive_tripwire` demotes tool | `demoted(trends.db, tool_name) == True` | Guard skips tool | `UNGUARDED_BYPASS` |

## State Diagram

```mermaid
stateDiagram-v2
    [*] --> NO_PRIOR_MATCH
    NO_PRIOR_MATCH --> REPEAT_POINTER_DELIVERED: "PostToolUse match [in window, ts > reset_at, byte-identical]"
    NO_PRIOR_MATCH --> UNGUARDED_BYPASS: "exempt / live-state / demoted / symlink"
    REPEAT_POINTER_DELIVERED --> OUTSIDE_WINDOW_OR_PRE_RESET: "/clear, compaction, /rewind, or window expiry"
    REPEAT_POINTER_DELIVERED --> CONTENT_CHANGED_OR_UNVERIFIED: "response bytes differ or archive corrupt"
    REPEAT_POINTER_DELIVERED --> UNGUARDED_BYPASS: "tripwire demotes tool"
    CONTENT_CHANGED_OR_UNVERIFIED --> [*]: "repeat_pointer returns None and caller keeps normal preview"
    UNGUARDED_BYPASS --> [*]: "repeat guard returns without replacing preview"
    OUTSIDE_WINDOW_OR_PRE_RESET --> REPEAT_POINTER_DELIVERED: "new archive + second identical call"
```

## Invariants
- **I-RG1 (PreToolUse never blocks)**: `refetch_guard()` never emits a deny decision on PreToolUse.
- **I-RG2 (Pointer always resolves to current archive)**: `repeat_pointer` formats the `expand` command using `current` (just written and verified by `archive_result`), never a stale older key that might be pruned sooner.
- **I-RG3 (Proof-only compression)**: Any malformed manifest row, duplicate `tool_use_id` collision, unparseable timestamp, symlink, or mismatched metadata (`tool_name`, `args_hash`, `runtime`, `chars`, `truncated`) returns `None` (fail-open to normal preview).
- **I-RG4 (Post-reset boundary honored)**: Entries archived at or before `context_reset_at(session_id)` are always outside the window (`ts <= reset_at -> False`). A call dropped by `/rewind` earns no pointer either: the model no longer holds what the pointer refers to.
- **I-RG5 (Byte-exact equivalence)**: Repeat pointer fires ONLY when `prior_response == response` byte-for-byte.
- **I-RG6 (Bounded memory/latency)**: Manifest tail read is capped at 1 MiB / 5,000 lines; entry read is capped at 8 MiB.

## When a tool is demoted (`mcp_archive_tripwire.decide`)
- Judged on the newest 20 archived results that are older than 5 minutes. A tool stops when what came back costs at least what was saved. The stop is permanent.
- Saved and fetched text both count their first write and every later re-read. Each extra request a fetch caused counts with its real context, once the report has settled it.
- Re-reads must be known for at least half of the sample. Otherwise neither re-reads nor extra requests count, because the requests alone would stop tools that pay.
- A tool with 3 to 19 results stops only if the newest 20 results of its whole server lose and its own results lose too.
- Judging reads the store without writing. Reading the ledger is limited to 8 ms; if that is not enough, this one result is passed through in full and nothing is decided.

## Crash Behavior at Each Write Step
`refetch_guard.py` performs NO disk writes of its own. If a prior `archive_result` crashed leaving a truncated final line in `manifest.jsonl`, `_read_manifest_tail` raises `JSONDecodeError` on the malformed newest row, which `repeat_pointer` catches and fails open (`return None`), never trusting a broken chain of evidence.

## Concurrency Behavior
- **Two sessions**: Isolated by per-session `tool-archive/<sid>/` and `.context-reset-<sid>`.
- **Concurrent MCP PostToolUse in one session**: `archive_result` serializes manifest writes under `.{sid}.lease`. If a concurrent writer adds an entry while `repeat_pointer` reads the manifest tail, `repeat_pointer` ignores `tool_use_id == current` and verifies the target `<id>.json` before emitting a pointer.

## Lifecycle Events
- **`/clear` & compaction**: `.context-reset-<sid>` advances past prior archives; `_within_window` immediately rejects pre-reset entries.
- **`/rewind`**: leaves no marker; the transcript is read when a pointer is about to be given.
- **`SessionEnd`**: No state of its own; archive retention cleans `tool-archive/<sid>/` on expiry.
- **`uninstall`**: Preserved with `tool-archive/`; purged on full wipe.

## Recovery
Stateless reader: fixing or removing a corrupt `manifest.jsonl` or `tool-archive/<sid>/` restores normal operation immediately.

## Defects & Verification
- Verified by [test_state_machine_refetch_guard.py](../../tests/test_state_machine_refetch_guard.py).
- Demotion rule verified by [test_fetch_brake.py](../../tests/test_fetch_brake.py) and [test_mcp_archive_tripwire.py](../../tests/test_mcp_archive_tripwire.py).
