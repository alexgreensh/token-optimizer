# Token Optimizer: how every savings number is measured

This is the single source of truth for every dollar and token figure Token Optimizer
shows: the CLI report, the dashboard, the status bar, the README snapshot and the
benchmark pages. If code and this document disagree, one of them is a bug. Change both
in the same commit.

Function names point to `skills/token-optimizer/scripts/measure.py`. The rules in
section 1 are enforced by tests; a rule without a test is a wish.

---

## 1. The rules (each one has a test)

| # | Rule | Enforced by |
|---|---|---|
| R1 | **One action headline.** The monthly total is logged actions, write-class premium, repeat reads and eligible estimates. Routing is separate. | `test_action_savings_components.py` |
| R2 | **Parts add up to the total, to the cent.** Round once (largest remainder), never each part on its own. The dashboard's 30-day hover card (whole dollars) and both folds (cents) do the same. | `test_savings_display_cents.py`, `test_savings_tab_small_bugs.py` |
| R3 | **What-ifs stay outside.** "Could save" items, cache drops and the routing what-if are never in the headline. | `test_action_savings_components.py`, `test_opportunity_routing_split.py` |
| R4 | **Since install separates evidence.** Show measured and estimated action savings separately, with stated-baseline routing in its own estimated band. | `test_since_install_all_in.py` |
| R5 | **Longer never means smaller.** For non-negative parts, a longer window is at least the shorter one, and since install is at least the last 30 days. | `test_savings_invariants.py` |
| R6 | **Every request counted once.** Streamed and replayed requests fold to one by request id, across sessions. | `test_usage_counted_once.py` |
| R7 | **Only real work counts.** Synthetic fixtures, screenshots priced as text, and twin rows are excluded. Benchmark sessions with transcript-proven API usage count. A session that lies on disk more than once counts once: of the bookings rebuilt for one tool call, only the copy with the most requests counts. What a shorter copy did alone afterwards is not counted. | `test_counted_views.py`, `test_transcript_backfill.py`, `test_copied_sessions.py`, `test_copied_sessions_closes.py`, `test_unproven_marker_closes.py` |
| R8 | **A debit mirrors its credit.** If a credit is left out (screenshot archive), its reversal (re-expanding that screenshot) is left out too. | `test_counted_views.py` |
| R9 | **Price by token class and exact model.** Fresh input, cache read, 5-minute cache write, 1-hour cache write and output each have their own rate, for the model generation that ran. | `test_counted_pricing_integrity.py` |
| R10 | **Unknown is $0 and said out loud.** A model or class with no known price is never given a guessed price. Its tokens are listed as unpriced and still count, once, in the tokens kept out of context. | `test_counted_pricing_integrity.py` |
| R11 | **Estimates follow the window's model mix.** Estimated parts are priced at the usage-weighted input rate of the window, not the model of the latest session. | `test_since_install_all_in.py` |
| R12 | **A vendor price cut is not routing.** Routing compares on one reference card per model family; the generation price gap is shown separately. | `test_routing_class_pricing.py`, `test_opportunity_routing_split.py` |
| R13 | **Upgrades re-measure all history once, then say so.** Until it finishes, affected figures carry "so far" and a sessions-left count. | `test_upgrade_drain_and_remeasure.py` |
| R14 | **History is never deleted.** Ledger rows stay; views decide what counts. `collect --rebuild` re-derives sessions, keeps recorded savings, and for transcript runtimes does nothing when no transcript is found. | `test_counted_pricing_integrity.py`, `test_counted_cumulative.py`, `test_rebuild_keeps_savings.py` |
| R15 | **This document lists every part.** Every headline part and estimate key in the code is named below. | `test_savings_invariants.py` |
| R16 | **The counted total never falls without a named correction.** | `test_counted_closes.py` |
| R18 | **Too low is as wrong as too high.** A charge against a saving comes from a measurement, never a worst case, and a scaled, borrowed or assumed value is named as one, and both sides of a comparison are charged alike. Savings compound: what was left out counts on every later request, and an earlier compaction adds to the next. | `test_savings_both_ways.py` |
| R17 | **A saving is never shown below zero.** Gains and costs are added up first, and only the shown amount stops at 0. The stored amounts keep their sign. So 0 can also mean that a feature cost more than it saved. Three features switch themselves off then: the fetch brake, keep-warm, and the 1-hour subagent cache if Token Optimizer set it. | `test_never_below_zero.py` |

---

## 2. Pricing

- **Rates.** Published API rates per model and token class (section 1, R9). On a flat
  plan, dollars mean capacity freed inside your limits, not cash refunded.
- **Exact model first.** A row is priced at the model it ran on, matched by exact id or
  dated snapshot (`_match_price_alias`). Route prefixes such as Bedrock, Vertex,
  OpenRouter or Copilot are stripped first.
- **Session mix when the row has no model.** Older rows without a model use the model
  mix that session recorded.
- **Unknown stays unknown (R10).** No family or "default" fallback price.
- **One-shot removals** (a tool result archived, a command output compressed) are priced
  at the billed class the next call shows. When no billed class is on record, they use
  the input rate as a stated minimum.
- **Dated price steps.** When a provider lists a new price from a date, past usage and
  past savings are read at the card of the day they happened, so a later price change
  never moves them. With no usable day the cheaper card applies and the price basis says
  so. "Cheaper" is judged on the request's own token mix: the card on which that
  request's input, output and cache tokens cost least, not the card with the lower input
  rate. Where only a card is returned and no mix is known, every rate on it, and every gap
  between two prompt-token rates (fresh input over cache read, say), is at most what it is
  on each of the model's cards, so no saving priced on it can come out larger than under
  any of them. A stamp's day is read by one grammar in Python (3.9 onward) and in
  TypeScript: `YYYY-MM-DD`, then optionally a `T`, `t` or space time `HH[:MM[:SS[.fraction]]]`
  with an offset `Z`, `z`, `+HH:MM` or `+HHMM`; a stamp with no offset is UTC, and an
  impossible date or time (`2026-02-30`, `24:00`) names no day. Days are not one clock: Python savings read the local day of the stored
  time, per-request spend the UTC day, OpenClaw, OpenCode and the price step read UTC, so an event
  near midnight can land on either side of a step. A session known only by its first and
  last time (Antigravity, a Hermes total without its own cost) takes its card when both
  fall on one, else the cheaper card with the range stated. A missing or impossible first or last
  time stays unknown: the span then reaches back past every step, or forward to today, and takes
  one card only when all of it falls on one. A refresh that would change a
  current card without keeping the old one as a dated step goes to human review. So does
  any other new dated step: one dated today (UTC) or earlier, one before a shipped step,
  or one added while the current card stays as it was. Each could move recorded usage to
  another card. Forward-looking figures use the
  current card. Window comparisons price both sides on one card. Keep-warm does not use
  the day it happened: an estimated ping cost and a warm return's value are read at the card in
  force when the row is written, and the stored figure is kept. A ping's reported cost is used when
  there is one. A ping row without a cost is priced at the card in force when it is read.

---

## 3. The monthly headline (all-in)

Built by `_action_savings_components` for a window of N days (30 by default). Shown in
the CLI and dashboard under `Last 30 days` for the default window. The dashboard
shows its period routing estimate in the fold and includes it in the displayed
period amount. The legacy 30-day status headline is the action total plus realized
routing, when routing is positive.

### 3.1 Logged actions (measured)

Token changes Token Optimizer metered itself: compressed command output
(`bash_compress_*`, `bash_search_noise_fold`, `build_output_compress`, safe
read-only pipelines via `pipe_compress`, proven unchanged Bash file re-reads via
`bash_reread_unchanged`, and opt-in large Bash output compression via
`large_output_policy` (`TOKEN_OPTIMIZER_LARGE_OUTPUT=1`, default off)), archived tool results that stayed collapsed (`tool_archive`), lossless built-in tool compression (`builtin_grep`, `builtin_glob`),
structure maps, big non-code read previews (`big_read_preview`), quality nudges,
cross-turn dedup (`crossturn_dedup`, removed in November 2026: past
rows still count, no new ones are written).
Dedicated measured command-output features in `compression_events` include
`cmd_git_diff_stat`, `cmd_git_ls`, `cmd_gh_log`, `cmd_gh_list`, `cmd_terraform`,
`cmd_kubectl_describe`, `cmd_pkg_install`, and `cmd_mypy`.
Verbosity nudges are not here: their before/after has no control, so they sit in
the estimated tier (section 3.4) at their net-of-control size.

