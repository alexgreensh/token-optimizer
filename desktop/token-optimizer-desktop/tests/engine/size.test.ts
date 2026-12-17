// One band, one line: the band's own width (bodyColumns) decides what fits on it.
import { expect } from 'claude-code/testing'

import { BAND, HEADLINE, START, stub, type World, test } from './world.ts'
import type { Engine } from 'claude-code/testing'
import type { On } from 'claude-code'

const calm = (): World['status'] => ({
  savings: null,
  savings_headline: HEADLINE,
  savings_state: 'ready',
  savings_reason: null,
  requestAgoS: 60,
  cache_lifetime: '1h',
})

async function mount($: Engine, on: On, bodyColumns: number, patch: Partial<World> = {}) {
  const w = stub(on, { status: calm(), ...patch })
  await $.session.start(START)
  await w.clock.settle()
  const ui = await $.ui.mount({ ...BAND, props: { ...BAND.props, bodyColumns }, surface: 'desktop' })
  return { w, ui }
}

const ALL = ['quality', 'context', 'cache', 'fiveHour', 'week']

test('every width: five marks, Dashboard and Keep warm on the band; no title, no size button', async ($, on) => {
  const { ui } = await mount($, on, 85)
  for (const id of ALL) expect(await ui.find({ key: `mark-${id}` }), id).toBeDefined()
  expect(await ui.find({ key: 'dashboard' })).toBeDefined()
  expect((await ui.find({ key: 'row-warm' }))?.props.label).toBe('Keep warm')
  expect(await ui.find({ key: 'size' })).toBeUndefined()
  expect(await ui.find({ type: 'Text', text: 'Token Optimizer' })).toBeUndefined()
})

test('wide: savings are spelled out on the band, and not twice', async ($, on) => {
  const { ui } = await mount($, on, 160)
  expect(await ui.find({ type: 'Text', text: HEADLINE.display.long })).toBeDefined()
  await ui.press({ key: 'details' })
  expect((await ui.findAll({ type: 'Text', text: HEADLINE.display.long })).length).toBe(1)
})

test('narrower: short savings on the band, the full line in the row', async ($, on) => {
  const { ui } = await mount($, on, 110)
  expect(await ui.find({ type: 'Text', text: '$237 saved in 30 days' })).toBeDefined()
  await ui.press({ key: 'details' })
  expect(await ui.find({ type: 'Text', text: HEADLINE.display.long })).toBeDefined()
})

test('a warning says its reason beside its button', async ($, on) => {
  const { ui } = await mount($, on, 110, { status: { ...calm(), requestAgoS: 2 * 3600 } })
  expect((await ui.find({ key: 'action' }))?.props.label).toBe('Clean up first')
  expect(await ui.find({ type: 'Text', text: 'Cache is cold.' })).toBeDefined()
  expect(await ui.find({ key: 'row-warm' })).toBeUndefined()
})

test('limits an earlier run saw stand in while the engine reports none', async ($, on) => {
  const week = { percentUsed: 19, resetsAt: '2099-01-01T00:00:00Z' }
  const { ui } = await mount($, on, 160, { dropFiveHour: true, store: { 'rate-limits': { fiveHour: week, week } } })
  expect(await ui.find({ key: 'mark-fiveHour' })).toBeDefined()
})
