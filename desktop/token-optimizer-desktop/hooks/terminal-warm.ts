// Automatic keep-warm in a terminal, where the band and its clock do not run.
//
// States: off (not a terminal) -> idle (a turn ended, one timer waits) -> asking (the
// command line decides) -> warming (one fork) -> idle again, or stopped for the session.
// Invariants: at most one timer and one fork; a new turn, a compaction, another session or
// another model (/model) drops everything under way; no fork without a booked reservation; every fork is booked;
// a warm-up that did not read the cache stops the session's pings.
// Money, caps, history and the off switch are all the command line's (keepwarm-decide).
import type { EngineInterface } from 'claude-code'
import { WARM_PROMPT, liveTokens } from '../src/actions.ts'
import { PROOF_STOP, decideArgs, liveMeters, parseDecision, proofOk } from '../src/autowarm.ts'
import { KEEP_WARM_MARGIN_MS } from '../src/clock.ts'
import { attempt, bookModAction, cleanId, findTokenOptimizerRoot, logForkFailure, readHome, readStatusBar, runMeasure } from './data.ts'
import { dataIo, toast } from './host.ts'
import { isWarmModel, noteWarmModel, transcriptOnDisk } from './warm-model.ts'

const HOUR_MS = 3_600_000
/** The warning window of a one-hour cache starts here (src/clock.ts); the return history is counted from here too. */
const ASK_AFTER_MS = 3_300_000
/** Timers stand still while a laptop sleeps, so a long wait looks at the clock on the way. */
const LOOK_MS = 240_000
/** Nobody waits for these commands, and a busy computer is slow to start them. */
const COMMAND_MS = 20_000
const FORK_MS = 120_000

let isOn = false
let run = 0
let isWarming = false
let compactedAt = 0
let timer: { cancel: () => void } | null = null
/** The transcript the start event named for a session, if this copy of the plugin saw it. */
let transcriptOf: (sid: string) => string | undefined = () => undefined
const stopped = new Set<string>()

/** Anything new in the session: what was waiting or being asked no longer counts. */
export function dropTerminalWarm(at = 0): void {
  run += 1
  compactedAt = Math.max(compactedAt, at)
  timer?.cancel()
  timer = null
}

export function startTerminalWarm(e: { surface: string | null; isInteractive: boolean }, transcript: typeof transcriptOf): void {
  dropTerminalWarm()
  transcriptOf = transcript
  isOn = e.isInteractive && e.surface === 'terminal'
}

/** The main turn ended: ask once, five minutes before the cache would drop. */
export async function armTerminalWarm($: EngineInterface): Promise<void> {
  if (!isOn) return
  dropTerminalWarm()
  const mine = run
  await noteWarmModel($)
  if (mine !== run) return
  await attempt(async () => waitUntil($, (await $.clock.now()) + ASK_AFTER_MS, mine), undefined)
}

async function waitUntil($: EngineInterface, due: number, mine: number): Promise<void> {
  const now = await $.clock.now()
  if (mine !== run || !(await isWarmModel($))) return
  if (now >= due) return void await attempt(() => ask($, mine), undefined)
  timer = $.clock.after(Math.min(due - now, LOOK_MS), () => void attempt(() => waitUntil($, due, mine), undefined))
}

async function ask($: EngineInterface, mine: number): Promise<void> {
  const io = dataIo($)
  const sid = cleanId(await $.session.id())
  const root = await findTokenOptimizerRoot(io, await readHome(io))
  if (!sid || !root || isWarming || stopped.has(sid)) return
  const status = await readStatusBar(io, root, sid, undefined, COMMAND_MS)
  if (!status || typeof status === 'string' || !status.cacheModel || !status.lastRequestEpoch) return
  const last = status.lastRequestEpoch * 1000
  if (status.cacheLifetime === '5m' || last <= compactedAt) return
  const isIdle = async (): Promise<boolean> =>
    mine === run && cleanId(await $.session.id()) === sid && (await isWarmModel($)) && (await $.clock.now()) < last + HOUR_MS - KEEP_WARM_MARGIN_MS
  const usage = await $.session.usage()
  const tokens = liveTokens(usage)
  if (!tokens || !(await isIdle())) return
  const idle = ((await $.clock.now()) - last) / 1000
  const decision = await runMeasure(io, root, decideArgs(sid, tokens, idle, status.cacheModel, HOUR_MS / 1000, liveMeters(usage)), { timeoutMs: COMMAND_MS })
  if (decision.exitCode !== 0 || parseDecision(decision.stdout) !== 'ping' || isWarming || !(await isIdle())) return
  isWarming = true
  try {
    await warm($, sid, tokens, isIdle)
  } finally {
    isWarming = false
  }
}

async function warm($: EngineInterface, sid: string, tokens: number, isIdle: () => Promise<boolean>): Promise<void> {
  const io = dataIo($)
  const at = await $.clock.now()
  const onDisk = await transcriptOnDisk($, transcriptOf(sid))
  if (!onDisk) return void await logForkFailure(io, 'keep-warm: no transcript to reserve against')
  const receipt = { action_id: `${sid}-${at}-${Math.random().toString(36).slice(2)}`, session_id: sid, auto: true, ...onDisk }
  const book = async (action: string, fields: Record<string, unknown> = {}): Promise<boolean> =>
    bookModAction(io, { ...receipt, ...fields, action, timestamp: (await $.clock.now()) / 1000 }, COMMAND_MS)
  const stop = (): void => {
    if (!stopped.has(sid)) toast($, PROOF_STOP)
    stopped.add(sid)
  }
  if (!(await book('warm-prepare', { ...liveMeters(await $.session.usage()), context_tokens: tokens }))) return
  if (!(await isIdle())) return void await book('warm-cancel')
  const reply = await fork($)
  if (reply && !reply.isAnswered && reply.reason === 'nothing-to-fork') {
    stop()
    return void await book('warm-cancel', { proof: false })
  }
  const used = reply && 'usage' in reply ? reply.usage : null
  if (!reply || !used || !Object.values(used).some(n => typeof n === 'number' && n > 0)) {
    // Sent, and no receipt came back: the reservation keeps counting as spent.
    stop()
    await book('warm-unproved', { proof: false })
    return void await logForkFailure(io, reply ? 'fork returned no usage' : 'fork failed or timed out')
  }
  const isProved = reply.isAnswered && proofOk(used, tokens)
  if (!isProved) stop()
  if (await book('warm', { answered: reply.isAnswered, usage: used, proof: isProved })) return
  stop()
  await book('warm-unproved', { proof: false })
}

type Reply = Awaited<ReturnType<EngineInterface['model']['fork']>>

/** One warm-up; null when it fails or takes too long, and a late answer is then ignored. */
function fork($: EngineInterface): Promise<Reply | null> {
  return new Promise(resolve => {
    const limit = $.clock.after(FORK_MS, () => resolve(null))
    $.model.fork({ prompt: WARM_PROMPT }).then(
      reply => { limit.cancel(); resolve(reply) },
      () => { limit.cancel(); resolve(null) },
    )
  })
}