"Measured" means observed token changes and observed actions only. A mechanism whose
trigger was seen but whose token value is inferred — the working set a checkpoint
restore would have re-read, the continuation a loop warning would have prevented, the
search a followed hint would have replaced, the context a fresh session would have
carried — is an estimate, and lives in section 3.4, never here.

- Source: `savings_events` and `compression_events`, read through the counted views
  (`counted_savings_events`, `counted_compression_events`).
- **Left out by the views (R7):**
  - sessions written by test suites and benchmarks (`_FIXTURE_SESSION_GLOBS`)
  - image tool results (`_MEDIA_TOOL_GLOBS`): images bill by pixels, not base64 length
  - twin rows: the same row twice within 3 seconds (`_COUNTED_TWIN_WINDOW_SECONDS`)
  - re-expansions of media archives (R8), matched by tool name or, for older rows, by
    session, time and size (`_media_reexpand_pair_sql`)
- **Host-billed media sizing:** every live savings event and offline oracle meter sizes
  images by pixel formula (bounded `[85, 1600]`, fallback `1600`), PDFs by page (`1500/page`),
  and strips embedded base64 data URIs or JSON media payloads before text estimation via
  `token_estimate.size_content`. Base64 image text is never credited as saved tokens.
- **After a compaction Claude Code gets only what its own summary left out.** Checked on
  1,313 real compactions of one person: the recovery note averaged 1,263 tokens, and most
  of its sections were hardly used afterwards when the summary did not have them. Now only
  rules the person stated, open requirements, a tracked next step, an unconfirmed fix and
  the commands that ran can go out, each line only when neither the summary nor a message
  Claude Code kept word for word says it: 474 tokens on average, no note in 5%. The commands
  stay because Opus 5.6 went back to them more often than chance explains.
  A line counts as said when it is quoted, or when 80% of its words, all its numbers and
  its "never" stand in one passage. The full text stays in the checkpoint file. What is no
  longer sent was our own cost, so it is not booked as a saving. Not measured: other hosts,
  which keep the longer note, and a rule Claude would have broken without it.
- **Post-compact re-read guide defaults:** restore-time working-file range hints
  (`TOKEN_OPTIMIZER_POSTCOMPACT_REREAD_GUIDE`, default on) cost zero extra turns.
  In Claude Code they come only with the steer below switched on.
  The PreToolUse Read steer (`TOKEN_OPTIMIZER_POSTCOMPACT_REREAD_STEER` /
  `config.json` `postcompact_reread_steer_mode`) defaults to **off** (opt-in) because
  the corrected best-case ceiling is 0.05-0.08% of bill and a PreToolUse steer can
  cost an extra turn.
- Re-expanding an archived result reverses its credit (`tool_archive_reexpand`).
  Coverage is a growing union per archived item: a bounded `expand` window debits
  only characters no earlier re-expansion of that item already covered (the detail
  records the debited char ranges); a full expand debits whatever is still
  uncovered, or the whole stored response when nothing was returned before.
- **Expand round-trip debit (`expand_round_trip`, measured bookkeeping):** when
  `tool_archive_reexpand` is logged, the next transcript request's cache-read tokens
  for context that existed before the expand call are debited at that request's
  exact model cache-read rate under `expand_round_trip`. It is never shown as its
  own saving line; it is subtracted inside the owning feature's net
  (`net = first write + repeat reads - re-expand - round trip`, signed, with no
  floor at zero). If the next request is not on record, nothing is debited and
  `round_trip_unknown` is incremented. When the request that fetched also made
  another tool call, the next request was coming anyway, so nothing is debited and
  the row says `no extra request`.
- **An archived result counts once its transcript shows the short version.** The host
  can ignore a replacement, so a credit waits until the short text is found in the
  session's own transcript or in one of its subagents' files. A result younger than a
  day is looked for at the end of the transcript; an older one is searched for in all
  of the session's files, line by line, at most once an hour (every ten minutes while
  something is left) and a limited amount each time. Until a session was really searched its rows stay open, and the total says it is
  still being checked. A file that cannot be read on three different days ends that.
  Rows from before this record existed go through the same search. A result that
  arrived in full, one the files do not show, and one whose transcript is gone are not
  counted.
- **Our own notes are charged, their benefit is not credited.** Every note Token
  Optimizer adds, including the recovery note after a compaction, is subtracted for its
  first read and every later one. What the recovery note saves is in no total. The
  charge follows the rules for removed context, request by request on that session's own
  model: the first read at the cache-write price, a rebuilt cache at the write price
  again, any other repeat at the cache-read price. Only a request whose model has no
  price card uses the ledger's average rates. Not charged yet: the guidance given to
  Claude Code before a compaction, at most 2,500 characters each time.
- Verbosity is folded per API request, never per transcript line.

### 3.2 Model routing (estimated)

What moving work off premium models saved, compared with your own mix before install.

- **Baseline:** the frozen pre-install model mix (`pretool_baseline`).
- **Current:** your mix over the window, from usage counted once (R6).
- **Price list:** one reference card per family, the newest of each (R12). The gap
  between the cards you actually ran and that list is reported as
  `generation_price_delta_usd`, never as savings.
- **Left out:** premium models you chose (for example Fable), models with no known price,
  and usage without a token-class split.
- **Coverage:** unsplit usage is reported separately and stays outside comparison
  coverage. With no comparable workload, routing is unavailable. The plan card,
  the Savings tab, the since-install card and the CLI report disclose the excluded
  unsplit token count, including when routing is unavailable.
- **Pending:** while sessions in the window still need re-measuring, routing shows
  "pending" and is not added (R13).
- **Windows:** each window is one signed sum (starting-mix cost minus actual cost), floored
  at zero only when shown. A shorter window can show more than a longer one when the older
  days ran costlier models than the starting mix. The pilot report and the Savings fold
  then name that cost (`window_note`), or say why the two windows cannot be subtracted.
  The note changes no figure.

### 3.3 Repeat reads avoided (modeled)

Removed context that the next calls would otherwise have re-read from cache.

- Each removal is followed through the transcript from the second call after it to the
  next real compaction, with turns deduped (`_counted_cumulative_summary`).
- Each turn is priced at that turn's cache-read rate. Rows without per-turn evidence
  use the session's recorded model mix.
- Results are stored in `counted_reread` keyed by event, so they survive transcript
  rotation. A row is re-scored when the pricing version changes.
- Attribution is by removal date: a removal on day D counts in D's window even if the
  re-reads it avoided happened later.
- The first call's removal is already in logged actions and is not added again.
- The dashboard labels this row modeled, with its own subtotal beside measured logged
  actions. The full amount stays in every total.
- A blocked read (`contextignore_block`, `redundant_block`) is followed like any other removal. A full
  retry is booked as a loss of the file and the reply, from the moment of the retry.
- The counted card (`counted_cumulative`) only follows removal classes whose
  magnitude was metered (`_COUNTED_SE_EVENT_TYPES`). Counterfactual classes are
  deliberately excluded so an inferred size never compounds into repeat-read
  dollars: `resume_lean`, `checkpoint_restore`, `mcp_cap` and `hint_followed`
  (plus the output-side `verbosity_*` nudges: a shorter reply IS re-read on every
  later call until compaction, and `verbosity_output_estimated` scores that carry
  turn by turn, net of the control, in the estimated tier). Their estimated-tier values still appear in section 3.4; they just do
  not ride the counted annuity. Removing `checkpoint_restore` from the counted
  set is why `counted_cumulative` / `reread_usd` can visibly drop for installs
  that used restores — the credit moved tiers, it was not deleted.

### 3.4 Other estimates (estimated)

Each key below is one line in the report. All are priced at the window's input-rate mix
(R11) unless noted.

