// The engine side of ../src/skill-hold.ts, which holds the states, the invariants and
// every decision: room freed in the skill list is not refilled with text nobody had before.
// Runs on every surface, `-p` and subagents too.
//
// Off switch: TOKEN_OPTIMIZER_SKILL_HOLD=0 (also false, off, no). Without Token Optimizer's
// own name-only entries in force it only learns.
import type { EngineInterface, On } from 'claude-code'
import { hold, learn, parsePolicy, shapeBook, type Policy } from '../src/skill-hold.ts'
import { switchedOff } from '../src/switches.ts'
import { attempt, claudeDir, dataDirs, readHome, type DataIo } from './data.ts'
import { dataIo, editStored, unlessTrial } from './host.ts'
import { isSent } from './sent-rows.ts'

const BOOK = 'skill-hold'
const POLICY = 'skill-listing-policy/policy.json'

/** The newest skill policy among Token Optimizer's data folders; null when none is in force. */
async function readPolicy(io: DataIo): Promise<Policy | null> {
  const dirs = await dataDirs(io, await claudeDir(io, await readHome(io)))
  const found = await Promise.all(dirs.map(async dir => {
    const path = `${dir}/${POLICY}`
    const stat = await attempt(() => io.stat(path), null)
    return stat?.kind === 'file' ? { path, at: stat.mtimeMs } : null
  }))
  const newest = found.reduce((a, b) => (b !== null && (a === null || b.at > a.at) ? b : a), null)
  return newest === null ? null : parsePolicy(await io.read(newest.path))
}

/** Every setting that changes the size of the list, as one string. */
async function budgetOf($: EngineInterface): Promise<string> {
  const [fraction, chars, env] = await Promise.all([
    $.settings.read({ key: 'skillListingBudgetFraction' }), $.settings.read({ key: 'skillListingMaxDescChars' }), $.env.get('SLASH_COMMAND_TOOL_CHAR_BUDGET'),
  ])
  return JSON.stringify([fraction ?? null, chars ?? null, env ?? null])
}

export function registerSkillHold(on: On): void {
  on('prompt.attachment', { type: 'skill_listing' }, async ($, e, next) => {
    let text = e.text
    try {
      const [off, budget, policy] = await Promise.all([unlessTrial($, $.env.get('TOKEN_OPTIMIZER_SKILL_HOLD')), budgetOf($), readPolicy(dataIo($))])
      if (!switchedOff(off)) {
        if (policy !== null) text = (await isSent($, e.agentId)) ? e.text : hold(shapeBook(await $.store.get(BOOK)), e.text, budget, policy)
        else if (e.agentId === undefined) {
          const now = await $.clock.now()
          // Learning is for later sessions, so this request does not wait for it.
          void editStored($, BOOK, shapeBook, book => learn(book, e.text, budget, now)).catch(() => null)
        }
      }
    } catch {
      text = e.text
    }
    return next(text === e.text ? e : { ...e, text })
  })
}
