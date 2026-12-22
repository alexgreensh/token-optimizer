// Servers and agent types the person hardly uses are announced short and explained on first use (src/listing-trim.ts).
import type { On } from 'claude-code'
import { expect, type Engine } from 'claude-code/testing'

import { LEGACY_DIR, NOW_MS, START, stub, test, type World } from './world.ts'

const POLICY = `${LEGACY_DIR}/listing-trim.json`
const RECEIPT = `${LEGACY_DIR}/listing-trim-receipts/sess-1.json`
const RAW = JSON.stringify({ v: 1, id: 'abc123def456', built_at: NOW_MS / 1000 - 60, servers: ['garden'], known: ['garden'], agents: ['web'] })
const FULL = `## garden\nLooks after beds. ${'Water them first. '.repeat(20).trimEnd()}`
const LIST = `# MCP Server Instructions\n\n${FULL}`
const AGENTS = `Available agent types for the Agent tool:\n- web: Reads pages. ${'Give it the URL. '.repeat(20).trimEnd()} (Tools: Read)`
const TERMINAL = { ...START, surface: 'terminal' } as const

/** A session with `files` on disk; what the module writes lands there too, unless `isDiskFull`. */
async function begin($: Engine, on: On, { files = { [POLICY]: RAW }, env, isDiskFull = false }: { files?: Record<string, string>; env?: Record<string, string>; isDiskFull?: boolean } = {}) {
  const w: World = stub(on, { env })
  for (const [path, raw] of Object.entries(files)) w.files[path] = [5, raw]
  on('fs.write', (_, e) => {
    if (isDiskFull) throw new Error('disk full')
    w.files[e.path] = [6, String((e as { data?: unknown; text?: unknown }).data ?? (e as { text?: unknown }).text)]
    return { value: undefined }
  })
  on('prompt.attachment', (_, e) => ({ text: e.text }))
  on('tool.call', () => ({ result: { matches: ['mcp__garden__plant'] } }) as never)
  await $.session.start(TERMINAL)
  await w.clock.settle()
  const announce = async (type: string, text: string, agentId?: string) =>
    (await $.prompt.attachment({ type, text, origin: { kind: 'engine' }, ...(agentId ? { agentId } : {}) } as never)).text
  const call = async (tool: string, input: object = {}, agentId?: string) =>
    ((await $.tool.call({ tool, input, ...(agentId ? { agentId } : {}) } as never)) as { context?: readonly string[] }).context ?? []
  return { w, announce, call }
}

test('a hardly used server is announced short, and its whole text comes with the first search that finds it', async ($, on) => {
  const s = await begin($, on)
  const sent = await s.announce('mcp_instructions_delta', LIST)
  expect(sent!.includes('Water them first')).toBe(false)
  expect(sent!.includes('Looks after beds. (Shortened.')).toBe(true)
  expect(JSON.parse(s.w.files[RECEIPT]![1]).items[0].full).toBe(FULL)
  const [text] = await s.call('ToolSearch', { query: 'garden' })
  expect(text!.endsWith(FULL)).toBe(true)
  expect((await s.call('mcp__garden__plant')).length).toBe(0)
  await s.w.clock.settle()
  expect(JSON.parse(s.w.files[RECEIPT]![1]).given).toEqual(['server:garden'])
})

test('an agent type is announced by its first sentence, and explained with its first run', async ($, on) => {
  const s = await begin($, on)
  expect(await s.announce('agent_listing_delta', AGENTS)).toBe('Available agent types for the Agent tool:\n- web: Reads pages. (Tools: Read)')
  expect((await s.call('Agent', { subagent_type: 'other' })).length).toBe(0)
  expect((await s.call('Agent', { subagent_type: 'web' })).length).toBe(1)
})

test('a subagent sees its own listing whole and takes nothing from the main conversation', async ($, on) => {
  const s = await begin($, on)
  expect(await s.announce('mcp_instructions_delta', LIST, 'a1')).toBe(LIST)
  await s.announce('mcp_instructions_delta', LIST)
  expect((await s.call('mcp__garden__plant', {}, 'a1')).length).toBe(0)
  expect((await s.call('mcp__garden__plant')).length).toBe(1)
})

test('nothing is shortened when the whole text cannot be saved', async ($, on) => {
  const s = await begin($, on, { isDiskFull: true })
  expect(await s.announce('mcp_instructions_delta', LIST)).toBe(LIST)
})

test('switched off, listings stay whole', async ($, on) => {
  const s = await begin($, on, { env: { TOKEN_OPTIMIZER_LISTING_TRIM: '0' } })
  expect(await s.announce('mcp_instructions_delta', LIST)).toBe(LIST)
  expect(await s.announce('agent_listing_delta', AGENTS)).toBe(AGENTS)
})

test('without a policy, listings stay whole', async ($, on) => {
  const s = await begin($, on, { files: {} })
  expect(await s.announce('mcp_instructions_delta', LIST)).toBe(LIST)
})

const OWED = JSON.stringify({ v: 1, session: 'sess-1', policy: 'abc123def456', at: 1, given: [], items: [{ kind: 'server', key: 'garden', name: 'garden', chars: FULL.length, short: 's', full: FULL }] })

test('a session resumed in a new process still gets the text it was promised, switched off or not', async ($, on) => {
  const s = await begin($, on, { files: { [RECEIPT]: OWED }, env: { TOKEN_OPTIMIZER_LISTING_TRIM: '0' } })
  expect((await s.call('mcp__garden__plant')).length).toBe(1)
})
