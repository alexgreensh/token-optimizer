import assert from 'node:assert/strict'
import { test } from 'node:test'
import {
  LISTINGS, MAX_SESSIONS, MAX_SETUPS, MAX_TEXT, SECTION_HEAD,
  emptyBook, hashText, listingText, onCompaction, onCompose, onRow, refsForSession, refsForSetup, sectionText, setupKey, shapeBook, takesPart, textsOf, withSession, withSetup,
  type Thread,
} from '../../src/prefix.ts'

const A = 'Available agent types:\n- alpha: does alpha'
const M = 'Server one: use it well'
const K = 'Skills:\n- demo: a demo skill'
const all = { agent_listing_delta: A, mcp_instructions_delta: M, skill_listing: K }
const fresh = (over: Partial<Thread> = {}): Thread => ({ id: 's', key: 'k', shared: all, round: 'start', isSent: true, seen: {}, ...over })
const setup = { model: 'claude-opus-5-5', cwd: '/w', tools: ['Read', 'Bash'], commands: [{ name: 'demo', description: 'd' }] }

test('the section is the same bytes whatever order the texts were learned in', () => {
  assert.equal(sectionText({ skill_listing: K, agent_listing_delta: A }), sectionText({ agent_listing_delta: A, skill_listing: K }))
  assert.equal(sectionText(all), [SECTION_HEAD, A, M, K].join('\n\n'))
})

test('start round: equal rows are left out, and nothing is said when all three came', () => {
  let t = fresh()
  for (const name of LISTINGS) {
    const step = onRow(t, name, all[name])
    assert.deepEqual(step.answer, { do: 'drop' }, name)
    t = step.thread
    if (name === 'skill_listing') assert.deepEqual(step.learned, all)
    else assert.equal(step.learned, null)
  }
  assert.equal(t.round, null)
})

test('a row that differs by one character goes out whole (I1)', () => {
  assert.deepEqual(onRow(fresh(), 'agent_listing_delta', A + '.').answer, { do: 'keep' })
})

test('a plain conversation keeps every row and still learns', () => {
  let t = fresh({ shared: null })
  const said = LISTINGS.map(name => { const s = onRow(t, name, all[name]); t = s.thread; return [s.answer.do, s.learned] })
  assert.deepEqual(said, [['keep', null], ['keep', null], ['keep', all]])
})

test('a listing that never came is taken back in the last row (I5)', () => {
  const t = onRow(fresh(), 'agent_listing_delta', A).thread
  const same = onRow(t, 'skill_listing', K)
  assert.equal(same.answer.do, 'say')
  assert.match((same.answer as { text: string }).text, /^The listing of MCP server instructions .* does not apply/)
  const changed = onRow(t, 'skill_listing', K + '\n- new: n')
  assert.ok((changed.answer as { text: string }).text.startsWith(K + '\n- new: n\n\nThe listing of MCP'))
  assert.deepEqual(same.learned, { agent_listing_delta: A, skill_listing: K })
})

test('between rounds a row equal to the section still goes out: it is news (I6)', () => {
  assert.deepEqual(onRow(fresh({ round: null }), 'mcp_instructions_delta', M).answer, { do: 'keep' })
})

test('after a compaction equal rows are left out, the late MCP row goes out, nothing is learned', () => {
  let t = onCompaction(fresh({ round: null }))
  let s = onRow(t, 'agent_listing_delta', A); assert.equal(s.answer.do, 'drop'); t = s.thread
  s = onRow(t, 'skill_listing', K); assert.equal(s.answer.do, 'say'); assert.equal(s.learned, null); t = s.thread
  assert.equal(onRow(t, 'mcp_instructions_delta', M).answer.do, 'keep')
})

