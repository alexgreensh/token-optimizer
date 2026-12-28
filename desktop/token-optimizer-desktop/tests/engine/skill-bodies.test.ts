// Long skills come back shorter after a compaction (src/skill-bodies.ts), against the engine's own dispatch.
import type { On } from 'claude-code'
import { expect, type Engine } from 'claude-code/testing'

import { LEGACY_DIR, NOW_MS, START, stub, test, type World } from './world.ts'

const POLICY = `${LEGACY_DIR}/skill-bodies.json`
const RECEIPT = `${LEGACY_DIR}/skill-bodies-receipts/sess-1.json`
const RAW = JSON.stringify({ v: 1, built_at: NOW_MS / 1000 - 60, whole: ['kept'] })
const DIR = '/home/me/.claude/skills'
const body = (name: string) => `Base directory for this skill: ${DIR}/${name}\n\n# ${name}\n\n${'A jar stands on every shelf of the store.\n'.repeat(250)}`
const list = (...names: string[]) => `The following skills were invoked EARLIER in this session (before).\n\n${names.map(name => `### Skill: ${name}\nPath: userSettings:${name}\n\n${body(name)}`).join('\n\n---\n\n')}`
const DISK: Record<string, string> = { [POLICY]: RAW, ...Object.fromEntries(['a', 'b', 'kept'].map(name => [`${DIR}/${name}/SKILL.md`, `---\nname: ${name}\n---\n\n${body(name)}`])) }

async function begin($: Engine, on: On, { files = DISK, env = { TOKEN_OPTIMIZER_SKILL_BODIES: '1' }, isDiskFull = false }: { files?: Record<string, string>; env?: Record<string, string>; isDiskFull?: boolean } = {}) {
  const w: World = stub(on, { env })
  for (const [path, raw] of Object.entries(files)) w.files[path] = [5, raw]
  on('fs.write', (_, e) => {
    if (isDiskFull) throw new Error('disk full')
    w.files[e.path] = [6, String((e as { data?: unknown; text?: unknown }).data ?? (e as { text?: unknown }).text)]
    return { value: undefined }
  })
  on('prompt.attachment', (_, e) => ({ text: e.text }))
  on('tool.call', () => ({ result: {} }) as never)
  await $.session.start({ ...START, surface: 'terminal' } as const)
  await w.clock.settle()
  const send = async (text: string, agentId?: string) =>
    (await $.prompt.attachment({ type: 'invoked_skills', text, origin: { kind: 'engine' }, ...(agentId ? { agentId } : {}) } as never)).text!
  return { w, send, call: (tool: string, input: object) => $.tool.call({ tool, ...input } as never) }
}

test('the older skill goes out short, with a receipt', async ($, on) => {
  const s = await begin($, on)
  const text = list('a', 'b', 'kept')
  const sent = await s.send(text)
  expect(sent.includes(`read ${DIR}/b/SKILL.md once`)).toBe(true)
  expect(sent.includes(body('a'))).toBe(true)
  expect(sent.includes(body('kept'))).toBe(true)
  await s.w.clock.settle()
  const { session, rows } = JSON.parse(s.w.files[RECEIPT]![1])
  expect([session, rows.length, rows[0].sent, rows[0].skills[0].name]).toEqual(['sess-1', 1, sent.length, 'b'])
  expect(rows[0].skills[0].gone).toBe(text.length - sent.length)
  expect(await s.send(text)).toBe(sent)
})

test('a skill read again is whole after the next compaction', async ($, on) => {
  const s = await begin($, on)
  await s.send(list('a', 'b'))
  await s.call('Read', { file_path: `${DIR}/b/SKILL.md` })
  expect((await s.send(`${list('a', 'b')}\n`)).includes(body('b'))).toBe(true)
})

test('no policy, no file, a changed file, a subagent or the switch: the text goes out as it came', async ($, on) => {
  const s = await begin($, on, { files: { [POLICY]: RAW, [`${DIR}/b/SKILL.md`]: 'something else\n' } })
  expect(await s.send(list('a', 'b'))).toBe(list('a', 'b'))
  s.w.files[`${DIR}/b/SKILL.md`] = [5, DISK[`${DIR}/b/SKILL.md`]!]
  expect(await s.send(list('a', 'b'), 'agent-1')).toBe(list('a', 'b'))
})
test('without a policy nothing is cut', async ($, on) => {
  const s = await begin($, on, { files: Object.fromEntries(Object.entries(DISK).filter(([path]) => path !== POLICY)) })
  expect(await s.send(list('a', 'b'))).toBe(list('a', 'b'))
})
test('switched off', async ($, on) => {
  const s = await begin($, on, { env: {} })
  expect(await s.send(list('a', 'b'))).toBe(list('a', 'b'))
})
test('an experiment with a control group runs: the text goes out as it came', async ($, on) => {
  const s = await begin($, on, { env: { TOKEN_OPTIMIZER_SKILL_BODIES: '1', TOKEN_OPTIMIZER_HOLDOUT_JOB: 'sample01' } })
  expect(await s.send(list('a', 'b'))).toBe(list('a', 'b'))
})
test('a receipt that cannot be written does not hold up the text', async ($, on) => {
  const s = await begin($, on, { isDiskFull: true })
  expect((await s.send(list('a', 'b'))).length < list('a', 'b').length).toBe(true)
})
