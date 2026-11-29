// The slim band: one line with a tiny Clawd, the + button and the five marks,
// its right end decided by the sentence; the user's size kept in $.store, with
// TOKEN_OPTIMIZER_STATUS_BAR_SIZE as the default when nothing is stored.
import { expect } from 'claude-code/testing'

import { BAND, START, stub, type World, test } from './world.ts'

type Finder = { findAll: (q: { type: string; text?: string }) => Promise<{ text: string; props: Record<string, unknown> }[]> }

/** Text elements showing exactly `text` (the kit's string query matches a substring). */
async function exactly(ui: Finder, text: string) {
  return (await ui.findAll({ type: 'Text', text })).filter(t => t.text === text)
}

async function clawd(ui: { findAll: (q: { type: string }) => Promise<{ props: Record<string, unknown> }[]> }) {
  return (await ui.findAll({ type: 'Svg' })).find(s => String(s.props.alt).startsWith('Clawd: '))
}

test('the – button slims the band to one line; + brings the full band back', async ($, on) => {
  const w = stub(on)
  await $.session.start(START)
  await w.clock.settle()
  const ui = await $.ui.mount({ ...BAND, surface: 'desktop' })

  expect((await exactly(ui, 'Token Optimizer')).length).toBeGreaterThan(0)
  expect((await ui.find({ key: 'size' }))?.props.label).toBe('–')

  await ui.press({ key: 'size' })

  // One line: no title, the row folded, its arrow still there. Clawd at 24 x 19.
  expect(await ui.find({ type: 'Text', text: 'Token Optimizer' })).toBeUndefined()
  expect((await ui.find({ key: 'details' }))?.props.label).toBe('▾')
  expect(await ui.find({ key: 'row' })).toBeUndefined()
  expect((await ui.find({ key: 'size' }))?.props.label).toBe('+')
  const tiny = await clawd(ui)
  expect(tiny?.props.width).toBe(24)
  expect(tiny?.props.height).toBe(19)

  // The five marks stay, each with its word.
  for (const id of ['quality', 'context', 'cache', 'fiveHour', 'week']) {
    expect(await ui.find({ key: `mark-${id}` }), id).toBeDefined()
  }
  for (const word of ['quality', 'context', 'cache', '5 hours', 'week']) {
    expect((await exactly(ui, word)).length, word).toBeGreaterThan(0)
  }
  // Calm: no action and no sentence, but the gauges row still ends with its link.
  expect(await ui.find({ key: 'action' })).toBeUndefined()
  expect(await ui.find({ type: 'Text', text: 'All clear.' })).toBeUndefined()
  expect((await ui.find({ key: 'dashboard' }))?.props.label).toBe('Dashboard ↗')
  expect(w.store['status-bar-size']).toBe('slim')

  await ui.press({ key: 'size' })

  expect((await exactly(ui, 'Token Optimizer')).length).toBeGreaterThan(0)
  expect(await ui.find({ key: 'details' })).toBeDefined()
  const big = await clawd(ui)
  expect(big?.props.width).toBe(72)
  expect(w.store['status-bar-size']).toBe('full')
})

test('a slim choice survives a new session; a stored one needs no press at all', async ($, on) => {
  const w = stub(on)
  await $.session.start(START)
  await w.clock.settle()
  const ui = await $.ui.mount({ ...BAND, surface: 'desktop' })
  await ui.press({ key: 'size' })
  expect((await ui.find({ key: 'size' }))?.props.label).toBe('+')

  // A new session keeps the user's size (it is theirs, not the session's).
  await $.session.start(START)
  await w.clock.settle()
  const ui2 = await $.ui.mount({ ...BAND, surface: 'desktop' })
  expect((await ui2.find({ key: 'size' }))?.props.label).toBe('+')
  expect(await ui2.find({ type: 'Text', text: 'Token Optimizer' })).toBeUndefined()
})

test('a size stored from a previous run draws slim before any press', async ($, on) => {
  const w = stub(on, { store: { 'status-bar-size': 'slim' } })
  await $.session.start(START)
  await w.clock.settle()
  const ui = await $.ui.mount({ ...BAND, surface: 'desktop' })
  expect((await ui.find({ key: 'size' }))?.props.label).toBe('+')
  expect(await ui.find({ type: 'Text', text: 'Token Optimizer' })).toBeUndefined()
})

