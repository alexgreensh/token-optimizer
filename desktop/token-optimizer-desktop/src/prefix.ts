// Shared prefix: which session-start listings can ride in the system prompt. Pure.
//
// Claude Code sends its skill, agent and MCP-server listings as messages, after
// the last cache marker that a later session can reuse. Two sessions minutes
// apart therefore each pay to write the same text. Sent as the last section of
// the system prompt instead, the same words sit in front of that marker, and
// the second session reads them from the cache.
//
// STATES of one conversation (key: session id)
//   UNDECIDED  no system prompt composed yet.
//   SHARED     the section went out; `refs` names the exact text of each listing.
//   PLAIN      no section; every listing goes out as Claude Code sends it.
// TRANSITIONS
//   UNDECIDED -> SHARED  first compose of an empty conversation whose setup
//                        (fingerprint) was seen before.
//   UNDECIDED -> SHARED  first compose of a resumed conversation this store
//                        recorded as SHARED, all its texts still held.
//   UNDECIDED -> PLAIN   anything else: unseen setup, unknown resumed
//                        conversation, switch off, damaged store, any error.
//   SHARED -> PLAIN      hardly any hook time left, and the section never went out.
//   Once the section went out, SHARED is final for the session id, and so is
//   PLAIN; a clear brings a new id.
// INVARIANTS
//   I1 a listing row is left out only in SHARED, only for the main conversation,
//      only when its text equals the section's text character for character, and
//      only after the section went out.
//   I2 a subagent's rows are never touched: its prompt does not carry the section.
//   I3 one conversation always composes the same section, so its cache holds.
//      Once sent it is sent every time, however late the hook is: rows may
//      already be empty, and the section is then the only place with their text.
//   I4 only models that already receive these rows under the `system` role take
//      part, so nothing gains authority by moving.
//   I5 a listing the section carries but this session never announced is taken
//      back in words, once, in the last listing row.
//   I6 rows are left out only while listings are being announced (session start,
//      after a compaction). Later rows are news and always go out whole.
// LIVENESS: no waits and no retries beyond three tries at the store; every path ends in the
//   engine's own answer. FAIL-CLOSED: doubt means PLAIN, never a missing row.

export const LISTINGS = ['agent_listing_delta', 'mcp_instructions_delta', 'skill_listing'] as const
export type Listing = (typeof LISTINGS)[number]
export type Refs = Partial<Record<Listing, string>>

/** The section's id, and its first line: the savings reader finds the section by this line. */
export const SECTION_ID = 'token-optimizer:shared-prefix'
export const SECTION_HEAD = '# Session listings\nIf a later message gives one of these listings again, use the later one.'

export const MAX_TEXT = 60_000
export const MAX_SETUPS = 12
export const MAX_SESSIONS = 60
const VERSION = 1

export interface Book {
  v: number
  /** Listing texts by content hash. */
  texts: Record<string, string>
  /** What each setup announced last, oldest first. */
  setups: { key: string; refs: Refs }[]
  /** Which texts a conversation's section carries, oldest first. */
  sessions: { id: string; refs: Refs }[]
}

export const emptyBook = (): Book => ({ v: VERSION, texts: {}, setups: [], sessions: [] })

/** 106-bit content hash (two seeds of a 53-bit mix) plus the length. Local lookup only, compared again as text. */
export function hashText(text: string): string {
  const one = (seed: number): string => {
    let a = 0xdeadbeef ^ seed
    let b = 0x41c6ce57 ^ seed
    for (let i = 0; i < text.length; i++) {
      const c = text.charCodeAt(i)
      a = Math.imul(a ^ c, 2654435761)
      b = Math.imul(b ^ c, 1597334677)
    }
    a = Math.imul(a ^ (a >>> 16), 2246822507) ^ Math.imul(b ^ (b >>> 13), 3266489909)
    b = Math.imul(b ^ (b >>> 16), 2246822507) ^ Math.imul(a ^ (a >>> 13), 3266489909)
    return (4294967296 * (2097151 & b) + (a >>> 0)).toString(36)
  }
  return `${one(0)}.${one(7919)}.${text.length}`
}

