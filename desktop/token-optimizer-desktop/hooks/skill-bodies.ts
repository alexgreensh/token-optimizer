// The engine side of ../src/skill-bodies.ts, which holds the states, the invariants and every
// decision: long skills come back shorter after a compaction. The main conversation only.
//
// Off by default. On with TOKEN_OPTIMIZER_SKILL_BODIES=1 (also true, on, yes).
import type { EngineInterface, On } from 'claude-code'
import { POLICY_FILE, RECEIPT_DIR, candidates, freshMemory, noteCall, parsePolicy, parseReceipt, receipt, row, sameText, shortenAll, switchedOn, type Memory, type Row } from '../src/skill-bodies.ts'
import { newestPolicy } from '../src/tool-loading.ts'
import { attempt, claudeDir, cleanId, dataDirs, readHome } from './data.ts'
import { dataIo, unlessTrial } from './host.ts'
import { isSent } from './sent-rows.ts'

type Ready = { memory: Memory; file: string; rows: Row[]; session: string }

async function ready($: EngineInterface, session: string): Promise<Ready | null> {
  if (!session || !switchedOn(await unlessTrial($, $.env.get('TOKEN_OPTIMIZER_SKILL_BODIES')))) return null
  const io = dataIo($)
  const found = await newestPolicy(io, await dataDirs(io, await claudeDir(io, await readHome(io))), POLICY_FILE, parsePolicy)
  if (found === null) return null
  const file = `${found.dir}/${RECEIPT_DIR}/${session}.json`
  const old = await attempt(async () => $.fs.read(file), null)
  return { memory: freshMemory(found.policy.whole), file, rows: typeof old === 'string' ? parseReceipt(old, session) : [], session }
}

export function registerSkillBodies(on: On): void {
  let held: Ready | null = null
  let asked: string | null = null
  on('prompt.attachment', { type: 'invoked_skills' }, async ($, e, next) => {
    const text = await attempt(async () => {
      if (e.agentId !== undefined) return e.text
      const session = cleanId(await $.session.id())
      // A /clear or /resume inside the process is another conversation: its skills start over.
      if (asked !== session) {
        asked = session
        held = await ready($, session).catch(() => null)
      }
      if (held === null || await isSent($)) return e.text
      const { memory, file, rows } = held
      if (memory.last?.text === e.text) return memory.last.sent.text
      const same = await Promise.all(candidates(e.text, memory).map(async ({ name, path, body }) =>
        [name, path, await attempt(async () => sameText(body, String(await $.fs.read(path))), false)] as const))
      const sent = shortenAll(e.text, memory, new Map(same.filter(([, , ok]) => ok).map(([name, path]) => [name, path])))
      if (sent.short.length === 0) return e.text
      rows.push(row(sent, await $.clock.now()))
      // The request does not wait for this: without a receipt the saving is simply not counted.
      void attempt(async () => $.fs.write(file, receipt(session, rows)), undefined)
      return sent.text
    }, e.text)
    return next(text === e.text ? e : { ...e, text })
  })
  on('tool.call', { tool: ['Skill', 'Read', 'Bash'] }, async (_$, e, next) => {
    if (held !== null && e.agentId === undefined) noteCall(held.memory, e)
    return next(e)
  })
}
