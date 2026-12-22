import { test } from 'node:test'
import assert from 'node:assert/strict'
import {
  SERVER_NOTE, TRIM_MAX_AGE_S,
  emptyTrim, firstSentence, onListing, onUse, parseTrimPolicy, readTrimReceipt, trimReceipt, wanted,
  type TrimPolicy,
} from '../../src/listing-trim.ts'

const NOW = 1_790_000_000
const HEAD = '# MCP Server Instructions\n\nThe following MCP servers have provided instructions for how to use their tools and resources:\n\n'
const block = (name: string, extra = '') => `## ${name}\n${name} looks after the garden. Always water &lt;bed> first. ${'Beds matter. '.repeat(20)}${extra}`.trimEnd()
const policy = (servers: string[], agents: string[] = [], known = ['garden', 'kitchen', 'my_mail']): TrimPolicy => ({ id: 'abc123def456', servers: new Set(servers), known: new Set(known), agents: new Set(agents) })
const agent = (name: string, more = 'Use it for beds. '.repeat(20).trimEnd()) => `- ${name}: Reads pages. ${more} (Tools: Read, Bash)`

test('a named server keeps its opening sentence; its neighbour and the header stay byte for byte', () => {
  const text = `${HEAD}${block('garden')}\n\n${block('kitchen')}\n`
  const out = onListing(emptyTrim('s'), 'server', text, policy(['garden']))
  assert.equal(out.text, `${HEAD}## garden\ngarden looks after the garden. ${SERVER_NOTE}\n\n${block('kitchen')}\n`)
  assert.equal(out.trim.items.get('server:garden')!.full, block('garden'))
})

test('the last server ends at the end of the text', () => {
  const out = onListing(emptyTrim('s'), 'server', `${HEAD}${block('garden')}\n\n${block('kitchen')}\n`, policy(['kitchen']))
  assert.equal(out.text, `${HEAD}${block('garden')}\n\n## kitchen\nkitchen looks after the garden. ${SERVER_NOTE}\n`)
})

test('nothing is cut where the end is unknown, the text is short, or the wording is new', () => {
  for (const text of [
    `${HEAD}${block('garden')}\n\n## Watering\nA heading of its own.\n\n${block('kitchen')}`,
    `${HEAD}${block('garden')}\n\n${block('a new server')}`,
    `${HEAD}## garden\nShort.\n\n${block('kitchen')}`,
    `The following MCP servers have disconnected. Their instructions above no longer apply:\n${block('garden')}`,
    `Something else\n${block('garden')}`,
  ]) assert.equal(onListing(emptyTrim('s'), 'server', text, policy(['garden'])).text, text)
})

test('a server is known by its tool-name spelling', () => {
  const out = onListing(emptyTrim('s'), 'server', HEAD + block('my mail'), policy(['my_mail']))
  assert.match(out.text, /^## my mail\nmy mail looks after the garden\. \(Shortened/m)
  const used = onUse(out.trim, wanted('mcp__my_mail__send', {}, {}))
  assert.equal(used.texts.length, 1)
})

test('an agent type keeps its first sentence and its tools', () => {
  const text = `Available agent types for the Agent tool:\n${agent('web')}\n${agent('plan')}\n\nWhen you launch`
  const out = onListing(emptyTrim('s'), 'agent', text, policy([], ['web']))
  assert.equal(out.text, `Available agent types for the Agent tool:\n- web: Reads pages. (Tools: Read, Bash)\n${agent('plan')}\n\nWhen you launch`)
  assert.equal(out.trim.items.get('agent:web')!.chars, agent('web').length)
  const bare = agent('web').replace(' (Tools: Read, Bash)', '')
  assert.equal(onListing(emptyTrim('s'), 'agent', bare, policy([], ['web'])).text, bare)
})

test('the whole text comes back once, unescaped, with the search, the call or the run that wants it', () => {
  const held = onListing(emptyTrim('s'), 'server', HEAD + block('garden'), policy(['garden'])).trim
  assert.deepEqual(onUse(held, wanted('ToolSearch', {}, { matches: ['mcp__kitchen__cook', 'WebSearch'] })).texts, [])
  const first = onUse(held, wanted('ToolSearch', {}, { matches: ['mcp__garden__plant'] }))
  assert.equal(first.texts.length, 1)
  assert.ok(first.texts[0]!.endsWith(block('garden').replace('&lt;', '<')))
  assert.deepEqual(onUse(first.trim, wanted('mcp__garden__plant', {}, {})).texts, [])
  const web = onListing(emptyTrim('s'), 'agent', agent('general-purpose'), policy([], ['general-purpose'])).trim
  assert.equal(onUse(web, wanted('Agent', {}, {})).texts.length, 1)
  assert.equal(onUse(web, wanted('Agent', { subagent_type: 'plan' }, {})).texts.length, 0)
})

test('what was used is announced whole the next time, shortened before or not', () => {
  const text = HEAD + block('garden')
  const used = onUse(emptyTrim('s'), wanted('mcp__garden__plant', {}, {})).trim
  assert.equal(onListing(used, 'server', text, policy(['garden'])).text, text)
  const given = onUse(onListing(emptyTrim('s'), 'server', text, policy(['garden'])).trim, wanted('mcp__garden__plant', {}, {})).trim
  assert.equal(onListing(given, 'server', text, policy(['garden'])).text, text)
})

test('a receipt gives a resumed session back what it still owes, and nothing it already gave', () => {
  const held = onListing(emptyTrim('s1'), 'server', HEAD + block('garden'), policy(['garden'])).trim
  const back = readTrimReceipt(trimReceipt(held, 'p', 1000), 's1')!
  assert.equal(onUse(back, wanted('mcp__garden__plant', {}, {})).texts.length, 1)
  const given = readTrimReceipt(trimReceipt(onUse(held, wanted('mcp__garden__plant', {}, {})).trim, 'p', 1000), 's1')!
  assert.deepEqual(onUse(given, wanted('mcp__garden__plant', {}, {})).texts, [])
  assert.equal(readTrimReceipt(trimReceipt(held, 'p', 1000), 's2'), null)
  for (const raw of ['', '{}', 'null', '{"v":1,"session":"s1","items":[{}],"given":[]}']) assert.equal(readTrimReceipt(raw, 's1'), null)
})

test('a policy is used only when fresh, whole and with something to do', () => {
  const raw = (over: object) => JSON.stringify({ v: 1, id: 'abc123def456', built_at: NOW - 60, servers: ['garden'], known: ['garden'], agents: [], ...over })
  assert.ok(parseTrimPolicy(raw({}), NOW))
  for (const over of [{ v: 2 }, { id: 'x' }, { built_at: NOW - TRIM_MAX_AGE_S - 1 }, { built_at: NOW + 90_000 }, { servers: [] }, { servers: [1] }, { known: null }, { agents: [''] }]) {
    assert.equal(parseTrimPolicy(raw(over), NOW), null, JSON.stringify(over))
  }
  assert.equal(parseTrimPolicy('not json', NOW), null)
})

test('a long opening sentence is cut without splitting a character', () => {
  assert.equal(firstSentence('One. Two.', 50), 'One.')
  assert.equal(firstSentence('a'.repeat(9) + '🌱 grows', 11), `${'a'.repeat(9)}…`)
})
