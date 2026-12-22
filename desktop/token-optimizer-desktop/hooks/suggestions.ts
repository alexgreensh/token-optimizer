// The engine side of ../src/suggestions.ts, which holds the states, the invariants
// and every decision: skip the grey next-prompt guess for a person who never uses it.
//
// Off switch: TOKEN_OPTIMIZER_SUGGESTION_PAUSE=0 (also false, off, no). A person who
// turned the guesses on by name (promptSuggestionEnabled, or the host's own variable)
// keeps every one.
import type { EngineInterface, On, PromptSubmitInput } from 'claude-code'
import { PAUSE_AFTER, isUsed, onAnswer, onBooked, onOffer, shapeBook, type Book } from '../src/suggestions.ts'
import { switchedOff } from '../src/switches.ts'
import { bookModAction, type DataIo } from './data.ts'
import { editStored, toast, unlessTrial } from './host.ts'

const BOOK = 'suggestion-pause'
/** Skips booked in one call, well inside the 64 KB a receipt may hold. */
const BOOK_AT_ONCE = 100

/** The guess on show, until the next prompt. */
let shown: { sid: string; text: string } | null = null
let handsOff: boolean | null = null

/** Whether this feature must leave the host alone here; asked once per process. */
async function isHandsOff($: EngineInterface): Promise<boolean> {
  if (handsOff !== null) return handsOff
  const [off, asked, setting] = await Promise.all([
    unlessTrial($, $.env.get('TOKEN_OPTIMIZER_SUGGESTION_PAUSE')), $.env.get('CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION'), $.settings.read({ key: 'promptSuggestionEnabled' }),
  ])
  handsOff = switchedOff(off) || setting === true || ((asked ?? '').trim() !== '' && !switchedOff(asked))
  return handsOff
}

/** Counts a prompt the person typed while a guess was on show. Never delays the prompt. */
export async function noteTyped($: EngineInterface, e: PromptSubmitInput): Promise<void> {
  const guess = shown
  if (guess === null || e.isMeta || e.turnId !== undefined || e.origin?.kind !== 'composer') return
  shown = null
  // A command says nothing about the guess, for or against.
  if (e.command !== undefined || e.text.trim().startsWith('/')) return
  try {
    if ((await $.session.id()) !== guess.sid) return
    const used = isUsed(guess.text, e.text)
    let wasPaused = false
    const book = await editStored($, BOOK, shapeBook, (held: Book) => {
      wasPaused = held.isPaused
      return onAnswer(held, used)
    })
    if (book?.isPaused && !wasPaused) toast($, `Grey prompt guesses paused: the last ${PAUSE_AFTER} went unused. TOKEN_OPTIMIZER_SUGGESTION_PAUSE=0 keeps them.`)
  } catch { /* A step of evidence is lost; the guesses stay as they were. */ }
}

/** Books the guesses skipped since the last start. A receipt is idempotent, so a repeat adds nothing. */
export async function settleSkipped($: EngineInterface, io: DataIo): Promise<void> {
  try {
    const { owed } = shapeBook(await $.store.get(BOOK))
    if (owed.length === 0) return
    const batch = owed.slice(0, BOOK_AT_ONCE)
    if (await bookModAction(io, { action: 'suggestions-skipped', skips: batch })) await editStored($, BOOK, shapeBook, (held: Book) => onBooked(held, batch))
  } catch { /* They wait for the next start. */ }
}

export function registerSuggestionPause(on: On): void {
  shown = null
  handsOff = null

  on('ui.offer', { kind: 'suggestion' }, async ($, e, next) => {
    let isMade = true
    try {
      if (!(await isHandsOff($))) {
        const [sid, at] = await Promise.all([$.session.id(), $.clock.now()])
        const edited = await editStored($, BOOK, shapeBook, (held: Book) => {
          const step = onOffer(held, sid, at)
          isMade = step.isMade
          return step.book
        })
        // A skip that could not be written down is not taken.
        if (edited === null) isMade = true
      }
    } catch {
      isMade = true
    }
    return isMade ? next(e) : { isShown: false }
  })

  on('prompt.suggest', { origin: { kind: 'suggestion' } }, async ($, e, next) => {
    const result = await next(e)
    try {
      shown = result.isShown && !(await isHandsOff($)) ? { sid: await $.session.id(), text: e.text } : null
    } catch {
      shown = null
    }
    return result
  })
}