const isListing = (name: unknown): name is Listing => (LISTINGS as readonly unknown[]).includes(name)

function shapeRefs(raw: unknown, texts: Record<string, string>): Refs {
  const refs: Refs = {}
  if (raw && typeof raw === 'object')
    for (const [name, hash] of Object.entries(raw)) if (isListing(name) && typeof hash === 'string' && Object.hasOwn(texts, hash)) refs[name] = hash
  return refs
}

/** A stored book, or an empty one when it is missing, damaged or from another version. */
export function shapeBook(raw: unknown): Book {
  const r = raw as Partial<Book> | null | undefined
  if (!r || typeof r !== 'object' || r.v !== VERSION || !r.texts || typeof r.texts !== 'object' || !Array.isArray(r.setups) || !Array.isArray(r.sessions)) return emptyBook()
  const texts: Record<string, string> = {}
  for (const [hash, text] of Object.entries(r.texts)) if (typeof text === 'string' && text.length <= MAX_TEXT && hashText(text) === hash) texts[hash] = text
  return {
    v: VERSION,
    texts,
    setups: r.setups.filter(s => s && typeof s.key === 'string').map(s => ({ key: s.key, refs: shapeRefs(s.refs, texts) })),
    sessions: r.sessions.filter(s => s && typeof s.id === 'string').map(s => ({ id: s.id, refs: shapeRefs(s.refs, texts) })),
  }
}

/** Keeps the newest setups and sessions, and only texts one of them names. */
function trim(book: Book): Book {
  const setups = book.setups.slice(-MAX_SETUPS)
  const sessions = book.sessions.slice(-MAX_SESSIONS)
  const used = new Set([...setups, ...sessions].flatMap(e => Object.values(e.refs)))
  return { v: VERSION, setups, sessions, texts: Object.fromEntries(Object.entries(book.texts).filter(([hash]) => used.has(hash))) }
}

export interface Setup {
  model: string
  cwd: string
  tools: readonly string[]
  commands: readonly { name: string; description: string; source?: unknown }[]
}

/** What decides the listings, as far as a module can see it before they are made. */
export function setupKey(s: Setup): string {
  return hashText(JSON.stringify([s.model, s.cwd, [...s.tools].sort(), s.commands.map(c => [c.name, c.description, String(c.source ?? '')])]))
}

export const refsForSetup = (book: Book, key: string): Refs => book.setups.find(s => s.key === key)?.refs ?? {}
export const refsForSession = (book: Book, id: string): Refs => book.sessions.find(s => s.id === id)?.refs ?? {}
export const hasRefs = (refs: Refs): boolean => Object.keys(refs).length > 0

/** The texts `refs` names, or null when one is gone (then nothing may be shared). */
export function textsOf(book: Book, refs: Refs): Partial<Record<Listing, string>> | null {
  const out: Partial<Record<Listing, string>> = {}
  for (const name of LISTINGS) {
    const hash = refs[name]
    if (hash === undefined) continue
    const text = book.texts[hash]
    if (text === undefined) return null
    out[name] = text
  }
  return out
}

/** The section's text: always the same order, so equal listings give equal bytes. */
export function sectionText(texts: Partial<Record<Listing, string>>): string {
  return [SECTION_HEAD, ...LISTINGS.flatMap(name => (texts[name] === undefined ? [] : [texts[name]]))].join('\n\n')
}

export function withSession(book: Book, id: string, refs: Refs): Book {
  return trim({ ...book, sessions: [...book.sessions.filter(s => s.id !== id), { id, refs }] })
}

/** The book after `key` announced `texts`; the same object when nothing changed (then nothing is written). */
export function withSetup(book: Book, key: string, texts: Partial<Record<Listing, string>>): Book {
  const refs: Refs = {}
  const held = { ...book.texts }
  for (const name of LISTINGS) {
    const text = texts[name]
    if (text === undefined || text.length === 0 || text.length > MAX_TEXT) continue
    const hash = hashText(text)
    held[hash] = text
    refs[name] = hash
  }
  if (!hasRefs(refs)) return book
  const old = refsForSetup(book, key)
  if (LISTINGS.every(name => old[name] === refs[name])) return book
  return trim({ ...book, texts: held, setups: [...book.setups.filter(s => s.key !== key), { key, refs }] })
}

