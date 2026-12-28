// Pausing the grey next-prompt guess, against the engine's own dispatch.
import { expect, mock, type Engine } from 'claude-code/testing'
import type { On } from 'claude-code'

import { test } from './world.ts'
import { PAUSE_AFTER, emptyBook } from '../../src/suggestions.ts'

interface Box { env: Record<string, string>; setting?: boolean; store: Map<string, { value: any; version: number }>; made: number; canStore?: boolean }
const KEY = 'suggestion-pause'

function world(on: On, box: Box): void {
  on('session.id', () => ({ value: 'one' }))
  on('clock.now', () => ({ value: 5 }))
  mock.env(on, box.env)
  on('settings.read', () => ({ value: box.setting === undefined ? {} : { promptSuggestionEnabled: box.setting } }) as never)
  on('store.get', (_$, e) => { const h = box.store.get(e.key); return { value: h?.value, version: h?.version ?? 0 } as never })
  on('store.set', (_$, e) => { if (box.canStore === false) return { value: { isSet: false, version: 0 } } as never; const version = (box.store.get(e.key)?.version ?? 0) + 1; box.store.set(e.key, { value: JSON.parse(JSON.stringify(e.value)), version }); return { value: { isSet: true, version } } as never })
  on('ui.offer', () => { box.made += 1; return { isShown: true } })
  on('prompt.suggest', () => ({ isShown: true }))
  on('prompt.submit', (_$, e) => ({ text: e.text }))
}

const box = (misses: number, over: Partial<Box> = {}): Box => ({ env: {}, store: new Map([[KEY, { value: { ...emptyBook(), misses, isPaused: misses >= PAUSE_AFTER }, version: 1 }]]), made: 0, ...over })
const offer = ($: Engine) => $.ui.offer({ kind: 'suggestion', place: 'prompt', id: 'prompt-suggestion' } as never)
const book = (b: Box) => b.store.get(KEY)!.value
async function answer($: Engine, guess: string, text: string, over: object = {}): Promise<void> {
  await $.prompt.suggest({ text: guess, origin: { kind: 'suggestion' } } as never)
  await $.prompt.submit({ text, wait: false, origin: { kind: 'composer' }, ...over } as never)
  // Counting runs behind the prompt: a few host round trips let it land.
  for (let i = 0; i < 6; i++) await $.prompt.suggest({ text: '', origin: { kind: 'plugin', name: 'x' } } as never)
}

test('learning lets the guess through; paused declines it and writes the skip down', async ($, on) => {
  const b = box(0)
  world(on, b)
  expect((await offer($)).isShown).toBe(true)
  b.store = box(PAUSE_AFTER).store
  expect((await offer($)).isShown).toBe(false)
  expect(b.made).toBe(1)
  expect(book(b).owed).toEqual([{ sid: 'one', at: 5 }])
})

test('a prompt typed over a guess is a miss, the last one pauses, and a used guess brings them back', async ($, on) => {
  const b = box(PAUSE_AFTER - 1)
  world(on, b)
  await answer($, 'run the tests', 'now update the docs')
  expect(book(b).isPaused).toBe(true)
  await answer($, 'run the tests', 'run the tests please')
  expect(book(b).isPaused).toBe(false)
  expect(book(b).misses).toBe(0)
})

test('commands, other senders and prompts with no guess on show are no evidence', async ($, on) => {
  const b = box(3)
  world(on, b)
  await answer($, 'run the tests', '/help')
  await answer($, 'run the tests', 'a note', { origin: { kind: 'peer' } })
  expect(book(b).misses).toBe(3)
})

test('the off switch keeps every guess', async ($, on) => {
  const b = box(PAUSE_AFTER, { env: { TOKEN_OPTIMIZER_SUGGESTION_PAUSE: '0' } })
  world(on, b)
  expect((await offer($)).isShown).toBe(true)
})

test('an experiment with a control group runs: every guess is made', async ($, on) => {
  const b = box(PAUSE_AFTER, { env: { TOKEN_OPTIMIZER_HOLDOUT: '0.1' } })
  world(on, b)
  expect((await offer($)).isShown).toBe(true)
})

test('a person who turned the guesses on by name keeps them', async ($, on) => {
  const b = box(PAUSE_AFTER, { setting: true })
  world(on, b)
  expect((await offer($)).isShown).toBe(true)
})

test('the host variable set to 1 keeps them', async ($, on) => {
  const b = box(PAUSE_AFTER, { env: { CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION: '1' } })
  world(on, b)
  expect((await offer($)).isShown).toBe(true)
})

test('a skip that cannot be written down is not taken', async ($, on) => {
  const b = box(PAUSE_AFTER, { canStore: false })
  world(on, b)
  expect((await offer($)).isShown).toBe(true)
})

test('an upsell is none of our business', async ($, on) => {
  const b = box(PAUSE_AFTER)
  world(on, b)
  expect((await $.ui.offer({ kind: 'upsell', place: 'toast', id: 'x' } as never)).isShown).toBe(true)
})
