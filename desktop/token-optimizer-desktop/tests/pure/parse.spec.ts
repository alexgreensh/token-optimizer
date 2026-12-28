// Parsing Token Optimizer's files and the engine's usage into the band's
// shapes. Pure: every input is passed in.
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync, mkdtempSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'
import { spawnSync, type SpawnSyncReturns } from 'node:child_process'

import {
  parseQualityCache,
  parseStatusBar,
  parseUsage,
  resolveTokenOptimizerRoot,
} from '../../src/parse.ts'

const NOW = 1_790_986_000

const QUALITY = {
  score: 31.6,
  grade: 'F',
  resource_health: 77.6,
  resource_health_grade: 'B',
  breakdown: {
    stale_reads: { score: 100, estimated_waste_tokens: 0 },
    bloated_results: { score: 100, estimated_waste_tokens: 123_338 },
    duplicates: { score: 100, estimated_waste_tokens: 0 },
    reread_loops: { estimated_waste_tokens: 6000 },
    total_estimated_waste_tokens: 123_338,
  },
  tool_calls: 349,
  compactions: 2,
  session_start_ts: 1_790_879_584,
  last_checkpoint_epoch: 1_790_985_684,
}

test('quality: resource health wins over the legacy score, with its own grade', () => {
  const q = parseQualityCache(JSON.stringify(QUALITY), NOW)
  assert.deepEqual(q, {
    score: 77.6,
    grade: 'B',
    drag: 'bloated tool results',
    toolCalls: 349,
    compactions: 2,
    recoveryStatus: null,
    checkpointEpoch: 1_790_985_684,
    sessionStartEpoch: 1_790_879_584,
    fillPct: q!.fillPct, // whatever the fixture's fill_pct holds, checked on its own below
  })
})

test('quality: fill_pct comes through as a percent; out-of-range is dropped', () => {
  const base = JSON.parse(JSON.stringify(QUALITY))
  assert.equal(parseQualityCache(JSON.stringify({ ...base, fill_pct: 0.4 }), NOW)!.fillPct, 0.4)
  assert.equal(parseQualityCache(JSON.stringify({ ...base, fill_pct: 140 }), NOW)!.fillPct, null)
})

test('quality: an older cache without resource health falls back to score and grade', () => {
  const q = parseQualityCache({ score: 64, grade: 'C' }, NOW)
  assert.equal(q?.score, 64)
  assert.equal(q?.grade, 'C')
  assert.equal(q?.drag, null)
  assert.equal(q?.toolCalls, null)
  assert.equal(q?.compactions, 0)
  assert.equal(q?.checkpointEpoch, null)
  assert.equal(q?.sessionStartEpoch, null)
})

test('quality: a missing grade is derived with Token Optimizer\'s own bands', () => {
  assert.equal(parseQualityCache({ resource_health: 91 }, NOW)?.grade, 'S')
  assert.equal(parseQualityCache({ resource_health: 55 }, NOW)?.grade, 'C')
  assert.equal(parseQualityCache({ resource_health: 12 }, NOW)?.grade, 'F')
})

test('quality: no waste anywhere means no drag', () => {
  const q = parseQualityCache({ ...QUALITY, breakdown: { stale_reads: { estimated_waste_tokens: 0 } } }, NOW)
  assert.equal(q?.drag, null)
})

test('quality: the biggest waste signal names the drag', () => {
  const q = parseQualityCache(
    { ...QUALITY, breakdown: { stale_reads: { estimated_waste_tokens: 9000 }, duplicates: { estimated_waste_tokens: 200 } } },
    NOW,
  )
  assert.equal(q?.drag, 'stale file reads')
})

test('quality: recovery_status comes through as an optional string', () => {
  const q = parseQualityCache({ ...QUALITY, recovery_status: 'needs_attention' }, NOW)
  assert.equal(q?.recoveryStatus, 'needs_attention')
  const junk = parseQualityCache({ ...QUALITY, recovery_status: 42 }, NOW)
  assert.equal(junk?.recoveryStatus, null)
})

