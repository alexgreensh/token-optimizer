// The shared-prefix hooks against the engine's own dispatch: what the main
// conversation, a subagent, a resume and the off switch are each sent.
import { expect, mock, type Engine } from 'claude-code/testing'
import type { On } from 'claude-code'

import { test } from './world.ts'
import { SECTION_ID } from '../../src/prefix.ts'

const wrap = (text: string) => `<system-reminder>\n${text}\n</system-reminder>`
const AGENTS = 'Agents:\n- alpha: a'
const SKILLS = 'Skills:\n- demo: d'
const INPUT = {
  model: 'claude-opus-5-5', promptModel: 'claude-opus-5-5', surfaces: [], tools: ['Bash', 'Read'], outputStyle: null, traits: ['lean'],
} as const

interface Box { id: string; rows: number; off?: string; trial?: string; store: Map<string, { value: unknown; version: number }>; sent: { name: string; agentId?: string; text: string }[] }

/** One process: everything the hooks read, answered from `box` beneath them. */
function world(on: On, box: Box): void {
  on('session.id', () => ({ value: box.id }))
  on('session.cwd', () => ({ value: '/w' }))
  on('session.messages', () => ({ value: Array.from({ length: Math.min(1, box.rows) }, () => ({ role: 'user' as const, text: 'x', toolUses: [] })) }))
  mock.env(on, { ...(box.off === undefined ? {} : { TOKEN_OPTIMIZER_SHARED_PREFIX: box.off }), ...(box.trial === undefined ? {} : { TOKEN_OPTIMIZER_HOLDOUT: box.trial }) })
  on('command.list', () => ({ value: [{ name: 'demo', description: 'd', source: 'user' as const }] }) as never)
  on('store.get', (_$, e) => { const h = box.store.get(e.key); return { value: h?.value, version: h?.version ?? 0 } as never })
  on('store.set', (_$, e) => { const version = (box.store.get(e.key)?.version ?? 0) + 1; box.store.set(e.key, { value: JSON.parse(JSON.stringify(e.value)), version }); return { value: { isSet: true, version } } as never })
  on('prompt.compose', () => ({ sections: [{ id: 'core', text: 'core', scope: 'shared' as const }] }))
  on('session.append', (_$, e, next) => {
    const text = (e.message.content as { text?: string }[]).map(b => b.text ?? '').join('')
    box.sent.push({ name: e.message.name ?? '', agentId: e.agentId, text })
    return next(e)
  })
}

const row = ($: Engine, name: string, text: string, agentId?: string) =>
  $.session.append({ door: 'attachment', origin: { kind: 'engine' }, uuid: `${name}-${agentId ?? 'main'}`, agentId, message: { type: 'attachment', name, role: 'user', isMeta: true, content: [{ type: 'text', text: wrap(text) }] } } as never)

async function announce($: Engine, skills = SKILLS): Promise<string | undefined> {
  const { sections } = await $.prompt.compose(INPUT)
  await row($, 'agent_listing_delta', AGENTS)
  await row($, 'skill_listing', skills)
  // Learning runs behind the request: a few host round trips let it land.
  for (let i = 0; i < 6; i++) await $.prompt.compose(INPUT)
  return sections.find(s => s.id === SECTION_ID)?.text
}

const box = (over: Partial<Box> = {}): Box => ({ id: 'one', rows: 0, store: new Map(), sent: [], ...over })
const texts = (b: Box) => b.sent.map(s => s.text)

test('first session: nothing shared, every row whole; the next one: both in the section, no row', async ($, on) => {
  const b = box()
  world(on, b)
  expect(await announce($)).toBeUndefined()
  expect(texts(b)).toEqual([wrap(AGENTS), wrap(SKILLS)])
  b.id = 'two'; b.sent = []
  const section = await announce($)
  expect(section?.includes(AGENTS) && section.includes(SKILLS)).toBe(true)
  expect(texts(b)).toEqual(['', ''])
  expect((await $.prompt.compose(INPUT)).sections.find(s => s.id === SECTION_ID)?.text).toBe(section)
})

test("a subagent's rows always go out whole", async ($, on) => {
  const b = box()
  world(on, b)
  await announce($)
  b.id = 'two'; b.sent = []
  await $.prompt.compose(INPUT)
  await row($, 'agent_listing_delta', AGENTS, 'agent-1')
  await row($, 'skill_listing', SKILLS, 'agent-1')
  expect(texts(b)).toEqual([wrap(AGENTS), wrap(SKILLS)])
})

test('a changed listing goes out whole beside the section', async ($, on) => {
  const b = box()
  world(on, b)
  await announce($)
  b.id = 'two'; b.sent = []
  await announce($, `${SKILLS}\n- new: n`)
  expect(texts(b)).toEqual(['', wrap(`${SKILLS}\n- new: n`)])
})

test('a resumed conversation this store never shared stays plain', async ($, on) => {
  const b = box()
  world(on, b)
  await announce($)
  b.id = 'old'; b.rows = 4; b.sent = []
  expect(await announce($)).toBeUndefined()
  expect(texts(b)).toEqual([wrap(AGENTS), wrap(SKILLS)])
})

test('switched off: the engine is left alone', async ($, on) => {
  const b = box({ off: '0' })
  world(on, b)
  await announce($)
  b.id = 'two'; b.sent = []
  expect(await announce($)).toBeUndefined()
  expect(texts(b)).toEqual([wrap(AGENTS), wrap(SKILLS)])
})

test('an experiment with a control group runs: the engine is left alone', async ($, on) => {
  const b = box({ trial: '0.1' })
  world(on, b)
  await announce($)
  b.id = 'two'; b.sent = []
  expect(await announce($)).toBeUndefined()
  expect(texts(b)).toEqual([wrap(AGENTS), wrap(SKILLS)])
})
