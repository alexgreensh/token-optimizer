// TOKEN_OPTIMIZER_STATUS_BAR_CARDS=0 turns the explanations off (#367). #391 moved them from
// hover cards to click-to-open panels and its rework dropped the engine test for the off switch.
import { expect } from 'claude-code/testing'

import { BAND, START, stub, test } from './world.ts'

test('TOKEN_OPTIMIZER_STATUS_BAR_CARDS=0: marks stay, nothing opens an explanation (#367)', async ($, on) => {
  const w = stub(on, { env: { TOKEN_OPTIMIZER_STATUS_BAR_CARDS: '0' } })
  await $.session.start(START)
  await w.clock.settle()
  const ui = await $.ui.mount({ ...BAND, surface: 'desktop' })
  for (const id of ['quality', 'context', 'cache']) {
    expect(await ui.find({ key: `mark-${id}` }), id).toBeDefined()
    expect(await ui.find({ key: `explain-${id}` }), `${id} is not a button`).toBeUndefined()
    expect(await ui.find({ key: `panel-${id}` }), `${id} has no panel`).toBeUndefined()
  }
})

test('explanations stay on by default: each mark is a button with its own panel (#367)', async ($, on) => {
  const w = stub(on)
  await $.session.start(START)
  await w.clock.settle()
  const ui = await $.ui.mount({ ...BAND, surface: 'desktop' })
  for (const id of ['quality', 'context', 'cache']) {
    expect(await ui.find({ key: `explain-${id}` }), `${id} button`).toBeDefined()
    expect(await ui.find({ key: `panel-${id}` }), `${id} panel`).toBeDefined()
  }
})
