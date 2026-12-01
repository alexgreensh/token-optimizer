# Hermes Desktop bar screenshots (lane to86-p352b; strip before merge)

The real `plugin.js`, bundled with React 19.3.0 and esbuild 0.28.2 from Hermes
v0.23.5's own web build, rendered in headless Chromium (Playwright) at 2x.
Electron was not started. `harness/sdk.js` is a fake `@hermes/plugin-sdk`:
host atoms, `useQuery` returning fixed data, and a Popover that portals above
the composer (Hermes's Radix Popover portals too). Colours are the default
"nous" skin's light and dark tokens from apps/shared/src/theme-presets.ts and
the `--ui-*` formulas in apps/desktop/src/styles.css.

States: realistic, details (row open), quality-popover, menu-popover, compact,
empty, error (backend unreachable), remote-refused (backend answered
forbidden), over-limit (context 104%, quality F, cold cache, busy, stale
savings), disconnected, unsupported-host (a Hermes without
host.state.focusedUsage). Each in light/dark at 900 px and 380 px.
