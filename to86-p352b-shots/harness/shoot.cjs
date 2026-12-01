const { chromium } = require('playwright')
const fs = require('fs'), path = require('path')
const out = process.argv[2]
fs.mkdirSync(out, { recursive: true })
const bundle = fs.readFileSync(path.join(__dirname, 'bundle.js'), 'utf8')
const now = Date.now() / 1000
const usage = { context_used: 84200, context_max: 200000, context_percent: 42, cache_hit_pct: 81, compressions: 1 }
const status = { quality: { score: 71.4, grade: 'B', band: 'Good' }, dashboard_port: 24844, savings: { total_30d_tokens: 1234567, total_30d_measured_tokens: 900000, session_tokens: 4321, state: 'fresh' }, session_details: { started_at: now - 3725, tool_calls: 17, branch: 'feature/parser-fix' }, checkpoint_at: now - 300 }
const warm = { confidence: 'declared', guaranteed_until: now + 190, estimated_until: now + 290 }
const S = {
  realistic: { state: { usage, status, cache: warm } },
  details: { details: true, state: { usage, status, cache: warm } },
  'quality-popover': { open: 'Context quality', state: { usage, status, cache: warm } },
  'menu-popover': { open: 'Token Optimizer details', state: { usage, status, cache: warm } },
  compact: { small: true, state: { usage, status, cache: warm } },
  empty: { details: true, state: { usage: null, status: {}, cache: null } },
  error: { state: { usage, status: undefined, isError: true, cache: warm } },
  'remote-refused': { small: true, state: { usage, status: { error: 'forbidden' }, cache: warm } },
  'over-limit': { details: true, open: 'Cache status', state: { busy: true, usage: { context_used: 208000, context_max: 200000, context_percent: 104, cache_hit_pct: 3, compressions: 4 }, status: { ...status, quality: { score: 12.3, grade: 'F', band: 'Critical' }, savings: { ...status.savings, state: 'stale' } }, cache: { confidence: 'assumed', estimated_until: now - 60 } } },
  disconnected: { state: { usage, status, cache: warm, gateway: 'connecting' } },
  'unsupported-host': { dropAtom: 'focusedUsage', state: { usage, status, cache: warm } }
}
const THEMES = {
  light: '--ui-base:#1f2328;--ui-accent:#0053fd;--page:#ffffff;--card:#f6f8fa;--popover-bg:#ffffff;color-scheme:light',
  dark: '--ui-base:#e6edf3;--ui-accent:#4a84fe;--page:#0d1117;--card:#010409;--popover-bg:#161b22;color-scheme:dark'
}
const CSS = `:root{--ui-text-primary:color-mix(in srgb,var(--ui-base) 94%,transparent);--ui-text-tertiary:color-mix(in srgb,var(--ui-base) 54%,transparent);--ui-stroke-secondary:color-mix(in srgb,var(--ui-accent) 0%,color-mix(in srgb,var(--ui-base) 7%,transparent))}
body{margin:0;background:var(--page);color:var(--ui-text-primary);font:13px -apple-system,BlinkMacSystemFont,"Segoe UI",Helvetica,Arial,sans-serif}
.frame{box-sizing:border-box;padding:16px;padding-top:var(--top)}
.composer{border:1px solid color-mix(in srgb,var(--ui-base) 14%,transparent);border-radius:14px;background:var(--card);padding:8px}
.input{padding:10px 8px 4px;color:var(--ui-text-tertiary)}`
;(async () => {
  const browser = await chromium.launch()
  let n = 0
  for (const [theme, vars] of Object.entries(THEMES)) for (const [wname, width] of [['normal', 900], ['narrow', 380]]) {
    const page = await browser.newPage({ viewport: { width, height: 600 }, deviceScaleFactor: 2 })
    for (const [name, scenario] of Object.entries(S)) {
      const top = scenario.open ? 210 : 16
      await page.setContent(`<!doctype html><html style="${vars}"><head><meta charset="utf-8"><style>${CSS}</style></head><body><div class="frame"><div id="layer" style="display:flex;min-height:${scenario.open ? 150 : 0}px;align-items:flex-end;padding-bottom:8px"></div><div class="composer"><div id="slot"></div><div class="input">Message Hermes…</div></div></div><script>window.__scenario=${JSON.stringify(scenario)}</script><script>${bundle}</script></body></html>`)
      await page.waitForFunction(() => window.__ready === true, null, { timeout: 5000 })
      if (scenario.details) { await page.click('[aria-label="Show session details"]'); await page.waitForSelector('#token-optimizer-session-details') }
      const frame = await page.$('.frame')
      await frame.screenshot({ path: path.join(out, `${name}-${theme}-${wname}.png`) })
      n++
    }
    await page.close()
  }
  await browser.close()
  console.log(`${n} screenshots`)
})().catch(e => { console.error(e); process.exit(1) })
