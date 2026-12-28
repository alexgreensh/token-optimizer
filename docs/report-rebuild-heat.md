# 30-day savings rebuild

The steady repeat used 40.3% less CPU and opened zero transcripts. A cold rebuild
used 3.8% less CPU and peaked 1.72 MiB higher. The main protection during a
cold scan is one worker with cooling pauses. Wall time can increase.

## What ran

Each row shows CPU seconds and peak resident memory in MiB for one fresh Python
process. These are single observations on synthetic files, in execution order.
The two opens include collection, counted backfill and forced rendering, so the
dashboard's 60-second throttle cannot hide work. Rows overlap and do not add up.

| Operation | Original CPU | New CPU | Original MiB | New MiB |
| --- | ---: | ---: | ---: | ---: |
| Cold rebuild, counted ledger and dashboard | 1.35667 | 1.30534 | 79.64 | 81.36 |
| First open after rebuild | 0.78492 | 0.44074 | 80.81 | 81.22 |
| Steady repeat open | 0.68516 | 0.40873 | 79.09 | 76.23 |
| Forced dashboard alone | 0.63268 | 0.42691 | 79.25 | 80.39 |
| Report command | 0.00993 | 0.01018 | 70.12 | 68.44 |
| Savings JSON | 0.20066 | 0.14590 | 72.89 | 76.89 |
| Live savings API | 0.53745 | 0.34234 | 75.62 | 72.45 |
| Daily usage with daily values cleared | 0.13389 | 0.01253 | 69.12 | 70.30 |
| Session metrics with scan flags cleared | 0.13481 | 0.01313 | 67.86 | 70.52 |
| Counted backfill, current ledger | 0.01278 | 0.01360 | 68.00 | 69.03 |
| Keep-warm backfill | 0.04794 | 0.00711 | 67.95 | 70.78 |
| Forced quality alone | 0.02808 | 0.02772 | 67.81 | 70.67 |
| Stop dispatch, worker launch stubbed | 0.00003 | 0.00003 | 68.95 | 70.06 |
| Upgrade drain including first verbosity study | 0.09972 | 0.09623 | 73.94 | 71.73 |
| Ordinary Claude collection | 0.04512 | 0.04075 | 71.02 | 72.47 |
| Explicit rebuild with indexed inputs and dashboard | 0.98045 | 0.42317 | 79.25 | 77.66 |
| SessionStart forced quality handler | 0.03440 | 0.03368 | 68.66 | 69.84 |
| Stop missing-cache handler | 0.03351 | 0.03382 | 70.69 | 72.48 |
| Detached Stop or SessionEnd worker, warm history | 0.77080 | 0.47657 | 80.72 | 80.78 |

The old repeat walked files again for counted turns, first calls, skill listings,
cache usage and coaching. Explicit rebuilds preserve the separate hook ledger.
Its first ordinary open still scans 13 files once for missing events. The first
upgrade study reads 12 Claude files for its own index. The report command samples
recent first usages, including five beyond the dashboard sample. Forced quality
reads the active session and its telemetry. Stop and SessionEnd delegate history
to a detached process. The dispatch measurement excludes child work. The worker
ran separately with checkpoint capture, external extensions and plugin cleanup
stubbed. The SessionStart handler skipped daemon and settings updates.

## Evidence and scale

Use [the isolated fixture helpers](../tests/test_report_rebuild_heat.py) with
`make_history(count=12, padding=270000)` in a fresh synthetic home. Copy the
input trees preserving timestamps into a second empty home. Run the stages above
with `run_reader` on the original revision `f16f7efa` and the candidate.
The fixture spans 30 days, with 12 Claude sessions of 12 calls each
(38,945,616 bytes total) and one Codex session. CPU uses `process_time` after
imports and setup. Peak RSS uses `getrusage` for the whole interpreter.
Background launches are disabled. File opens are counted with a Python audit hook.

With a common cutoff, the old and new sorted savings JSON matched byte for byte
(21,435 bytes). Both counted 12 removals, 12,000 removed tokens and 132,000
reread tokens. The tests also compare the complete incremental report after a
same-mtime append with a fresh rebuild, then separately exercise subagent growth,
interruption, hook deferral, lock contention, pacing and retention.

Scaling by session count alone, (2,705 + 240) / 13, gives **307.3 to 295.7 CPU
seconds cold** and **155.2 to 92.6 on repeat**. This arithmetic multiplies fixed
rendering work too. It cannot predict actual time or temperature on 8.8 GB of
varied transcripts. The old parallel path starts at 256 files, above this fixture.
Peak memory does not scale linearly. No private history was used.

## Operating limits

One nonblocking lock covers historical readers sharing a snapshot directory.
The worker requests low priority and yields for 0.6 seconds after 0.4 CPU seconds
at cooperative checkpoints. A long record, query or render can exceed the slice.
The worker resumes in place. After interruption, completed file parses survive
independently of the atomic session rebuild. Large files retain byte offsets.

`report-inputs.db` is local and created with mode 0600. It contains derived
metrics and dashboard material including topics and short prompt excerpts.
Size, nanosecond mtime and inode identify changes. A same-size rewrite preserving
all three can evade detection. Changes to extraction rules require incrementing
`INPUT_VERSION`. Old per-session marker files expire after the configured
quality-cache retention window (default seven days, zero disables cleanup).
Links, protected directories and unrelated state are left alone.