| Key | What it estimates |
|---|---|
| `resume_lean_estimated` | Unverified historical proxy, excluded from totals. |
| `resume_lean_verified` | Receiver-verified reload and carry estimate. The new session's first request counts as the avoided reload, each later one as a cache read, or as a cache write where that request wrote the conversation again. Capped at the old session's compaction window and the receiver's next compaction. |
| `checkpoint_restore_estimated` | Unverified restore estimate, excluded from totals. |
| `structural_estimated` | Realized setup cleanup estimated from dated archives or owner-attested trims, priced at each eligible call's cache-read rate, and at the cache-write rate it paid where the call is shown to have written that text: the first request of a session, and one that wrote it again after a pause or a compaction. For the agent list the session's own transcript decides, request by request; without the transcript the bills do, and then the least the session can have written counts. A session whose agent list holds only the agents that come with Claude Code gets no credit for a shorter list, as long as other sessions since the trim list the user's own agents. For a shorter agent list, subagent calls count too, from the point where the subagent's own transcript shows the list, never its first call, and only calls billed under the session that started it. The same holds for delegated runs, sessions that another agent started with a prompt. |
| `keepwarm_estimated` | Keep-warm, net and signed. The cache-rewrite cost avoided by verified warm resumes, minus the full cost of every warm-up ping (pings that never led to a return, and manual warm-ups booked from the Claude Code mod, included). A paused session is credited once however many warm-ups it received. Can be negative, and is then subtracted. |
| `cold_guard_estimated` | Cold-session guard. For an observed fresh start, the old context's cache-write premium less the new session's first-request cache writes, priced on each session's exact model card. Signed, with overlapping lean-resume credits excluded. |
| `autocompact_window_estimated` | Earlier auto-compact, net and signed. An estimate. Each session is walked a second time with the context it would have held under the old window. Later requests are credited with the difference at their own cache rate until the old window would have compacted too (33K below a window you set, at 367K for Claude Code's default). Charged: the compaction request, its summary, the rebuild, what is read back in and the extra requests, each at the value under Measured charges. The larger session's own request at that moment is credited, at the size it has grown to by then and with its newest text at the write price. When the larger session is due to compact at that same moment, only the difference between the two compaction bills counts, and both go on from the same size. The same costs are credited when the old window's own compaction comes due, and requests after it count with their minus when that session would have been smaller. Only automatic compactions that fired at the new window qualify, only while a receipt proves the old window and the new value is still in force. The extra requests are ones only the smaller session makes, so they are charged and earn nothing. A manual compaction reads the larger session too and then ends the credit. Sessions started by scripts count too; compactions inside subagents do not. If you changed the window on our advice without our button, `measure.py autocompact-advice --record-earlier` looks for the change in your own sessions: at least 10 automatic compactions at one larger size, then at least 10 at the window set now. It shows date, sizes and amount, and records nothing until you confirm with `--yes` that our advice was the reason. An old size that was Claude Code's own default counts as today's default, 367K. Known limit: when a session compacts and later receives a resume note, requests after that note can be credited here and in the resume line too. |
| `mod_fresh_estimated` | Start-fresh actions taken from the Claude Code mod. The dropped old context (less the handoff) is priced at the cache-read rate for a continuation estimated from your own earlier sessions (cohort median, capped at 10 turns, needs a cohort of 5). Counted as 0 when `handover_rerun` is already positive, so the two overlapping counterfactuals are never stacked. |
| `expand_overhead` | Estimated expansion-command and reread overhead, subtracted from action savings. |
| `behavioral_estimate` | One more loop span avoided per caught loop |
| `mcp_cap_estimated` | Unsupported flat cap estimate, excluded from totals. |
| `handover_rerun` | Re-work avoided by a continuity handover, from your own session cohorts. Restored and other sessions are compared within the same month (months with at least 3 of each); the signed month gaps are pooled by restored sessions and only the total is floored at zero. Weak evidence: when sessions are resampled, the 90-day estimate's interval contains zero, and a label shuffle within months cannot tell the 30- or 90-day figure from chance. It stays an estimate, and restored sessions can differ in kind from the rest |
| `contamination_exit` | Sessions that heeded a fresh-session nudge, from your own cohorts |
| `verbosity_steer` | Output shortened by a concise-output nudge, before an observed measurement exists |
| `verbosity_output_estimated` | Nudged replies against matched replies in sessions TO ran in but never nudged (same position, reply count, running mean, context size), plus the later rereads of that difference until compaction. Signed; credits only a positive net, else $0 with the per-nudge figure and its 95% interval shown. Recomputed at most daily by a user-run or detached collect, never on the hook path. The booked `verbosity_steer_measured` rows are kept for reference and never credited |
| `nudge_followed` | Estimated savings from observed follow-through on a context nudge, based on the subsequent reduction in context and priced requests. A compaction that Claude Code started by itself is not follow-through. Rows that older versions booked for one are voided once at upgrade, with a reason and without deleting them (`savings_voids`, [state machine 20i](STATE-MACHINES.md)). |
| `hint_followed` | Searches avoided by a followed context hint. The hint->read pair is observed; the avoided-search size is a fixed estimate |

Overlap note: `handover_rerun` (B7) estimates re-work avoided *beyond* a
continuity handover's restored context — stale re-reads of material the
handover did not carry — while `checkpoint_restore_estimated` estimates the
working-set re-reads a checkpoint restore let the session skip. On installs
that use both mechanisms the two pools can describe adjacent slices of the
same avoided re-read; they are summed as separate estimates and are not netted
against each other.

Loop-detection warnings log the observed loop volume as a `tier=estimated`
compression event (it is spend that already happened, not a removal), and it never
reaches the measured headline; the avoided continuation is `behavioral_estimate`.
Non-savings warning and advisory features are also omitted from compression
coverage buckets. Their diagnostic events remain stored.

The fresh-session nudge's dollar figure is a separate counterfactual estimate shown
in the nudge message itself. It reports the recurring per-turn saving — warm
context the continued session would keep re-sending at the cache-read rate,
minus the working set the fresh session must carry anyway — against the one-time
costs of starting fresh (the lean block's cache-write handover plus rebuild
re-reads at the input rate). The message states the per-turn saving and the
break-even turns (`ceil(one_time / per_turn)`), labelled `est.`; no horizon is
assumed, so no session-total dollar figure is claimed. When the per-turn saving
is zero or negative the message omits the dollar clause rather than inventing a
payback period.
The lean-block floor used by OpenCode is a lower bound on rebuild size, making
per-turn savings an upper bound and payback turns a lower bound. The Python
nudge stays within 160 characters and does not claim a checkpoint was saved.

---

#### Measured charges

What a compaction costs in `autocompact_window_estimated`. Code and table must agree
(`test_savings_both_ways.py`). To change a value, measure again and change both.

| Charge | Value | Measured on | When |
|---|---|---|---|
| `READ_BACK claude-opus-5-5` | 5,000 tokens, 0.6 extra | Tokens: 568 automatic compactions with 44 or more requests after them, growth in requests 1 to 20 against 21 to 40. Extra requests: 893 compactions, mean 0.36, 95% interval 0.03 to 0.70. The charge is near the high end | 2026-12 |
| `READ_BACK claude-opus-5-6` | 17,000 tokens, 0.6 extra | Tokens: 254 such compactions, same windows. Extra requests: 117 compactions, no increase found, 95% interval -1.21 to 0.53. The charge is just above the high end | 2026-12 |
| `SUMMARY_FACTOR` | 1.25 | Claude Code's own usage totals less the transcripts, 44 compactions in 5 sessions: about 8,900 output tokens for a summary whose visible text is about 21,000 characters, counted at 3 characters per token | 2026-12 |
| `SUMMARY_CALL` | 8,100 uncached, 3,200 written | the same 44 compactions. The conversation itself is read once. Charging every hidden token to compactions would make it 2.6 reads; that is the worst case, so it is not used | 2026-12 |

`scripts/measure_compaction_readback.py <folder of transcripts>` repeats the count of extra requests.
It counts requests that only look at files the session had already touched, in the 20 requests after
an automatic compaction, less the 20 after those, less the same difference 40 requests earlier in the
same session, where nothing was compacted. The intervals draw whole sessions. Without that last step
the means are 1.43 for Opus 5.5 and 0.48 for Opus 5.6 (1.03 over all 269 of its compactions), but sessions show such swings where nothing was
compacted too. A look back at work that names no file is not seen. The rule was widened from read-only
commands to any program after the narrower one hardly saw Opus 5.6.

A model without its own row takes the largest listed values, borrowed and not measured. A compaction
whose summary text is not in the transcript is charged an assumed 20,000 output tokens, or its
recorded size if that is larger.

Until 5.13.91 the code charged 60,000 tokens, four extra requests and a double summary, a
worst case on purpose. That error is per compaction, so it grew with their number, and with
enough compactions a real saving showed as $0.

## 4. Since install (all-time)

`_savings_since_install` applies the action recipe over the window from the first
baseline snapshot or the first recorded session to today. The dashboard leads
with the stored **saved since install** total, which includes measured savings,
eligible estimates and the supported routing estimate. The CLI, status bar and
limits use the same stored balance. The fold shows the latest breakdown,
including the counted context subtotal (initial removals and repeat reads).

A savings refresh records the current lifetime balance by day. Lifetime estimates
depend on the mix across the whole window, so each close is a cumulative balance.
The headline reads the latest one. Rises apply on refresh. Lower readings are
held during a recheck and can replace the stored balance through a named
correction. Plan-window figures still use their own reset boundaries.

**Weekly limit card.** The dashboard turns that same since-install total into how much longer a
weekly limit lasts. Extra work that fits in the same limit = saved since install ÷ what the same
period cost (`since_install.spend_usd`, priced on today's reference card). A 7-day week that ran
out at hour 168 runs 168 × that share longer: for example $800 saved on $10,000 of spend is +8%
more work, about +13 hours a week. When a weekly limit reading exists, two bars show the week now
and the same week without Token Optimizer (used share × (1 + extra work)). Label: estimate.
Providers meter limits in their own units, so dollars at one fixed price card stand in for that
meter. Without both figures the card is left out and the older limits card shows.
While the card shows, the short-window capacity line ("+N% more work, last 7 days") is hidden,
so the page carries one capacity figure, the since-install one.

### Tools loaded on demand (measured)

`_measure/tool_loading.py` records one `tool_schema_deferral` row per session, positive or negative. It is in the measured total because no other line counts it.

- **Evidence**: the hooks module's receipt that it moved the tool, and Claude Code's record of a request without that tool's description. If either is missing, nothing is counted.
- **Credit**: the tool's size on the wire (3.05 characters per token) times each request, at the cache-read price. The size comes from this person's earlier sessions. For a tool never seen on the wire, only its description counts. One case counts at the cache-write price: the request before had the same list and model, and this one wrote the list again. The whole list would have expired as well. A session's first request stays at the read price, because another session may have kept the whole list warm.
- **Shorter name list**: the characters saved by writing each MCP server once (2.4 characters per token), at the write price for a request shown to have written the list and at the cache-read price otherwise, for each list Claude Code recorded, until the next compaction. Never more than the receipt reports, and only where the text Claude Code recorded as sent really has the shorter names.
- **Charges**: the extra names in the tool list, a full rewrite of the tool list on any request that found it cold (except in the case above), and the whole round trip for each tool loaded later, with its place in every request until the next compaction. After one, Claude Code sends a loaded tool as waiting again (646 of 646 compactions checked), so loading it again is charged again.
- **Not counted**: savings inside subagents, and anything after a resume of a session already recorded.

### Shorter MCP guides (measured)

`_measure/listing_trim.py` records one `listing_trim` row per session, positive or negative. It is in the measured total because no other line counts it.

- **Evidence**: the hooks module's receipt with the short text it sent, and that exact text in Claude Code's record of what the model was given. If either is missing, nothing is counted.
- **Credit**: the characters left out (3 per token) times each request until the next compaction: at the cache-write price for a request whose own counters show it wrote the short text (as for the setup text), at the cache-read price for every other. After one, the short text must be on record again.
- **Charges**: a whole text handed over later, at the cache-write price and then on every request after it (2.4 characters per token), again at the write price where a request wrote it again. No extra request is charged: in 24 test runs that needed a shortened server, the model made as many requests as with the whole text. If the receipt says one was handed over and Claude Code's record does not show it, that server earns nothing.
- **Agent types are left alone**. Their descriptions were tried the same way and rejected. Cut to the first sentence, an agent whose trigger stood in the second sentence was never chosen (0 of 6 runs, against 6 of 6 with the whole text), and handing the rest over at the first run costs a full extra request. With every "when to use it" sentence kept, the replay finds at most 0.08% to save. `scripts/oracle_listing_trim.py` reproduces the prices.
- **Not counted**: savings inside subagents, and anything after a resume of a session already recorded.

---

### Shorter skills after a compaction (measured)

`_measure/skill_bodies.py` records one `skill_bodies` row per session, positive or negative. It is in the measured total because no other line counts it. The line appears in the report once a session had one.

- **Evidence**: the hooks module's receipt (skill names, characters left out, length of the text sent) and Claude Code's own record of a text of exactly that length with the same skills shortened. If either is missing, nothing is counted.
- **Credit**: the characters left out (2.8 per token) at the cache-write price for the request that first carried the text, then at the cache-read price for every request until the next compaction. Measured on real prompts, skills come to 2.6 characters per token on Opus and 2.75 on Fable, so this understates.
- **Charges**: when Claude opens a shortened skill again, its text (2.4 characters per token) is charged at the write price and then on every request that carries it, plus one whole extra request.
- **Off by default** (`TOKEN_OPTIMIZER_SKILL_BODIES=1` turns it on): Claude opened a shortened skill again in every one of our 36 test runs, and then a typical session comes out about even.
- **Who it is for**: sessions that compact after using long skills. A session without a compaction saves nothing.

## 5. Outside the headline

| Figure | What it is | Rule |
|---|---|---|
| Could save | Stale re-reads | Opportunity, never added |
| Cache drops | Sessions idle past the cache window that re-wrote the prefix | Opportunity, never added |
| Routing what-if | If about 20% of Opus work ran on the current Sonnet: fresh input and output only (`_ROUTABLE_OPUS_FRACTION`) | Assumption, never added |
| Your transformation | Cost per unit of work now vs the old way. Both arms are priced at the same current reference card per model family (`like_for_like`), so generation/vendor price drift cannot count while real family routing still can. Its removed-token and estimated-volume add-backs reprice at section 3.2's standardized baseline-to-actual ratio (`_routing_mix_reprice_ratio`), the same factor the Savings surfaces publish, computed over the same window (days or since-reset) as the dollars it multiplies; pending or unavailable routing reprices neutrally and the card discloses the neutral basis (`compression_reprice_basis`). Within ±5% it reads "no measurable change" (`_TRANSFORMATION_FLAT_BAND`) | Cross-check, never the headline |
| Token card | Metered tokens plus five estimate pools (MCP caps, hints, verbosity, lean resumes, checkpoint restores). Repeat reads and routing are not in it | Its own scope, labelled |
| Cost-per-message trend | Indexed monthly cost per message on the same current per-model-family reference card as Your transformation. Its message denominator is the trend's own, while the transformation headline is per message (nothing is headlined when either messages or API calls lack coverage) and charges delegated spend to parent messages, so the two can move differently; the before/after payload carries `cost_per_message_comparison` with that explanation. Never attributed to Token Optimizer | Its own scope, labelled |
| Plan card | Extra work per token: saved context times the model-mix factor, against your live rate-limit windows. The model-mix factor is section 3.2's standardized baseline cost divided by its standardized actual cost (`_runway_routing_lever`): same baseline, reference cards, class weights and exclusions. Above 1 the mix got lighter, below 1 heavier. While routing is pending or unavailable the card says so and leaves it out of the factor. Hidden below a 2% change. The mix-coverage line names the window the snapshot computed over (`routing_window_days`) | Its own scope, labelled |

Transformation subagent accounting: parent activity rows use the combined parent+delegated usage and call maps, so nested delegated work is already inside the work-normalized pool. Standalone sidechain rows are admitted only when the request-claiming usage parser proves their stored usage is disjoint from parent claims. Any Token-Optimizer-caused reduction is therefore counted exactly once. The raw sidechain scan overlaps both mechanisms, so its delta is a drill-down diagnostic and is never added again. A pinned baseline built before per-model evidence existed borrows detailed model classes from the retained ledger when possible; transcript rebuild is the aged-out-window fallback.

---

## 6. Usage (what you spent)

- Parsed from transcripts by `collect_sessions` into `session_log`, `model_daily` and
  per-day usage.
- A request is counted once by request id, even when it streams in pieces or replays in
  another session (R6). The parser version is stored per session
  (`_USAGE_PARSER_VERSION`), so a parser fix re-reads only what it changed.
- **Limit-unit accounting (`_measure/limit_units.py`):** plan-limits share uses the
  same currency (`limit_units(row)`) for both numerator and denominator:
  `input*1 + cache_write_5m*1.25 + cache_write_1h*2 + cache_read*(card ratio) + output*(card ratio)`,
  with ratios taken from the exact model card (R9, e.g. Opus 5.5 read 0.05x, Fable 5.2
  read 0.025x) and unknown cards staying unpriced (R10). Denominator is all top-level
  requests in the window in limit units; the view is labelled
  `"share of window, modeled at API-rate weights"`. The old fresh-input-plus-output
  figure is retained strictly as a diagnostic row (`diagnostic_fresh_plus_output_tokens`).
- **Consumed tokens (diagnostic):** deduplicated fresh input plus
  output from top-level requests, sliced by the calendar day of activity. Cache
  reads and writes are excluded. The separate `reported_*` fields retain the raw
  `/stats` observation count for explicitly labelled diagnostics only.
  Top-level means the parent transcript's own requests: `parent_daily_usage_json`
  supplies it directly. Rows collected before parent provenance existed fall back
  to the combined parent+delegated map; those rows are counted in
  `combined_fallback_rows`, the basis string says "combined", and `complete` is
  false — legacy combined usage is never certified as top-level. The reported
  model mix uses the same parent-then-combined selection and reports its own
  `model_mix_combined_fallback_rows`.
- **Every volume window** uses `session_activity`, a projection of the stored
  per-day, per-model billing classes. A session crossing a cutoff contributes
  only its in-window requests. `model_daily` and `daily_stats` use those same
  slices. `session_log.date` means last known activity day, with separate
  `first_activity_day`, `last_activity_day`, `transcript_mtime` and `collected_at`.
  Every writer bounds the union of combined usage, parent usage and metadata
  days, including the DB-free JSONL fallback. The trends prefilter keeps NULL
  bounds and rows whose last activity reaches the window; an empty parent map
  does not exempt an old row from filtering.
  File modification time and collection time never supply missing activity dates.
  The projection unions billing days with `daily_metrics_json` days: a day with
  dated user/tool/skill activity but no billed usage still emits a row carrying
  its dated metadata and zero tokens, so metadata-only activity never disappears
  from windows or rebuilt aggregates.
- Messages, tools, skills and dispatches use dated records when available.
  Historical metadata without dated records uses a **lifetime session cohort**
  on the last known activity day. Duration, quality, stale-waste and historical
  gap statistics are cohort properties, not measurements of work performed that
  day. Daily session details label lifetime metadata separately from dated tokens
  and dollars. Cache-drop and stale-waste opportunities inherit this cohort limit.
- Per-day API-call counts come from `daily_calls_json`. When that evidence was
  never recorded the day contributes NULL, not a measured zero, and the
  projection's `api_calls_known` flag exposes the gap. The migration allocates a
  session's whole call count to its day only when the session has exactly one
  proven activity day and all retained usage/metadata buckets have valid dates
  and object values; invalid buckets and multi-day sessions keep unknown.
  Work-unit figures (`_price_parent_window`, the structural compounding formula)
  disclose `api_calls_unknown` sessions, and the api_call work unit is only used
  when both eras have complete call evidence ; a lower bound is never priced as measured.
- The headline unit is **messages** when both eras recorded them (at least one per session,
  at most 5% of tokens on message-less days: `messages_complete`), else API calls, and
  then nothing is headlined, because there is no second covered unit to check it against.
  When a figure is shown, the API-call figure is shown next to it; on the capacity cards and in pilot-report the output-token one is
  shown when it differs by more than 10% or in sign. The weekly figure and the CLI list every unit
  (`other_units`); the card for units that disagree states each once, in its sentence or in the list. Messages are counted
  for work billed there: a row-day with no usage adds no messages, calls or sessions, in both
  periods. Most such rows are resume, fork or teleport copies of requests another transcript
  already counted, but a real prompt with no billed reply, a failed billing parse or a model that
  reports zero tokens looks the same. Error directions: a real message dropped from the current
  period lowers the figure, one dropped from the baseline raises it; a copy left in the current
  period raises it, one left in the baseline lowers it. The rule was adopted after its effect on one
  real ledger had been seen (it lowered that headline); a tuned cap on messages per call was
  rejected. Most of the messages it drops are matched by request claims, the ledger's own dedup
  (that is not independent proof of their dollars); the rest are unmatched and may be real prompts.
  Replies copied onto a billed day leave the count when that transcript is collected. Rows stored
  before that rule carry no `messages_version` stamp. The rule only drops a reply another session
  also claims, so on the first collect after upgrade a row that shares no request with any other
  session (no resume, fork or teleport copy, read from the stored request claims) is stamped at once,
  transcript or not: its count already follows the rule. A row that shares one is re-parsed a few at
  a time, within collect's per-pass caps (150 transcripts) and newest transcript first, so the rows
  of the current 30-day window go before older ones; a collect pass never does one full rescan. 150 is the most a collect pass
  re-parses, not a promise, and the detached upgrade worker has no such cap (it can re-parse every
  stale transcript in one pass): at that rate 1,500 sessions take 10 passes and 6,000 take 40, and a full
  time limit, a large transcript or a busy database makes it more. The two sides
  treat a row still waiting differently. In the current period its messages count as missing (its
  tokens as message-less): a replayed reply there makes today look cheaper per message and would
  raise the saving. That holds for good when its transcript is gone, until the row ages out of the
  30-day window, so no ledger stays dark for longer than that. In the baseline its stored count
  stands, transcript or not: extra messages there make the past look cheaper per message, so they
  can only understate the saving (`test_message_count_direction.py` works it by hand). An upgrade
  and a fresh install then reach the same counts,
  and copied user prompts on billed days carry no request id, so they stay in both periods.
  If the session that holds a copied request's claim is deleted (retention is off by default), both
  copies stay out until the remaining one is collected again: its dollars and messages leave together. A pinned baseline counts only messages on billed days in its window, after
  request dedup: the same rule as the current period. A session with no dated messages counts its
  whole total only when its billed requests fall on one day; a multiday one counts as missing. A
  baseline frozen under an earlier counting rule (`messages_basis` below 3) is re-counted from the
  ledger while it still holds that window, never when that would leave a complete baseline with
  too few messages to lead; otherwise the larger count stays and can only understate the saving.
- API calls count every billed request once, delegated (subagent) ones included, in the baseline
  and in the weekly figure alike; messages stay the parent's own.
- The baseline and the current window never share a day: when the baseline reaches into the
  window, the current arm starts the day after it (`compared_from`), also for the weekly figure.
- A stored baseline is read only by the runtime whose stamp it carries. Versions before 5.13.86
  wrote no stamp and the rows behind a baseline age out, so one with no stamp is refused only when
  the ledger proves it counted another runtime's rows: its window holds such rows, this runtime's
  own sessions there are fewer than it counted, and all rows together reach that number (or the
  ledger holds such rows and has no dates to place them by). A refused baseline is recomputed from
  this runtime's rows, or shown as unavailable. Every other one is shown, and the fold says "from
  an older version, owner not recorded" unless this runtime's own rows reproduce its figures
  within 2% or it lies in Claude Code's or Codex's own home with nothing against it. Rows that
  give under half or over twice an install baseline's tokens are a reason for the label, not for
  a refusal: a backfill or a recount does that to an honest baseline too.
- The same-budget capacity (1/(1-s)) divides the window's itemized saving by that same window's
  pooled spend, both as recorded: a 7-day window is never scaled to 30 days. When `compared_from`
  shortens the spend to fewer days, the saving is not dated to those days, so the figure is not shown.
- A before/after difference is a description of two periods. It is not attributed to Token
  Optimizer; what it itemizes is its own smaller figure (measured, estimated and routing).
- **A before/after figure is shown only when its two units of work agree** (messages and API calls):
  both units have complete coverage (messages complete in both periods, dated call evidence for
  every session), both deltas are finite, they have the same sign, and they are no more than 10% of
  the larger one apart. Only then is any direction, saving or regression, or any percentage shown,
  on the dashboard, in the CLI, in the weekly figure or in pilot-report. Otherwise nothing is
  headlined: `methods_disagree` when both units are covered but do not agree, and
  `insufficient_coverage` when only one unit (or no work-unit pool at all, the legacy per-session
  path) is covered. The card says it cannot tell yet, gives the available cost changes in words
  and lists only the other units, the weekly figure falls back to counted savings, and no color or amount stands in for it on the
  dashboard. The CLI names the available dollar figures and says none is headlined. Counted
  savings stay in front in every case. When the figure shows, it is neutral in color and says
  "range not measured", because no confidence range is computed. Units other than the headline's
  are one sentence per card. Order: a flat result (both units within a small band of spend) is
  reported first, then the agreement rule, then no net saving; so units pointing in opposite
  directions read as a disagreement, never as a regression. The weekly result carries its own
  compared interval (`compared_start`, `compared_end`) beside the subscription week (`start`,
  `end`, `resets_at`).
  History: `62944086` (Oct 30) introduced the rule for every unit. `fe47122c` (Nov 29) made messages
  the leading unit and exempted them from it, so the card would show again; its message gives no
  measurement reason for the exemption, and its tests were changed to expect a headline the rule
  would have withheld. The exemption is removed and those expectations are back (Dec 1). Also on
  Dec 1, a missing or incompletely covered second unit stopped counting as agreement, and
  disagreement is decided before no net saving (both previously documented exceptions). Messages
  still lead when the units agree. On periods where the units disagree or only one is covered this
  takes a number away; it never adds one.
- Missing or invalid dates remain **incomplete coverage** and contribute no
  invented volume to a period. Lifetime session-cost queries still show retained
  estimates. Date queries sum only `on_date`; recent queries sum `in_window`, while
  each entry keeps its explicitly separate lifetime total. Missing transcripts can
  still supply dated history from retained daily buckets. Adapter totals without
  request dates or proven single-day activity remain incomplete.
- The one-time `activity_dating_v1` migration repairs stored dates backward as
  well as forward and rebuilds all four aggregate tables. Before rewriting it
  journals the old `session_log` dates and `daily_calls_json`, keyed by
  `jsonl_path`, in `activity_dating_v1_journal` and copies
  the four aggregate tables to `*_pre_activity_v1` inside the same transaction;
  `rollback_activity_dating` restores those fields and aggregates and clears
  the marker. This is a **developer-only safety net**, with no CLI, for checking
  a migration on a database copy before any recollection or new writes. It
  restores snapshot dates even for recollected rows and discards subsequent
  aggregate days, so it is not a supported downgrade or live recovery path.
  A migration failure, including a write lock at `BEGIN IMMEDIATE`, rolls back,
  logs the error and returns a usable unmigrated connection for retry on the
  next init. Old derived
  baselines, workload anchors and weekly caches always leave their live names —
  a taken `.pre-activity-v1` archive moves the active copy to the next free
  `.pre-activity-v1.N`, so a stale file cannot survive — and rebuilt anchors
  carry an `activity_basis` marker their readers enforce. Older snapshot model
  mixes cannot serve as activity-based evidence; explicit user model-mix
  settings and raw savings/compression event dates stay intact. Retention
  follows ingestion time, so repairing an old activity date does not itself
  evict the session.
- OpenCode retains recording time as metadata and stores model buckets by UTC
  activity day. Its dashboard and savings windows use those slices; unknown
  timestamps remain incomplete. Python uses local calendar days. Baseline and
  recent populations count distinct sessions after selecting activity, so crossing
  midnight cannot manufacture extra sessions.

Regression coverage: `test_activity_dating.py`, `test_usage_counted_once.py`,
`test_dashboard_data.py`, `test_session_cost.py`, `test_savings_invariants.py`,
`test_trends_window_filter.py` and OpenCode's `trends.activity-dating.test.ts`.

---

## 7. Upgrades

- After an update that changes pricing or parsing, a background pass re-reads all
  history since install once (`_run_upgrade_drain`, `_upgrade_drain_days`). It runs
  detached, holds a lock, and records completion per version.
- Until it finishes, affected figures say "re-measuring (N sessions left)" or "so far"
  (R13). Numbers are not final until it completes.

---

## 8. Before any number goes public

Run these on the real figures before a README, benchmark, release note or reply quotes
them:

1. **Sum check.** Parts add up to the total to the cent (R2).
2. **Window check.** Run 30, 90 and since install. Totals grow with the window (R5),
   and since install divided by months is close to the monthly figure.
3. **Category diff.** Compare each category with the previous release on the same data.
   Explain every change over 5%.
   `scripts/check_savings_drop.py` does this and exits 1 when a line or the total falls
   by more than 5%, turns negative, or the total is $0. A fall is released only with its
   measured cause named in the changelog.
4. **Leak check.** No test-suite sessions or synthetic benchmark fixtures in the counted totals;
   benchmark sessions with transcript-proven API usage count (R7).
5. **Pending check.** No figure is quoted while re-measuring is still in progress (R13).
6. **Copy check.** When measuring on a copy of real data, the copy must keep the
   install snapshot, a fresh setup-size cache, and transcript paths that point at the
   copy. Otherwise structural savings, routing and re-measuring read wrong.

---

## 9. Quality score (a figure, but not a savings figure)

The 0–100 "quality" number is a **resource-pressure indicator**, not an accuracy measure. In score schema v3, the base remains fill (5/7) plus absolute waste (2/7), multiplied by continuity: `0.45 + 0.55 × 0.90 ** n_eff`. Each compaction contributes a size factor, clamped to 0.25–1.0 using tokens removed divided by 150,000, multiplied by an evidence factor: 0.5 for a delivered restore and clean follow-up, 0.75 for either a delivered restore awaiting measurement or a clean follow-up without one, 1.0 when unknown, and 1.5 when recovery needs attention.

This is a **prior**, not a fitted measure of information loss. Compaction can lose details and repeated summaries compound that risk, so the score uses a bounded, evidence-sensitive term. The earlier paired-window audit found no support for a fixed per-count penalty. Fit the retention rate and evidence factors on paired-window data before treating these values as calibrated.

Recovery evidence remains provisional and its public panel remains observational. Score versions are never compared for nudge baselines; a v2 cache does not seed v3 comparisons.

- **Size remedies share one gate.** `/compact`, `/clear` and "start fresh"
  recommendations — including the 300–400K context-size advisory (default
  350K, once per session, eligibility not instruction) — require ≥300K
  **current** context tokens from real telemetry (`_absolute_context_tokens`).
  Missing or contradictory telemetry means no recommendation. The score
  itself still prints below 300K; only the remedy is gated. On windows of
  200K or less, including default Sonnet and most Codex/Cursor sessions,
  compact and fresh-session remedies therefore never appear.
- **Advisories are bookkeeping, not savings.** `context_advisory_shadow` and
  `context_size_advisory` belong to `_NON_SAVINGS_COMPRESSION_FEATURES` and
  log with `tier="estimated"`. Shadow evaluations use one per-session marker
  holding the latest hourly bucket. The live advisory requires a real user
  prompt or assistant end-of-turn, plus a restorable checkpoint saved within
  30 minutes and since the latest compaction boundary. Unknown timing or body
  validity suppresses the advisory. Checkpoint validity is connected through
  `_advisory_checkpoint_has_restorable_body`, the merge integration hook for
  checkpoint-state's `_checkpoint_has_restorable_body`.

## 10. Known limits

- Checkpoint task state is deterministic transcript evidence. Constraints are scanned
  from full redacted user texts and the original objective before sentence caps;
  the objective retains up to 1,500 characters. Missing semantic fields stay unknown.
  Verified facts require a recognized verification command target and a pass marker
  in the result's summary tail. An exit code alone records a completed check.
- Compaction DROP guidance needs an explicit reference in completed requirements or
  dead ends, with no open-work reference. Files edited in the session store are
  protected even after the latest checkpoint; unknown dependencies retain the
  conservative repeated-read fallback.
- Checkpoint restore content budgets total **6,300 characters**: **800** for the pinned
  Next Action (or labelled last assistant statement), **4,000** for the body and
  **1,500** for provenance-tagged earlier facts, plus truncation markers and fences.
  The estimated `checkpoint_restore` credit is sized from the working set, not from
  this payload length. This task-state path serves Claude Code, Codex, Cowork and
  Hermes. OpenCode and OpenClaw retain their own checkpoint implementations; this
  task-state change is not ported to them.
- The latest redacted user message is capped at **4,000 characters** in the
  active-task field for Claude Code and Codex. Constraint extraction still scans
  the full message, including constraints after that cap. `make` contributes a
  verified fact only with an explicit test/check/build/lint/all target and a
  passing result marker.
- Each archived output's search index keeps at most **256 KiB** of UTF-8 head
  and tail text, including its truncation marker. The archive remains the full
  recovery source; the smaller search copy protects later session-store writes.
- Maps of related files (one-hop periphery shown beside a read) are built from
  the whole file after credential redaction, so short lines and custom rules
  spanning omitted lines are covered. A file that cannot be redacted is skipped,
  and the outbound block is scrubbed again (skipped if that fails). When redaction
  breaks the file's parse, the raw-source map is used only if it holds no piece of
  a removed value; otherwise the related file shows a redacted digest instead.

- Routing and estimates are estimates. They are labelled and kept separate from
  measured parts. "Measured" covers observed token changes and observed actions
  only: an observed trigger does not make a counterfactual magnitude measured.
- Rows from before per-turn evidence was recorded use session-mix or input-rate floors,
  disclosed in the report.
- Rows with no known price stay unpriced, so totals are priced subtotals.
- The headline is an API-rate equivalent, not a bill reconciliation.
- **Notes to the model.** A note stays in the conversation and is paid for again on every
  later request, so a kind of note without a measured benefit is not sent on its own. One
  exception is **not measured**: the note after a command has printed the same output several
  times. There is no fair comparison group for it; it stays because it is there to stop loops.
  What notes cost is subtracted in the totals either way.

## 11. POC savings features
### 11.1 Counted total since install (lane A)

The counted subtotal adds the initial removals and their later repeat reads by
removal day using the same cohort as section 3.3. Each day has a durable close
in `counted_day_close`. The lifetime subtotal sums those closes across all
history and retains the days covered by source retention.

A lower reading stays on hold for seven days. Two things an older
version counted are the exception: copies of one session, and results from the
first versions without proof that Claude received a shorter text. Each comes off
once, on the first page build after the update, with its reason beside the number. A completed pricing update can
correct it immediately. A newly observed day with net costs records a debit
correction when first booked. Each decrease records the previous value, the
revised value and the reason. The headline shows the most recent correction
for 14 days, as the sum of every day restated together for the same reason, and `measure.py counted-total` lists counted corrections for 90
days. The subtotal and the all-in balance have separate correction histories.

Repeat reads found in pre-ledger Claude Code transcripts (`mk` rows) belong only
to Claude Code's ledger. The backfill does not run under another runtime. Rows
an earlier version wrote into another runtime's ledger stay stored but are left
out of every count, and each day closed with them is restated once, with a
`foreign_runtime` correction. That correction needs the stored rows. With a
retention limit set (`TOKEN_OPTIMIZER_TRENDS_RETENTION_DAYS`, off by default),
pruning removes those rows from another runtime's ledger, because their Claude
sessions are not in its session log. A closed day stores only dollars and
tokens, not their source, so a day left without rows cannot be told apart from
the runtime's own pruned day. It keeps its closed value and is not corrected.

A blocked re-fetch (`tool_archive_refetch_block`) is credited the preview the
repeated call would have returned. It is credited the full archived size only
when the transcript shows the host ignored the replacement. Rows logged by
earlier versions keep the full archived size they recorded: some replayable
rows had come back in full, so a blanket cut would remove real savings, and the
row does not say which kind it is.

### 11.2 Apply safe savings and compact-window advice (lane B)
The plan uses recent use, age and the user's request mix; changes require an explicit approval and have an undo receipt. A compact-window recommendation requires a 1M window, enough long sessions and positive net savings after compaction costs. An environment override blocks the recommendation.

How the amount is worked out, and what each compaction is charged, is under `autocompact_window_estimated` and Measured charges. All prices are those of the first request after the compaction; later requests use their own. These are estimates, not observed request charges. A boundary at or above the previous window is excluded, as is any boundary overlapping a manual-compaction receipt. Reports and the dashboard refresh this accounting outside hook paths; a later manual receipt suppresses an overlapping estimate.
### 11.3 Cold-session guard (lane C)

The guard logs one `cold_guard` bookkeeping event per warning or hold with
`tier=estimated`. These events carry zero measured savings. The default mode
warns once per cold gap. The hold requires opt-in and a restorable checkpoint.

After ten minutes, a usage row in the old transcript shows a continuation. A
compaction boundary before that row shows compaction. A single new transcript
started in the same project during those ten minutes, with no new usage in the
old transcript, shows a fresh start. Otherwise the choice is unknown. This
uses local transcript metadata. Marker files expire after 14 days and contain
no prompt or transcript text.

Only a fresh start can contribute to `cold_guard_estimated`. Multiply the old
input context by its exact cache-write rate minus its cache-read rate. Subtract
the new session's first-request cache-creation tokens at its exact write rates,
including each lifetime separately for a mixed write. Record the signed result
once per recipient. A previously credited lean resume for the old session,
compaction, continuation or a missing price contributes zero. Plan limits
express the same estimate in input-equivalent units for each model. The estimate
stays out of the counted total. See `test_cold_guard.py`.
### 11.4 Automatic keep-warm (lane D)

Cache reads cost 0.1x of input on some models, 0.05x on Opus and Sonnet 5.5/5.6 and 0.025x on Fable
5.1/5.2. A ping, the rebuild it avoids, the cache-lifetime advice and the MCP cache report all read
the model's own card. `price_ratios.py` does this where the measure engine is not loaded. A
model without a card gets 0.1x. Cache-lifetime observations stored without a model also count at 0.1x.

Automatic keep-warm is on by default in Claude Code, in the terminal and the desktop app, for
every model with a price card, inside a daily dollar limit, and only after
a one-line notice. The open session sends the ping itself (`$.model.fork`), so nothing pings once
Claude Code is closed. VS Code sessions are not pinged. Each ping spends plan limits
or API credits: a cache read of the whole prefix plus a small fresh request.

**Notice first.** With no answer saved, nothing pings until a session start in an
interactive terminal printed one line: that it is on, what it can spend a day, and the off
command. The line counts as shown only after it was written out and that fact was saved.
A print-mode, agent, delegated, cloud or desktop-only session, Windows, and every other
runtime show no line, so they never open the default. A higher default limit needs a new line.

**Daily limit.** $3.00 per rolling 24 hours (`DEFAULT_DAILY_USD`), across both paths and
every session, checked under the spend lock. On API billing, or when billing cannot be told,
the ledger's automatic ping cost in that window plus the next ping's whole worst case must
fit: a full one-hour rewrite of the prefix with 5% headroom, 1,000 fresh input tokens and a
4,096-token reply at the model's output rate (`keepwarm_budget.worst_case`,
`OUTPUT_ALLOWANCE_TOKENS`). A large prefix whose reservation is above the limit is not pinged.
The limit is checked before each ping; it is not a cap on one reply, which the host cannot set.
One unusually long reply can pass it once. Its receipt is booked in full, and a receipt above
its reservation stops automatic pings on API billing for 24 hours; plan pings are not affected
(`keepwarm_budget.overrun`, reason `cap-overrun`). Paid pings go one at a time across sessions and
both paths, so two long replies cannot pass it together: the next one waits for the receipt of the
last, at most 10 minutes (`keepwarm_budget.in_flight`, reason `paid-in-flight`). The headless `--max-budget-usd` is the larger of
the full rewrite and the reservation, capped at what is left of the day, with no floor. Billing counts as a subscription
only when an account sign-in is recorded, fresh 5-hour and weekly meters exist, and no API key,
gateway or cloud provider appears in the environment or in user, project or managed settings
(`bills_dollars`). A proven subscription pays no dollars: there the ping's predicted price must
fit the same limit, and the plan meters decide. A ping without a receipt counts as a
full rewrite of its prefix for the whole 24 hours, a row ahead of the clock counts, and an
unreadable cost stops pings. `keepwarm-decide set budget
DOLLARS` lowers or raises it and 0 is off. A repository and the environment cannot change it.
The default is $3, the owner's choice from a 30-day replay of one heavy user's history under
the worst-case rule above: at $3 a day the replay came out ahead, at $1 a day it forecast a
small loss. Label: estimate. One heavy user, in-sample.

**Answers.** No answer, and a question that was shown but not answered, follow the default.
An existing decline is never asked and never pinged. An unreadable settings file or an unknown
saved value is off, for everyone. So is an unknown value in a keep-warm environment switch. A yes needs no notice and has the same limit.

A yes is one of: `measure.py keepwarm-decide set on` (or approving it in the
savings plan), or an existing keep-warm consent of `enabled`. Either covers the open session's
pings. The environment is
never a yes, because a repository's `.claude/settings.json` can set it and nothing
tells that apart from the user: `TOKEN_OPTIMIZER_KEEPWARM_HEADLESS=on` is ignored.
Before the notice and after any off there is no ping, no pause record and no watcher process.
Versions 5.13.76 through 5.13.85 ran headless by default while the documentation said it was
disabled, with no notice and no dollar limit.

The older ping, which resumed a copy of the paused session from outside, is off. A copy with
other tools misses the whole cache, and in the live test it then rewrote everything. Only
`"keepwarm_headless": true` in the user's own `config.json`, on top of a yes or the notice, turns
it back on (`in-session-only`); a repository and the environment cannot. It covers terminal
sessions and forks without saving the fork.
The newest explicit choice wins, on both paths. `keepwarm-decide set on` is a fresh
yes and clears an earlier decline. `set off` and `keepwarm-disable` stop both paths
and clear an earlier yes. `TOKEN_OPTIMIZER_KEEPWARM=off` stops both paths,
`TOKEN_OPTIMIZER_KEEPWARM_HEADLESS=off` stops headless, and the tripwire stops both;
each beats any choice. A decline and a yes saved together by an older version carry
no order, so the decline wins until the next choice. A running watcher reads the
choice again before each ping. A repository's `.claude/token-optimizer.json` can
turn keep-warm off and cannot turn it on. Not closed: an environment variable that moves the
config folder can point it at a file a trusted repository carries. That is the same trust
as the hooks that repository can already run.

At the cache warning, a local decision evaluates these checks in order:

1. The selected warm-up path is enabled.
2. The tripwire allows it. At least five pings and a negative verified net over
   the last seven days stop automatic warm-ups.
3. The session has a measured one-hour cache.
4. The prefix holds at least 100,000 tokens.
5. The model has a known price (`unpriced`) and is not on the switch-off list
   (`MODELS_OFF`, empty today, `model-off`).
6. Usage is below 80% of the five-hour limit and 90% of the weekly limit.
   Subscription warm-ups require both readings.
7. The shared ledger allows another ping. The caps are two per pause, four per
   session in 24 hours and eight across the installation in 24 hours. Reservations
   take a slot before any request can spend tokens.
8. The session never had a miss (`failed-proof`), and the model had misses in fewer than two
   sessions in the last seven days (`model-stopped`). A miss is a ping that wrote the cache
   instead of reading it, or a ping that read it while the person's next request, on the same
   model and within the kept hour, wrote it anyway. Each is booked as a loss. A return after the
   kept hour, or on another model, is only a cost.
9. The return-history cache is at most seven days old. The nearest of the
   55-, 115- and 175-minute buckets needs at least 20 observable pauses.
10. The probability of a return, calculated as returns divided by observations
    plus ten, times 73% of the avoided write premium is at least three times the
    ping cost, and the lower end of the 95% range of that probability still covers 1.25 times
    the ping cost. Both sides use the model's exact card: the ping is a cache read of
    the prefix plus 5%, 100 fresh input tokens and 100 reply tokens (live pings used 14 and 4). 73% (`REWRITE_SHARE`) is the
    share of the old prefix that real resumes rewrote (0.736 over 436 deduped
    resumes, one install, 31 days). The forecast applies the same share. The
    history refresh uses 30 days of local timings and stores counts.
11. The ping fits in what is left of the daily limit: its worst case on API billing or when
    billing cannot be told, its predicted price on a proven subscription.

A ping proves its cache read from reported usage. It must read at least 90% of
the prefix and write at most 5%. Missing proof or a failed threshold stops
automatic warm-ups for that session. For headless warm-ups it also stops
headless for the installation. The headless fork uses one turn, disables
hooks and blocks permission prompts so a model reply cannot act on the
project. A changed headless prefix can still fail the proof.

`keepwarm_estimated` reports the signed net at API rates. A later, proven warm
return after the original deadline can earn one avoided rewrite per pause. The credit leaves out
what the session's first request already read from the cache: other sessions keep that part warm.
Every warm-up cost is deducted once, including failed or unused pings. When
the headless receipt is missing its cost, the ledger reserves the cost of a
full rewrite. Status, Savings and Limits reuse that net. The Limits view
labels it in API-rate dollars because it has no measured quota conversion.

**Live test, one hour.** Real interactive sessions on a subscription, asked again 75 minutes after
their last reply. On Opus 5.6 two of two pinged sessions wrote 18 tokens. Two that were not pinged
wrote about 19,400, and two pinged with another tool list wrote about 19,500. The test drove the
same `$.model.fork` call outside this plugin; the plugin's own timer has only simulated-clock tests.
Other models have not been through this test yet. The two stops in check 8 are what limits the
cost of a model whose cache does not hold: at most one missed ping in each of two sessions a week, plus pings
already on their way. A terminal session sends one ping per pause, the desktop app up to two, and the second
has to pass every check again with the odds of its own, later moment. After `/model` a waiting ping is dropped.

**Size.** Replay of 30 days of one heavy user, bill $11,455, all models, with the limits above:
217 pings, $48 net (95% range $25 to $71), which is 0.42% of the bill (0.22 to 0.62), or 0.27%
without the two best sessions. 65 of the 92 sessions with a ping lose a few cents. The cap of eight
a day refused 393 pauses. Until 5.13.88 the gate priced a ping at 1,000 fresh and 4,096 reply
tokens, the ceiling a reservation holds, and in the same replay it never pinged at all.
Label: projection, from one user's history. The numbers for this install are measured in its own ledger.

### 11.5 Next actions and the status-bar action (lane E)

`measure.py next` uses the user's last 30 days and reports each action separately.
Each source already includes its own costs. Pools can overlap and none of the
figures printed by `next` is part of a savings total.

| Action | Source | Bound |
|---|---|---|
| Apply safe savings | Safe plan's net total | Firm |
| Trim the skill list | Available skill listing budget | Firm |
| Start fresh after a cold pause | Cold-session pool | Upper bound |
| Avoid stale re-reads | Reclaimable stale-read opportunity | Upper bound |
| Review routing | Routing opportunity | Upper bound |

Firm actions precede upper bounds, with each group sorted by value. Declined
and non-positive actions are hidden. Routing is hidden when disabled; the cold
action is hidden when the safe plan already contains a cold or keep-warm item.
The status bar shows only a firm action worth at least $5 per month, and pauses
it for 30 days after seven days unless its value doubles. The command changes no
settings; decline and restore only update the optimizer's own data directory.

### 11.6 The printed list and its total

`measure.py next` prints the section 11.5 values, the individual items of the safe plan, and the priced settings in the
daily usage recommendations record (complete, 30-day window, at most 7 days old). It prices nothing
itself. Every line is an estimate of future spend avoided and none of it enters a savings total.

Printed lines sort by value; `--json` keeps the `actions` list of section 11.5 and adds this one as `changes`. The total is the highest-value set of lines in which no two can claim the same
dollars. Lines left out name the line they overlap. Unpriced lines are listed last and add nothing.
Overlapping pools (`change_list.OVERLAPS`): skill archives and the skill list; setup trims, earlier
compaction, cold fresh starts and keep-warm (all priced on carried context); routing with targeted
edits and stale re-reads (all priced on the same fresh input and output). When the safe plan's items
do not add up to its total, the plan is one line marked "(not in
the total)" and is never added.