test('TOKEN_OPTIMIZER_STATUS_BAR_SIZE is the default when nothing is stored', async ($, on) => {
  const w = stub(on, { env: { TOKEN_OPTIMIZER_STATUS_BAR_SIZE: 'slim' } })
  await $.session.start(START)
  await w.clock.settle()
  const ui = await $.ui.mount({ ...BAND, surface: 'desktop' })
  expect((await ui.find({ key: 'size' }))?.props.label).toBe('+')
})

test('an env value that is not slim draws the full band', async ($, on) => {
  const w = stub(on, { env: { TOKEN_OPTIMIZER_STATUS_BAR_SIZE: 'wide' } })
  await $.session.start(START)
  await w.clock.settle()
  const ui = await $.ui.mount({ ...BAND, surface: 'desktop' })
  expect((await ui.find({ key: 'size' }))?.props.label).toBe('–')
  expect((await exactly(ui, 'Token Optimizer')).length).toBeGreaterThan(0)
})

test('a stored click beats the env default', async ($, on) => {
  const w = stub(on, { env: { TOKEN_OPTIMIZER_STATUS_BAR_SIZE: 'slim' }, store: { 'status-bar-size': 'full' } })
  await $.session.start(START)
  await w.clock.settle()
  const ui = await $.ui.mount({ ...BAND, surface: 'desktop' })
  expect((await ui.find({ key: 'size' }))?.props.label).toBe('–')
  expect((await exactly(ui, 'Token Optimizer')).length).toBeGreaterThan(0)
})

test('a press under an env default writes the other size, which wins next run', async ($, on) => {
  const w = stub(on, { env: { TOKEN_OPTIMIZER_STATUS_BAR_SIZE: 'slim' } })
  await $.session.start(START)
  await w.clock.settle()
  const ui = await $.ui.mount({ ...BAND, surface: 'desktop' })
  await ui.press({ key: 'size' })
  expect((await ui.find({ key: 'size' }))?.props.label).toBe('–')
  expect(w.store['status-bar-size']).toBe('full')
})

test('a refused write still switches the band; it just does not persist', async ($, on) => {
  const w = stub(on, { storeSetFails: 1 })
  await $.session.start(START)
  await w.clock.settle()
  const ui = await $.ui.mount({ ...BAND, surface: 'desktop' })
  await ui.press({ key: 'size' })
  expect((await ui.find({ key: 'size' }))?.props.label).toBe('+')
  expect(await ui.find({ type: 'Text', text: 'Token Optimizer' })).toBeUndefined()
  expect(w.store['status-bar-size']).toBeUndefined()
})

test('the unfolded row opens under the slim line and follows the user across sizes', async ($, on) => {
  const w = stub(on)
  await $.session.start(START)
  await w.clock.settle()
  const ui = await $.ui.mount({ ...BAND, surface: 'desktop' })
  await ui.press({ key: 'size' })
  expect(await ui.find({ key: 'row' })).toBeUndefined()

  // Slim keeps the arrow: the row is where branch, time, tool calls, checkpoint and savings live.
  await ui.press({ key: 'details' })
  expect(await ui.find({ key: 'row' })).toBeDefined()
  expect((await ui.find({ key: 'details' }))?.props.label).toBe('▴')
  expect(await ui.find({ type: 'Text', text: 'Token Optimizer' })).toBeUndefined()

  // Back to full: still open. Slim again: still open.
  await ui.press({ key: 'size' })
  expect(await ui.find({ key: 'row' })).toBeDefined()
  await ui.press({ key: 'size' })
  expect(await ui.find({ key: 'row' })).toBeDefined()

  await ui.press({ key: 'details' })
  expect(await ui.find({ key: 'row' })).toBeUndefined()
  expect((await ui.find({ key: 'size' }))?.props.label).toBe('+')
})

test('a sentence with a button shows its icon and that button on the slim line, nothing else', async ($, on) => {
  const w = stub(on)
  const key = Object.keys(w.files).find(k => k.includes('quality-cache-sess-1'))!
  w.files[key] = [1, JSON.stringify({ ...JSON.parse(w.files[key]![1]), resource_health: 60 })]
  await $.session.start(START)
  await w.clock.settle()
  const ui = await $.ui.mount({ ...BAND, surface: 'desktop' })
  await ui.press({ key: 'size' })
  expect((await ui.find({ key: 'action' }))?.props.label).toBe('Clean up')
  // The sentence itself stays off the line: the button says it.
  expect(await ui.find({ type: 'Text', text: /Quality slipped/ })).toBeUndefined()
})

