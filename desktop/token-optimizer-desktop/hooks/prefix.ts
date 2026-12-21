// The shared-prefix hooks: the engine side of ../src/prefix.ts, which holds the
// states, the invariants and every decision. Runs on every surface, `-p` too.
//
// Off switch: TOKEN_OPTIMIZER_SHARED_PREFIX=0 (also false, off, no).
import type { EngineInterface, On } from 'claude-code'
import {
  CAS_TRIES, LISTINGS, SECTION_ID,
  hasRefs, listingText, onCompaction, onRow, refsForSession, refsForSetup, sectionText, setupKey, shapeBook, takesPart, textsOf, withSession, withSetup,
  type Book, type Listing, type Thread,
} from '../src/prefix.ts'
import { switchedOff } from '../src/switches.ts'

const BOOK = 'shared-prefix'
/** Below this much hook time left, answer plainly rather than risk a section the engine did not take. */
const MIN_BUDGET_MS = 250

let thread: Thread | null = null
/** The open decision for a session id, so two composes at once cannot decide twice. */
let deciding: { id: string; done: Promise<Thread> } | null = null

/** Applies `change` to the stored book, last writer never losing another session's entry. */
async function editBook($: EngineInterface, change: (book: Book) => Book): Promise<boolean> {
  for (let i = 0; i < CAS_TRIES; i++) {
    const held = await $.store.get(BOOK, { isVersioned: true })
    const book = shapeBook(held.value)
    const next = change(book)
    if (next === book) return true
    if ((await $.store.set(BOOK, next, { ifVersion: held.version })).isSet) return true
  }
  return false
}

/** What a decision reads, all asked for at once. */
interface Facts { isOff: boolean; book: Book; isFresh: boolean; cwd: string }
let primed: { id: string; facts: Promise<Facts> } | null = null

async function readFacts($: EngineInterface): Promise<Facts> {
  const [off, book, rows, cwd] = await Promise.all([$.env.get('TOKEN_OPTIMIZER_SHARED_PREFIX'), $.store.get(BOOK), $.session.messages({ last: 1 }), $.session.cwd()])
  return { isOff: switchedOff(off), book: shapeBook(book), isFresh: Array.isArray(rows) && rows.length === 0, cwd }
}

/** Starts the slow reads at session start, so the first request does not wait for them. */
export async function primeSharedPrefix($: EngineInterface): Promise<void> {
  try {
    const facts = readFacts($)
    facts.catch(() => undefined)
    primed = { id: await $.session.id(), facts }
  } catch { /* The first compose reads for itself. */ }
}

async function decide($: EngineInterface, id: string, model: string, tools: readonly string[]): Promise<Thread> {
  const plain: Thread = { id, key: '', shared: null, round: 'start', seen: {} }
  try {
    if (id === '' || !takesPart(model)) return plain
    const [facts, commands] = await Promise.all([primed?.id === id ? primed.facts : readFacts($), $.command.list()])
    if (facts.isOff) return plain
    const { book, isFresh, cwd } = facts
    const key = setupKey({ model, cwd, tools, commands })
    const refs = isFresh ? refsForSetup(book, key) : refsForSession(book, id)
    const texts = hasRefs(refs) ? textsOf(book, refs) : null
    const base = { ...plain, key, round: isFresh ? ('start' as const) : null }
    if (texts === null) return base
    // Nobody waits for this note: a resume that does not find it stays plain, and
    // the engine still sends the prompt it recorded, section included.
    if (isFresh) void editBook($, b => withSession(b, id, refs)).catch(() => false)
    return { ...base, shared: texts }
  } catch {
    return plain
  }
}

async function threadFor($: EngineInterface, model: string, tools: readonly string[]): Promise<Thread> {
  const id = await $.session.id()
  if (thread?.id === id) return thread
  if (deciding?.id !== id) deciding = { id, done: decide($, id, model, tools) }
  const decided = await deciding.done
  if ((thread as Thread | null)?.id !== id) thread = decided
  return thread!
}

export function registerSharedPrefix(on: On): void {
  thread = null
  deciding = null
  primed = null

  on('prompt.compose', async ($, e, next) => {
    const composed = await next(e)
    const mine = await threadFor($, e.model, e.tools).catch(() => null)
    if (mine === null || mine.shared === null) return composed
    if (next.budget.ms > 0 && next.budget.remainingMs < MIN_BUDGET_MS) {
      thread = { ...mine, shared: null }
      return composed
    }
    return { sections: [...composed.sections, { id: SECTION_ID, text: sectionText(mine.shared), scope: 'session' as const }] }
  })

  // A compaction announces the listings again.
  on('session.append', { door: 'compaction' }, async ($, e, next) => {
    if (e.agentId === undefined && thread !== null) thread = onCompaction(thread)
    return next(e)
  })

  on('session.append', { door: 'attachment' }, async ($, e, next) => {
    const name = e.message.name as Listing
    if (e.agentId !== undefined || thread === null || !(LISTINGS as readonly string[]).includes(name)) return next(e)
    if ((await $.session.id()) !== thread.id) return next(e)
    const step = onRow(thread, name, listingText(e.message))
    thread = step.thread
    const { key } = step.thread
    // Learning is for later sessions, so this request does not wait for it.
    if (step.learned !== null && key !== '') void editBook($, b => withSetup(b, key, step.learned!)).catch(() => false)
    if (step.answer.do === 'keep') return next(e)
    const content = step.answer.do === 'drop' ? [] : [{ type: 'text' as const, text: `<system-reminder>\n${step.answer.text}\n</system-reminder>` }]
    return next({ ...e, message: { ...e.message, content } })
  })
}
