# Hermes Desktop bar (experimental)

An optional bar above the Hermes Desktop composer. It shows, for the session you are looking at:

- **Quality**: Token Optimizer's context quality score. Same scorer and inputs as the dashboard, so the numbers match.
- **Context**: how full the context is, as Hermes reports it.
- **Cache**: time left in the prompt-cache window, from Hermes's own cache clock, and the cache hit rate.
- **Savings**: tokens saved in the last 30 days (the dashboard's headline figure) and in this session.
- **Details** (the arrow): branch, session age, tool calls, compactions and the newest checkpoint.

It is read-only. It never sends a request to a model, never changes or compacts a session and never sends keep-warm pings. The one action, **Add checkpoint to draft**, appends the session's newest checkpoint to the end of your own draft for you to review; it does not replace or send the draft. Checkpoint text is wrapped as inert recovered data first.

## Install

Needs the Token Optimizer Hermes plugin. The backend was run against the Hermes 0.19.0 dashboard; the desktop half follows the Hermes Desktop plugin API and has not been run inside the desktop app here.

```sh
python3 skills/token-optimizer/scripts/measure.py hermes-install --enable --desktop-bar
```

Restart Hermes, then turn on **Token Optimizer Bar (experimental)** in Hermes Desktop under Capabilities > Plugins. It ships switched off. `hermes-doctor` reports whether the bar is installed, current and allow-listed; it cannot see the desktop toggle.

Remove it with `hermes-install --uninstall` (this removes the main plugin too). Hermes Desktop drops its own copy of the bar when the package folder is gone.

## Limits

- Local only. The backend answers only a caller on the same computer that carries Hermes's dashboard session token and no foreign web-page Origin; a remote Hermes backend gets no data, and the bar says so. It only reads, so it has no POST route.
- A Hermes Desktop without the APIs the bar reads shows a one-line message instead of the bar.
- Not in this release, because the host calls could not be proven on Hermes v0.23.5: starting a fresh session from a checkpoint, one-click cleanup (compaction), and 5-hour / weekly quota windows.

The Hermes animation frames come from NousResearch/hermes-agent (commit `51c68d4ab1a9`); their MIT license is in `HERMES-ASSET-LICENSE.txt`.