test('quality: garbage, half-written or scoreless input reads as nothing', () => {
  assert.equal(parseQualityCache('{"score": 4', NOW), null)
  assert.equal(parseQualityCache('[]', NOW), null)
  assert.equal(parseQualityCache(null, NOW), null)
  assert.equal(parseQualityCache({ grade: 'A' }, NOW), null)
  assert.equal(parseQualityCache({ score: 'high' }, NOW), null)
})

test('quality: epochs in the future (or in milliseconds) are not trusted', () => {
  const q = parseQualityCache({ ...QUALITY, last_checkpoint_epoch: NOW * 1000, session_start_ts: NOW + 3600 }, NOW)
  assert.equal(q?.checkpointEpoch, null)
  assert.equal(q?.sessionStartEpoch, null)
})

test('quality: negative or fractional counts are cleaned', () => {
  const q = parseQualityCache({ score: 50, compactions: -1, tool_calls: 12.7 }, NOW)
  assert.equal(q?.compactions, 0)
  assert.equal(q?.toolCalls, 12)
})

const day = (i: number, tokens: number) => ({ date: `2026-09-${String(i + 1).padStart(2, '0')}`, tokens, usd: tokens / 1e6 })

const STATUS = {
  schema: 1,
  session_id: 'sess-1',
  savings: {
    unit: 'tokens',
    session_tokens: 41_000,
    session_usd: 0.6,
    daily: Array.from({ length: 30 }, (_, i) => day(i, i * 100)),
    total_30d_usd: 12.3,
    total_30d_tokens: 2_400_000,
    computed_at: NOW - 5,
  },
  savings_state: 'fresh',
  savings_age_s: 5,
  savings_reason: null,
  refresh_started: false,
  last_request_epoch: 1_790_985_772.132,
  cache_lifetime: '1h',
  last_checkpoint_epoch: 1_790_985_752,
}

test('status bar: parses the headline in a real Python savings payload', () => {
  const home = mkdtempSync(join(tmpdir(), 'to-payload-'))
  const scripts = resolve('..', '..', 'skills', 'token-optimizer', 'scripts')
  const code = `import json, sys, datetime
sys.path.insert(0, sys.argv[1])
import measure
c = measure._init_trends_db()
c.execute("INSERT INTO savings_events (timestamp,event_type,tokens_saved,cost_saved_usd,session_id,session_uuid) VALUES (?,?,?,?,?,?)", (datetime.datetime.now().isoformat(), 'tool_archive', 3000000, 12.0, 'session-123', 'session-123'))
c.commit(); c.close()
print(json.dumps(measure.status_bar_payload('session-123', sync=True)))`
  // Windows has no python3 by default; try the py launcher first there.
  const launchers: Array<[string, ...string[]]> = process.platform === 'win32' ? [['py', '-3'], ['python'], ['python3']] : [['python3'], ['python']]
  const options = { encoding: 'utf8' as const, env: { ...process.env, HOME: home, USERPROFILE: home, CLAUDE_CONFIG_DIR: join(home, '.claude'), TOKEN_OPTIMIZER_SNAPSHOT_DIR: join(home, 'data'), PYTHONDONTWRITEBYTECODE: '1' } }
  let result: SpawnSyncReturns<string> | undefined
  for (const [exe, ...prefix] of launchers) {
    result = spawnSync(exe, [...prefix, '-c', code, scripts], options)
    if (!result.error) break
  }
  assert.ok(result)
  assert.equal(result.status, 0, result.stderr)
  const raw = JSON.parse(result.stdout)
  assert.ok(raw.savings.savings_headline.display)
  assert.equal(parseStatusBar(raw)?.savingsHeadline?.display?.short, raw.savings.savings_headline.display.short)
})

