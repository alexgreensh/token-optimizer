// Which model the last main turn ran on. After /model the cache of the last request is not the
// one the next request reads, so an automatic warm-up would write everything again.
import type { EngineInterface } from 'claude-code'
import { attempt } from './data.ts'

let atTurnEnd: string | null = null

async function current($: EngineInterface): Promise<string | null> {
  return attempt(() => $.session.model(), null)
}

/** The session started or its main turn ended: this is the model a warm-up would keep warm. */
export async function noteWarmModel($: EngineInterface): Promise<void> {
  atTurnEnd = await current($)
}

/** False after a switch, and when Claude Code cannot name the model. */
export async function isWarmModel($: EngineInterface): Promise<boolean> {
  return atTurnEnd !== null && (await current($)) === atTurnEnd
}