test('a row of unknown shape is never replaced', () => {
  assert.deepEqual(onRow(fresh(), 'skill_listing', null).answer, { do: 'keep' })
  const wrap = (text: string) => ({ content: [{ type: 'text', text }] })
  assert.equal(listingText(wrap(`<system-reminder>\n${K}\n</system-reminder>`)), K)
  assert.equal(listingText(wrap(`<system-reminder>\n${K}\n</system-reminder>\n`)), K)
  assert.equal(listingText(wrap(K)), null)
  assert.equal(listingText(wrap('<system-reminder>\n</system-reminder>')), null)
  assert.equal(listingText({ content: [{ type: 'text', text: 'a' }, { type: 'text', text: 'b' }] }), null)
  assert.equal(listingText({ content: 'a' }), null)
})

test('only models that take these rows as system messages take part (I4)', () => {
  for (const m of ['claude-opus-5-5', 'claude-opus-5-6', 'claude-sonnet-5', 'claude-haiku-5-5-20261001', 'claude-fable-5-2', 'claude-opus-5-5[1m]']) assert.ok(takesPart(m), m)
  for (const m of ['claude-opus-4-1', 'claude-3-5-sonnet-20241022', 'gpt-6', '', 'my-claude-opus-5', 'us.anthropic.claude-opus-5-5']) assert.ok(!takesPart(m), m)
})

test('the setup key ignores tool order and sees every other change', () => {
  const k = setupKey(setup)
  assert.equal(setupKey({ ...setup, tools: ['Bash', 'Read'] }), k)
  for (const other of [{ ...setup, model: 'claude-opus-5-6' }, { ...setup, cwd: '/x' }, { ...setup, tools: ['Read'] }, { ...setup, commands: [{ name: 'demo', description: 'e' }] }])
    assert.notEqual(setupKey(other), k)
})

test('the book learns, answers, and writes nothing when nothing changed', () => {
  const b = withSetup(emptyBook(), 'k', all)
  assert.deepEqual(textsOf(b, refsForSetup(b, 'k')), all)
  assert.equal(withSetup(b, 'k', all), b)
  assert.equal(withSetup(b, 'other', {}), b)
  const c = withSetup(b, 'k', { ...all, skill_listing: K + '!' })
  assert.equal(textsOf(c, refsForSetup(c, 'k'))!.skill_listing, K + '!')
  assert.equal(Object.keys(c.texts).length, 3, 'the text nothing names any more is gone')
})

test('a conversation keeps its own texts after its setup moved on', () => {
  let b = withSetup(emptyBook(), 'k', all)
  b = withSession(b, 's1', refsForSetup(b, 'k'))
  b = withSetup(b, 'k', { skill_listing: 'new' })
  assert.deepEqual(textsOf(b, refsForSession(b, 's1')), all)
})

test('the book stays small and drops oversized texts', () => {
  let b = withSetup(emptyBook(), 'big', { skill_listing: 'x'.repeat(MAX_TEXT + 1) })
  assert.equal(b.setups.length, 0)
  for (let i = 0; i < 80; i++) { b = withSetup(b, `k${i}`, { skill_listing: `t${i}` }); b = withSession(b, `s${i}`, refsForSetup(b, `k${i}`)) }
  assert.equal(b.setups.length, MAX_SETUPS)
  assert.equal(b.sessions.length, MAX_SESSIONS)
  assert.ok(Object.keys(b.texts).length <= MAX_SETUPS + MAX_SESSIONS)
})

test('a damaged book is empty, and a changed text is not trusted', () => {
  for (const raw of [undefined, null, 1, 'x', {}, { v: 2, texts: {}, setups: [], sessions: [] }, { v: 1, texts: {}, setups: {}, sessions: [] }]) assert.deepEqual(shapeBook(raw), emptyBook())
  const b = withSetup(emptyBook(), 'k', all)
  const h = hashText(K)
  const bad = shapeBook({ ...b, texts: { ...b.texts, [h]: 'tampered' } })
  assert.equal(refsForSetup(bad, 'k').skill_listing, undefined)
  assert.equal(textsOf(b, { skill_listing: 'missing' }), null)
  assert.deepEqual(shapeBook(JSON.parse(JSON.stringify(b))), b)
  assert.deepEqual(shapeBook({ ...b, setups: [{ key: 'k', refs: { __proto__: 'x', skill_listing: 'constructor' } }] }).setups[0]!.refs, {})
})

