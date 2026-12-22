import { test } from 'node:test'
import assert from 'node:assert/strict'
import { MIN_CHARS, MIN_GAIN, POLICY_MAX_AGE_S, candidates, freshMemory, noteCall, parseBodies, parsePolicy, parseReceipt, receipt, row, sameText, shorten, shortenAll, sourceOf, switchedOn, type Memory } from '../../src/skill-bodies.ts'

const NOW = 1_800_000_000
const HEAD = 'The following skills were invoked EARLIER in this session (before the conversation was compacted), not on the current turn.\n\nIMPORTANT: Do NOT re-execute these skills.\n\n'
const base = (name: string) => `Base directory for this skill: /home/me/.claude/skills/${name}\n\n`
const filler = (n: number) => Array.from({ length: n }, (_, i) => `Shelf ${i} holds the jars that came in on day ${i}.`).join('\n')
const long = (name: string) => `${base(name)}# ${name}\n\nSorts shells.\n\n${filler(60)}\n\n## Steps\n\n${filler(90)}\n\nNever wash a shell.\n\n## Format\n\n\`\`\`\n# not a heading, must stay out\n<name> / <jar>\n\`\`\`\n${filler(40)}`
const list = (...skills: [string, string][]) => HEAD + skills.map(([name, body]) => `### Skill: ${name}\nPath: userSettings:${name}\n\n${body}`).join('\n\n---\n\n')
const file = (name: string) => `/home/me/.claude/skills/${name}/SKILL.md`
const send = (text: string, memory: Memory, same: (name: string) => boolean = () => true) =>
  shortenAll(text, memory, new Map(candidates(text, memory).filter(x => same(x.name)).map(x => [x.name, x.path])))

test('an older long skill comes back short, the newest and the short ones whole', () => {
  const text = list(['new', long('new')], ['old', long('old')], ['tiny', `${base('tiny')}Be brief.`])
  const { text: sent, short } = send(text, freshMemory())
  assert.deepEqual(short.map(x => x.name), ['old'])
  assert.deepEqual(parseBodies(sent).map(x => x.name), ['new', 'old', 'tiny'])
  assert.equal(parseBodies(sent)[0]!.body, long('new'))
  assert.equal(sent.length, text.length - short[0]!.gone)
})

test('what stays: opening, headings, rules and the way back; what goes is marked', () => {
  const short = shorten(file('old'), long('old'))!
  for (const kept of ['Sorts shells.', '## Steps', '## Format', 'Never wash a shell.', file('old'), '[…]']) assert.ok(short.includes(kept), kept)
  for (const gone of ['Shelf 89 holds', 'not a heading', '<name> / <jar>']) assert.ok(!short.includes(gone), gone)
  assert.ok(long('old').length - short.length >= MIN_GAIN)
})

test('the newest skill is shortened when it comes back a second time unused', () => {
  const memory = freshMemory()
  const text = list(['a', long('a')])
  assert.equal(send(text, memory).text, text)
  assert.deepEqual(send(`${text}\n`, memory).short.map(x => x.name), ['a'])
})

test('a skill opened again stays whole from then on', () => {
  const cases: [string, unknown][] = [['read', { file_path: file('old') }], ['shell', { command: `sed -n 1,99p ~/.claude/skills/old/SKILL.md` }], ['skill', { skill: '/plug:old' }]]
  for (const [why, input] of cases) {
    const memory = freshMemory()
    const text = list(['new', `${base('new')}Be brief.`], ['old', long('old')])
    assert.equal(send(text, memory).short.length, 1, why)
    noteCall(memory, input)
    assert.equal(send(`${text}\n`, memory).short.length, 0, why)
  }
  const memory = freshMemory()
  const text = list(['new', `${base('new')}Be brief.`], ['old', long('old')])
  send(text, memory)
  for (const input of [null, 'x', { file_path: file('other') }, { command: 'ls' }]) noteCall(memory, input)
  assert.equal(send(`${text}\n`, memory).short.length, 1)
})