test('status bar: savings, clock anchor, lifetime and checkpoint come through', () => {
  const s = parseStatusBar(JSON.stringify(STATUS))
  assert.ok(s)
  assert.equal(s.savings?.sessionTokens, 41_000)
  assert.equal(s.savings?.last30Tokens, 2_400_000)
  assert.equal(s.savings?.daily.length, 30)
  assert.equal(s.savings?.daily[0], 0)
  assert.equal(s.savings?.daily[29], 2900)
  assert.equal(s.savingsState, 'fresh')
  assert.equal(s.savingsAgeSeconds, 5)
  assert.equal(s.savingsComputedAt, NOW - 5)
  assert.equal(s.savingsRefreshFailed, false)
  assert.equal(s.savingsReason, null)
  assert.equal(s.lastRequestEpoch, 1_790_985_772.132)
  assert.equal(s.cacheLifetime, '1h')
  assert.equal(s.checkpointEpoch, 1_790_985_752)
})

test('status bar: savings_headline comes through whole; absent reads as no pill', () => {
  const headline = {
    usd_30d: 237.4,
    usd_week: null,
    tokens_30d: 602_700_000,
    display: {
      kind: '30d',
      short: 'Saved $237/30d · 602.7M kept out',
      long: '$237 saved in 30 days · 602.7M tokens kept out of context',
      url: 'http://localhost:24842/token-optimizer#savings',
    },
  }
  const s = parseStatusBar({ ...STATUS, savings_headline: headline })
  assert.deepEqual(s?.savingsHeadline, {
    usd30d: 237.4,
    usdWeek: null,
    tokens30d: 602_700_000,
    display: { kind: '30d', short: headline.display.short, long: headline.display.long, url: headline.display.url },
  })
  // Older installs and foreign files simply have no pill.
  assert.equal(parseStatusBar(STATUS)?.savingsHeadline, null)
  assert.equal(parseStatusBar({ ...STATUS, savings_headline: 'yes' })?.savingsHeadline, null)
  assert.equal(parseStatusBar({ ...STATUS, savings_headline: 42 })?.savingsHeadline, null)
  assert.deepEqual(parseStatusBar({ ...STATUS, savings: { ...STATUS.savings, savings_headline: headline } })?.savingsHeadline, s?.savingsHeadline)
})

test('status bar: a malformed savings_headline keeps what parses and drops what does not', () => {
  const s = parseStatusBar({
    ...STATUS,
    savings_headline: {
      usd_30d: 'lots',
      usd_week: -3,
      tokens_30d: 12.9,
      display: { kind: 'bogus', short: '  Saved $237/30d  ', long: '', url: 7 },
    },
  })
  assert.deepEqual(s?.savingsHeadline, {
    usd30d: null,
    usdWeek: -3,
    tokens30d: 12,
    display: { kind: null, short: 'Saved $237/30d', long: '', url: null },
  })
  // A display with no text at all is no display; numbers alone never make a pill.
  const bare = parseStatusBar({ ...STATUS, savings_headline: { usd_30d: 5, display: { kind: 'week' } } })
  assert.equal(bare?.savingsHeadline?.display, null)
  assert.equal(bare?.savingsHeadline?.usd30d, 5)
})

test('status bar: loading has no savings, keeps the reason, and the transcript facts still land', () => {
  const s = parseStatusBar({ ...STATUS, savings: null, savings_state: 'loading', savings_reason: 'computing savings' })
  assert.ok(s)
  assert.equal(s.savings, null)
  assert.equal(s.savingsState, 'loading')
  assert.equal(s.savingsReason, 'computing savings')
  assert.equal(s.cacheLifetime, '1h')
})

test('status bar: stale savings retain their numbers', () => {
  const s = parseStatusBar({ ...STATUS, savings_state: 'stale', savings_reason: null, savings_refresh_failed: true })
  assert.equal(s?.savingsState, 'stale')
  assert.deepEqual(s?.savings, parseStatusBar(STATUS)?.savings)
  assert.equal(s?.savingsReason, null)
  assert.equal(s?.savingsRefreshFailed, true)
})

