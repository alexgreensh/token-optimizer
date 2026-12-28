import { test } from 'node:test'
import assert from 'node:assert/strict'

import { marks, cards, row, savingsPill, tinySavings, type Card } from '../../src/marks.ts'
import { sentence } from '../../src/ladder.ts'
import { iconSvg, ICONS } from '../../src/icons.ts'
import { snap, withQuality, TZ } from './fixtures.ts'
import type { CacheView, SavingsHeadline } from '../../src/contracts.ts'

const means = (c: Card) => c.means.map((r) => r.text).join('')
const todo = (c: Card) => c.todo.map((r) => r.text).join('')
const cacheCard = (cache: CacheView) => cards(snap({ cache }), TZ).find((c) => c.id === 'cache')!
const actionIds = (c: Card) => c.actions.map((a) => a.id)

test('five marks for a healthy subscriber, each with an icon and alt text', () => {
  const m = marks(snap(), TZ)
  assert.deepEqual(m.map((x) => x.id), ['quality', 'context', 'cache', 'fiveHour', 'week'])
  for (const x of m) {
    assert.ok(x.icon in ICONS, `${x.id} icon`)
    assert.ok(x.alt.length > 0, `${x.id} alt`)
  }
  const [q, ctx, cache, five, week] = m
  assert.equal(q!.value, '92')
  assert.equal(q!.badge, 'S')
  assert.equal(q!.tone, 'good')
  assert.equal(ctx!.value, '34%')
  assert.equal(ctx!.ringPercent, 34)
  assert.equal(cache!.value, '42m') // minutes: the band redraws once a minute, never per second
  assert.equal(cache!.tone, 'good')
  assert.equal(five!.value, '41%')
  assert.equal(five!.label, '5 hours')
  assert.match(five!.alt, /renews today at 3:20 PM/)
  assert.equal(week!.label, 'week')
})

test('quality missing: the mark shows "--"', () => {
  const q = marks(snap({ quality: null }), TZ)[0]!
  assert.equal(q.value, '--')
  assert.equal(q.badge, '--')
  assert.equal(q.tone, 'none')
})

test('context missing: "--"', () => {
  const c = marks(snap({ contextPercent: null }), TZ)[1]!
  assert.equal(c.value, '--')
  assert.equal(c.ringPercent, 0)
})

test('API user with no rate limits: no limit marks', () => {
  assert.deepEqual(marks(snap({ fiveHour: null, week: null }), TZ).map((x) => x.id), ['quality', 'context', 'cache'])
})

test('cache mark per state', () => {
  const cold = marks(snap({ cache: { state: 'cold', secondsLeft: 0, lifetime: 3600, measured: true, tokensAtStake: 1 } }), TZ)[2]!
  assert.equal(cold.value, 'cold')
  assert.equal(cold.tone, 'cold')
  assert.equal(cold.icon, 'cold')
  const unknown = marks(snap({ cache: { state: 'unknown', secondsLeft: null, lifetime: 300, measured: false, tokensAtStake: null } }), TZ)[2]!
  assert.equal(unknown.value, '--')
  const warn = marks(snap({ cache: { state: 'warning', secondsLeft: 42, lifetime: 300, measured: false, tokensAtStake: 1 } }), TZ)[2]!
  assert.equal(warn.value, '1m')
  assert.equal(warn.tone, 'caution')
  assert.equal(warn.ringPercent, 14)
  assert.match(warn.alt, /estimate/)
  assert.match(warn.alt, /not measured/)
})

test('tones follow the thresholds', () => {
  const m = marks(withQuality(snap({ contextPercent: 81, fiveHour: { percentUsed: 76, resetsAt: null } }), { score: 61 }), TZ)
  assert.equal(m[0]!.tone, 'bad')
  assert.equal(m[0]!.badge, 'C')
  assert.equal(m[1]!.tone, 'bad')
  assert.equal(m[3]!.tone, 'caution')
})

