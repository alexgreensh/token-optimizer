# Changelog

## [5.13.94] - 2027-01-01

- **An interrupted update of the dashboard server finishes by itself.** If a session was stopped halfway through the update, the old version could keep serving your dashboard until the next release. The next session now completes it.

## [5.13.93] - 2026-12-31

- **"Savings by feature" adds up to the total above it.** The list left out some of what the 30-day total counts, so the biggest line, compacting earlier, could be missing from it. Every part of the total now has its own line, very small ones share one, and a sentence says when the total is after what Token Optimizer itself uses.
- **Your corrected savings appear first after an update.** The first dashboard after an update can take long on a big history. If you already had a page, it now gets the new savings as soon as they are counted, with a note that the other sections still show the previous build. A page asked for while another report runs is built right after it, and an older version that is still running no longer overwrites a newer page.
- **Switches on the dashboard work again, and say so when they do not.** Turning a feature on or off could be reported as done while nothing was saved. A process stopped at the wrong moment left a marker that blocked every later change to our own settings; such a marker is now cleared, there and in the two other places built the same way. A change that cannot be saved puts the switch back and tells you why.
- **Locked switches have an Unlock button.** A feature set in the `env` part of `~/.claude/settings.json` could not be changed from the page. Unlock removes that one line after asking you, keeps the feature as it is, and the switch works from then on. The page also shows the saved state each time you open it, and the switches can be used with the keyboard.
- **Skill and MCP server switches show what is saved.** After a reload they could show the old state, and the page could say that no restart was needed when it was. Both are right now, and the lists are read again each time you open the page.
- **The dashboard is easier to use.** The menu and the rows that open work with the keyboard, the side panel no longer disappears in a narrow window, a session's details open again, and a feature we are still measuring no longer promises a saving.
- **Less repeated work.** Compactions that were already counted are not worked out again while nothing about them changed.
- **The charge for Opus 5.6 after a compaction is measured.** We take off the extra requests a session needs to look things up again. For Opus 5.6 that was scaled from Opus 5.5 at 2 per compaction. Counted in real sessions, we found no increase, with a margin that reaches about half a request, so we now take off 0.6. `docs/METHODOLOGY.md` has the numbers and the limits of the count, and `scripts/measure_compaction_readback.py` repeats it on your own sessions.

## [5.13.92] - 2026-12-31

- **The saving from compacting earlier is counted properly again.** If you made Claude Code compact earlier on our advice, that line could shrink with every compaction until the page showed $0 saved for the last 30 days. Each compaction was charged for a worst case of reading things back in, a request that happens either way was charged to one side only, and the request at a second compaction left out what the first one had saved. The charges now come from measurements on real sessions. Where one is scaled or borrowed from another model, `docs/METHODOLOGY.md` says so. Past days correct themselves the next time the dashboard is built, for sessions still on your disk and while the setting we advised is still in place. The result is an estimate.
- **A saving that is counted too low now fails our tests, like one that is too high.** The amount is worked out a second time by adding up both full bills, request by request. A new check, which we run before a release, compares every savings line with the last release on the same data and fails when one falls.

## [5.13.91] - 2026-12-31

