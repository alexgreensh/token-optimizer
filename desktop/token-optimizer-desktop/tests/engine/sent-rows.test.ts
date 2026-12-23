// A row the model already read goes out as it was sent (hooks/sent-rows.ts); a new conversation still gets the short ones.
import type { On } from 'claude-code'
import { expect, type Engine } from 'claude-code/testing'

import { LEGACY_DIR, NOW_MS, START, stub, test, type World } from './world.ts'

const BUILT = NOW_MS / 1000 - 60
const DIR = '/home/me/.claude/skills'
const body = (name: string) => `Base directory for this skill: ${DIR}/${name}\n\n# ${name}\n\n${'A jar stands on every shelf of the store.\n'.repeat(250)}`
const GUIDE = `# MCP Server Instructions\n\n## garden\nLooks after beds. ${'Water them first. '.repeat(20).trimEnd()}`
const NAMES = 'The following deferred tools are now available via ToolSearch. To load them:\nWebSearch\nmcp__crm__get\nmcp__crm__list'
const SKILLS = `The following skills were invoked EARLIER in this session (before).\n\n${['a', 'b'].map(name => `### Skill: ${name}\nPath: userSettings:${name}\n\n${body(name)}`).join('\n\n---\n\n')}`
const ROWS = { mcp_instructions_delta: GUIDE, deferred_tools_delta: NAMES, invoked_skills: SKILLS }
const FILES = {
  'listing-trim.json': { v: 1, id: 'abc123def456', built_at: BUILT, servers: ['garden'], known: ['garden'] },
  'tool-loading.json': { v: 1, id: 'abc123def456', built_at: BUILT, tools: ['Workflow'], group: true },
  'skill-bodies.json': { v: 1, built_at: BUILT, whole: [] },
}

/** This mod meeting a conversation in which `said` was said, with every list measured. */
async function meet($: Engine, on: On, said?: World['said']) {
  const w = stub(on, { env: { TOKEN_OPTIMIZER_SKILL_BODIES: '1' }, said })
  for (const [name, data] of Object.entries(FILES)) w.files[`${LEGACY_DIR}/${name}`] = [5, JSON.stringify(data)]
  for (const name of ['a', 'b']) w.files[`${DIR}/${name}/SKILL.md`] = [5, `---\nname: ${name}\n---\n\n${body(name)}`]
  on('fs.write', (_, e) => {
    w.files[e.path] = [6, String((e as { data?: unknown; text?: unknown }).data ?? (e as { text?: unknown }).text)]
    return { value: undefined }
  })
  on('tool.list', () => ({ value: ['Bash', 'Workflow'].map(name => ({ name, description: 'x', mcp: false })) as never }))
  on('prompt.attachment', (_, e) => ({ text: e.text }))
  await $.session.start({ ...START, surface: 'terminal' } as const)
  await w.clock.settle()
  /** Which rows come out as they went in. */
  const kept = async (rows: Record<string, string> = ROWS, agentId?: string) => {
    const same: string[] = []
    for (const [type, text] of Object.entries(rows)) {
      const out = await $.prompt.attachment({ type, text, origin: { kind: 'engine' }, ...(agentId ? { agentId } : {}) } as never)
      if (out.text === text) same.push(type)
    }
    return same
  }
  const compacted = (agentId?: string) =>
    $.session.append({ door: 'compaction', origin: { kind: 'engine' }, uuid: `c-${agentId ?? 'main'}`, ...(agentId ? { agentId } : {}), message: { type: 'user', role: 'user', content: [{ type: 'text', text: 'summary' }] } } as never)
  return { w, kept, compacted }
}

const ALL = Object.keys(ROWS)

test('a new conversation gets every row short', async ($, on) => {
  expect(await (await meet($, on)).kept()).toEqual([])
})

test('a conversation with a prompt and no answer yet is new', async ($, on) => {
  expect(await (await meet($, on, ['user'])).kept()).toEqual([])
})

test('rows of a new conversation stay short after its answers', async ($, on) => {
  const s = await meet($, on)
  s.w.said = ['user', 'assistant']
  expect(await s.kept()).toEqual([])
})

test('a conversation that had an answer before this mod keeps every row as it was sent', async ($, on) => {
  expect(await (await meet($, on, ['user', 'assistant', 'user'])).kept()).toEqual(ALL)
})

test('a conversation that cannot be read keeps its rows', async ($, on) => {
  expect(await (await meet($, on, 'unreadable')).kept()).toEqual(ALL)
})

test('its next compaction writes the rows anew, short', async ($, on) => {
  const s = await meet($, on, ['user', 'assistant'])
  await s.compacted('a1')
  expect(await s.kept()).toEqual(ALL)
  await s.compacted()
  expect(await s.kept()).toEqual([])
  expect(await s.kept({ deferred_tools_delta: NAMES }, 'a1')).toEqual(['deferred_tools_delta'])
})

test('another conversation opened in the same process is judged by itself', async ($, on) => {
  const s = await meet($, on)
  s.w.sessionId = 'sess-2'
  s.w.said = ['user', 'assistant']
  expect(await s.kept()).toEqual(ALL)
  s.w.sessionId = 'sess-3'
  s.w.said = []
  expect((await s.kept({ mcp_instructions_delta: GUIDE, invoked_skills: SKILLS }))).toEqual([])
})
