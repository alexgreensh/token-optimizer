# Keep-Warm consent

Automatic Keep-Warm pings a paused session's one-hour cache before it expires. In Claude Code it is on by default (API billing: a $3.00 rolling 24-hour budget the user can raise, checked before each ping; an in-flight reply can run past it, after which automatic pings pause for 24 hours; subscription: plan allowance, not dollars), and nothing pings before a one-line notice was shown at a session start. Each ping spends plan limits (subscription) or API credits. Never run `set on` or raise the limit without an explicit yes.

## 1. Check whether to ask

```bash
"$PY" "$MEASURE_PY" keepwarm-consent-status   # JSON: {billing_mode, consent, should_ask}
```

`should_ask` is false in this release: say nothing unless the user asks about it. Do not run `keepwarm-enable`; it is paused and changes nothing.

## 2. What to tell the user who asks

- What it spends: each ping is a cache read of the whole session, a tenth of its input price or less, plus a small fresh request. At most 2 per pause, 4 per session per 24 hours, 8 in total per 24 hours. Every model with a known price is covered.
- It only pings sessions of 100,000 tokens or more, when their own history says a return is likely enough to pay. A ping that did not keep the cache is booked as a loss and stops it for that session, a second such session on the same model within 7 days stops it for that model, and a losing week of 5 pings or more stops it everywhere.
- What it saves depends on their own pause-and-resume pattern. Never supply a number of your own.

## 3. Only after an explicit yes

```bash
"$PY" "$MEASURE_PY" keepwarm-decide set on     # while a session is open
"$PY" "$MEASURE_PY" keepwarm-decide set off    # turn it off, any time
"$PY" "$MEASURE_PY" keepwarm-decide set budget 1   # dollars per 24 hours, 0 is off
```

Terminal and desktop sessions need nothing else: the open session sends the ping.