test('a section that went out goes out every time, however late the hook is (I3)', () => {
  const first = fresh({ isSent: false })
  assert.equal(onCompose(first, true).shared, null)
  const sent = onCompose(first, false)
  assert.equal(sent.isSent, true)
  assert.equal(onCompose(sent, true), sent)
  assert.equal(onCompose(onCompaction(sent), true).shared, sent.shared)
})

test('no row is emptied before the section went out (I1)', () => {
  assert.deepEqual(onRow(fresh({ isSent: false }), 'mcp_instructions_delta', M).answer, { do: 'keep' })
  assert.deepEqual(onRow(fresh({ isSent: false }), 'skill_listing', all.skill_listing!).answer, { do: 'keep' })
})

/** One process with the real hooks over a made-up engine: `left` is the hook time a compose has. */
async function process(id: string, rows: number, store: Map<string, { value: unknown; version: number }>) {
  const path = '../../hooks/prefix.ts'
  const { registerSharedPrefix } = await import(path)
  const hooks: { compose?: Function; attachment?: Function } = {}
  registerSharedPrefix((event: string, a: unknown, b?: unknown) => {
    if (event === 'prompt.compose') hooks.compose = a as Function
    else if ((a as { door: string }).door === 'attachment') hooks.attachment = b as Function
  })
  const $ = {
    session: { id: async () => id, cwd: async () => '/w', messages: async () => Array.from({ length: rows }, () => ({})) },
    env: { get: async () => undefined },
    command: { list: async () => [{ name: 'demo', description: 'd', source: 'user' }] },
    store: {
      get: async (key: string, how?: { isVersioned?: boolean }) =>
        how?.isVersioned ? { value: store.get(key)?.value, version: store.get(key)?.version ?? 0 } : store.get(key)?.value,
      set: async (key: string, value: unknown) => { store.set(key, { value, version: (store.get(key)?.version ?? 0) + 1 }); return { isSet: true } },
    },
  }
  return {
    compose: async (left: number): Promise<boolean> => {
      const next = Object.assign(async () => ({ sections: [] as { id: string }[] }), { budget: { ms: 10_000, remainingMs: left } })
      return (await hooks.compose!($, { model: 'claude-opus-5-6', tools: ['Bash'] }, next)).sections.length === 1
    },
    /** Whether the row went out with its words. */
    row: async (text: string): Promise<boolean> => {
      const e = { message: { name: 'skill_listing', content: [{ type: 'text', text: `<system-reminder>\n${text}\n</system-reminder>` }] } }
      return (await hooks.attachment!($, e, async (x: typeof e) => x)).message.content.length === 1
    },
  }
}

test('the skill list is always in the section or in its row, also when a later hook has no time left', async () => {
  const store = new Map<string, { value: unknown; version: number }>()
  const settle = () => new Promise(done => setTimeout(done, 30))
  const learn = await process('one', 0, store)
  assert.deepEqual([await learn.compose(9000), await learn.row('Skills')], [false, true])
  await settle()
  const late = await process('late', 0, store)
  assert.deepEqual([await late.compose(100), await late.row('Skills'), await late.compose(9000)], [false, true, false])
  const two = await process('two', 0, store)
  assert.deepEqual([await two.compose(9000), await two.row('Skills')], [true, false])
  assert.deepEqual([await two.compose(100), await two.compose(9000)], [true, true])
  await settle()
  const resumed = await process('two', 5, store)
  assert.deepEqual([await resumed.compose(100), await resumed.compose(9000)], [true, true])
})