test('cache card offers Keep warm only when warm or warning and measured', () => {
  const base = { secondsLeft: 900, lifetime: 3600, tokensAtStake: 720_000 }
  assert.deepEqual(actionIds(cacheCard({ ...base, state: 'warm', measured: true })), ['warm'])
  assert.deepEqual(actionIds(cacheCard({ ...base, state: 'warning', secondsLeft: 40, measured: true })), ['warm'])
  assert.deepEqual(actionIds(cacheCard({ ...base, state: 'warm', measured: false })), [])
  assert.deepEqual(actionIds(cacheCard({ ...base, state: 'warning', secondsLeft: 40, measured: false })), [])
  for (const state of ['unknown', 'refreshing', 'warming'] as const) {
    assert.deepEqual(actionIds(cacheCard({ ...base, state, measured: true })), [], state)
  }
  const cold = cacheCard({ ...base, state: 'cold', secondsLeft: 0, measured: true })
  assert.deepEqual(actionIds(cold), ['clean-first'])
  assert.deepEqual(cold.means.filter((r) => r.lose), [{ text: '720k tokens', lose: true }])
  assert.match(todo(cold), /makes later messages cheaper/)
})

test('warning cache card flags the tokens at stake', () => {
  const c = cacheCard({ state: 'warning', secondsLeft: 40, lifetime: 3600, measured: true, tokensAtStake: 720_000 })
  assert.equal(c.title, 'Drops in 1m')
  assert.deepEqual(c.means.filter((r) => r.lose), [{ text: '720k tokens', lose: true }])
})

test('every card says what it means, and what to do if anything, in plain short words', () => {
  for (const c of cards(snap(), TZ)) {
    assert.ok(means(c).length > 0, `${c.id} means`)
    // `todo` is empty when there is nothing to do: no filler line.
    for (const line of [means(c), todo(c)]) {
      assert.doesNotMatch(line, /—/, `${c.id} em-dash`)
      assert.doesNotMatch(line, /\b(compaction continuity|top_drag|tokens_at_stake)\b/, `${c.id} internal name`)
    }
  }
})

test('quality, context and limit cards', () => {
  const all = cards(snap({ contextBasis: 'model' }), TZ)
  const q = all.find((c) => c.id === 'quality')!
  assert.equal(q.title, 'Quality S 92')
  assert.equal(means(q), "How clean Claude's working context is, 0 to 100. Biggest drag: 3 oversized tool results, about 4k tokens.")
  assert.equal(todo(q), '')
  assert.deepEqual(q.actions, [{ id: 'clean', label: 'Clean up' }, { id: 'fresh', label: 'Start fresh' }])
  const ctx = all.find((c) => c.id === 'context')!
  assert.equal(ctx.title, '340k of 1M in the model window')
  const five = all.find((c) => c.id === 'fiveHour')!
  assert.match(five.title, /^5-hour limit · \d+% used$/)
  assert.equal(means(five), 'Resets today at 3:20 PM, in 2h 14m.')
  assert.equal(todo(five), '')
  const week = all.find((c) => c.id === 'week')!
  assert.match(means(week), /^Resets Thursday, Oct 8 at 9:00 AM, /)
  assert.deepEqual(cards(snap({ fiveHour: null, week: null }), TZ).map((c) => c.id), ['quality', 'context', 'cache'])
})

test('row: compaction count zero has no compaction fact; three says 3× compacted', () => {
  const zero = row(snap(), TZ)
  assert.equal(zero.facts.find((f) => f.icon === 'compact'), undefined)
  const three = row(withQuality(snap(), { compactions: 3 }), TZ)
  const fact = three.facts.find((f) => f.icon === 'compact')!
  assert.equal(fact.runs.map((r) => r.text).join(''), '3× compacted')
})

