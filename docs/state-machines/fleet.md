# Fleet auditor scans, rollups, findings and prices

## Overview & Storage

`skills/fleet-auditor/scripts/fleet.py` manages `fleet.db` under `<runtime-home>/_backups/token-optimizer/`, using `shared.py` to open and initialize it. The auditor runs through CLI commands, outside host hooks.

| Store | Writer | Reader |
|---|---|---|
| `fleet_meta` | Database initialization seeds schema version `1` | Initialization reads the version row and separately inspects the run schema |
| `fleet_runs` | `scan` stores adapter observations and source identity | Adapter deduplication, audit, reports and dashboard |
| `fleet_daily` | `scan` rebuilds date/system totals | Dashboard |
| `fleet_waste` | `audit` replaces findings for the selected host or all hosts | Report and dashboard |
| `pricing.json` | User edits the file alongside the database | `_load_pricing` merges normalized override keys over defaults and bundled prices, then caches the result in-process |

## States

The database starts absent, then initialized, then populated as adapters commit. Daily totals may lag those commits until the final scan rebuild. Findings start empty and describe the most recent audit for each scope. Prices are defaults plus bundled data when an override is absent or unreadable, and merged when usable override entries exist.

## Transitions

| From | Event | Guard | Action | To |
|---|---|---|---|---|
| Absent or legacy | Open | Directory writable | Create tables, seed version and add missing `token_source` column | Ready |
| Ready or rolled up | Scan adapter | Selected, detected and confidence at least 0.3 | Insert unseen runs and commit per adapter | Runs committed |
| Runs committed or ready | End scan | SQL succeeds | Replace date/system aggregates from all runs in one transaction | Rolled up |
| Empty or published findings | Audit | Database exists | Read selected runs and replace findings in scope with those at confidence at least 0.4 | Published findings |
| Prices unloaded | First pricing lookup | Always | Read bundled and optional override prices | Cached prices |

## State Diagram

```mermaid
stateDiagram-v2
    [*] --> Absent
    Absent --> Ready: "initialize database"
    Ready --> RunsCommitted: "commit detected adapter"
    Ready --> RolledUp: "finish scan without adapter inserts"
    RunsCommitted --> RunsCommitted: "commit next adapter"
    RunsCommitted --> RolledUp: "rebuild daily aggregates"
    RolledUp --> RunsCommitted: "scan again"
```

```mermaid
stateDiagram-v2
    [*] --> EmptyFindings
    EmptyFindings --> PublishedFindings: "commit one or more findings"
    PublishedFindings --> PublishedFindings: "replace findings within audit scope"
    PublishedFindings --> EmptyFindings: "audit removes all remaining findings and detects none"
```

```mermaid
stateDiagram-v2
    [*] --> PricesUnloaded
    PricesUnloaded --> CachedPrices: "load prices and optional override"
    CachedPrices --> [*]: "process exits"
```

## Invariants

- A targeted audit preserves findings for every other host. See `tests/test_state_machine_fleet.py::test_scoped_audit_preserves_other_hosts_findings`.
- A repeated Cursor scan skips a collected identity. See `tests/test_fleet_cursor.py::test_scan_dedup_skips_already_collected`.
- Initialization can open a legacy run schema and add provenance. See `tests/test_fleet_cursor.py::test_fleet_db_migration_adds_token_source`.
- User rates take precedence over bundled long-prompt rates where configured. See `tests/test_fleet_pricing_and_serve.py::test_fleet_user_price_override_beats_long_prompt_tier`.

## Crash Behavior at Each Write Step

Schema creation, version seed and additive migration have separate write boundaries. A later initialization checks for missing schema and columns again. A scan can lose the active adapter's uncommitted rows, while earlier adapter commits survive. Daily rebuild and audit replacement each roll back delete plus inserts together if interrupted before commit. A scan interrupted after an adapter commit can leave daily totals stale until the next completed scan. The pricing loader only reads the override file.

## Concurrency Behavior

The database uses WAL and a 5,000 ms busy timeout. The `fleet_runs` unique key is system, source path and session ID. The preliminary lookup and insertion are separate, so the unique key decides between concurrent scans, and only the one that inserted the run reports it as new. SQLite permits multiple NULL session IDs under this key. Simultaneous initializers may both write; the second keeps the first one's version row and column. Audits read source rows before acquiring the replacement transaction's write lock.

## Lifecycle Events

Scan and audit default to a 30-day lookback. Run rows persist beyond that window. The fleet CLI has no hook for `/clear`, compaction or SessionEnd, and no uninstall cleanup for these stores. Opening an older database after a plugin update applies the additive migration when needed.

## Recovery

Run scan again to complete a partial collection and regenerate daily totals. Run audit again for the scope whose findings need regeneration. A new CLI process reloads pricing after an override edit. Existing run rows retain the costs persisted at collection.

## Defects & Verification

A scoped audit used to delete other hosts' findings. The regression drove the real `cmd_audit` entry point and failed with `assert [] == [('openclaw',)]` before the fix. It passed after scoping the deletion. Two commands started together used to crash in setup or count a run twice as new. See `tests/test_state_machine_fleet.py::test_two_fleet_commands_can_set_up_and_scan_at_once`.
