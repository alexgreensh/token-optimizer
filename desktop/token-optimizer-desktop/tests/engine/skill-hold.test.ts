// Holding the skill list at its old size, against the engine's own dispatch.
import { expect, mock, type Engine } from 'claude-code/testing'
import type { On } from 'claude-code'

import { learn, shapeBook } from '../../src/skill-hold.ts'
import { test } from './world.ts'

const DIR = '/home/me/.claude/token-optimizer'
const POLICY = `${DIR}/skill-listing-policy/policy.json`
const TAIL = '\n\nThis list is shortened to save room: a description that ends in … is cut there.'
const BEFORE = `Skills:\n\n- old: ${'old words '.repeat(9)}\n- cut: some te…\n- last: l${TAIL}`
const REFILLED = `Skills:\n\n- old\n- cut: some text it never showed before…\n- last: l${TAIL}`
const HELD = `Skills:\n\n- old\n- cut: some te…\n- last: l${TAIL}`

interface Box { env: Record<string, string>; files: Record<string, string>; store: Map<string, { value: unknown; version: number }>; fraction?: number; broken?: boolean; said?: ('user' | 'assistant')[]; id?: string }

function world(on: On, box: Box): void {
  on('session.id', () => ({ value: box.id ?? 'one' }))
  on('session.messages', () => ({ value: (box.said ?? []).map(role => ({ role, text: 'x', toolUses: [] })) }))
  on('clock.now', () => ({ value: 5 }))
  mock.env(on, { HOME: '/home/me', ...box.env })
  on('settings.read', () => ({ value: box.fraction === undefined ? {} : { skillListingBudgetFraction: box.fraction } }) as never)
  on('fs.list', () => ({ value: [] }))
  on('fs.stat', (_$, e) => { const f = box.files[e.path]; if (f === undefined) throw new Error('ENOENT'); return { value: { kind: 'file' as const, size: f.length, mtimeMs: 1, isLink: false } } })
  on('fs.read', (_$, e) => ({ value: box.files[e.path]! }))
  on('store.get', (_$, e) => { if (box.broken) throw new Error('store'); const h = box.store.get(e.key); return { value: h?.value, version: h?.version ?? 0 } as never })
  on('store.set', (_$, e) => { const version = (box.store.get(e.key)?.version ?? 0) + 1; box.store.set(e.key, { value: JSON.parse(JSON.stringify(e.value)), version }); return { value: { isSet: true, version } } as never })
  on('prompt.attachment', (_$, e) => ({ text: e.text }))
}

const box = (over: Partial<Box> = {}): Box => ({ env: {}, files: {}, store: new Map(), ...over })
const APPLIED = { [POLICY]: JSON.stringify({ state: 'applied', owned_keys: ['old'], used_skills: ['last'] }) }

async function sent($: Engine, text: string, agentId?: string, settles = false): Promise<string | null> {
  const ask = () => $.prompt.attachment({ type: 'skill_listing', text, origin: { kind: 'engine' }, ...(agentId ? { agentId } : {}) } as never)
  const answer = await ask()
  // Learning runs behind the request, and only while no policy is in force: a few host round trips let it land.
  if (settles) for (let i = 0; i < 6; i++) await $.prompt.attachment({ type: 'todo_reminder', text: 'x', origin: { kind: 'engine' } } as never)
  return answer.text
}

/** Learns the list as it was, then turns the policy on. */
async function learned($: Engine, b: Box): Promise<void> {
  expect(await sent($, BEFORE, undefined, true)).toBe(BEFORE)
  b.files = APPLIED
}

test('learned first, then held at what was shown before, for subagents too', async ($, on) => {
  const b = box()
  world(on, b)
  await learned($, b)
  expect(await sent($, REFILLED)).toBe(HELD)
  expect(await sent($, REFILLED, 'agent-1')).toBe(HELD)
})

test('a subagent teaches nothing', async ($, on) => {
  const b = box()
  world(on, b)
  await sent($, BEFORE, 'agent-1', true)
  expect(b.store.size).toBe(0)
})

test('a new list size, a policy not in force and a broken store each leave the text alone', async ($, on) => {
  const b = box()
  world(on, b)
  await learned($, b)
  b.fraction = 0.02
  expect(await sent($, REFILLED)).toBe(REFILLED)
  b.fraction = undefined
  b.broken = true
  expect(await sent($, REFILLED)).toBe(REFILLED)
  b.broken = false
  b.files = { [POLICY]: '{"state":"reverted","owned_keys":[]}' }
  expect(await sent($, REFILLED)).toBe(REFILLED)
})

test('switched off, it neither learns nor cuts', async ($, on) => {
  const b = box({ env: { TOKEN_OPTIMIZER_SKILL_HOLD: '0' }, files: APPLIED })
  world(on, b)
  expect(await sent($, REFILLED)).toBe(REFILLED)
  b.files = {}
  await sent($, BEFORE, undefined, true)
  expect(b.store.size).toBe(0)
})

test('an experiment with a control group runs: it neither learns nor cuts', async ($, on) => {
  const store = new Map([['skill-hold', { value: learn(shapeBook(undefined), BEFORE, JSON.stringify([null, null, null]), 5) as unknown, version: 1 }]])
  const b = box({ env: { TOKEN_OPTIMIZER_HOLDOUT: '0.1' }, files: APPLIED, store })
  world(on, b)
  expect(await sent($, REFILLED)).toBe(REFILLED)
  b.files = {}
  await sent($, REFILLED, undefined, true)
  expect(b.store.get('skill-hold')!.version).toBe(1)
})

test('a conversation from before this mod keeps the list it was sent', async ($, on) => {
  const b = box()
  world(on, b)
  await learned($, b)
  expect(await sent($, REFILLED)).toBe(HELD)
  b.id = 'two'
  b.said = ['user', 'assistant']
  expect(await sent($, REFILLED)).toBe(REFILLED)
})
