// The beta report of 2026-12-17: at a normal width the savings were cut mid-word with their
// outline gone, "Dashboard" cut to "Dashbo", and the top line broke in two.
import { expect } from 'claude-code/testing'

import { BAND, HEADLINE, START, stub, type World, test } from './world.ts'
import { headlineRoom } from '../../src/size.ts'
import type { Engine } from 'claude-code/testing'

const calm = (): World['status'] => ({
  savings: null,
  savings_headline: HEADLINE,
  savings_state: 'ready',
  savings_reason: null,
  requestAgoS: 60,
  cache_lifetime: '1h',
})

// bodyColumns counts "0"-widths: about 8px each in the app's text size.
const CELL_PX = 8
const WIDTHS_PX = [560, 655, 760, 900]

const mountAt = ($: Engine, bodyColumns: number) => $.ui.mount({ ...BAND, props: { ...BAND.props, bodyColumns }, surface: 'desktop' })
type Mounted = Awaited<ReturnType<typeof mountAt>>
const savingsText = async (ui: Mounted) => (await ui.findAll({ type: 'Text' })).find(t => (t.text ?? '').startsWith('$237 saved'))

for (const px of WIDTHS_PX) {
  const columns = Math.floor(px / CELL_PX)
  test(`a ${px}px band: one savings line that fits, nothing clipped, Dashboard reachable`, async ($, on) => {
    const w = stub(on, { status: calm() })
    await $.session.start(START)
    await w.clock.settle()
    const ui = await mountAt($, columns)

    const head = await savingsText(ui)
    expect(head, 'savings line').toBeDefined()
    expect(head?.props.wrap).toBe('truncate-end')
    const words = head?.text ?? ''
    expect(words.length <= headlineRoom(columns), `"${words}" fits ${headlineRoom(columns)} cells`).toBe(true)

    // The words give way, so their widest line never sets the band's width.
    expect((await ui.find({ key: 'words' }))?.props.minWidth).toBe(0)
    expect((await ui.find({ key: 'buttons' }))?.props.flexWrap).toBe('wrap')
    expect((await ui.find({ key: 'dashboard' }))?.props.label).toBe('Dashboard ↗')
    for (const id of ['quality', 'context', 'cache', 'fiveHour', 'week']) expect(await ui.find({ key: `mark-${id}` }), id).toBeDefined()
  })
}

test('narrow to wide, the savings words step up: tiny, short, long', async ($, on) => {
  const w = stub(on, { status: calm() })
  await $.session.start(START)
  await w.clock.settle()
  const said = async (bodyColumns: number) => {
    const ui = await mountAt($, bodyColumns)
    return (await savingsText(ui))?.text
  }
  expect(await said(30)).toBe('$237 saved · 30d')
  expect(await said(70)).toBe('$237 saved in 30 days')
  expect(await said(160)).toBe(HEADLINE.display.long)
})
