// Keeping the room Token Optimizer frees in the skill list. Pure.
//
// Claude Code gives the skill list a fixed size and cuts descriptions to fit. When Token
// Optimizer lists unused skills by name only, the host hands the room to the other skills,
// so most of the saving is spent again on text the person never had before. This file
// cuts that regrown text back to what the same skill showed before, and nothing else.
//
// States of the book (one per person, in the plugin's store):
//   EMPTY    no listing seen yet without our name-only entries: nothing is cut.
//   LEARNED  what each skill showed then: its size, and a fingerprint of its text.
// Transitions:
//   EMPTY   -> LEARNED  a listing arrives while no name-only entry of ours is in force.
//   LEARNED -> LEARNED  a listing at least as long, or any full one once REFRESH_MS passed.
//
// Invariants:
//   I1  An entry sent is either the host's own text or, byte for byte, what the book saw.
//   I2  A skill the person used lately is never cut. One that is only protected from being
//       listed by name goes back to its earlier text, which is what it had anyway.
//   I3  Room that would have been free anyway (a skill removed, or one the host itself
//       shows shorter) stays with the host: that much regrowth is let through.
//   I4  Cutting the sent text again changes nothing (idempotent).
// Fail-closed: a damaged book, a changed list size, a description that was rewritten, or a
// listing longer than the one learned (a bigger model window) leaves the host's text alone.

export const REFRESH_MS = 14 * 86_400_000

/** What one skill showed: whole size, characters before the cut, their fingerprint, and how it was shown. */
type Seen = readonly [size: number, kept: number, print: string, kind: 'full' | 'cut' | 'bare']
export interface Book { v: 1; at: number; total: number; budget: string; note: string; seen: Readonly<Record<string, Seen>> }
/** What Token Optimizer's own policy file says: names it shortened, and names in use, which keep their text. */
export interface Policy { mine: ReadonlySet<string>; keep: ReadonlySet<string> }

interface Entry { name: string; text: string }
interface Listing { head: string; entries: Entry[]; note: string }

const CUT = '…'

/** Two 32-bit rolling hashes; only ever compared with one of the same skill and length. */
export function print(text: string): string {
  let a = 0x811c9dc5
  let b = 0x1b873593
  for (let i = 0; i < text.length; i++) {
    const c = text.charCodeAt(i)
    a = Math.imul(a ^ c, 0x01000193)
    b = Math.imul(b ^ c, 0x85ebca6b) ^ (b >>> 13)
  }
  return `${(a >>> 0).toString(36)}.${(b >>> 0).toString(36)}`
}

export function parseListing(text: string): Listing {
  const lines = text.split('\n')
  const first = lines.findIndex(l => l.startsWith('- '))
  if (first < 0) return { head: text, entries: [], note: '' }
  const entries: Entry[] = []
  for (const line of lines.slice(first)) {
    if (line.startsWith('- ')) entries.push({ name: line.slice(2).split(': ', 1)[0]!.trim(), text: line })
    else entries[entries.length - 1]!.text += `\n${line}`
  }
  // The host's closing remark about cut descriptions, when there is one.
  const last = entries[entries.length - 1]!
  const gap = last.text.indexOf('\n\n')
  const note = gap >= 0 && last.text.slice(gap).includes(CUT) ? last.text.slice(gap) : ''
  if (note) last.text = last.text.slice(0, gap)
  return { head: lines.slice(0, first).map(l => `${l}\n`).join(''), entries, note }
}

const join = ({ head, entries, note }: Listing): string => head + entries.map(e => e.text).join('\n') + note
const sizeOf = (entries: readonly Entry[]): number => entries.reduce((n, e) => n + e.text.length + 1, 0)