const OPEN = '<system-reminder>\n'
const CLOSE = '\n</system-reminder>'

/**
 * A listing row's own words, or null when the row is not exactly one text in
 * the engine's reminder frame (then it is left alone).
 */
export function listingText(message: { content?: unknown }): string | null {
  const content = message.content
  if (!Array.isArray(content) || content.length !== 1) return null
  const block = content[0] as { type?: unknown; text?: unknown }
  if (block?.type !== 'text' || typeof block.text !== 'string') return null
  const text = block.text.trimEnd()
  return text.startsWith(OPEN) && text.endsWith(CLOSE) && text.length > OPEN.length + CLOSE.length ? text.slice(OPEN.length, -CLOSE.length) : null
}

/** Models seen to receive the listings as `system` messages. Any other name stays on the engine's own path. */
export const takesPart = (model: string): boolean => /^claude-(opus|sonnet|haiku|fable|mythos)-([5-9]|[1-9]\d)(-|\[|$)/.test(model)

/** One conversation's position in the state machine above. */
export interface Thread {
  id: string
  key: string
  /** What the section carries; null in PLAIN. */
  shared: Partial<Record<Listing, string>> | null
  /**
   * Which round of announcements is open (I6), null between rounds. At `start`
   * the skill listing comes last. After a `compaction` the MCP one follows it:
   * that round teaches the book nothing, and the MCP listing goes out whole.
   */
  round: 'start' | 'compaction' | null
  /** The section went out, here or before a resume (I3). */
  isSent: boolean
  seen: Partial<Record<Listing, string>>
}

export type RowAnswer = { do: 'keep' } | { do: 'drop' } | { do: 'say'; text: string }
export interface RowStep {
  thread: Thread
  answer: RowAnswer
  /** Set on the last listing row of an announcement: what this setup announced, to learn. */
  learned: Partial<Record<Listing, string>> | null
}

const LABEL: Record<Listing, string> = { agent_listing_delta: 'agent types', mcp_instructions_delta: 'MCP server instructions', skill_listing: 'skills' }

/** The listing that closes a round. */
const LAST: Listing = 'skill_listing'

/** One main-conversation listing row. `text` is null when the row has a shape this module does not know. */
export function onRow(thread: Thread, name: Listing, text: string | null): RowStep {
  if (thread.round === null) return { thread, answer: { do: 'keep' }, learned: null }
  const seen = text === null ? thread.seen : { ...thread.seen, [name]: text }
  const same = text !== null && thread.isSent && thread.shared !== null && thread.shared[name] === text
  if (name !== LAST) return { thread: { ...thread, seen }, answer: { do: same ? 'drop' : 'keep' }, learned: null }
  const stale = thread.shared === null || !thread.isSent ? [] : LISTINGS.filter(n => n !== LAST && thread.shared![n] !== undefined && seen[n] === undefined)
  const closed: Thread = { ...thread, seen: {}, round: null }
  const learned = thread.round === 'start' ? seen : null
  if (stale.length === 0 || text === null) return { thread: closed, answer: { do: same ? 'drop' : 'keep' }, learned }
  const back = `The listing of ${stale.map(n => LABEL[n]).join(' and ')} under "Session listings" does not apply in this session.`
  return { thread: closed, answer: { do: 'say', text: same ? back : `${text ?? ''}\n\n${back}` }, learned }
}

/** One system prompt of the main conversation. `isLate`: hardly any hook time left, so the engine may not wait for the answer. */
export function onCompose(thread: Thread, isLate: boolean): Thread {
  if (thread.shared === null || thread.isSent) return thread
  return isLate ? { ...thread, shared: null } : { ...thread, isSent: true }
}

export const onCompaction = (thread: Thread): Thread => ({ ...thread, seen: {}, round: 'compaction' })