test('status bar: unknown state and lifetime values read as unavailable and unmeasured', () => {
  const s = parseStatusBar({ ...STATUS, savings_state: 'weird', cache_lifetime: '30m', last_request_epoch: 'x' })
  assert.equal(s?.savingsState, 'unavailable')
  assert.equal(s?.cacheLifetime, null)
  assert.equal(s?.lastRequestEpoch, null)
})

test('status bar: a short or long daily series is fitted to 30 days ending today', () => {
  const short = parseStatusBar({ ...STATUS, savings: { ...STATUS.savings, daily: [day(0, 7), day(1, 9)] } })
  assert.equal(short?.savings?.daily.length, 30)
  assert.deepEqual(short?.savings?.daily.slice(27), [0, 7, 9])
  const long = parseStatusBar({ ...STATUS, savings: { ...STATUS.savings, daily: Array.from({ length: 35 }, (_, i) => day(i % 28, i)) } })
  assert.equal(long?.savings?.daily.length, 30)
  assert.equal(long?.savings?.daily[29], 34)
  assert.equal(long?.savings?.daily[0], 5)
})

test('status bar: bad day entries count as zero, missing totals as null', () => {
  const s = parseStatusBar({ ...STATUS, savings: { daily: [{ tokens: 'x' }, null, { tokens: -4 }] } })
  assert.deepEqual(s?.savings?.daily.slice(27), [0, 0, 0])
  assert.equal(s?.savings?.sessionTokens, null)
  assert.equal(s?.savings?.last30Tokens, null)
})

test('status bar: output that is not a JSON object reads as nothing', () => {
  assert.equal(parseStatusBar(''), null)
  assert.equal(parseStatusBar('Traceback (most recent call last):'), null)
  assert.equal(parseStatusBar('[1]'), null)
})

test('usage: fill, window and both limits', () => {
  const u = parseUsage({
    startedAt: 0,
    context: { tokens: 620_000, window: 1_000_000, percent: 62 },
    rateLimits: [
      { kind: 'five_hour', percentUsed: 80, resetsAt: '2026-10-03T05:00:00Z' },
      { kind: 'seven_day', percentUsed: 12 },
      { kind: 'spend_limit', percentUsed: 99 },
    ],
  })
  assert.deepEqual(u, {
    contextPercent: 62,
    contextTokens: 620_000,
    contextWindow: 1_000_000,
    contextBasis: 'model',
    fiveHour: { percentUsed: 80, resetsAt: '2026-10-03T05:00:00Z' },
    week: { percentUsed: 12, resetsAt: null },
    startedAtMs: null, // startedAt 0 is no start time
  })
  assert.equal(parseUsage({ startedAt: 1_791_000_000_000 }).startedAtMs, 1_791_000_000_000)
})

test('usage: a percent the engine left out is worked out from tokens and window', () => {
  const u = parseUsage({ context: { tokens: 50_000, window: 200_000 }, rateLimits: [] })
  assert.equal(u.contextPercent, 25)
  assert.equal(u.fiveHour, null)
  assert.equal(u.week, null)
})

test('usage: nothing known reads as all nulls', () => {
  assert.deepEqual(parseUsage(null), {
    contextPercent: null,
    contextTokens: null,
    contextWindow: null,
    contextBasis: 'unknown',
    fiveHour: null,
    week: null,
    startedAtMs: null,
  })
})

const INSTALLED = {
  version: 2,
  plugins: {
    'token-optimizer-desktop@alexgreensh-token-optimizer': [{ scope: 'user', installPath: '/c/desktop/0.1.0' }],
    'token-optimizer-cowork@x': [{ scope: 'user', installPath: '/c/cowork' }],
    'token-optimizer@alexgreensh-token-optimizer': [
      { scope: 'project', installPath: '/c/to/5.13.20', lastUpdated: '2026-09-01T00:00:00Z' },
      { scope: 'user', installPath: '/c/to/5.13.26', lastUpdated: '2026-09-27T10:59:52.599Z' },
    ],
  },
}

