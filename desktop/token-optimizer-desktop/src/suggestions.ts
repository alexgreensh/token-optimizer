// Pausing the grey next-prompt guess for a person who never uses it. Pure.
//
// After a turn the terminal asks the main model to guess the person's next prompt.
// That request reads the whole conversation again and never shows in the transcript.
// The guess changes nothing the model does, so skipping it can only cost the person
// a guess they would have used. This file decides when that is known not to happen.
//
// States of the book (one per person, in the plugin's store):
//   LEARNING  every guess is made. `misses` counts, in a row, the prompts a person
//             wrote themselves while a guess was on show.
//   PAUSED    guesses are declined, but every PROBE_EVERY-th offer is let through.
// Transitions:
//   LEARNING -> PAUSED    `misses` reaches PAUSE_AFTER.
//   any      -> LEARNING  a guess was used (`isUsed`); `misses` starts again at 0.
//
// Invariants: only a prompt typed over a guess on show is evidence, so sessions nobody
// answered never count; anything close to the guess counts as used, since the host
// records a guess that was edited as plain typing; a pause always probes, so a person
// who changes habit gets the guesses back (liveness); every edit is a pure function of
// the stored book, applied by compare and swap, so two sessions cannot lose a step.
// Fail-closed: a damaged or unknown book reads as LEARNING at 0, and any error, the off
// switch or the person's own setting leaves the host alone.

export const PAUSE_AFTER = 40
export const PROBE_EVERY = 20
/** Most skipped guesses kept until they are booked; older ones drop, so the savings line can only be low. */
export const OWED_MAX = 200

/** A guess that was not made: which session, and when (ms). */
export interface Skip { sid: string; at: number }
export interface Book { v: 1; misses: number; isPaused: boolean; offers: number; owed: readonly Skip[] }

export const emptyBook = (): Book => ({ v: 1, misses: 0, isPaused: false, offers: 0, owed: [] })

const count = (v: unknown): number | null => (typeof v === 'number' && Number.isSafeInteger(v) && v >= 0 ? v : null)

export function shapeBook(raw: unknown): Book {
  if (!raw || typeof raw !== 'object') return emptyBook()
  const { v, misses, isPaused, offers, owed } = raw as Record<string, unknown>
  const m = count(misses)
  const o = count(offers)
  if (v !== 1 || m === null || o === null || typeof isPaused !== 'boolean' || !Array.isArray(owed)) return emptyBook()
  const kept = owed.filter((s): s is Skip => !!s && typeof s === 'object' && typeof (s as Skip).sid === 'string' && count((s as Skip).at) !== null)
  return { v: 1, misses: m, isPaused: isPaused && m >= PAUSE_AFTER, offers: o, owed: kept.slice(-OWED_MAX) }
}

/** The host is about to pay for a guess: make it, or skip it. */
export function onOffer(book: Book, sid: string, at: number): { book: Book; isMade: boolean } {
  if (!book.isPaused) return { book, isMade: true }
  const offers = book.offers + 1
  if (offers % PROBE_EVERY === 0) return { book: { ...book, offers }, isMade: true }
  return { book: { ...book, offers, owed: [...book.owed, { sid, at }].slice(-OWED_MAX) }, isMade: false }
}

const words = (text: string): string[] => text.toLowerCase().match(/[\p{L}\p{N}]+/gu) ?? []

/** Whether what was sent is, or grew from, the guess: at least half of the guess's words are in it. */
export function isUsed(guess: string, sent: string): boolean {
  const theirs = new Set(words(sent))
  const mine = [...new Set(words(guess))]
  if (mine.length === 0) return guess.trim() === sent.trim()
  return mine.filter(w => theirs.has(w)).length * 2 >= mine.length
}

/** A person sent a prompt while a guess was on show. */
export function onAnswer(book: Book, used: boolean): Book {
  if (used) return { ...book, misses: 0, isPaused: false, offers: 0 }
  const misses = Math.min(book.misses + 1, PAUSE_AFTER)
  return { ...book, misses, isPaused: misses >= PAUSE_AFTER }
}

/** Drops the skips that were booked, keeping any added since. */
export function onBooked(book: Book, booked: readonly Skip[]): Book {
  const done = new Set(booked.map(s => `${s.sid} ${s.at}`))
  const owed = book.owed.filter(s => !done.has(`${s.sid} ${s.at}`))
  return owed.length === book.owed.length ? book : { ...book, owed }
}
