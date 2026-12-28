// Tools the person hardly uses wait behind ToolSearch, on every surface (src/tool-loading.ts).
import type { On } from 'claude-code'
import { expect, type Engine } from 'claude-code/testing'

import { LEGACY_DIR, NOW_MS, START, stub, test, type World } from './world.ts'

const POLICY = `${LEGACY_DIR}/tool-loading.json`
const policy = (tools: string[], builtAt = NOW_MS / 1000 - 60, group = false) => JSON.stringify({ v: 1, id: 'abc123def456', built_at: builtAt, tools, group })
const LIST = 'The following deferred tools are now available via ToolSearch. To load them:\nWebSearch'
const ENGINE = { kind: 'engine' } as const
const TERMINAL = { ...START, surface: 'terminal' } as const

type Setup = { raw?: string; env?: Record<string, string>; pool?: string[]; early?: boolean }

/** A session with `raw` as its policy file; what the module writes lands in `wrote`. */
async function begin($: Engine, on: On, { raw, env, early, pool = ['Bash', 'Workflow', 'Agent', 'WebSearch'] }: Setup) {
  const wrote: { path: string; data: string }[] = []
  const w: World = stub(on, { env })
  if (raw !== undefined) w.files[POLICY] = [5, raw]
  on('fs.write', (_, e) => {
    wrote.push({ path: e.path, data: String((e as { data?: unknown; text?: unknown }).data ?? (e as { text?: unknown }).text) })
    return { value: undefined }
  })
  on('tool.describe', (_, e) => ({ description: e.description, isDeferred: e.isDeferred }))
  on('tool.list', () => ({ value: pool.map(name => ({ name, description: `${name} does it.`, mcp: false })) as never }))
  on('prompt.attachment', (_, e) => ({ text: e.text }))
  if (early) {
    await $.classic.SessionStart({ source: 'startup', transcript_path: '/t/sess-1.jsonl', session_id: 'sess-1' } as never)
    await w.clock.settle()
    delete w.files[POLICY]
  }
  await $.session.start(TERMINAL)
  await w.clock.settle()
  const describe = async (tool: string, isDeferred = false) =>
    (await $.tool.describe({ tool, description: `${tool} does it.`, isDeferred, provider: { plugin: 'engine', tier: 'core' } } as never)).isDeferred === true
  const list = async (agentId?: string, text = LIST) =>
    (await $.prompt.attachment({ type: 'deferred_tools_delta', text, origin: ENGINE, ...(agentId ? { agentId } : {}) } as never)).text
  return { w, wrote, describe, list }
}

test('a policy moves its tools behind ToolSearch in a terminal, names them at once and leaves a receipt', async ($, on) => {
  const s = await begin($, on, { raw: policy(['Workflow', 'Bash']) })
  expect(await s.describe('Workflow')).toBe(true)
  expect(await s.describe('Bash')).toBe(false)
  expect(await s.describe('Agent')).toBe(false)
  expect(await s.list()).toBe(`${LIST}\nWorkflow`)
  expect(await s.list()).toBe(LIST)
  await s.w.clock.settle()
  const last = s.wrote[s.wrote.length - 1]!
  expect(last.path).toBe(`${LEGACY_DIR}/tool-loading-receipts/sess-1.json`)
  expect(JSON.parse(last.data).tools).toEqual([{ name: 'Workflow', description_chars: 'Workflow does it.'.length }])
})

test('the policy is read at the first start event, not waited for at session.start', async ($, on) => {
  // The file is gone by session.start: only a read begun at classic.SessionStart can have it.
  const s = await begin($, on, { raw: policy(['Workflow']), early: true })
  expect(await s.describe('Workflow')).toBe(true)
})

test('an experiment with a control group runs: every tool stays where Claude Code put it', async ($, on) => {
  const s = await begin($, on, { raw: policy(['Workflow']), env: { TOKEN_OPTIMIZER_HOLDOUT: '0.1' } })
  expect(await s.describe('Workflow')).toBe(false)
  expect(await s.list()).toBe(LIST)
})

test('a second session.start in one process adds no second set of hooks', async ($, on) => {
  const s = await begin($, on, { raw: policy(['Workflow'], undefined, true) })
  await $.session.start(TERMINAL)
  await s.w.clock.settle()
  expect(await s.describe('Workflow')).toBe(true)
  expect(await s.list()).toBe(`${LIST}\nWorkflow`)
  await s.w.clock.settle()
  expect(new Set(s.wrote.map(x => x.path)).size).toBe(1)
})

test('a tool Claude Code already deferred is not claimed', async ($, on) => {
  const s = await begin($, on, { raw: policy(['WebSearch']) })
  expect(await s.describe('WebSearch', true)).toBe(true)
  await s.w.clock.settle()
  expect(s.wrote.length).toBe(0)
})

test('a subagent is never told of a tool from the session pool', async ($, on) => {
  const s = await begin($, on, { raw: policy(['Workflow']) })
  expect(await s.list('a1')).toBe(LIST)
  expect(await s.list()).toBe(`${LIST}\nWorkflow`)
})

test('a tool this session does not have is never announced', async ($, on) => {
  const s = await begin($, on, { raw: policy(['Workflow', 'Artifact']) })
  expect(await s.list()).toBe(`${LIST}\nWorkflow`)
})

test('names are grouped per server for everyone, moved tools or none, and main leaves the receipt', async ($, on) => {
  const s = await begin($, on, { raw: policy([], undefined, true) })
  const flat = `${LIST}\nmcp__crm__get\nmcp__crm__list`
  expect(await s.describe('Workflow')).toBe(false)
  expect(await s.list('a1', flat)).toBe(`${LIST}\nmcp__crm__{get,list}`)
  await s.w.clock.settle()
  expect(s.wrote.length).toBe(0)
  expect(await s.list(undefined, flat)).toBe(`${LIST}\nmcp__crm__{get,list}`)
  await s.w.clock.settle()
  const last = JSON.parse(s.wrote[s.wrote.length - 1]!.data)
  expect([last.tools, last.list_cut_chars]).toEqual([[], 'mcp__crm__'.length - 2])
})

for (const [why, setup] of Object.entries<Setup>({
  'no policy': {},
  'a broken policy': { raw: '{' },
  'a stale policy': { raw: policy(['Workflow'], 1) },
  'the switch off': { raw: policy(['Workflow'], undefined, true), env: { TOKEN_OPTIMIZER_TOOL_LOADING: '0' } },
})) {
  test(`${why}: Claude Code's own tool list stands`, async ($, on) => {
    const s = await begin($, on, setup)
    expect(await s.describe('Workflow')).toBe(false)
    expect(await s.list()).toBe(LIST)
    await s.w.clock.settle()
    expect(s.wrote.length).toBe(0)
  })
}