test('row facts: branch, session time, tool calls, checkpoint', () => {
  const r = row(snap(), TZ)
  const texts = r.facts.map((f) => [f.icon, f.runs.map((x) => x.text).join('')])
  assert.deepEqual(texts, [
    ['branch', 'feat/billing-tests'],
    ['clock', '1h 5m'],
    ['tool', '86 tools'],
    ['bookmark', 'Checkpoint 3m ago'],
  ])
  const bare = row(snap({ branch: null, quality: null }), TZ)
  assert.deepEqual(bare.facts.map((f) => f.icon), ['bookmark'])
  assert.equal(bare.facts[0]!.runs.map((x) => x.text).join(''), 'No checkpoint yet')
})

test('row savings: ready, loading with last figures, unavailable', () => {
  const ready = row(snap(), TZ).savings
  assert.equal(ready.state, 'ready')
  assert.equal(ready.sessionTokens, 640_000)
  assert.equal(ready.sessionText, '640k')
  assert.equal(ready.last30Text, '48M')
  assert.equal(ready.daily.length, 30)
  assert.equal(ready.bars.length, 30)
  assert.equal(ready.bars[29], 100)
  assert.ok(ready.bars.every((b) => b >= 8))

  const loading = row(snap({ savingsLoading: true }), TZ).savings
  assert.equal(loading.state, 'loading')
  assert.equal(loading.sessionText, '640k')

  const none = row(snap({ savings: null }), TZ).savings
  assert.equal(none.state, 'unavailable')
  assert.equal(none.sessionText, '--')
  assert.equal(none.last30Text, '--')
  assert.deepEqual(none.daily, [])
  assert.deepEqual(none.bars, [])
  assert.ok(none.reason && none.reason.length > 0)
})

test('iconSvg returns a standalone SVG with xmlns, colour and alt', () => {
  const svg = iconSvg('check', '#2f9e55', { alt: 'All clear' })
  assert.match(svg, /^<svg xmlns="http:\/\/www\.w3\.org\/2000\/svg"/)
  assert.match(svg, /stroke="#2f9e55"/)
  assert.match(svg, /aria-label="All clear"/)
  assert.ok(svg.includes(ICONS.check))
  assert.ok(svg.endsWith('</svg>'))
  assert.match(iconSvg('ask', 'red" onload="x'), /stroke="red&quot; onload=&quot;x"/)
  for (const name of ['branch', 'clock', 'tool', 'compact', 'bookmark', 'cold', 'hourglass', 'gauge', 'check', 'slip', 'ask', 'saved'] as const) {
    assert.ok(ICONS[name].length > 0, name)
  }
})

test('#270: a smaller auto-compact window is named without implying an exact trigger or quality warning', () => {
  // 213k on a 1M model with autoCompactWindow 300k: the ring is 71%, quality sees 21%.
  const c = cards(snap({ contextTokens: 213_000, contextWindow: 300_000, contextPercent: 71, contextModelWindow: 1_000_000, contextBasis: 'auto-reported' }), TZ).find((x) => x.id === 'context')!
  assert.equal(c.title, '213k of 300k in the auto-compact window')
  assert.equal(means(c), '21% of the 1M model window.')
  assert.doesNotMatch(means(c), /half full/)
})

test('model fill, configured fallback, disabled compaction, and unknown readings are distinct', () => {
  const stored = snap({ contextTokens: 213_000, contextWindow: 1_000_000, contextPercent: 21, contextModelWindow: null })
  const card = (overrides: Partial<typeof stored>) => cards({ ...stored, ...overrides }, TZ).find(x => x.id === 'context')!
  const mark = (overrides: Partial<typeof stored>) => marks({ ...stored, ...overrides }, TZ).find(x => x.id === 'context')!
  const model = card({ contextBasis: 'model' })
  assert.equal(model.title, '213k of 1M in the model window')
  assert.equal(means(model), 'The active auto-compact window was not confirmed.')
  assert.equal(mark({ contextBasis: 'model' }).label, 'model context')
  assert.equal(means(card({ contextBasis: 'model-auto-off' })), 'Auto-compaction is off.')
  const configured = { contextBasis: 'auto-configured' as const, contextWindow: 300_000, contextModelWindow: 1_000_000, contextPercent: 71 }
  assert.equal(mark(configured).label, 'auto window')
  assert.equal(card(configured).title, '213k of 300k in the configured auto-compact window')
  assert.equal(card({ contextBasis: 'unknown' }).title, 'Context fill estimate')
  assert.equal(mark({ contextBasis: 'unknown' }).label, 'context')
})