test('Token Optimizer root: newest plugin install first, then the skill install', () => {
  const roots = resolveTokenOptimizerRoot(JSON.stringify(INSTALLED), '/home/me/.claude')
  assert.deepEqual(roots, [
    { scriptsDir: '/c/to/5.13.26/skills/token-optimizer/scripts', runner: '/c/to/5.13.26/hooks/module_runner.py' },
    { scriptsDir: '/c/to/5.13.20/skills/token-optimizer/scripts', runner: '/c/to/5.13.20/hooks/module_runner.py' },
    { scriptsDir: '/home/me/.claude/skills/token-optimizer/scripts', runner: null },
  ])
})

test('Token Optimizer root: no registry, or a broken one, still offers the skill install', () => {
  const skill = [{ scriptsDir: '/home/me/.claude/skills/token-optimizer/scripts', runner: null }]
  assert.deepEqual(resolveTokenOptimizerRoot(null, '/home/me/.claude'), skill)
  assert.deepEqual(resolveTokenOptimizerRoot('{nope', '/home/me/.claude'), skill)
  assert.deepEqual(resolveTokenOptimizerRoot({ plugins: { 'token-optimizer@m': 'x' } }, '/home/me/.claude'), skill)
})

test('Token Optimizer root: a Windows home keeps its own separators out of the way', () => {
  const roots = resolveTokenOptimizerRoot(
    { plugins: { 'token-optimizer@m': [{ installPath: 'C:\\Users\\me\\.claude\\plugins\\cache\\to\\5.13.26\\' }] } },
    'C:\\Users\\me/.claude',
  )
  assert.equal(roots[0]?.scriptsDir, 'C:\\Users\\me\\.claude\\plugins\\cache\\to\\5.13.26/skills/token-optimizer/scripts')
  assert.equal(roots[1]?.scriptsDir, 'C:\\Users\\me/.claude/skills/token-optimizer/scripts')
})

test('Token Optimizer root: no home gives only registry entries', () => {
  assert.deepEqual(resolveTokenOptimizerRoot(null, ''), [])
})

test('Token Optimizer root: a relocated Claude folder (CLAUDE_CONFIG_DIR) is where the skill install lives', () => {
  assert.deepEqual(resolveTokenOptimizerRoot(null, '/data/claude'), [{ scriptsDir: '/data/claude/skills/token-optimizer/scripts', runner: null }])
})

test('usage: auto-compaction ceiling replaces both the model window and host percent', () => {
  const usage = { context: { tokens: 191_100, window: 1_000_000, percent: 18 } }
  const u = parseUsage(usage, '480000')
  assert.equal(u.contextWindow, 480_000)
  assert.equal(u.contextPercent, 39.8125)
  assert.equal(u.contextTokens, 191_100)
  assert.equal(u.contextModelWindow, 1_000_000)
  assert.deepEqual(usage.context, { tokens: 191_100, window: 1_000_000, percent: 18 })
})

test('usage: live 400K, raised, and deliberate full windows use the measured reply, not the trigger', () => {
  const plain = { context: { tokens: 320_000, window: 1_000_000, percent: 32 } }
  const summary = (n: number, source: string, enabled = true, sample = plain.context) => ({ context: {
    ...sample, breakdown: { rawMaxTokens: n, maxTokens: n, isAutoCompactEnabled: enabled,
      autocompactSource: source, autoCompactThreshold: n - 33_000, totalTokens: 320_400 },
  } })
  for (const [window, source] of [[400_000, 'experiment'], [671_954, 'experiment'], [1_000_000, 'settings']] as const) {
    const got = parseUsage(plain, '250000', 300_000, undefined, summary(window, source))
    assert.equal(got.contextBasis, 'auto-reported')
    assert.equal(got.contextPercent, 320_000 / window * 100)
    assert.equal(got.contextWindow, window)
  }
  const off = parseUsage(plain, '250000', 300_000, undefined, summary(1_000_000, 'model-default', false))
  assert.equal(off.contextBasis, 'model-auto-off')
  assert.equal(off.contextPercent, 32)
})

