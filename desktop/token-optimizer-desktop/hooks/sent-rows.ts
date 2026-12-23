// Which conversations keep the rows they already sent.
//
// Claude Code asks a mod that is new or was updated about rows of a resumed conversation once
// more, with the text the model already read. A thinking block is bound to everything sent
// before it, so another answer there costs the thinking after it and the cache, and Opus 5.6
// can refuse the request (400).
//
// States of one conversation (key: session id):
//   FRESH  met before its first answer: its rows may be written the way we want them
//   SENT   met with an answer in it (resumed, or this mod loaded, reloaded or updated since),
//          or it could not be read: its rows go out as they stand
// SENT -> FRESH  for the main conversation when a compaction begins its rows anew; a subagent's
//                rows stay as they stand until the process ends.
import type { EngineInterface, On } from 'claude-code'

/** Rows looked at for an answer: a conversation stopped in the middle ends in a few tool results. */
const LAST = 40

let met: { id: string; hasAnswer: Promise<boolean>; isCompacted: boolean } | null = null

async function meet($: EngineInterface): Promise<NonNullable<typeof met>> {
  const id = await $.session.id()
  if (met?.id !== id) {
    const hasAnswer = Promise.resolve($.session.messages({ last: LAST }))
      .then(rows => !Array.isArray(rows) || rows.some(row => row.role === 'assistant')) // No list: another mod refused the read.
      .catch(() => true)
    met = { id, hasAnswer, isCompacted: false }
  }
  return met
}

/** Whether a row asked about now may have been sent before. Doubt says yes. */
export async function isSent($: EngineInterface, agentId?: string): Promise<boolean> {
  try {
    const thread = await meet($)
    return (await thread.hasAnswer) && (agentId !== undefined || !thread.isCompacted)
  } catch {
    return true
  }
}

/** Looks at the conversation as it starts, before anything is added to it. */
export async function meetThread($: EngineInterface): Promise<void> {
  try { await meet($) } catch { /* The first row asks again. */ }
}

export function registerSentRows(on: On): void {
  met = null
  on('session.append', { door: 'compaction' }, async ($, e, next) => {
    if (e.agentId === undefined && (await $.session.id()) === met?.id) met.isCompacted = true
    return next(e)
  })
}