const HEADLINE: SavingsHeadline = {
  usd30d: 237,
  usdWeek: null,
  tokens30d: 602_700_000,
  display: {
    kind: '30d',
    short: 'Saved $237/30d · 602.7M kept out',
    long: '$237 saved in 30 days · 602.7M tokens kept out of context',
    url: 'http://localhost:24842/token-optimizer#savings',
  },
}

test('savingsPill: the calm line gets the short figure from the headline', () => {
  const s = snap({ savingsHeadline: HEADLINE })
  const say = sentence(s, TZ)
  const pill = savingsPill(s, say)
  assert.equal(pill?.url, HEADLINE.display!.url)
  assert.match(pill?.text ?? '', /^\$[\d,]+ saved (in 30 days|this week)$|kept/)
})

test('savingsPill: no headline, no display, or a sentence that asks for something means no pill', () => {
  assert.equal(savingsPill(snap(), sentence(snap(), TZ)), null) // installs that predate savings_headline
  const noDisplay = snap({ savingsHeadline: { ...HEADLINE, display: null } })
  assert.equal(savingsPill(noDisplay, sentence(noDisplay, TZ)), null)
  const urgent = snap({ savingsHeadline: HEADLINE, fiveHour: { percentUsed: 95, resetsAt: '2026-10-03T19:20:00Z' } })
  assert.equal(savingsPill(urgent, sentence(urgent, TZ)), null)
  const armed = snap({ savingsHeadline: HEADLINE, freshArmed: true })
  assert.equal(savingsPill(armed, sentence(armed, TZ)), null)
})

test("tinySavings: the narrowest words, from the headline's own figures", () => {
  assert.equal(tinySavings(HEADLINE), '$237 saved · 30d')
  assert.equal(tinySavings({ ...HEADLINE, usdWeek: 41, display: { ...HEADLINE.display!, kind: 'week' } }), '$41 saved · week')
  assert.equal(tinySavings({ ...HEADLINE, usd30d: null, display: { ...HEADLINE.display!, kind: 'tokens' } }), '603M kept out · 30d')
  assert.equal(tinySavings({ ...HEADLINE, usd30d: null, tokens30d: null }), '')
  assert.equal(tinySavings(null), '')
  const s = snap({ savingsHeadline: HEADLINE })
  assert.equal(savingsPill(s, sentence(s, TZ))?.tiny, '$237 saved · 30d')
})

test('a saving never shows below zero, not even with words from an older version', () => {
  const loss = { ...HEADLINE, usd30d: -30, display: { ...HEADLINE.display!, short: 'Extra cost $30.00 in the last 30 days' } }
  const s = snap({ savingsHeadline: loss })
  const pill = savingsPill(s, sentence(s, TZ))
  assert.equal(pill?.text, '$0 saved in 30 days')
  assert.equal(pill?.tiny, '$0 saved · 30d')
})

test('keep-warm words without a kind quote no unfinished figure', () => {
  const open = { ...HEADLINE, usd30d: 5000, display: { ...HEADLINE.display!, kind: null, short: 'Keep-warm +$1.20 est.' } }
  const s = snap({ savingsHeadline: open })
  const pill = savingsPill(s, sentence(s, TZ))
  assert.equal(pill?.text, 'Keep-warm +$1.20 est.')
  assert.equal(pill?.tiny, '')
})