test('usage: ambiguous, malformed, or mismatched summaries cannot claim an auto window', () => {
  const plain = { context: { tokens: 320_000, window: 1_000_000, percent: 32 } }
  const summary = (n: number, source: string, tokens: number | undefined = 320_000, max = n) => ({ context: {
    ...plain.context, tokens, breakdown: { rawMaxTokens: n, maxTokens: max, isAutoCompactEnabled: true, autocompactSource: source },
  } })
  for (const fallback of [summary(1_000_000, 'model-default'), summary(400_000, 'auto'), summary(NaN, 'experiment'),
    summary(1_050_000, 'experiment'), summary(400_000, 'experiment', 310_000), summary(400_000, 'experiment', 320_000, 500_000)]) {
    assert.equal(parseUsage(plain, undefined, undefined, undefined, fallback).contextBasis, 'model')
    assert.equal(parseUsage(plain, undefined, undefined, undefined, fallback).contextPercent, 32)
    assert.equal(parseUsage(plain, undefined, 400_000, undefined, fallback).contextBasis, 'auto-configured')
  }
  const noReply = parseUsage({ context: { window: 1_000_000 } }, undefined, undefined, undefined, summary(1_000_000, 'model-default'))
  assert.equal(noReply.contextBasis, 'unknown')
  assert.equal(noReply.contextPercent, null)
  assert.equal(parseUsage({ context: { percent: 32 } }).contextBasis, 'unknown')
})

test('usage: absent, malformed auto-compaction ceilings preserve host usage', () => {
  const usage = { context: { tokens: 191_100, window: 1_000_000, percent: 18 } }
  for (const ceiling of [undefined, null, '', ' ', 'Infinity', 'NaN', 'junk', '１２３', '\u200b480000', '\0', 480_000, true, {}, []]) {
    assert.deepEqual(parseUsage(usage, ceiling), parseUsage(usage), `ceiling: ${String(ceiling)}`)
  }
})

test('usage: equal or larger ceilings cannot enlarge the host window or change its percent', () => {
  const usage = { context: { tokens: 50_000, window: 200_000, percent: 24 } }
  for (const ceiling of ['200000', '480000']) {
    assert.deepEqual(parseUsage(usage, ceiling), parseUsage(usage))
  }
})

test('usage: decimal token counts allow surrounding whitespace and leading zeros', () => {
  const usage = { context: { tokens: 50_000, window: 200_000 } }
  for (const ceiling of [' 100000\n', '0100000']) {
    assert.equal(parseUsage(usage, ceiling).contextWindow, 100_000)
    assert.equal(parseUsage(usage, ceiling).contextPercent, 50)
  }
})

test('usage: ceiling needs a valid host window and does not invent missing context', () => {
  for (const window of [undefined, null, 0, -1, NaN, Infinity, '1000000']) {
    const usage = { context: { tokens: 191_100, window, percent: 19 } }
    assert.deepEqual(parseUsage(usage, '480000'), parseUsage(usage))
    assert.equal(parseUsage(usage, '480000').contextWindow, null)
  }
  assert.deepEqual(parseUsage(null, '480000'), parseUsage(null))
})

test('usage: reduced window without valid tokens cannot reuse the host percent', () => {
  for (const tokens of [undefined, null, '191100', NaN, Infinity, -1]) {
    const u = parseUsage({ context: { tokens, window: 1_000_000, percent: 19 } }, '480000')
    assert.equal(u.contextWindow, 480_000)
    assert.equal(u.contextPercent, null)
  }
})

test('usage: reduced-window fill supports zero and over-full usage without rounding', () => {
  assert.equal(parseUsage({ context: { tokens: 0, window: 1_000_000, percent: 19 } }, '480000').contextPercent, 0)
  assert.equal(parseUsage({ context: { tokens: 600_000, window: 1_000_000, percent: 60 } }, '480000').contextPercent, 125)
})

