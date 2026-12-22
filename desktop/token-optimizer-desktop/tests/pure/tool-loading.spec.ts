import { test } from 'node:test'
import assert from 'node:assert/strict'
import { KEEP, MAX_TOOLS, POLICY_MAX_AGE_S, announce, groupNames, listTools, parsePolicy, readPolicy, receipt } from '../../src/tool-loading.ts'

const NOW = 1_800_000_000
const policy = (over: Record<string, unknown> = {}) =>
  JSON.stringify({ v: 1, id: 'abc123def456', built_at: NOW - 60, tools: ['Workflow', 'Agent'], ...over })

test('a fresh policy names its tools', () => {
  const p = parsePolicy(policy(), NOW)
  assert.deepEqual([p?.id, [...(p?.tools ?? [])]], ['abc123def456', ['Workflow', 'Agent']])
})

test('the everyday tools stay in front even when a policy names them', () => {
  assert.deepEqual([...(parsePolicy(policy({ tools: [...KEEP, 'Workflow'] }), NOW)?.tools ?? [])], ['Workflow'])
  assert.equal(parsePolicy(policy({ tools: [...KEEP] }), NOW), null)
})

test('anything malformed, stale, from the future or too large is no policy at all', () => {
  const bad: [string, string][] = [
    ['not json', '{'], ['null', 'null'], ['an array', '[]'],
    ['another version', policy({ v: 2 })], ['no id', policy({ id: '' })], ['an id that is a path', policy({ id: '../../../etc' })],
    ['tools not a list', policy({ tools: 'Workflow' })], ['a name that is not one', policy({ tools: ['Workflow', 'a b'] })],
    ['a glob', policy({ tools: ['*'] })], ['a number', policy({ tools: [1] })],
    ['stale', policy({ built_at: NOW - POLICY_MAX_AGE_S - 1 })], ['from the future', policy({ built_at: NOW + 90_000 })],
    ['no date', policy({ built_at: null })], ['too many', policy({ tools: Array.from({ length: MAX_TOOLS + 1 }, (_, i) => `T${i}`) })],
  ]
  for (const [why, raw] of bad) assert.equal(parsePolicy(raw, NOW), null, why)
})

const LIST = [
  '<system-reminder>',
  'The following deferred tools are now available via ToolSearch. Their schemas are NOT loaded. To load them:',
  'CronCreate',
  'McpTaskCheck: When the user asks how a task is going.',
  'WebSearch',
  '</system-reminder>',
  '',
].join('\n')

test('a moved tool the first list left out is named in it, once, inside the list', () => {
  const text = announce(LIST, ['Workflow', 'Agent', 'WebSearch', 'McpTaskCheck', 'Agent'])
  assert.deepEqual(text.split('\n').slice(2), ['CronCreate', 'McpTaskCheck: When the user asks how a task is going.', 'WebSearch', 'Agent', 'Workflow', '</system-reminder>', ''])
  assert.equal(announce(text, ['Workflow', 'Agent']), text)
})

test('a list that ends in a blank line keeps what follows it', () => {
  const text = LIST.replace('</system-reminder>', '\nAn MCP server is still connecting.')
  assert.equal(announce(text, ['Agent']), text.replace('WebSearch\n', 'WebSearch\nAgent\n'))
})

test('wording this version does not know is left alone', () => {
  const text = 'Tools were removed:\nWebSearch\n'
  assert.equal(announce(text, ['Agent']), text)
})

test('the newest policy wins, and a broken newest one is not replaced by an older one', async () => {
  const files: Record<string, [number, string]> = { '/a/tool-loading.json': [1, policy({ tools: ['Workflow'] })], '/b/tool-loading.json': [2, policy({ tools: ['Agent'] })] }
  const io = {
    now: async () => NOW * 1000,
    stat: async (p: string) => {
      const f = files[p]
      if (!f) throw new Error('ENOENT')
      return { kind: 'file', mtimeMs: f[0] } as never
    },
    read: async (p: string) => files[p]![1],
  }
  const found = await readPolicy(io, ['/a', '/gone', '/b'])
  assert.deepEqual([found?.dir, [...(found?.policy.tools ?? [])]], ['/b', ['Agent']])
  files['/b/tool-loading.json'] = [2, '{']
  assert.equal(await readPolicy(io, ['/a', '/b']), null)
  assert.equal(await readPolicy(io, ['/gone']), null)
})

test('the receipt lists the moved tools in name order', () => {
  assert.deepEqual(JSON.parse(receipt('s1', 'abc123def456', new Map([['Workflow', 9], ['Agent', 5]]), 7, 1_500)), {
    v: 1, session: 's1', policy: 'abc123def456', at: 1, tools: [{ name: 'Agent', description_chars: 5 }, { name: 'Workflow', description_chars: 9 }], list_cut_chars: 7,
  })
})

const MCP = LIST.replace('WebSearch', ['WebSearch', 'mcp__crm__get_deal', 'mcp__crm__list', 'mcp__mail__send', 'mcp__my-app_x__a', 'mcp__my-app_x___b', 'mcp__crm__odd: a hint'].join('\n'))

test('each MCP server is written once and every full name can be read back', () => {
  const text = groupNames(MCP)
  assert.deepEqual(text.split('\n').slice(4), ['WebSearch', 'mcp__crm__{get_deal,list}', 'mcp__mail__send', 'mcp__my-app_x__{a,_b}', 'mcp__crm__odd: a hint', '</system-reminder>', ''])
  const back = text.replace(/^(mcp__.+__)\{(.*)\}$/gm, (_, head: string, tools: string) => tools.split(',').map(tool => head + tool).join('\n'))
  assert.equal(back, MCP)
  assert.equal(groupNames(text), text)
  assert.equal(groupNames(LIST), LIST)
  assert.equal(groupNames(`Tools were removed:\nmcp__a__b\nmcp__a__c`), `Tools were removed:\nmcp__a__b\nmcp__a__c`)
})

test('the reported cut is what grouping took off, not what moved tools added', () => {
  const both = { id: 'x', tools: new Set(['Workflow']), group: true }
  const out = listTools(MCP, ['Workflow', 'Bash'], both)
  assert.equal(out.cut, MCP.length - groupNames(MCP).length)
  assert.ok(out.text.includes('\nWorkflow\n') && !out.text.includes('Bash'))
  assert.deepEqual(listTools(MCP, [], { ...both, group: false }), { text: MCP, cut: 0 })
})

test('a policy may shorten the list without moving any tool; one that does neither is none', () => {
  assert.deepEqual([parsePolicy(policy({ tools: [], group: true }), NOW)?.tools.size, parsePolicy(policy({ tools: [], group: true }), NOW)?.group], [0, true])
  assert.equal(parsePolicy(policy({ tools: [], group: false }), NOW), null)
  assert.equal(parsePolicy(policy({ tools: [], group: 'yes' }), NOW), null)
})