export function shapeBook(raw: unknown): Book | null {
  if (!raw || typeof raw !== 'object') return null
  const { v, at, total, budget, note, seen } = raw as Record<string, unknown>
  if (v !== 1 || typeof at !== 'number' || typeof total !== 'number' || typeof budget !== 'string' || typeof note !== 'string' || !seen || typeof seen !== 'object') return null
  const sound = Object.values(seen).every(s => Array.isArray(s) && Number.isSafeInteger(s[0]) && Number.isSafeInteger(s[1]) && typeof s[2] === 'string' && ['full', 'cut', 'bare'].includes(s[3]))
  return sound ? (raw as Book) : null
}

/** Reads Token Optimizer's skill policy; null when it is not in force. */
export function parsePolicy(raw: string): Policy | null {
  let doc: Record<string, unknown>
  try { doc = JSON.parse(raw) } catch { return null }
  const list = (key: string): string[] => (Array.isArray(doc?.[key]) ? (doc[key] as unknown[]).filter((x): x is string => typeof x === 'string') : [])
  const mine = [...list('owned_keys'), ...list('pending_add_keys')]
  if (mine.length === 0) return null
  return { mine: new Set(mine), keep: new Set([...list('used_skills'), ...list('recently_used_since_apply')]) }
}

/** The book after a listing that carries none of our name-only entries; the same object when nothing is learned. */
export function learn(book: Book | null, text: string, budget: string, now: number): Book | null {
  const { entries, note } = parseListing(text)
  const total = sizeOf(entries)
  if (entries.length === 0) return book
  if (book !== null && book.budget === budget && total < book.total) {
    const isStale = now - book.at > REFRESH_MS
    // A later addition lists a few skills only; it never replaces a full listing.
    if (!isStale || entries.length * 2 < Object.keys(book.seen).length) return book
  }
  const seen: Record<string, Seen> = {}
  for (const { name, text: shown } of entries) {
    const kind = shown === `- ${name}` ? 'bare' : shown.endsWith(CUT) ? 'cut' : 'full'
    const kept = kind === 'cut' ? shown.slice(0, -CUT.length) : shown
    seen[name] = [shown.length, kept.length, print(kept), kind]
  }
  return { v: 1, at: now, total, budget, note, seen }
}

/** The listing with regrown text cut back; the text it was given when there is nothing to hold. */
export function hold(book: Book | null, text: string, budget: string, policy: Policy): string {
  if (book === null || book.budget !== budget) return text
  const listing = parseListing(text)
  const { entries } = listing
  if (sizeOf(entries) > book.total) return text
  const before = (name: string): Seen | undefined => (Object.hasOwn(book.seen, name) ? book.seen[name] : undefined)
  const here = new Set(entries.map(e => e.name))
  if (!entries.some(e => policy.mine.has(e.name) && e.text.length < (before(e.name)?.[0] ?? 0))) return text

  // I3: what the host would have had to hand out without us.
  let room = 0
  for (const [name, seen] of Object.entries(book.seen)) if (!here.has(name)) room += seen[0] + 1
  const regrown: { at: number; text: string; by: number }[] = []
  entries.forEach((e, at) => {
    const seen = before(e.name)
    if (seen === undefined) { room -= e.text.length + 1; return }
    const by = e.text.length - seen[0]
    if (by <= 0) { if (!policy.mine.has(e.name)) room -= by; return }
    const next = entries[at + 1]
    // A line of a description can look like an entry: with an unknown name next, leave this one whole.
    const isSafe = !policy.keep.has(e.name) && seen[3] !== 'full' && (next === undefined || before(next.name) !== undefined)
    if (isSafe && print(e.text.slice(0, seen[1])) === seen[2]) regrown.push({ at, by, text: e.text.slice(0, seen[1]) + (seen[3] === 'cut' ? CUT : '') })
    else room -= by
  })
  let isCut = false
  for (const { at, by, text: shorter } of regrown) {
    if (by <= room) { room -= by; continue }
    entries[at] = { ...entries[at]!, text: shorter }
    isCut = true
  }
  if (!isCut) return text
  return join({ ...listing, note: listing.note || book.note })
}