test('usage: ceiling leaves start time and rate limits untouched', () => {
  const usage = {
    startedAt: 1_791_000_000_000,
    context: { tokens: 191_100, window: 1_000_000, percent: 19.11 },
    rateLimits: [{ kind: 'five_hour', percentUsed: 80 }, { kind: 'seven_day', percentUsed: 12 }],
  }
  const original = parseUsage(usage)
  const reduced = parseUsage(usage, '480000')
  assert.deepEqual(reduced.fiveHour, original.fiveHour)
  assert.deepEqual(reduced.week, original.week)
  assert.equal(reduced.startedAtMs, original.startedAtMs)
})

test('usage: env normalization follows the host: decimal prefix, 100K-1M bounds, invalid ignored', () => {
  const usage = { context: { window: 2_000_000, tokens: 50_000, percent: 2.5 } }
  for (const [raw, expected] of [['50000', 100_000], ['500k', 500_000], ['480k', 480_000],
    ['+480000', 480_000], ['480000.5', 480_000],
    ['480000junk', 480_000], ['1e5', 100_000], ['2000000', 1_000_000],
    ['9007199254740993', 1_000_000], ['9'.repeat(400), 1_000_000]] as const) {
    const result = parseUsage(usage, raw)
    assert.equal(result.contextWindow, expected, raw)
    assert.equal(result.contextPercent, 50_000 / expected * 100, raw)
  }
})

test('usage: an invalid env value (zero, negative, garbage) is ignored, not clamped to the floor', () => {
  const usage = { context: { window: 2_000_000, tokens: 50_000, percent: 2.5 } }
  for (const raw of ['0', '-1', 'abc', '1e-1']) {
    const result = parseUsage(usage, raw)
    assert.equal(result.contextWindow, 2_000_000, raw)
    assert.equal(result.contextPercent, 2.5, raw)
  }
})

test('usage: env window parses like the host (shared vectors with Python and statusline.js)', () => {
  const { vectors } = JSON.parse(readFileSync(
    new URL('../../../../tests/fixtures/compact_window_env_vectors.json', import.meta.url), 'utf8')) as
    { vectors: Array<{ raw: string; window: number | null }> }
  assert.ok(vectors.length > 20)
  const usage = { context: { window: 2_000_000, tokens: 50_000, percent: 2.5 } }
  for (const v of vectors) {
    const result = parseUsage(usage, v.raw)
    assert.equal(result.contextWindow, v.window ?? 2_000_000, JSON.stringify(v.raw))
  }
})

test("usage: with nothing set, Claude Code's own window counts, but not past it (#396)", () => {
  const at = (tokens: number) => ({ context: { window: 1_000_000, tokens, percent: tokens / 10_000 } })
  const near = parseUsage(at(320_000), undefined, null, 400_000)
  assert.equal(near.contextPercent, 80)
  assert.equal(near.contextWindow, 400_000)
  assert.equal(parseUsage(at(400_001), undefined, null, 400_000).contextWindow, 1_000_000)
  assert.equal(parseUsage(at(320_000), undefined, null, null).contextPercent, 32)
  // What the user set wins over it.
  assert.equal(parseUsage(at(320_000), '1M', null, 400_000).contextPercent, 32)
  assert.equal(parseUsage(at(320_000), undefined, 800_000, 400_000).contextPercent, 40)
})

test('usage: an invalid model window cannot provide a measured denominator', () => {
  const result = parseUsage({ context: { tokens: 50_000, window: -200_000 } })
  assert.equal(result.contextWindow, null)
  assert.equal(result.contextBasis, 'unknown')
  assert.equal(result.contextPercent, null)
})

test('usage: an unsafe token counter cannot provide a measured numerator', () => {
  const result = parseUsage({ context: { tokens: Number.MAX_VALUE, window: 1_000_000 } }, '1')
  assert.equal(result.contextWindow, 100_000)
  assert.equal(result.contextBasis, 'unknown')
  assert.equal(result.contextPercent, null)
})
