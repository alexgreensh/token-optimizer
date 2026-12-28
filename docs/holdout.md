# Compare real tasks with and without Token Optimizer

Experiments are off by default. Use paired trials to check whether a feature helps on your own recurring Claude Code tasks. The control skips Token Optimizer hooks. Your normal provider charges still apply.

## Run one job at a time

From the project directory, point `MEASURE` at the installed `skills/token-optimizer/scripts/measure.py`. Leave `TOKEN_OPTIMIZER_HOLDOUT` unset. Use a new job name for each independent task.

```sh
python3 "$MEASURE" pilot-report --run sample01 --feature mcp \
  --tool mcp__lab__read --family calibration --model sonnet \
  --effort high --context clean -- claude
```

The command after `--` runs once. The labels describe the actual setup. They do not configure the host. Use the same job name and labels to resume a job or retry it before scoring. Child hooks inherit the assignment. Start each independent job in a fresh session.

After exiting the host, record the outcome. Include one `--transcript` per parent session, including retries. The reader also checks the matching `subagents/` directory.

```sh
python3 "$MEASURE" pilot-report --finish sample01 --outcome success \
  --transcript "$TRANSCRIPT" --required 1 --accepted 1 --fresh 1
python3 "$MEASURE" pilot-report --pairs
python3 "$MEASURE" pilot-report --pairs --json
```

Use `success` only for a correct, completed task. Other outcomes are `failure`, `abandoned`, `timeout`, `unknown`, `blocked` (TO prevented a required call) and `dropped` (a required result was lost). A blocked or dropped job can be scored without a transcript. Missing usage stays unknown. Optional counts include `--denied`, `--delivered`, `--expanded` and `--retried`. Hook counts alone cannot prove acceptance.

Repeat with the **next comparable task**. Never replay a live operation just to make a pair. The first assignment is random, the second gets the other arm. Pairing requires the same project directory, runtime, model, effort, family, starting context label, feature, tool and calendar week. Keep tool fixtures comparable. Use `--partial` if static setup, other plugins, external pings or missing transcripts make the comparison incomplete.

**Choose both tasks before running the first.** This trial is unblinded. The first job's behavior or the unmatched result in `--pairs` can reveal the next assignment. Choosing a task after seeing that result can bias the comparison.

## Interpret the result

**Net tokens = off minus on.** Negative means TO cost more. The median percentage change uses on relative to off, excluding zero denominators. Full request usage already includes injected text, previews, denials and recovery. The report counts streaming updates once per provider request. Dated API price equivalents require known rates and write durations.

The JSON includes individual pairs, unpaired attempts, counts, time, spend per successful task including failures, and 95% intervals resampling whole pairs. Each group has a fixed window of 30 pairs. A positive verdict requires complete successful jobs, prices for all 30 pairs, a positive lower bound for token savings, no cost increase, no crossover and no observed slowdown. When some pairs lack prices, the full dollar total stays unknown. An observed net loss on the priced pairs still counts as harm.

**A protective pause takes effect at scoring.** A reported block or drop on treatment pauses immediately. Other pauses require complete evidence for both jobs, including hooks for the tested feature. A lost completion against a successful control or higher total tokens or API cost on a successful pair pauses the feature. This safety rule can act on one pair. It does not establish causality.

The pause applies to future hooks for this user and runtime. `mcp` targets only the named tool. `bash` covers Bash and PowerShell events, `read` covers Read events, and `all` covers all dispatched hooks. Feature trials enable only the selected hook group on treatment. Static instructions, installed settings and independently scheduled processes are outside the switch.

The Claude Code mod (status bar, tool and skill lists, shared prefix, prompt guesses, automatic keep-warm) does not ask which group a session is in. While `TOKEN_OPTIMIZER_HOLDOUT` or a paired job is set, it changes nothing by itself in either group, so a comparison measures the hooks alone. The bar and the buttons you press keep working.

If the dispatcher cannot read the pause ledger when a pause may be active, it skips optimization for that event. The original tool call proceeds unchanged.

To re-enable a paused feature, use `python3 "$MEASURE" pilot-report --restore TRIAL_ID` with the 12-character ID from `--pairs`. This keeps the trial evidence.

Trial state lives in `~/.token-optimizer/holdout.sqlite3` or the configured `TOKEN_OPTIMIZER_SNAPSHOT_DIR`. It contains opaque identifiers, assignments, outcomes and measurements. It stores no command lines, transcript paths, prompts or tool payloads.

## Sample sessions without pairing

Set `TOKEN_OPTIMIZER_HOLDOUT=0.1` in the hook environment for about 10% control sessions, or `1` for 100% control on **new** sessions. Existing assignments stay fixed while sampling is enabled. The Claude Code and Codex plugin dispatcher skips every intervention in control. Hosts with independent native adapters are outside this dispatcher. The legacy dashboard's unpaired per-call comparison is observational.
