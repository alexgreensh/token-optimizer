// What an automatic warm-up is tied to: the model of the last main turn and the transcript on disk.
// After /model the cache of the last request is not the
// one the next request reads, so an automatic warm-up would write everything again.
import type { EngineInterface } from 'claude-code'
import { attempt } from './data.ts'
import { isTrial } from './host.ts'

/** The transcript as it is on disk now. measure.py books no warm-up without it, and refuses one that changed since. */
export type OnDisk = { transcript_path: string; byte_size: number; transcript_mtime: number }

let atTurnEnd: string | null = null

async function current($: EngineInterface): Promise<string | null> {
  return attempt(() => $.session.model(), null)
}

/** The session started or its main turn ended: this is the model a warm-up would keep warm; none during an experiment. */
export async function noteWarmModel($: EngineInterface): Promise<void> {
  atTurnEnd = (await isTrial($)) ? null : await current($)
}

/** False after a switch, and when Claude Code cannot name the model. */
export async function isWarmModel($: EngineInterface): Promise<boolean> {
  return atTurnEnd !== null && (await current($)) === atTurnEnd
}

/**
 * Claude Code is asked first: a plugin that was loaded again after the session started never saw
 * the event that names the transcript. `named` is that event's path, for versions without the call.
 */
export async function transcriptOnDisk($: EngineInterface, named: string | undefined): Promise<OnDisk | null> {
  const path = (await attempt(async () => (await $.session.info()).transcriptPath, '')) || named
  const stat = path ? await attempt(() => $.fs.stat(path), null) : null
  return path && stat ? { transcript_path: path, byte_size: stat.size, transcript_mtime: stat.mtimeMs / 1000 } : null
}