- **Code Mode scripts get their files and results whole (#401).** When Claude Code runs a script that calls tools, we no longer refuse a file the script reads, shorten a result the script works with, or tell the model it already has a file that only the script saw.
- **OpenCode 2 sessions show up with the right day and model (#405, #406).** Usage was stored without a date and under "unknown". A model switched mid-session, and a plugin that starts mid-session, are counted under the model that really ran.
- **Hermes no longer takes a subagent's instructions for yours (#403).** A finished background task could turn its own orders into rules for your session. New ones are ignored, and ones saved earlier are dropped at the session's next save.
- **GPT-6 models are scored as OpenAI models (#408).** GPT-6.3 Astra, and every other GPT-6 model such as Sol, Terra and Luna, was scored on the Claude curve in one place or another. They now use the closest OpenAI curve, marked as uncalibrated.
- **Automatic saves happen once, as meant.** The save taken when a session's quality drops was forgotten every few minutes and taken again, in our own data up to 266 times in one session. Each kind is now remembered for the whole session.
- **A stuck background job no longer holds up the rest.** One job that kept failing could block everything queued behind it, savings included, and keep a processor core busy. The others now run, retries slow down, and a job still failing after a day is set aside with its reason.
- **Savings features that cost more than they save pause themselves.** Loading tools later, shorter server guides and shorter skills each stop for a while when your last 30 days show a loss, and try again later.
- **Your choices survive bad timing.** Turning Token Optimizer off at the moment it saves its settings now sticks, and clearing the dashboard choice reports a failure instead of claiming success.
- **OpenCode keeps your newest history when it moves to the new folder.** If the move was cut short, the latest entries could be lost. It is now repeated in full.
- **Prices follow the calendar.** GPT-5.6 Sol cost less from August 21 to November 30. Usage from those days now keeps that price, and usage before and after it the standard one, in every tool. Twelve other prices are up to date too.
- **Checking one tool in the fleet audit keeps the findings of the others.**
- **More fixes for rare timing problems and damaged files.** We mapped every file and table we keep and closed each gap we found: 42 in all, each with a test. A new check fails when something we save is missing from the maps.

## [5.13.90] - 2026-12-24

- **The Savings page stays whole.** In 5.13.89, a page renewed by itself after a session lost its savings story: no heading, no tokens for the last 30 days, and dollars before our own costs were taken off. It now shows the same page and the same numbers as one you build yourself.
- **The weekly limit card is back.** In 5.13.89, a single token without a known price hid how much longer your weekly limit lasts. Such tokens are left out, and the card says so. If our costs are higher than the savings, the card still stays away.
- **One number for what you saved.** The Savings page shows what you saved since you installed, in the last 30 days, and the tokens kept out of context. What Token Optimizer itself costs is still taken off, and no longer listed as an amount of its own.

## [5.13.89] - 2026-12-23

- **More of your savings are counted.** On the same 30 days of our own data, the savings after our own costs went from $76 to about $425. About $378 of that is the new line for compacting earlier, explained below, and it is an estimate; without that line it is about $48, because our own notes are now taken off. Before our own costs, and without that line, the savings went from $76 to $97. Smaller setup went from $26 to $51, because it now counts at the price really paid when it is written to the cache and again in every later request. Continuing a session from a short summary went from $17 to $21. The dashboard shows what was saved, what Token Optimizer itself cost, and what stays.
- **Compacting earlier now counts, for everyone who did it on our advice.** If you made Claude Code compact earlier with our button, the saving now appears on the dashboard by itself; before, it only appeared after you ran `savings` in a terminal. It counts until your old limit would have compacted too, with the extra summaries and re-reading taken off, and sessions that lose count in full. It is an estimate, and we book the careful end. If you changed the limit by hand on our advice, `measure.py autocompact-advice --record-earlier` finds the change in your own sessions, shows it, and counts it once you confirm. The offer to compact at 400K, its button and its undo now also work when `CLAUDE_CODE_AUTO_COMPACT_WINDOW` is set in your settings file; one set in your shell stays untouched. In our own data, going from 500K to 300K comes to about $375 in 29 days. A few long sessions carry most of that, so your amount will differ, and it is $0 if you never changed the limit.
- **Older resumed sessions count.** Sessions continued from our summary between June and August were missing from the total since install, because the search only knew today's wording. Every wording we ever shipped is recognised now, and older notes of ours are charged the same way. In our own data that adds about $309 to the savings since install, or about $280 after what those older notes cost.
- **Less sent with every request.** In Claude Code, built-in tools you hardly use load only when they are needed, and guides of MCP servers you rarely touch arrive in short form until you use them. Both follow your own last 30 days, count what they save, and have an off switch. A shell startup error that repeats with every command is shown to Claude once, then as one short line.
- **Our own notes got much shorter.** After a compaction, Claude Code gets only what its own summary left out: rules you stated, open requirements, errors nobody confirmed as fixed, and the commands and checks that ran. Our old recovery note averaged about 1,260 tokens and was read again with every later request. In a replay of 1,313 of our own compactions that drops to about 470 on average. A much shorter note left out commands and checks that Claude Opus 5.6 often used again, so those stay in. Everything else stays in the checkpoint on your disk. Token Optimizer also no longer adds notes to pictures and PDFs, and no longer brings up an earlier session unasked. Asking to continue earlier work is unchanged, and `TOKEN_OPTIMIZER_PRIOR_SESSION_HINTS=1` turns the hints back on. Other tools keep the longer recovery note.
- **Savings from open sessions count.** A session that stays open is counted while you work, not only after it ends, and on a very long history every counting pass now moves forward.
- **Prices for more model names.** Gemini and GPT names with an effort level, such as gemini-4-neon-medium, have a price, and Antigravity sessions on Gemini 4 no longer show $0. That is what those sessions cost, not a saving. Sessions that name only "Gemini Neon", without a version, still have no price.
- **OpenClaw shows its tokens again.** Sessions that record usage under OpenClaw's own names no longer show zero tokens and zero cost, and an hour-long cache write has its own price. The context level, the quality score and the hint to start fresh now work for these sessions too (#384, #393).
- **Older conversations stay as they were.** If you reopened a conversation from before an update, our Claude Code mod could shorten tool lists and guides in it that Claude had already read. That can cost the cache and Claude's earlier thinking. Such a conversation now keeps them as they were until its next compaction.
- **Keep-warm now really pings.** It was on before, but priced each ping far too high and almost never sent one. When you pause a big session in the terminal or the desktop app, one small request before the hour is up keeps the prompt cache alive. It pings only when your own history says it pays, at most 8 times a day, and every ping counts as a cost on your dashboard. A ping that didn't keep the cache still counts in full as a cost, and it stops keep-warm for that session, and for that model for a week if it happens in a second session. If you said no before, it stays off.
- **Sessions share more of the prompt cache.** The list of skills, agents and servers that opens every session is reused when you open another one within the hour and nothing on it changed, and Claude Code's prompt suggestions pause when you never take them.
- **Faster hooks.** On macOS and Linux a small background process keeps our code loaded, so hooks answer sooner. It leaves after 30 idle minutes. Trouble while a hook starts, such as an update replacing files, no longer blocks a tool. At most four of these processes stay around, and if one hangs, one hook waits about 0.3 seconds and the next ones go around it.
- **Savings after costs.** What Token Optimizer itself adds to your sessions is now taken off your savings. If the costs are higher than the savings, you see 0, never a minus. Moving to pricier models counts as neither a saving nor a loss. Cache prices come from each model's own price card, a session counted while it was open is brought up to date, and savings booked by mistake are taken out once when you update.
- **Cached tokens count at what they really cost.** Setup text you trimmed now counts at the cache-write price in each request that is shown to have written it, and at the cache-read price in every later one. Before, all of it counted as reads. Subagents and sessions started by another tool now count too, from the point where their own transcript shows the shorter agent list. Sessions that never got that list, or list only the agents Claude Code brings along, no longer count as saving on it. When you continue an earlier session from our short summary, the first request counts once, no longer twice, and a rewrite after a long pause counts at the write price. Savings booked before their model had a price get it by themselves the next time the dashboard is built. A session that is stored on your disk more than once counts once. Results from the first versions, before May 2026, count only if the text Claude received ends in our note with the original size. Before, our words were enough, even inside a file you had edited. Reads that we block count in every later request until the next compaction. For tools and server guides that are loaded only when needed, the first write counts at its real, higher price.
- **What our notes cost is counted everywhere.** The notes we add are charged in every session, subagents and sessions started by another tool included, at the price that session really pays and every time they are read again. That charge stays when an old transcript is deleted. One thing is not charged yet: the short guidance Claude Code gets from us before a compaction, at most 2,500 characters each time. If your 30-day amount falls below $60, the short savings line names tokens instead of dollars.
- **The dashboard stays put.** An older version no longer replaces a newer dashboard, and one that is only slow to answer is left running. Sessions opened before this update still carry the old code: restart them once.
- **Background workers end on time.** The worker that saves a finished session now has a time limit and no longer stays around for as long as you work.
- **The dashboard opens at once.** `dashboard` opens your last page right away, in under a second with our own very large history. The page says that it is being renewed and switches to the new numbers by itself. With nothing new to count, renewing took about 35 to 60 seconds there; after a busy day it takes longer. The first renewal after this update takes longer, once, because every saving and every cost is checked again: about 15 minutes in the background on that very large history.
- **Background builds keep your computer cool.** A build nobody is waiting for rests between files. If a large history needs more than 25 minutes, it goes on 15 minutes later instead of the next day, at most four rounds in 24 hours. A report you start in a terminal takes no rests for its first ten minutes of computing time.
- **The right compaction limit (#396).** Since 2.1.334, Claude Code gives current 1M models a 400K window unless you set one, and compacts at about 367K. The desktop band and the status line now count against that window: 320K tokens show as 80%, not 32%. If compaction is off, or a session is already past 400K, you see Claude Code's own number. `CLAUDE_CODE_AUTO_COMPACT_WINDOW=400k` is now read as 400K, not as 100K. Thanks @RobinDeBockAccurat.
- **Repeated tool calls always run.** A repeated MCP call is never refused. If the answer is identical, Claude gets a short pointer to it, and after a rewind the full answer again.
- **Safer cleanup and upgrades.** Cleanup touches only what you approved, undo restores only what was changed, a status line you set up yourself is never replaced, the setting that keeps your transcripts longer is written once and stays away if you remove it, and updating from 5.13.88 keeps every session and savings row.
- **Private things stay private.** The dashboard's list of costly prompts could show a password or key you had typed into a prompt, in a file on your own computer. It is now removed before anything is saved. The history database is readable only by you, and the privacy page says exactly what is stored and for how long.
- **The npm package has every part of the dashboard.** Several cards were missing there.
- **Hooks no longer crash or skip on Windows.** When the app kept its input open, a hook could end with an error or do nothing. It now reads the message that arrived.
- **Grok on Windows: output shortening is off.** It was written for Mac and Linux shells, and in PowerShell it could make simple commands such as `git status` fail. Grok with Git Bash loses the shortening too, for now.
- **For long sessions with big skills, off by default.** After a compaction, long skill texts can come back in short form. Turn it on with `TOKEN_OPTIMIZER_SKILL_BODIES=1`.
- **Stricter where there was no proof.** Results counted twice or never shown to be shorter, screenshots booked as shortened, and two estimates without proof no longer count, and our own notes are now taken off. Depending on your history, your total can go up or down once; the reason is on the page. After the update your sessions are counted again; until that is done, the total says so.

## [5.13.88] - 2026-12-17

- **A desktop band that fits any window.** The Claude Desktop band was redesigned: gauges and buttons rearrange to the window width, the 5-hour and weekly limits show again and survive a restart, Keep warm is a visible button, and explanations open on click, one at a time (#391, thanks @freyandere). Nothing is clipped at normal widths any more, and the savings line shortens itself instead of cutting off "Dashboard". The size button is gone, so `TOKEN_OPTIMIZER_STATUS_BAR_SIZE=slim` no longer changes the desktop band.
- **Your first prompt never times out on a huge session.** The prompt hook now stops its quality scan in time instead of running into Claude Code's 20-second limit on very large transcripts (#378, thanks @WingedGuardian for the measurements). When more than 48 MB of transcript has been added since the last score, the prompt hook leaves the score as it is and a later tool call or the next session start updates it; `TOKEN_OPTIMIZER_UPS_SCAN_MAX_BYTES` changes the limit.
- **Hermes shows real costs and live skill use.** Hermes sessions now store their cost, so the dashboard and before/after savings stop reading $0 (#379, thanks @kangmaolin1953-eng), and Usage Trends counts skills loaded in sessions that are still open (#386).
- **OpenClaw compression works again.** In-session compression matches OpenClaw's own tool names, and the session scan reads OpenClaw's new SQLite storage (#384).
- **Clearer advice and checks.** The routing block now names Claude Code's effort control, not a "thinking budget" (#381), and the Hermes doctor on Windows recognises a correctly recorded home folder (#372).

## [5.13.87] - 2026-12-02

- **Pilot reports show your weekly limit gain from day one.** Newer installs now see how many extra hours of work fit in every weekly limit, the same figure as the dashboard card, instead of "not measured yet".
- **Quality score after the first reply.** In a new Claude Code session the status line shows the quality score after your first message instead of the second (#377).

## [5.13.86] - 2026-12-02

- **See how much longer your weekly limit lasts.** A new dashboard card turns everything Token Optimizer saved since install into extra hours of work in every weekly limit, with your week now next to the same week without it.
- **Come back to a warm session.** In Claude Code, keep-warm now runs on its own after one notice. Subscriptions pay no dollars for it; on API billing a $3 daily budget, checked before every ping, keeps it small. Off any time: `measure.py keepwarm-decide set off`.
- **One command shows what to change and what it saves.** `/token-optimizer:next` lists each safe change once, the status line shows when your prompt cache expires (#371), and the savings chip can be switched off (#370).
- **Savings that hold their value.** Counted savings keep the price of their own day, so a later price change doesn't move them, and each tool counts only its own sessions.
- **More tools, safer paths.** Hermes Desktop bar (experimental, opt-in; #352, thanks @giacbiologicbomb), Hermes hook checks (#372, #374), Antigravity restore (#366, thanks @diogojandiroba1) and no console flash when the dashboard scans on Windows (#354, thanks @luysfernnando). Secret-looking paths stay hidden.

## [5.13.85] - 2026-11-29

- **Capacity gain, front and center.** The top savings card now shows how much more work the same budget covers, as a big number right under your savings.

## [5.13.84] - 2026-11-29

- **Capacity gain on your dashboard.** The Saved since install card now shows how much more work the same budget covers.
- **One command for your pilot numbers.** `/token-optimizer:pilot-report` shows capacity gain, savings since install and the last 7 days.
- **The dashboard stays fresh on busy machines.** Automatic rebuilds now finish even when they take longer than 20 seconds.

## [5.13.83] - 2026-11-29

- **Hover cards read clearly in every desktop theme.** The card now takes the app's own colours, so its words show up in light and dark mode (#367, thanks @gamerpaddy).
- **No more stray popup over Clawd.** Pointing at the status bar no longer pops up a second Clawd.

## [5.13.82] - 2026-11-29

- **Fair before-and-after savings on every runtime.** Both sides of the comparison are priced on today's prices for the same model family, so a model upgrade or a vendor price cut never counts as a saving or a loss. Codex and Gemini generations compare like for like.
- **Quality averages count real scores only.** Sessions a runtime couldn't score are stored as unknown instead of a perfect 100, so Codex, Antigravity and every other runtime report the quality you actually had (#360).
- **Pilot report numbers line up.** Routing savings use matching windows, capacity reads on a 30-day footing, and checkpoint restores that earned no credit no longer count as credit.
- **Edits go through after a smart re-read.** When Token Optimizer sends only the changed lines of a file, the next full read now reaches Claude Code, so Edit is never refused, and your savings count only what was really saved (#362).
- **Codex and Antigravity, tidier.** Codex shows the right version and logs every Stop checkpoint (#357, #358), and Antigravity on Windows no longer registers a shell hook that never ran there (#351).
- **The desktop status bar fits any window.** In a narrow window whole marks and the savings chip move down a line instead of splitting "5 hours" or running off the edge (#356). Hover cards read clearly in dark mode, `TOKEN_OPTIMIZER_STATUS_BAR_CARDS=0` turns them off (#367), and the savings chip looks right in dark mode too (#355, thanks @HomardetFred).

## [5.13.81] - 2026-11-25

- **Antigravity shell commands work again.** Token Optimizer's hook no longer blocks `run_command` in Antigravity, on every platform and permission mode (#350).
- **Antigravity doctor catches it.** `antigravity-doctor` now fails a hook reply Antigravity would treat as a block, instead of passing it.
- **Faster dashboard builds.** Rebuilding the dashboard skips transcripts that can't change this week's numbers and reads each one only once per build. Big histories rebuild much faster, with identical results.

## [5.13.80] - 2026-11-24

- **Dashboard stays light on big histories.** Rebuilding the dashboard no longer loads your whole transcript history into memory. On a 17 GB history it now peaks near 0.6 GB instead of running past 11 GB and filling swap.
- **Background rebuild pauses reliably on Windows.** After a rebuild hits its limit, it now always waits before trying again.

## [5.13.79] - 2026-11-24

- **No more runaway dashboard rebuilds.** The background rebuild after an update now runs at low priority, stops itself after 10 minutes or 1.5 GB of memory, and waits a day before trying again. Big histories no longer push your Mac into swap.
- **Compact at 300K, our new recommendation.** On 1M-context models, `/token-optimizer:next` offers compacting at 300K tokens as a one-approval safe saving, with undo.
- **Keep-warm refreshes on time.** Paused sessions refresh close to cache expiry, even during an upgrade or while another session is saving.
- **Faster wrap-up on long transcripts.** Small sessions finish background work sooner.

## [5.13.78] - 2026-11-24

- **Keep-warm holds through upgrades.** Paused sessions stay warm while Token Optimizer updates, even with older sessions still open.
- **Reliable on Windows.** Keep-warm rides out brief file locks, and still never refreshes unless it can confirm your spending limits.

## [5.13.77] - 2026-11-24

- **Keep-warm covers every pause.** A big session stays cached after each reply, not only the first time it goes idle.
- **Steadier under load.** Keep-warm arms reliably even when your Mac is busy or several hooks finish at once.

## [5.13.76] - 2026-11-23

- **See what to do next.** `/token-optimizer:next` shows what you saved and your top actions, ranked by real monthly value.
- **One-yes savings.** `/token-optimizer:apply-safe` cleans up duplicates and unused startup load, with one approval and a full undo.
- **Automatic keep-warm.** Big paused sessions stay cached when a refresh is cheaper than a rebuild, within hard daily limits.
- **Cold-session guard.** Coming back to a big idle session shows the cost first, with fresh start, compact, or continue.
- **A savings total you can trust.** Your since-install number holds steady and only changes through a named correction.

## [5.13.75] - 2026-11-20

- Savings cards for long-time users keep their pre-install model mix: baselines saved before the per-model mix field existed are read correctly again, so routing savings no longer show as $0 for them.
- Test suite runs clean on Windows again.

## [5.13.74] - 2026-11-20

- Savings and capacity are measured against your own 30 days before install, frozen on install day. Every headline number now counts since install.
- Model-routing guidance is on from your first session, and routing savings count your model-mix shift since install, against your own pre-install mix. Opt out of the guidance with `TOKEN_OPTIMIZER_ROUTING=0`.
- Nudges you act on now count: compacting or starting fresh after a status-bar nudge books an estimated saving, priced per request, into the all-in total and the capacity cards.
- The Claude Code mod's Keep warm button shows whenever the cache state can be computed, and every press is recorded. `measure.py mod-action --selftest` checks the path in one command.
- Session health judges activity, not age: a busy orchestrator or outsourcerer delegate running for days is never flagged ZOMBIE, and `kill-stale` only ends sessions Claude Code confirms have been idle past the threshold.
- New `measure.py pilot-report`: a short, paste-ready summary of capacity gained, savings since install and this week, routing status and nudges followed.

## [5.13.73] - 2026-11-16

- The prior-session hint arrives once per session instead of on most prompts. A session that stays on one topic no longer stacks copies of the same pointer in context; compaction or /clear re-arms it, and a different prior session or a stronger match still gets its hint. In the reporter's 20-prompt test, hint tokens dropped from 1,626 to 316 (#339, thanks @luysfernnando).

## [5.13.72] - 2026-11-16

- Your savings number stays on screen: the 30-day figure is counted once for all sessions, new sessions show it at once, and a slow or failed refresh keeps the last good number instead of an error.
- Savings refresh up to 87% faster: the band skips a scan it never showed, so on a large history a refresh takes about 14 s of CPU instead of over 100 s, with the same numbers.
- Failed refreshes back off from one minute up to ten minutes instead of retrying every minute, and the band adds "Last updated ... Will try again later." only after two failures in a row.
- The green savings chip in the Claude Code band now appears when there is a figure worth showing. It was hidden by a mismatch in where the band looked for it.
- Code map costs nothing by default: the session hint is opt-in (`TOKEN_OPTIMIZER_CODEMAP_HINT=1`, about 75 to 81 tokens), indexes cover up to 6,000 files, lookups fall back to a read-only index in sandboxes, and old indexes are cleaned up daily on macOS and Linux.
- Also: docs corrected for savings, command counts, GPT-6 pricing and Cursor; status line and code map pages updated.

## [5.13.71] - 2026-11-12

- See what you saved without opening anything: the Claude Code band and the status line show your savings, and one click opens the Savings page.
- Only numbers worth showing: this week's savings from $20, otherwise the last 30 days from $60 with the tokens kept out of context, otherwise nothing.
- A limits card that answers one question: how much more work fits in your weekly limit compared with your own baseline, and how it was worked out.
- Hover the headline numbers and the band's marks for what they mean and what to do next. Fix buttons on "Still on the table" open the fix.
- Linux and Windows fixes: the status bar no longer stalls on large histories with older SQLite, the first refresh after an upgrade no longer leaves later ones stuck catching up, and busy moments no longer drop a /clear or compaction marker.
- Also: a calmer dashboard with duplicate cards, debug lines and generic advice removed; unused keep-warm proxy code removed; test fixtures no longer look like secrets to scanners.

## [5.13.70] - 2026-11-11

- A Savings page you can read in five seconds: last 30 days, since install, tokens kept out of context, your transformation, and your usage limits as bars. Every figure says if it is measured or estimated and where its "before" came from.
- Parallel sessions stay separate: each compaction restores its own work, and busy moments queue tracking writes instead of dropping them.
- Keep warm, Clean up and Start fresh from the Claude Code mod now count in your savings, with their costs booked too.
- Your transformation is priced at the models you actually use, so this figure changes after upgrading, in either direction.
- Settings backup never stores secrets: `env`, key helpers, MCP `env`/`headers` and anything that looks like a credential are left out, old copies are scrubbed, and every restore is announced (`TOKEN_OPTIMIZER_SETTINGS_HEAL=0` turns it off).
- Also: error lines in chained commands always reach the model; an honest context-quality score; "so far" labels while history updates after an upgrade; restores counted again; keep-warm accounting ships with automatic pings paused until they prove net savings.

## [5.13.69] - 2026-11-09

- Weekly savings stay whole when a few old transcripts were cleaned up (coverage shown), a partial count is labelled as one, and the savings report names its real period instead of "/mo".
- Cursor adds re-read warnings, checkpoints, quality, coaching and fleet audit (beta). Counts use Cursor data where available; estimates are labelled. Read blocking is off by default pending live verification.
- Dashboard history is easier to explore with 90-day, 180-day and All ranges, a remembered choice and on-demand full history when served locally.
- Dashboard opens reliably when Claude runs it and reports interrupted builds instead of silently skipping them.
- Search keeps every match when a saved copy cannot be made, and previews say exactly what was omitted (#334).
- Cursor hooks work on Windows by skipping a POSIX-only file call; `install.sh --cursor` honors `--home`.

## [5.13.68] - 2026-11-07

- Your own hooks are safe: repair, cleanup and uninstall only touch hooks Token Optimizer can prove it wrote, even when yours share our script names.
- Custom command filters now work on Copilot, Cursor and Grok, and keep working on Antigravity and Devin with Python 3.9 and 3.10.
- Codex hooks are tracked per entry and upgrade cleanly on Windows, and their tracking file lives in Codex's own folder, not your repo.
- Doctor hides likely secrets in hook commands and only flags hooks that really look like ours.
- The desktop band can show times in 12 or 24 hour format.

## [5.13.67] - 2026-11-07

- Python 3.9 and 3.10 are fully supported again: custom command filters and Codex config load there, and CI now tests both.
- Hooks start faster: Bash calls no longer wait on a silent no-op hook, and users with no custom filter rules skip filter parsing entirely.
- Custom command filters never compress destructive commands, even when a user rule matches them.
- Hook cleanup in settings.json only removes hooks Token Optimizer can prove it wrote, so other tools' hooks stay put.
- Verified installs work on older git, and a failed update returns you to the branch you started on.
- Steadier data: the read cache stays correct after /clear, keep-warm sends one ping instead of duplicates, and Antigravity copes with a read-only data folder.

## [5.13.66] - 2026-11-06

- Token Optimizer's engine is now split into smaller modules, so it loads faster and is easier to keep reliable. Same results, same savings.

## [5.13.65] - 2026-11-06

- Fixes the desktop band failing to load after 5.13.64 ("Export named 'COMPACT_HEAVY' not found"). The quality card now appears only when quality is low or recovery after a compaction needs attention (#307).

## [5.13.64] - 2026-11-05

- A truer "more work per token" figure. Usage is now dated by the day it actually happened, not by when a session file was last touched, so old sessions no longer pile into this month and drag the number down. Upgrading re-dates your history once; the change is reversible and figures are labelled as estimates.
- One routing number everywhere. The plan card, Savings tab and "Your transformation" all use the same model-routing math, and say plainly when part of your usage can't be compared (Cursor totals, older history).
- Measured means measured. Checkpoint restores, lean resumes, loop warnings and hint-follow credits are shown as estimates on every surface, including OpenCode and OpenClaw, whose totals now add these estimates and can read higher. Fresh-session nudges show savings per turn and when they pay back.
- Compactions no longer cost you quality points. Long sessions that compact normally stay green; recovery after a compaction is tracked quietly while it is calibrated. Size suggestions only appear above 300K tokens of live context, so 200K windows never see them.
- Richer checkpoints. Each checkpoint keeps your goal, constraints, files changed, checks run, dead ends and the next step, and resume picks the latest valid one instead of an older, longer one.
- Read just the part you need. `expand` takes line ranges, character ranges and search matches with surrounding context, prints the command for the next window, and only charges what it returns. Search now covers the whole archived output.
- Windows: MEMORY.md is charged to the right project, skill docs use a Windows-safe Python, and the MCP estimate includes server instructions and honours enabled/disabled project servers (#301).
- No more repeated resume block on every subagent notification: harness prompts are ignored and an identical block is injected once per session (#303).
- Cursor and Antigravity dashboards no longer show Claude-only rows or controls (#300).
- Same rules everywhere: Claude Code, Codex, Cowork, OpenClaw (2.4.26), OpenCode (1.2.2) and the VS Code companion (0.1.19). How every number is measured: `docs/METHODOLOGY.md`.

## [5.13.63] - 2026-11-01

- One monthly savings number. Logged savings, routing you actually used, repeat reads avoided and estimates are added up once, with nothing counted twice. The CLI and dashboard show the same figure.
- Your total since install. The dashboard and CLI show everything saved since you installed, using the same four parts as the monthly number. After updating, a one-time background pass re-reads your history; figures say "so far" until it finishes.
- Usage counted once. A request that streams or replays across sessions is counted a single time, so token totals and costs match what you used.
- A realistic "money on the table" card. The model-routing "what if" assumes about 20% of Opus work could move to a cheaper model, looks only at new input and output, and sits outside your total. When two ways of estimating disagree, the dashboard says so instead of showing a headline number.
- Full files after /clear. After /clear or compaction, the first Read returns the full file again (#295).
- Antigravity, Cursor and Grok install on native Windows. Hook commands now use a form PowerShell and cmd.exe both run, instead of the installer refusing (#296).
- Antigravity: hooks fire again. Since 5.13.5 the installer pointed them at a temporary folder that no longer existed. Re-run `antigravity-install` once; `antigravity-doctor` now flags the old setup.
- Hermes dashboard shows your real setup: skills from `~/.hermes/skills/`, MCP servers from `config.yaml`, plus SOUL.md and memory, and no longer counts Token Optimizer's own plugin code as context (#298).
- Hermes dashboard labels name Hermes instead of Claude Code, and the CLAUDE.md health card no longer appears there (#297).
- Same rules everywhere: Claude Code, Codex, Cowork, OpenClaw (2.4.25), OpenCode (1.2.1), Hermes (plugin 0.2.2), Pi and the VS Code companion (0.1.18). How every number is measured: `docs/METHODOLOGY.md`.

## [5.13.62] - 2026-11-01

- Up-to-date model prices: gpt-6-astra-law.

## [5.13.61] - 2026-10-31

- Up-to-date model prices: gpt-6-rosalind.

## [5.13.60] - 2026-10-28

- Hermes: with `gateway.multiplex_profiles` (and cron on non-default profiles), each profile's sessions now land in that profile's own dashboard. Checkpoints, saved tool output and the read cache follow the profile too. Re-run `hermes-install` in each profile, then restart Hermes (plugin 0.2.1). Thanks @stusims (#291).
- Hermes: `hermes-doctor` lists every profile and shows whether Token Optimizer is installed, enabled and current there.
- `measure.py hermes-rollup --help` and the other `hermes-*` commands now print usage instead of running.
- Usage trends say which figures include cache reads, so "Avg tokens/session" and "Model mix" no longer look contradictory.

## [5.13.59] - 2026-10-28

- Codex on Windows: hook commands now run under PowerShell, which is the shell Codex uses for hooks, as well as cmd.exe. The 5.13.57 command only worked under cmd.exe, so hooks still failed with "hook exited with code 1". Any Token Optimizer command rewrites existing hooks to the new form; restart Codex afterwards, and approve the Token Optimizer entries if Codex asks you to review the changed hooks. Paths with `$`, a backtick, `%` or `!` (for example in your Windows user name) work too. If Python itself sits in such a folder, `codex-doctor` tells you exactly what to change. Thanks @porkmagus (#278).
- Codex: the Stop hook passes its session id to the background checkpoint job, and no longer saves an anonymous "unknown" checkpoint when the host sent no session id. `codex-doctor` shows which fields the Stop hook received (names only, never values).
- Codex: the Stop hook finds your session's transcript from the session id alone, and never saves an empty "No transcript data available" checkpoint. `codex-doctor` says why a checkpoint was skipped.
- Codex on Windows: the automatic hook repair also updates the launcher it relies on, so quiet hooks stay quiet after the repair, and a folder name containing `&&` no longer makes it rewrite your hooks and ask for a Codex restart on every run.
- Codex on Windows: hooks installed from a development checkout run under PowerShell too.
- GitHub Copilot CLI on Windows: hooks now fire. The installer only wrote the Linux and macOS form, which Copilot skips on Windows.
- Claude Code on Windows: after a plugin update replaces the version a session started with, hooks find the new version instead of quietly doing nothing until a restart.
- Claude Code on Windows: smart compaction and quality bar hooks use your real Python instead of `python3`, which Git Bash often lacks.
- Windows: hooks accept Python installed by conda, Scoop or uv in their default folders.
- Windows: the dashboard background service starts when your user folder has accented letters.
- Windows: sessions collected by older versions now show under the right tool (Claude Code or Codex) in the dashboard.
- Automatic price releases now reach npm too.
- Windows: `purge --force` stops the dashboard service before deleting its files, and background locks no longer mistake a running process for a dead one.

- GitHub Copilot CLI: the `preToolUse` hook loads again. `copilot-install` wrote its matcher in a form Copilot rejects, so Copilot skipped the hook and bash output was never compressed. Re-run `copilot-install` once to pick up the fix. `copilot-doctor` now reports a hook config whose matcher Copilot would skip instead of showing it as OK. Thanks @imabusyman (#284).
- GitHub Copilot CLI: the end-of-session rollup, dashboard refresh and in-flight tally cleanup run again. `copilot-install` registered them under a `stop` event that Copilot does not have, so they never fired. They now run on `sessionEnd`. Re-run `copilot-install` once to switch. Session cleanup no longer depends on the refresh being available. `copilot-doctor` warns while the old entry is present or the bridge cannot find `measure.py`, and no longer crashes on a malformed hook file.
- Context fill no longer reads about double on turns that call the advisor tool. Token Optimizer now sizes the context from the last executor request, the same number Claude Code shows, so checkpoints, nudges and the status line stop firing early. Thanks @Buttermilkplug (#287).
- Checkpoints and session topics now keep your real task instead of harness text such as meta notes, the `/compact` wrapper or a resume prompt. Thanks @Buttermilkplug (#288).
- Advisor tool sessions: the tokens the advisor model uses are now counted in your costs and priced at the advisor model's own rate. Before, they were left out of the total.
- Keep-warm history and the cache-expiry waste check now size advisor turns by their real context, so a paid cache rewrite after a long pause is no longer missed.
- Checkpoints and session topics no longer pick up "Request interrupted by user", cut-off notices, a bare `/model`, `/context` or `/exit`, or a leading system reminder as your current task.
- Codex: injected AGENTS.md instructions, environment context and interrupted-turn markers no longer show up as your session topic or current task.
- The most expensive prompts list now shows only prompts you typed, not compact summaries or command notes.
- Session message counts no longer include notes Claude Code writes on its own, only messages from you and replies.
- OpenClaw: older Claude Code style logs no longer take a system note as their session topic.

- Session topics and resume matching now keep short words in Chinese, Japanese, Korean and other non-Latin scripts, so "continue the 결제 work" finds the right session. Python, OpenClaw and OpenCode apply the same rule. Thanks @dajiaohuang (#279).
- Claude desktop status bar: on managed or Team machines you see at most two "hook was skipped" notices per session instead of four. The notice comes from Claude Code's built-in security guard; the docs explain it. Thanks @asaarela-bw (#281).

- Saved tool results: the `expand` command shown by Codex, Copilot, Cursor, OpenCode, Antigravity, Grok and Devin now names its tool, so it finds the result from any shell. A plain `expand <id>` also looks in every tool's saved results when the id is not in its own.
- A relocated Claude Code config folder (`CLAUDE_CONFIG_DIR`) is now honored by the cache checks, durable memory, the fleet auditor and the `claude` lookup for keep-warm and health, and older dashboard rows from that folder are labeled Claude Code.
- `cleanup` now removes the compact instructions Token Optimizer added and service files left from another operating system, works right after any other Token Optimizer command, and keeps your own compact instructions when you reinstall (#106).
- Running `setup-hook`, `setup-smart-compact` and `setup-quality-bar` one after another no longer fails with "settings.json write was refused".
- Cost-saving suggestions now price advisor turns at the advisor model too.

- Hermes: terminal output is compressed with the same engine Claude Code uses (git, find, tests, builds, logs and more), and the full original stays one command away.
- Hermes: re-reading a file you already read returns a short structure map, and re-reading it after an edit returns only the diff.
- Hermes: large MCP results come back as a preview with the full result saved, and repeating the same MCP call reads the saved copy instead.
- Hermes: a short note appears when the same command keeps failing or returning the same output, so the agent changes approach sooner.
- Hermes: your task, decisions, files and next step are saved as the context fills, right before Hermes compacts, at each turn and at session end, and they come back after a compaction.
- Hermes: a new session can pick up where an earlier one left off. A prompt like "continue the parser work" brings back the matching session.
- Hermes: a short "keep answers focused" note when the context passes 75%, at most three times per session.
- Hermes: skill usage and compression savings now show per session in the dashboard.
- Hermes: Token Optimizer's credential patterns, including your custom ones, now also mask secrets in Hermes's own output and logs.
- Hermes: `/token-optimizer` can show what a past session cost, save a checkpoint now, and print a saved tool result.
- Hermes: a session is now recorded once when it ends instead of after its first turn, so the dashboard shows the whole session, and the context nudge fires at most once per session as intended.
- Hermes: dashboard totals keep growing when the dashboard refreshes while a session is still running, instead of freezing at that moment.
- Hermes: `hermes-doctor` lists every live hook and warns when the installed plugin is older than your checkout. Re-run `install.sh --hermes` to get plugin 0.2.0.
- `measure.py --runtime NAME` now also uses that runtime's data folder, so commands like `expand` find results saved there.

## [5.13.58] - 2026-10-27

- Up-to-date model prices: gpt-6.1-terra.

## [5.13.57] - 2026-10-22

- Codex on Windows: hooks run again instead of failing with "hook exited with code 1" after every tool call and reply. Re-run `codex-install` once to pick up the fix. Thanks @porkmagus for the detailed report (#276).
- Codex: the compact prompt setting now lands at the top of `config.toml`, where Codex reads it. The same `codex-install` run moves one an older version put under a project table.
- Codex: re-running `codex-install` on macOS and Linux replaces its hooks instead of adding a second copy, and uninstall removes them all.
- `codex-doctor` recognizes the current hooks, reads Windows paths correctly, and shows when the Stop hook last ran and what it did.
- Codex reports count each plugin's skills once and credit them to the right plugin, and use the Codex model's own context window.
- The "Remove hardcoded model" tip stays away when a model-routing plugin already picks subagent models. Thanks @Tom0092 (#275).
- New Codex setup guide with a PowerShell path for Windows.

## [5.13.56] - 2026-10-21

- Your own status line stays put when it lives in a folder whose name includes "token-optimizer". Token Optimizer no longer mistakes it for its own, so it won't replace or remove it.

## [5.13.55] - 2026-10-21

- The checkpoint saved right before a compaction is no longer skipped on a busy machine after an update, so the restore brings back your latest work.

## [5.13.54] - 2026-10-21

- The desktop widget's context card now reads "213k of 300k before auto-compact · 21% of the 1M model window" when you've set a smaller auto-compact window, instead of a quality warning the score doesn't agree with. Thanks @NehoraiHadad (#270).
- Windows session starts skip the Task Scheduler check on a healthy install, so starting a session is a little quicker.
- Very large tool results (several MB) are archived reliably on a busy machine instead of sometimes being skipped.
- On Windows and Linux, turning the dashboard back on after `setup-daemon --uninstall` works again.

## [5.13.53] - 2026-10-20

- Windows desktop app sessions find their own project again, instead of borrowing the most recently touched one, so costs and baselines stay with the right project (#265).
- A session's model is read from its own transcript, wherever that lives.

## [5.13.52] - 2026-10-20

- Context fill reads like your own meter: with a smaller auto-compact window, Claude now sees "38% of 1M window (auto-compact at 500k, 76% of the way there)" instead of a bare 76%, so it stops calling a half-empty session full.
- Session cost examples in the docs and help text use neutral sample names.

## [5.13.51] - 2026-10-19

- Ask what any session cost in plain words ("the Garden session yesterday") and get a priced answer.
- Codex and Claude Code side by side stay separate: a Codex session no longer writes its data into Claude Code's folder or changes Claude Code's status line.
- Codex now saves checkpoints at Stop and before compaction, and its hooks keep working after a plugin update mid-session.
- After a compact, Claude gets back your real task instead of the compaction summary.
- Windows desktops no longer query Task Scheduler on every session start.
- Hook time limits are enforced again, so a stuck hook can't hang your session.
- Copilot, Cursor, Antigravity and Grok installs ship every file their hooks need, including the full secret-redaction list.
- Desktop Clean up says "Cleaned up." only when the compact really happened, and shows Claude Code's reason when it didn't, in any language (#207).
- Fleet reports warn instead of showing a silent zero, and an unknown system name is an error.
- The before-compact checkpoint is faster on big conversations.
- Hooks keep their compiled-code cache even when your environment sets `PYTHONDONTWRITEBYTECODE`. Thanks @Rewdzi (#259).
- Windows: hooks no longer time out in the Claude desktop app while Python compiles Token Optimizer for the first time. Thanks @NehoraiHadad (#264).
- Start fresh and the desktop status bar work on Windows when `python` and `python3` are Microsoft Store shortcuts. Thanks @Flurry2005 (#261).
- Desktop: Token Optimizer's band no longer hides other plugins' bands above the prompt. Thanks @jfrankelp (#263).
- The cloud setup works on a minimal PATH and when generated on a Windows machine.

## [5.13.50] - 2026-10-19

- Token Optimizer now runs in Claude Code cloud sessions with the same savings as on your desktop: paste one setup script into your cloud environment and every session, in every repo, gets the full plugin. `measure.py cloud-setup-script` prints it; `measure.py cloud-doctor` checks it.
- Claude Code cloud sessions are recognised as cloud, not Cowork, so reports show the right labels and advice.
- In the cloud, background work that can't help there (dashboard service, keep-warm, status bar setup) is skipped and stats are saved before the session ends.
- Re-reading a file after the conversation was compacted now returns the file instead of "already in context".
- A warning that could slip into Claude's context and break file-read hooks now goes to the log.

## [5.13.49] - 2026-10-17

- Hooks finish sooner on macOS and Linux: the hook runner now wakes the moment a hook is done instead of polling for it. In our tests each hook, on every tool call and prompt, finished 25-80 ms faster.
- Parallel Claude Code sessions no longer evict each other's process-scan cache, so fewer hooks pay for a fresh `ps` scan.
- On Windows the before-compact checkpoint is written again. The save now has 15 s instead of 2.5 s, so after a compact you get today's checkpoint, not an older one. Thanks @Rewdzi (#253).

## [5.13.48] - 2026-10-16

- Tool-call fatigue warnings now scale with the real context window: a 1M session warns at 202 calls and goes critical at 324, instead of the 200K values of 25 and 40.
- The desktop status bar and Full dashboard work on non-English Windows: the Microsoft Store python alias is detected by its exit code, in any language.
- The context hint names the window it measured against: `Context 87% (of 600k compact window, 53% of 1M model window)` when autoCompactWindow is set.
- The README platform icons are one size on every screen, with their names built in, and the row wraps cleanly on phones.
- A new import guard keeps the tool-call thresholds from silently falling back to 200K values again.

## [5.13.47] - 2026-10-16

- Up-to-date model prices: gpt-5.5-cyber-preview.

## [5.13.46] - 2026-10-15

- `git log` output now compresses: for the default format, every commit becomes one line (10-character hash, date, author name, subject), with bodies, trailers and author emails condensed to counts and Co-authored-by names kept. `git log -60` on this repo drops from about 6,100 to 2,300 estimated tokens, so the automatic Devin path now delivers it compressed instead of raw. A commit cut off by `| head` is listed as truncated instead of guessed. Every other shape is delivered exactly as git printed it: `--oneline`, `--format`, `--pretty`, `-z`, `--porcelain`, `--show-signature`, `--stat`, `--name-status`, `--name-only`, `--numstat`, `--graph`, `-p`, `-L` and output that does not parse cleanly.
- `find` path lists now compress: grouped by directory with every name kept for small directories and a count, type breakdown and example names for larger ones. In a full-tree listing the `.git`, `node_modules` and `__pycache__` trees collapse to a count with examples; they are never collapsed when the find root is inside them or the command is a `-name`/`-path` search. The total path count is always stated and absolute roots keep their real prefix. `find . -type f` on this repo drops from about 23,700 to 4,000 estimated tokens.
- Summaries apply only when `find` or `git log` is the command, or is followed only by `head`, `tail` or `sort` (through `|` or `|&`, with or without spaces). Pipelines through `cut`, `uniq`, `xargs`, `awk`, `sed` and similar, `find` with `-print0`, `-printf`, `-exec`, `-delete`, `-ls` or `-fprint`, error lines, names containing newlines or other ambiguous separators, and lists over 50,000 paths are delivered untouched. Failed commands still pass raw.
- Claude Code and Devin recover the full original exactly as before (archive pointer and capture ID).
- Devin automatic mode is steadier under load: when many commands finished at once, a compressed result could miss the cleanup list and stay on disk until `uninstall --purge`. Checks of Token Optimizer's own state files now run under the same lock their writers hold, a failed capture preparation leaves nothing behind, and a cleanup failure is reported instead of swallowed.
- While an install, refresh or uninstall is running, Devin hooks wait at most 2 seconds for it, then let the command run normally without compression; nothing hangs.

## [5.13.45] - 2026-10-14

- New for Devin CLI and Devin Desktop's agent: automatic mode. `bash install.sh --devin --auto` wires two hooks into the `hooks` key of `~/.config/devin/config.json`, so large command output is compressed in interactive sessions and `devin -p` with no new prompts. `bash install.sh --devin` alone stays manual-only (the `/token-optimizer-output` skill remains the fallback), `--manual` removes the hooks and keeps the skill, and a plain reinstall keeps the active mode. Restart running Devin sessions after installing.
- Only commands your own Devin allow rules already run without a prompt are compressed; commands Devin asks about still ask. The allow rule must be in your user-level Devin config (`~/.config/devin/config.json` or `config.local.json`); a project's `.devin/` rules can only make it stricter. Commands with unquoted globs, `~` or `#` (`ls *.txt`) run natively, untouched. `git status --short`, `--porcelain` and `-z` run untouched, and failures, stderr and credential-looking output pass through raw.
- Every automatic result carries a capture ID and a recover command that returns the exact original. Automatic captures are kept 7 days or 200 entries.
- `--auto` records your statement that no Devin team or enterprise permission policy applies, because those policies are not stored locally and cannot be checked.
- Uninstall and purge remove only Token Optimizer's own hook entries and keep every other hook and key. A JSONC config with comments is refused; the skill still installs. Mac and Linux only.
- `devin_doctor.py --probe` now proves the round trip (rewrite, one-time approval, other calls still prompt, sizes) and reads Devin's log for loaded global hooks. If Python is upgraded to a new Homebrew versioned path, doctor flags it; rerun the install.
- Measured live on Devin CLI 3000.11.3 (`-p` and interactive) and over ACP with the CLI agent and Desktop's bundled agent (3000.10.48): `grep -rn` on a real repo 5,054 to 1,846 tokens, a `pytest -v` run 4,932 to 1,323 tokens, no new prompts; `docker ps -a` (not in the allow rules) still prompted. As on Claude Code, `git log` and `find` mostly pass through uncompressed. Over ACP, Desktop's tool card shows the wrapper command.

## [5.13.44] - 2026-10-14

- Up-to-date model prices: gemini-4-argon.

## [5.13.43] - 2026-10-14

- Devin Desktop: the `/token-optimizer-output` skill now has install guidance for Desktop's Devin Local agent. Checked on macOS with Devin Desktop 1.126.0: the app's bundled agent listed the skill from the user skills folder and, when it was invoked over the agent's ACP interface, ran prepare, capture, seal and filter, compressed a repetitive output and recovered the original. The Desktop window itself, Linux and Windows were not exercised; native Windows remains unsupported.
- Devin dry-runs now tell the truth: `--dry-run` for install, uninstall and purge refuses, with exit 1 and no writes, in the same unsafe states where the real command refuses.
- Devin purge is all-or-nothing on the states it cannot finish: a directory-shaped state file, a symlinked or loose-mode captures folder, or unchanged adapter files in a read-only folder now refuse before anything is removed, instead of stopping halfway.
- Devin purge now completes after an interrupted update. Files a half-finished refresh wrote are recognised as the adapter's own and removed; a file you edited still stops the purge and is named.
- Devin refusals name the file or folder at fault and how to fix it (the symlink, the pending record, the missing payload file, the loose-mode path with its `chmod`).
- Unsafe optional metrics state (`metrics.db`, its sidecars, `session-salt`) no longer blocks install or readiness on Devin: install and doctor warn and name the file, and doctor reports it as `numeric_state_ok: false`.
- On macOS, an immutable installed file now refuses Devin install, uninstall and purge before anything changes. Elsewhere, uninstall keeps its ownership record when one file cannot be removed, names that file, and finishes on a rerun. Uninstall with nothing installed writes nothing. A foreign folder it would never touch is no longer a reason to refuse.
- Devin doctor reports pending recovery (exit 1, no local probe), warns when the install lock would make install or uninstall refuse, names an unsafe data folder instead of reporting consent as missing, and adds a best-effort Desktop app check from files on disk.

## [5.13.42] - 2026-10-13

- On Devin, `git status --short` output keeps its file names: the `git-status` hint now applies to the long form only, and short or porcelain listings get generic compression.

## [5.13.41] - 2026-10-13

- On Devin, a named format hint is now only trusted when the capture actually looks like that command's output; foreign output like `git log` hinted as `git-status` gets the generic treatment instead of collapsing to a few mislabeled lines.

## [5.13.40] - 2026-10-13

- The Devin output filter now verifies every installed payload file against the install manifest before it can run, and the doctor checks that the whole payload still imports.
- Devin install, refresh and uninstall keep working across home overrides and adapter versions, and purge clears stale install records.
- The Devin installer runs isolated like the rest of the adapter, and the install docs match the doctor and capture cleanup contract.
- On Devin, a wrong or unhelpful format hint no longer loses output: the filter falls back to generic compression, named formats never deliver more bytes than generic, and `git log` output now compresses.
- Colour-highlighted output containing a credential still passes through raw on Devin, even when the colour escapes split the token.

## [5.13.39] - 2026-10-13

- Memory health no longer reports every topic file as orphaned when MEMORY.md is a flat list of links.
- Session health only flags a session as outdated when its version is really older than the installed one.
- Doctor and the Hooks tab now recognise the hooks that plugin installs ship, so Smart Compaction and Session Tracking show as on.
- The desktop status bar finds Python on Windows machines where the Store alias reports a shortened exit code.
- On Codex, the optional command rewrite no longer approves `tree -o`, which writes a file. It now uses the same inspection-only check as every other host.
- On Windows, cleaning up a stale lock no longer fails when several sessions reach for it at once.
- New for Devin CLI: an optional skill you trigger yourself that shrinks large command output, with the original kept privately on your machine and recoverable. No automatic hooks, no permission changes.
- On Codex, quality and state now report the session that asked, and say "unresolved" instead of guessing when Codex provides no thread ID.

## [5.13.38] - 2026-10-12

- Your permission prompts and auto mode checks now apply to every Bash command. Token Optimizer no longer approves any command on your behalf.
- Bash output is still compressed, after the command has run.
- On Cursor, Copilot CLI and Grok, only inspection commands such as `ls`, `git status` and `rg` are compressed before they run.

## [5.13.37] - 2026-10-11

- Slim desktop status bar: one compact line by default, unfold for detail, with a link to the full dashboard.
- Advice from your own usage: the dashboard measures whether a different compact window or a 1 hour subagent cache would pay on your history, and says so either way. Nothing is changed for you.
- Context % you can trust: the desktop bar follows `CLAUDE_CODE_AUTO_COMPACT_WINDOW`, and compaction counts match what happened.
- Lighter and clearer on Windows: hooks start fewer helper processes, the health check counts real sessions only, and printed commands paste into cmd, PowerShell and Git Bash.
- Stronger secret redaction on every platform, including credentials typed in a command, and restored tool results come back intact.
- `kill-stale` only acts when it can prove a session is not the one it runs in, and only on your own sessions.

Thanks to @rexplx, @Reetryyy, @hexsprite and @reach4thelasers for the reports.

## [5.13.36] - 2026-10-08

- Up-to-date model prices: haiku_5_5, sonnet_5_5.

## [5.13.35] - 2026-10-05

- Browser and screenshot tools can be called again with the same input, even when the server's name doesn't say "browser". Clicks, snapshots and screenshots go through.
- Name any other live tools in `TOKEN_OPTIMIZER_LIVE_STATE_TOOLS`, set in your shell or in your settings `env`.

## [5.13.34] - 2026-10-05

- Works with the new OpenCode 2 plugin system, alongside the current one. Thanks to the contributor who built it.
- OpenCode tracking counts compactions and failed steps once each, and stays accurate when events repeat.
- The OpenCode plugin downloads at less than half its old size.

## [5.13.33] - 2026-10-04

- The "start a fresh session" tip shows once per session, as intended, instead of returning on later prompts.
- Clean up in the desktop status bar says when Claude Code skips the compaction, instead of reporting "Cleaned up."

## [5.13.32] - 2026-10-04

- Every session now keeps its own checkpoints, so running several sessions at once no longer clears out the quiet ones. Applies on every platform that saves checkpoints through Token Optimizer's engine.
- The desktop status bar only shows a checkpoint that is still there to restore.
- Passes the stricter plugin check in Claude Code 2.1.289.

## [5.13.31] - 2026-10-04

- The desktop status bar comes alive again: Clawd follows what your session is doing, and the arrow, Clean up, Start fresh and Keep warm respond to a click.

## [5.13.30] - 2026-10-03

- The desktop status bar now comes with Token Optimizer itself: install or update the plugin and it appears above your prompt, nothing extra to add.
- Hide it any time with `TOKEN_OPTIMIZER_STATUS_BAR=0` in your settings `env`.
- Older Claude Code versions keep every Token Optimizer feature and simply skip the bar.

## [5.13.29] - 2026-10-03

- New: a Token Optimizer status bar for the Claude desktop app, as the separate `token-optimizer-desktop` plugin: `/plugin install token-optimizer-desktop@alexgreensh-token-optimizer`.
- Quality, context, cache countdown and both usage limits at a glance, with a one-click Clean up, Start fresh or Keep warm when you need one.
- One more line shows your session, its last checkpoint, and the tokens Token Optimizer saved you in the last 30 days.
- Clawd acts out what your session is doing. Needs Claude Code 2.1.287 or newer; the terminal status line is unchanged.
- The status line now counts compactions the moment they happen.

## [5.13.28] - 2026-09-30

- Up-to-date model prices: gpt-6.1-sol.

## [5.13.27] - 2026-09-29

- Up-to-date model prices: sonnet_5_5.

## [5.13.26] - 2026-09-27

- Keep detached dashboard self-heals single-flight for the entire rebuild, even on large histories, and record the rebuild child's PID.
- Back off repeated Stop-hook dashboard attempts for one hour after a successful background refresh, while retrying promptly after a failed refresh or version upgrade. Fixes #204.
- Keep OpenCode and OpenClaw core dashboard labels aligned with 5.13.26; correct the OpenClaw adapter fallback to its current 2.4.24 package version.

## [5.13.25] - 2026-09-27

- Add opt-in native Pi diagnostics, active-branch usage, local archives, and review-before-use continuity checkpoints.
- Keep OpenCode and OpenClaw core version labels aligned with the release. Fixes #201.
- Protect Pi's local data from shared directories and symlinked files, reject authorization and cookie headers in archives, and keep optional checkpoint failures from interrupting compaction.
- Bound Pi archives to 1,024 files and pin OpenCode's transitive TOML parser to a patched release.
- Reject malformed Cowork telemetry requests, keep concurrent capture records intact, read capture lines with a firm memory bound, skip bad records without blocking later sessions, reject negative or imprecise token counts, and remove stale Cowork copies on the next ingest after a Claude row for the same session arrives. Restrict capture paths, keep captures private, and stop storing authentication headers. Document protected HTTPS ingress for cloud senders.
- Exit with an error when Cowork ingestion writes only some database rows, including in quiet mode.
- Keep Codex hooks working when an optional launcher is missing, validate Cowork collector URLs, and keep test child processes from inheriting host secrets.
- Update docs and VS Code development dependencies to audited versions. Install release CI dependencies without lifecycle scripts.
- Bound VS Code transcript tail reads so opening a long session cannot allocate memory for the entire file.
- Label compact-instruction dry runs as previews.

## [5.13.24] - 2026-09-25

- **Savings report matches the dashboard.** Measured savings, repeat reads avoided, estimates, and one all-in total.
- **Exact rates for repeat reads** on every model, including Opus 5.5 and Fable 5.1.
- **Every number checked against known answers** on each release.

## [5.13.23] - 2026-09-25

- **Full savings in the report.** Measured savings now include the context you no longer re-read on every later turn, often the biggest share.
- **Your own baseline, pinned.** Savings compare against your sessions from before you installed Token Optimizer, and that baseline no longer drifts as old history ages out.
- **Weekly card always shows what was measured.**

## [5.13.22] - 2026-09-25

- **Accurate daily cost.** Each day on the dashboard shows exactly what that day's requests cost, subagents included. Thanks @asaarela-bw (#200).
- **Prices that stay current.** New Claude, OpenAI/Codex and Gemini models are priced automatically with each update. The plugin still makes no network calls.
- **Exact rates for Opus 5.5 and Fable 5.1** in every engine.
- **Clean dashboard launch from OpenCode.** (#199)
- Faster dashboard, tidier logs.

## [5.13.16] - 2026-09-17

- Fix: the Hermes context-fill nudge measured the session-CUMULATIVE input tally instead of the live
  prompt, so it reported a context emergency that did not exist. Every host re-sends the whole
  conversation on each turn, so that sum climbs past the model window regardless of real occupancy:
  on a 129-call Hermes session the cumulative figure reached 1,285,803 against a 1,000,000 window
  ("Context ~100% full ... Grade: F", the percentage being capped at 100) while Hermes itself
  reported 278,545 / 1,000,000 = 28% for the same session. The nudge now uses the prompt the last
  call actually sent -- the full prompt_tokens (fresh input + cache-read + cache-write), since every
  prompt token occupies the window -- and says so in the message ("last request prompt ~N tokens vs
  model window M"). The cumulative tally is unchanged for cost and usage reporting. Regression tests:
  `tests/test_hermes_context_fill_nudge.py` (3 of the 5 original cases fail on the previous code,
  plus a cache-write case so the live figure is not undercounted on a cache-creation turn).

- Fix: Bash cross-turn output dedup and the repeat-command thrash nudge were keyed only by session, so
  a subagent could be told its output was "identical to your previous output", or that a command "has
  run N times this session", for work only the main agent had done. Both are now scoped to session plus
  agent identity: a supplied agent id is treated as an opaque identity (never normalized or merged),
  while a missing, empty, or whitespace-only id falls back to the historical session-only identity so
  the main-agent case is unchanged. The thrash guard's edit-detection reads the shared session activity
  log, so a subagent that edits a file between two identical runs still suppresses the false "stuck in a
  loop" nudge. (issue #189)

- Fix: the Windows hook launcher could select an incomplete or unreadable runtime version. It now admits
  only versioned install dirs whose `run.py` actually opens, choosing the newest that does and skipping
  incomplete, unreadable, or zero-byte candidates before falling back to the baked install. This replaces
  a readability check that was a no-op on Windows and removes a case where an unreadable candidate could
  cause the wrong version to be selected on some Python versions. Argv, stdin, and environment
  forwarding are unchanged. (issue #188)

- Fix: `health` and `kill-stale` found no running sessions when Claude Code is launched by the Claude
  Desktop app under WSL2, because the desktop starts a versioned `ccd-cli` binary rather than a `claude`
  binary, so session detection never matched. Detection now also recognizes the ccd-cli launcher via an
  anchored, version-shaped path match on the process command, which excludes bundled helpers and
  unrelated processes so no false sessions are counted. (issue #192)

## [5.13.15] - 2026-09-16

- Fix: `codex_install.py` no longer emits a base64 `python -c` exec-bootstrap as the Windows hook command on versioned marketplace installs (issue #183). The encoded-exec string trips generic-loader antivirus signatures (SentinelOne flagged it as a Metasploit variant, once per shipped copy of the file), even though the payload was fixed, readable, and decode-auditable. The installer now copies a plain, auditable `windows-launcher.py` next to the versioned install dirs -- a stable path that survives marketplace upgrades -- and bakes a command that invokes it by quoted path with plainly quoted argv. Version resolution (newest semver sibling, fail-open to the baked install, TOKEN_OPTIMIZER_DEBUG-gated resolver log), stdin/argv/env passthrough, legacy-command recognition on reinstall/uninstall, and upgrade trust semantics are unchanged: the command signature now normalizes only the `--baked-root` version leaf, legacy base64 commands compare verbatim so the next install replaces them (the one-time review that ships this fix), and `--decode-launcher` still decodes legacy commands while pointing launcher-file commands at their plain source. Regression coverage: an AV-safe source-string guard (the generator and the launcher never contain or emit `exec(`/base64/bootstrap patterns), launcher install/idempotence/stability tests, cross-platform resolver execution tests, and cmd.exe execution tests on Windows CI.
- Fix: the Codex command-compression shell resolver no longer crashes on unreadable PATH entries. A directory the user cannot stat (e.g. another account's private `~/.cargo/bin` on a shared machine) raised PermissionError out of `_default_shell()` and failed the hook; unreadable entries are now skipped like any other non-match.
- Fix: the generated Windows hook command now force-quotes every path/value token. `list2cmdline` only wraps a token containing whitespace, so a space-free install path carrying a cmd.exe metacharacter (`& | < > ^`) was emitted bare and `cmd` parsed it as a command separator; every token is now quoted (cmd treats those as literal inside quotes). A `%` in the install path remains the one documented, unsupported case.

## [5.13.14] - 2026-09-14

- Fix: the Codex log-index now self-heals on Windows instead of crashing on a locked or corrupt database. The open path closes the broken connection before rebuilding (Windows refuses to unlink an open file, so the rebuild previously reconnected to the same corrupt DB), retries each unlink briefly to ride out transient share locks, and no longer misdiagnoses a merely-locked database as corruption and deletes it out from under a live process. Transient lock contention (concurrent first-opens racing journal-mode/schema setup, a writer mid-commit, or a lock-upgrade deadlock that returns BUSY without consulting the busy handler) now retries on a deadline at both the connect and write-transaction stages instead of surfacing "database is locked" to callers -- follow-up hardening on #175.
- Fix: the release installable check no longer races the signing workflow. A fresh release missing CHECKSUMS.sha256 is polled through the signing grace window (measured from published_at) instead of failing instantly -- v5.13.13's check ran at publish+2s while the asset landed ~20s later. An old unsigned release still fails immediately.
- Fix: Codex hooks on native Windows failed with "hook exited with code 1" on versioned marketplace installs. The generated cmd.exe command assigned TOKEN_OPTIMIZER_RUNTIME_ROOT inside a `for /f` loop and read it back with `!TOKEN_OPTIMIZER_RUNTIME_ROOT!` on the same line; cmd parses a /C line once and `setlocal EnableDelayedExpansion` only applies from the next line, so Python received the literal placeholder path. The runner path is now built from the FOR variable `%R` inside the do-body, and the version resolver always prints one directory (newest semver install, else the baked install) so the fallback still runs. Regression tests execute the generated command through `%COMSPEC% /D /C` with spaces in the install path. Reinstall and uninstall now also recognize those broken commands: they carry no `token-optimizer/scripts` path marker (backslash install paths and `hooks/<name>_runner.py` args), so `_is_token_optimizer_group` additionally matches the full signature of our generated command -- the quoted `TOKEN_OPTIMIZER_RUNTIME_ROOT=` assignment together with our `hooks\run.py` runner invocation under a token-optimizer path (or via our own FOR/delayed-expansion variable) -- so a user's own hook that merely references the env var is never swept up. When the version resolver falls back to the baked install it now appends a line to `token-optimizer-codex-resolver.log` next to the version dirs if `TOKEN_OPTIMIZER_DEBUG` is set, making the previously silent fallback observable.

- Fix: the token-saving hooks now reach every supported harness. Codex, Cowork, and manual installs get the same savings as Claude Code -- startup diagnostics stay out of the model's context, and the command-failure and long-output nudges reach the model through each host's supported channel.
- Fix: SessionStart no longer adds anything to the model's context. Startup diagnostics (health checks, dashboard setup, daemon status) now write to a local log file instead of stdout/stderr, both of which the host captures into the session context. Sessions begin at their true baseline, so the token savings start on the first turn.
- Add: burn nudge. When the same command fails 3 times in a row with different output, a nudge suggests changing approach instead of re-running. Catches the edit-compile-fail cycle that the existing identical-output streak guard cannot see. Tunable with `TOKEN_OPTIMIZER_FAIL_STREAK_THRESHOLD` (default `3`).
- Add: inline-script repeat nudge. When a command with a heredoc body >= 300 chars has been run 8 times in a session, a nudge suggests saving the script to a file and running that instead, so the body is not re-sent as input tokens every turn. Tunable with `TOKEN_OPTIMIZER_INLINE_SCRIPT_THRESHOLD` (default `8`).

## [5.13.13] - 2026-09-14

- Add: first-class Codex support, extracted and hardened from external PR #175 by @dormancygrace. Codex sessions get real model pricing (gpt-6-astra, gpt-5.6-sol) through a versioned model catalog, delta-based token accounting that stops the over-count on incremental log writes, canonical session-ids, a SQLite log-index for fast session discovery, native Windows process handling, a security-hardened command-compression hook, and a base64 Windows launcher that survives cmd.exe quoting.
- Add: Codex Token-Coach port with full runtime isolation. Context-window detection, model config, and savings accounting now resolve per-runtime across Claude, Codex, and the five other supported harnesses, so a foreign runtime never inherits Claude's model env vars, ~/.claude config, or the 1M default.
- Fix: coach-integrity hardening across the measurement pipeline. Safe-int/type/size guards reject malformed session records, ANSI/VT escape sequences are stripped before terminal output, log-index reads are confined to the runtime home, concurrent writers no longer corrupt the index, and the consent gate narrows its exception handling and logs unexpected errors so a corrupt config is visible, while still failing open by design.
- Docs: new benchmarks category (Overview, Terminal-Bench floor, Controlled A/B, One real month) with a refreshed real-savings.svg built from current measurements.

## [5.13.10] - 2026-09-08

- Prevent sandbox dashboard tests from replacing the real background service. Isolate hook test homes and cached modules, and keep capped transformation percentages and older marker history consistent.

- Include modeled repeat-read savings in the action card for removals made during the selected period. Retain logged setup, output, routing and unmatched-event savings without counting initial removals twice.
- Make Savings easier to scan: compact transformation and action summaries, explicit periods and estimates, matching percentage and dollar comparisons, and expandable methods that stay open during live refresh.
- Compare lifetime context savings with its matching period subtotal. Preserve previously verified history when transcripts rotate, and remove duplicate delta-read entries from the derived ledger.
- Retain other logged savings in the weekly fallback calculation and show the previously omitted concise-output estimate. Supported runtimes without repeat-read evidence keep their logged totals.

## [5.13.9] - 2026-09-08

- Fix growing session logs being skipped after their first collection. Refresh parent and child activity without duplicating totals or overwriting newer collector results.
- Show the full Savings-tab estimate for the actual subscription week, counting overlapping savings once and labeling the amount as estimated savings accrued so far. Include new sessions before background collection catches up.
- Recover the workload comparison after history backfill or rebuild changes its baseline month. Cache weekly results for up to 60 seconds and retain weekly dollars when quota readings are unavailable.