test('the keep list, a changed file and a skill without one stay whole', () => {
  const text = list(['new', `${base('new')}Be brief.`], ['old', long('old')], ['built-in', long('x').slice(base('x').length)])
  assert.equal(send(text, freshMemory(['plug:old'])).text, text)
  assert.equal(send(text, freshMemory(), () => false).text, text)
  assert.deepEqual(send(text, freshMemory()).short.map(x => x.name), ['old'])
  assert.equal(sourceOf('# no base'), null)
  assert.equal(sameText(long('a'), long('a').split('\n').slice(1).join('\n')), true)
  assert.equal(sameText(`${long('a')}\n\nARGUMENTS: now`, long('a')), true)
  assert.equal(sameText(long('a'), filler(20)), false)
  assert.equal(sameText('', 'x'), false)
})

test('a text that does not read as the list we know goes through untouched', () => {
  const body = long('old')
  const odd = [
    `### Skill: old\nPath: userSettings:old\n\n${body}`,
    HEAD + `### Skill: old\n\n${body}`,
    HEAD + `### Skill: old\nPath: userSettings:other\n\n${body}`,
    list(['old', body], ['old', body]),
    '',
  ]
  for (const text of odd) assert.equal(send(text, { ...freshMemory(), back: new Set(['old', 'other']) }).text, text)
})

test('a heading inside a skill that looks like the next one does not split it', () => {
  const body = `${long('old')}\n\n### Skill: fake\nPath: somewhere else\n\nend`
  assert.deepEqual(parseBodies(list(['old', body])).map(x => x.body), [body])
})

test('the arguments a skill was given are kept', () => {
  assert.ok(shorten(file('old'), `${long('old')}\n\nARGUMENTS: sort the blue ones`)!.includes('ARGUMENTS: sort the blue ones'))
})

test('just under the limits nothing is cut, and a cut skill is not cut again', () => {
  assert.equal(shorten(file('a'), 'x'.repeat(MIN_CHARS - 1)), null)
  assert.equal(shorten(file('a'), Array.from({ length: 200 }, () => '## A heading that has to stay in place').join('\n')), null)
  assert.equal(shorten(file('old'), shorten(file('old'), long('old'))!), null)
})

test('one endless line is cut too', () => {
  const short = shorten(file('a'), `${base('a')}${'word '.repeat(4000)}`)!
  assert.ok(short.length < 3000)
})

test('a policy that is malformed, stale or from the future is none', () => {
  const policy = (over: object = {}) => JSON.stringify({ v: 1, built_at: NOW - 60, whole: ['a'], ...over })
  assert.deepEqual([...parsePolicy(policy(), NOW)!.whole], ['a'])
  assert.deepEqual([...parsePolicy(policy({ whole: [], off: false }), NOW)!.whole], [])
  for (const raw of ['{', 'null', policy({ v: 2 }), policy({ off: true }), policy({ off: 1 }), policy({ whole: 'a' }), policy({ whole: [1] }), policy({ built_at: null }), policy({ built_at: NOW - POLICY_MAX_AGE_S - 1 }), policy({ built_at: NOW + 90_000 })]) assert.equal(parsePolicy(raw, NOW), null, raw)
})

test('a receipt reads back, and only for its own session', () => {
  const rows = [row(send(list(['n', 'x'], ['old', long('old')]), freshMemory()), NOW * 1000)]
  assert.equal(rows[0]!.skills.length, 1)
  assert.deepEqual(parseReceipt(receipt('sess-1', rows), 'sess-1'), rows)
  for (const raw of [receipt('sess-2', rows), '{', 'null', '{"v":2}']) assert.deepEqual(parseReceipt(raw, 'sess-1'), [])
})

test('the switch', () => {
  for (const on of ['1', 'true', ' ON ', 'yes']) assert.equal(switchedOn(on), true)
  for (const off of [undefined, '', '0', 'false', 'off', 'maybe']) assert.equal(switchedOn(off), false)
})
