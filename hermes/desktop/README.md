# Hermes Desktop bar (experimental)

An optional bar above the Hermes Desktop composer. It shows, for the session you are looking at:

- **Quality**: Token Optimizer's context quality score, from the same scorer as the dashboard, so the same context numbers give the same score.
- **Context**: how full the context is, as Hermes reports it.
- **Cache**: time left in the prompt-cache window, from Hermes's own cache clock, and the cache hit rate.
- **Savings**: tokens saved in the last 30 days (including estimates) and in this session.
- **Details** (the arrow): branch, session age, tool calls, compactions and the newest checkpoint.

It is read-only. It never sends a request to a model, never changes or compacts a session and never sends keep-warm pings. The one action, **Add checkpoint to draft**, appends the session's newest checkpoint to the end of your own draft for you to review; it does not replace or send the draft. Checkpoint text is wrapped as inert recovered data first.

## Install

Built and checked against Hermes v0.23.5 with the desktop app. Needs the Token Optimizer Hermes plugin.

```sh
python3 skills/token-optimizer/scripts/measure.py hermes-install --enable --desktop-bar
```

Restart Hermes, then turn on **Token Optimizer Bar (experimental)** in Hermes Desktop under Capabilities > Plugins. It ships switched off. `hermes-doctor` reports whether the bar is installed, current and allow-listed; it cannot see the desktop toggle.

Remove it with `hermes-install --uninstall` (this removes the main plugin too). Hermes Desktop drops its own copy of the bar when the package folder is gone.

## Limits

- Local only. The backend answers only the desktop app on the same computer; a remote Hermes backend gets no data, and the bar says so.
- Authentication is Hermes's alone: Hermes checks the session token or the desktop grant before any plugin code runs. The bar adds only a same-computer check on top and cannot tell an authenticated request from an unauthenticated one.
- Another user of the same computer who can reach the Hermes backend can read what the bar shows, by Hermes's own design.
- Checkpoint text and the branch name pass through Token Optimizer's credential and home-path redaction when they are read. If the engine cannot be reached, the bar shows no text rather than unredacted text.
- On Windows the engine locator is protected by the ACL of your own profile folder, not by file mode bits, which Windows does not use. The locator relies on your `HERMES_HOME` profile folder, so a shared `HERMES_HOME` is not safe on Windows. The same holds for the engine folder: on macOS and Linux the bar runs the engine only when that folder, every folder above it and every file inside it are owned by you or root and writable by no other account (root's group and the macOS admin group count as root); on Windows it relies on your profile folder's ACL.
- A Hermes Desktop without the APIs the bar reads shows a one-line message instead of the bar.
- Not in this release, because the host calls could not be proven on Hermes v0.23.5: starting a fresh session from a checkpoint, one-click cleanup (compaction), and 5-hour / weekly quota windows.

The Hermes animation frames come from NousResearch/hermes-agent (commit `51c68d4ab1a9`); their MIT license is in `token-optimizer-bar/HERMES-ASSET-LICENSE.txt`, which the installer copies with them.
