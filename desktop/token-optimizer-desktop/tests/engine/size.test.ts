// The slim band: one line with a tiny Clawd, the + button and the five marks,
// its right end decided by the sentence; the user's size kept in $.store, with
// TOKEN_OPTIMIZER_STATUS_BAR_SIZE as the default when nothing is stored.
import { expect } from 'claude-code/testing'

import { BAND, START, stub, type World, test } from './world.ts'

const RED = '#d6453d' // clawd.ts LIGHT.bad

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

type CardNode = { type?: string; props?: Record<string, unknown>; children?: unknown[] }

/** What is wrong with a card tree: a fixed (hex) fill, a fill that is not the host's, or a word with a fixed ink. */
function cardFaults(card: unknown): string[] {
  const faults: string[] = []
  const walk = (n: unknown): void => {
    if (!n || typeof n === 'string') return
    const e = n as CardNode
    if (e.type === 'Box' && e.props?.position === 'absolute' && e.props.backgroundColor !== 'userMessageBackground') faults.push(`fill ${String(e.props.backgroundColor)}`)
    if (e.type === 'Text' && e.props?.color !== undefined) faults.push(`ink ${String(e.props?.color)}`)
    for (const c of e.children ?? []) walk(c)
  }
  walk(card)
  return faults
}

test('the card check catches the #367 pairs: a fixed light fill, a fixed dark ink (negative control)', () => {
  const old = { type: 'Box', props: { position: 'absolute', backgroundColor: '#ffffff' }, children: [{ type: 'Text', props: { color: '#1f1e1d' }, children: ['x'] }] }
  expect(cardFaults(old)).toEqual(['fill #ffffff', 'ink #1f1e1d'])
  const redOld = { type: 'Box', props: { position: 'absolute', backgroundColor: 'userMessageBackground' }, children: [{ type: 'Text', props: { color: '#d6453d' }, children: ['x'] }] }
  expect(cardFaults(redOld)).toEqual(['ink #d6453d'])
})

const CARD_STATES: Array<[string, (w: World) => void]> = [
  ['calm', () => {}],
  ['cold cache with a loss figure', w => { w.status = { ...w.status, requestAgoS: 2 * 3600 } }],
  ['warm cache nearing expiry', w => { w.status = { ...w.status, requestAgoS: 55 * 60 } }],
  ['context near full', w => { w.context = { window: 1_000_000, tokens: 950_000, percent: 95 } }],
  ['five-hour limit nearly used', w => { w.fiveHourUsed = 95 }],
]

for (const [name, setup] of CARD_STATES) {
  test(`a hover card pairs a host theme fill with the host text colour, never a fixed fill or ink: ${name} (#367)`, async ($, on) => {
    const w = stub(on)
    setup(w)
    await $.session.start(START)
    await w.clock.settle()
    const ui = await $.ui.mount({ ...BAND, surface: 'desktop' })
    for (const id of ['quality', 'context', 'cache', 'fiveHour', 'week']) {
      const mark = await ui.find({ key: `mark-${id}` })
      const cardsOf: unknown[] = []
      const find = (n: unknown): void => {
        if (!n || typeof n === 'string') return
        const e = n as CardNode
        if (e.type === 'Box' && e.props?.position === 'absolute') cardsOf.push(e)
        else for (const c of e.children ?? []) find(c)
      }
      find(mark)
      expect(cardsOf.length, id).toBe(1)
      expect(cardFaults(cardsOf[0]), id).toEqual([])
    }
    // The band outside the cards keeps its own colours: the title carries none, and a loss in the sentence stays the loss red.
    expect((await ui.find({ type: 'Text', text: 'Token Optimizer' }))?.props.color).toBeUndefined()
    if (name.startsWith('cold')) expect((await ui.findAll({ type: 'Text', text: '620k tokens' })).some(t => t.props.color === undefined && t.props.bold === true)).toBe(true) // the card's own loss figure: bold, host colour
    if (name.startsWith('cold')) expect((await ui.findAll({ type: 'Text', text: '620k tokens' })).some(t => t.props.color === RED)).toBe(true)
  })
}
