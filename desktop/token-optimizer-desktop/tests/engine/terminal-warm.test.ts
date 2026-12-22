import { expect, type Engine } from 'claude-code/testing'
import type { On } from 'claude-code'
import { START, stub, test, type World } from './world.ts'

const TERMINAL = { ...START, surface: 'terminal' } as const
const MIN = 60_000
const TRANSCRIPT = '/work/sess-1.jsonl'

/** A terminal session whose last request ended as the turn did, and a command line that says yes. */
function world(on: On, patch: Parameters<typeof stub>[1] = {}): World {
  const w = stub(on, { decide: '{"action":"ping","reason":"due"}', ...patch })
  w.status = { ...w.status, requestAgoS: 0, cache_model: 'claude-opus-5-6', ...(patch.status ?? {}) }
  return w
}
async function turn($: Engine, w: World, agentId?: string): Promise<void> {
  const id = agentId === undefined ? {} : { agentId }
  await $.turn.start({ text: 'hi', turnId: 't-1', ...id } as never)
  await $.turn.complete({ turnId: 't-1', answer: 'done', reason: 'answer', ...id } as never)
  await w.clock.settle()
}
async function pass(w: World, minutes: number): Promise<void> {
  await w.clock.advance(minutes * MIN)
  await w.clock.settle()
}
const booked = (w: World) => w.runs.filter(r => r.argv.includes('mod-action')).map(r => JSON.parse(r.stdin!)).filter(e => e.action !== 'diagnostic')
const asked = (w: World) => w.runs.filter(r => r.argv.includes('keepwarm-decide'))

test('a paused terminal session is warmed once, five minutes before its cache drops, and booked', async ($, on) => {
  const w = world(on)
  await $.session.start(TERMINAL)
  await turn($, w)
  await pass(w, 54)
  expect(asked(w).length).toBe(0)
  expect(w.forks).toBe(0)
  await pass(w, 2)
  expect(w.forks).toBe(1)
  expect(booked(w).map(e => e.action)).toEqual(['warm-prepare', 'warm'])
  expect(booked(w).every(e => e.auto === true && e.action_id === booked(w)[0].action_id)).toBe(true)
  expect(booked(w)[1].proof).toBe(true)
  expect(booked(w)[0]).toMatchObject({ transcript_path: TRANSCRIPT, byte_size: 19, transcript_mtime: 1_700_000_000.123 })
  const argv = asked(w)[0]!.argv
  expect(argv[argv.indexOf('--model') + 1]).toBe('claude-opus-5-6')
  expect(argv[argv.indexOf('--context-tokens') + 1]).toBe('620000')
  // One ping per turn: nothing more happens however long the pause lasts.
  await pass(w, 180)
  expect(w.forks).toBe(1)
})

test('an experiment with a control group runs: no automatic warm-up', async ($, on) => {
  const w = world(on, { env: { TOKEN_OPTIMIZER_HOLDOUT: '0.1' } })
  await $.session.start(TERMINAL)
  await turn($, w)
  await pass(w, 180)
  expect(asked(w).length).toBe(0)
  expect(w.forks).toBe(0)
})

test('nothing is asked or sent before the first turn, on another surface, or without a person', async ($, on) => {
  const w = world(on)
  await $.session.start(TERMINAL)
  await pass(w, 60)
  for (const other of [{ ...TERMINAL, surface: 'vscode' }, { ...TERMINAL, isInteractive: false }]) {
    await $.session.start(other as never)
    await turn($, w)
    await pass(w, 60)
  }
  expect(asked(w).length).toBe(0)
  expect(w.forks).toBe(0)
})

test('a no, a failed command or a refused reservation sends nothing', async ($, on) => {
  const w = world(on, { decide: '{"action":"stop","reason":"off"}' })
  await $.session.start(TERMINAL)
  await turn($, w)
  await pass(w, 57)
  expect(asked(w).length).toBe(1)
  expect(booked(w).length).toBe(0)
  w.decide = undefined
  w.status = { ...w.status, requestAgoS: -57 * 60 }
  await turn($, w)
  await pass(w, 57)
  expect(asked(w).length).toBe(2)
  w.decide = '{"action":"ping"}'
  w.modActionFail = true
  w.status = { ...w.status, requestAgoS: -114 * 60 }
  await turn($, w)
  await pass(w, 57)
  expect(booked(w).map(e => e.action)).toEqual(['warm-prepare'])
  expect(w.forks).toBe(0)
})

