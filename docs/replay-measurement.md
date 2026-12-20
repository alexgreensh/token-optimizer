# Measure tool results offline

Compare two trusted Token Optimizer checkouts against the same exported Claude Code
or Codex transcripts. Use a separate directory of JSONL copies. Replay never needs
a model, an API key or a running agent.

```sh
python3.14 scripts/bench_replay.py ./exports --old ../before --new . > report.json
```

Use a private working directory. The table goes to stderr and the JSON to stdout.
Exit **1** means a restore failed or a denial was unsafe. Inspect those counts
before trusting any gain. Exit **2** means invalid input, no paired calls or a
hook error. A clean comparison exits **0**, even when savings are negative.

## Read the result

* `total.net_gain` is new minus old signed savings. Each tree's `net_saved`
  is raw tokens minus model tokens minus the recovery allowance. Token counts
  use the same offline `token_estimate.py` for both trees. They include denial
  reasons, additional context and literal pointers, so checkout path lengths matter.
  Each replacement or denial reserves 192 tokens for another turn plus the larger
  of 96 tokens or the printed command estimate plus 16. Silent backups cost zero.
* `changed_outputs` counts calls with different delivered text. `checked` counts
  archive and pointer checks, including silent native copies. Full `measure.py expand`
  runs **after** replay so its accounting cannot affect later calls. Any byte
  difference, including redaction, fails. `failure_calls` and `other_denial_calls`
  list one-based [run, call] pairs. Call 0 means an unattributable archive.
* A safe repeat needs the same tool and arguments and a byte-identical result
  with the same error status as the last completed match. A first Read served
  from a new archive is a replacement. A denied call gets no post hook.
* Latency is wall time by event in milliseconds, including Python startup.
  Cold is the first invocation of each entry point and event in a run. Warm
  reuses that run's state in fresh processes. Null means no samples. Totals
  pool individual timings. No OS caches are flushed.

## Replay boundaries

Each nonempty session file is a run, in sorted relative path order. Supply
complete Claude message blocks or Codex `response_item` call/output pairs,
with original results before optimization. Already shortened logs can only
measure further changes. Empty files are counted separately.

The harness runs the checkout's Read and MCP pre-hooks and consolidated
post-hook with a private temporary home under the working directory. It maps
Codex shell calls to Bash and disables native Codex output rewrites. It assumes
the host accepts MCP replacements. Read files are reconstructed from recorded
text. Partial reads, media, live contention and host-side truncation can differ.
It never executes recorded commands. Hook subprocesses cannot spawn commands
or use Python sockets. Only use trusted checkouts.

Run `python3.14 -m pytest tests/test_bench_replay.py -q -p no:cacheprovider`
for synthetic coverage, including a same-length one-byte corruption control.