test('a bad sentence with no button shows its icon and text on the slim line', async ($, on) => {
  const w = stub(on, { fiveHourUsed: 95 })
  await $.session.start(START)
  await w.clock.settle()
  const ui = await $.ui.mount({ ...BAND, surface: 'desktop' })
  await ui.press({ key: 'size' })
  expect(await ui.find({ key: 'action' })).toBeUndefined()
  expect(await ui.find({ type: 'Text', text: /5-hour limit 95% used/ })).toBeDefined()
})

test('the slim line keeps the hover cards on its marks', async ($, on) => {
  const w = stub(on)
  await $.session.start(START)
  await w.clock.settle()
  const ui = await $.ui.mount({ ...BAND, surface: 'desktop' })
  await ui.press({ key: 'size' })
  // The cache card's title text is drawn (hidden until hovered, as in full mode).
  expect(await ui.find({ type: 'Text', text: /^Warm for / })).toBeDefined()
})

test('TOKEN_OPTIMIZER_STATUS_BAR_CARDS=0 draws no hover cards, in either size (#367)', async ($, on) => {
  const w = stub(on, { env: { TOKEN_OPTIMIZER_STATUS_BAR_CARDS: '0' } })
  await $.session.start(START)
  await w.clock.settle()
  const ui = await $.ui.mount({ ...BAND, surface: 'desktop' })
  expect(await ui.find({ type: 'Text', text: /^Warm for / })).toBeUndefined()
  // The marks themselves are still there.
  expect(await ui.find({ key: 'mark-cache' })).toBeDefined()
  await ui.press({ key: 'size' })
  expect(await ui.find({ type: 'Text', text: /^Warm for / })).toBeUndefined()
  expect(await ui.find({ key: 'mark-cache' })).toBeDefined()
})

test('hover cards stay on by default (#367)', async ($, on) => {
  const w = stub(on)
  await $.session.start(START)
  await w.clock.settle()
  const ui = await $.ui.mount({ ...BAND, surface: 'desktop' })
  expect(await ui.find({ type: 'Text', text: /^Warm for / })).toBeDefined()
})

test("every hover card takes the app's own colours: no fixed fill, no fixed text colour (#367)", async ($, on) => {
  const w = stub(on)
  await $.session.start(START)
  await w.clock.settle()
  const ui = await $.ui.mount({ ...BAND, surface: 'desktop' })
  for (const id of ['quality', 'context', 'cache', 'fiveHour', 'week']) {
    const mark = await ui.find({ key: `mark-${id}` })
    const texts: Array<{ props?: Record<string, unknown> }> = []
    let cards = 0
    const walk = (n: unknown, inCard: boolean): void => {
      if (!n || typeof n === 'string') return
      const e = n as { type?: string; props?: Record<string, unknown>; children?: unknown[] }
      const card = !inCard && e.props?.position === 'absolute'
      if (card) {
        cards++
        expect(e.props?.backgroundColor).toBeUndefined()
      }
      const here = inCard || card
      if (here && e.type === 'Text') texts.push(e)
      for (const c of e.children ?? []) walk(c, here)
    }
    walk(mark, false)
    expect(cards).toBe(1)
    expect(texts.length).toBeGreaterThan(0)
    for (const t of texts) expect(t.props?.color).toBeUndefined()
  }
})

const hiddenPictures = async (ui: { find: (q: object) => Promise<unknown> }) => {
  const hidden: unknown[] = []
  const walk = (n: unknown, inHidden: boolean): void => {
    if (!n || typeof n === 'string') return
    const e = n as { type?: string; props?: Record<string, unknown>; children?: unknown[] }
    const here = inHidden || e.props?.display === 'none'
    if (here && e.type === 'Svg') hidden.push(e)
    for (const c of e.children ?? []) walk(c, here)
  }
  walk(await ui.find({ key: 'band' }), false)
  return hidden
}

test('pointing at the full band pops up no extra Clawd picture (#367)', async ($, on) => {
  const w = stub(on)
  await $.session.start(START)
  await w.clock.settle()
  const ui = await $.ui.mount({ ...BAND, surface: 'desktop' })
  await w.clock.advance(5000) // past the wake-up, when he is watching
  await w.clock.settle()
  expect(await hiddenPictures(ui)).toEqual([])
})

test('pointing at the slim band pops up no extra Clawd picture (#367)', async ($, on) => {
  const w = stub(on, { store: { 'status-bar-size': 'slim' } })
  await $.session.start(START)
  await w.clock.settle()
  const ui = await $.ui.mount({ ...BAND, surface: 'desktop' })
  await w.clock.advance(5000) // past the wake-up, when he is watching
  await w.clock.settle()
  expect(await hiddenPictures(ui)).toEqual([])
})