test('a new turn, a compaction and another session each drop the waiting ping; a subagent does not', async ($, on) => {
  const w = world(on)
  await $.session.start(TERMINAL)
  await turn($, w)
  await pass(w, 30)
  await $.turn.start({ text: 'more', turnId: 't-2' } as never)
  await pass(w, 40)
  expect(asked(w).length).toBe(0)

  await turn($, w)
  await $.session.compact({ trigger: 'manual', messages: [] } as never)
  await pass(w, 57)
  expect(asked(w).length).toBe(0)

  // The last request is older than the compaction: its cache is not the one in use.
  await turn($, w)
  await pass(w, 57)
  expect(asked(w).length).toBe(0)

  w.status = { ...w.status, requestAgoS: -200 * 60 }
  await turn($, w)
  await pass(w, 20)
  await $.turn.start({ text: 'side job', turnId: 't-9', agentId: 'a-1' } as never)
  await $.turn.complete({ turnId: 't-9', answer: '', reason: 'answer', agentId: 'a-1' } as never)
  await pass(w, 37)
  expect(asked(w).length).toBe(1)
})

test('/model during the pause drops the ping: it would write the whole cache on the new model', async ($, on) => {
  const w = world(on)
  await $.session.start(TERMINAL)
  await turn($, w)
  await pass(w, 30)
  w.model = 'claude-sonnet-5-6'
  await pass(w, 60)
  expect(asked(w).length).toBe(0)
  expect(w.forks).toBe(0)

  // Switched while the reservation was being booked: nothing is sent, and it is given back.
  w.status = { ...w.status, requestAgoS: -90 * 60 }
  await turn($, w)
  w.beforeWarmPrepare = () => { w.model = 'claude-opus-5-6' }
  await pass(w, 57)
  expect(booked(w).map(e => e.action)).toEqual(['warm-prepare', 'warm-cancel'])
  expect(w.forks).toBe(0)
})

test('a wake-up after the cache dropped, and a five-minute cache, send nothing', async ($, on) => {
  const w = world(on)
  await $.session.start(TERMINAL)
  w.status = { ...w.status, requestAgoS: 5 * 60 }
  await turn($, w)
  await pass(w, 57)
  expect(asked(w).length).toBe(0)
  w.status = { ...w.status, requestAgoS: -57 * 60, cache_lifetime: '5m' }
  await turn($, w)
  await pass(w, 57)
  expect(asked(w).length).toBe(0)
  expect(w.forks).toBe(0)
})

test('a warm-up that missed the cache is booked as unproved and stops this session', async ($, on) => {
  const w = world(on, { fork: { read: 19_000 }, forkWrites: 601_000 })
  await $.session.start(TERMINAL)
  await turn($, w)
  await pass(w, 57)
  expect(booked(w).map(e => [e.action, e.proof])).toEqual([['warm-prepare', undefined], ['warm', false]])
  expect(w.toasts.length).toBe(1)
  w.status = { ...w.status, requestAgoS: -57 * 60 }
  await turn($, w)
  await pass(w, 57)
  expect(w.forks).toBe(1)
})

test('a warm-up that never answers keeps its reservation as spent and stops this session', async ($, on) => {
  const w = world(on, { forkDelayMs: 10 * MIN })
  await $.session.start(TERMINAL)
  await turn($, w)
  await pass(w, 60)
  expect(booked(w).map(e => e.action)).toEqual(['warm-prepare', 'warm-unproved'])
})

test('the transcript: from the start event on an older Claude Code, and nothing is sent without one', async ($, on) => {
  const w = world(on, { transcriptPath: null })
  await $.session.start(TERMINAL)
  await turn($, w)
  await pass(w, 57)
  expect(asked(w).length).toBe(1)
  expect(booked(w).length).toBe(0)
  expect(w.forks).toBe(0)

  await $.classic.SessionStart({ source: 'startup', session_id: 'sess-1', transcript_path: TRANSCRIPT } as never)
  w.status = { ...w.status, requestAgoS: -57 * 60 }
  await turn($, w)
  await pass(w, 57)
  expect(booked(w).map(e => e.action)).toEqual(['warm-prepare', 'warm'])
  expect(w.forks).toBe(1)
})
