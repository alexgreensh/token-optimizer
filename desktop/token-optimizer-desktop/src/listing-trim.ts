// Shorter MCP instructions for servers this person hardly uses. Pure.
//
// Claude Code announces every MCP server's instructions once, and they ride along in each
// request after that. Token Optimizer's own measurements (_measure/listing_trim.py) name the
// servers this person was offered and hardly ever used. For those, the announcement keeps the
// opening sentence, and the whole text arrives with the first of its tools that is loaded.
// Agent types are left alone: what can be cut there is what says when to use them (METHODOLOGY.md).
//
// States, per server, per session:
//   WHOLE    announced in full: no policy names it, it is short, or its text is not understood
//   HELD     announced short; the whole text is in the receipt file and arrives on first use
//   GIVEN    the whole text was handed over, or it was used while whole
// WHOLE -> HELD   when it is announced and the policy names it
// HELD  -> GIVEN  on the first load or call, once
// GIVEN stays GIVEN: announced again after a compaction, it comes whole
// Invariants:
//   - nothing is shortened before the receipt holding its whole text is written
//   - a server's text ends where the next server Token Optimizer knows begins; any other heading
//     after it means the end is unknown, and it stays whole
//   - every line not named by the policy goes through untouched
//   - only the main conversation is touched: a subagent's listing is its own
//   - any failure leaves Claude Code's own text
// A session with neither a receipt nor an announcement of its own may be a fork: its history says
// the text will come, under an id no receipt knows. It takes the text from the newest receipts
// that still hold it. At worst that repeats a guide once; it never writes a receipt, so earns nothing.

export const TRIM_POLICY_FILE = 'listing-trim.json'
export const TRIM_RECEIPT_DIR = 'listing-trim-receipts'
/** Evidence older than this no longer speaks for the person: the policy lapses. */
export const TRIM_MAX_AGE_S = 45 * 86_400
export const MAX_NAMES = 400
/** Under this many characters a cut is not worth a changed text. */
export const MIN_CUT = 120
export const SERVER_SENTENCE = 160
export const SERVER_NOTE = '(Shortened. The full instructions arrive with the first tool of this server you load or call.)'

export type TrimPolicy = { id: string; servers: ReadonlySet<string>; known: ReadonlySet<string> }
/** One shortened text. `full` is dropped once it was handed over. */
export type Item = { key: string; name: string; chars: number; short: string; full?: string }
/** What one session knows. `given` holds the key of every server used or handed over. */
export type Trim = { session: string; items: ReadonlyMap<string, Item>; given: ReadonlySet<string> }

export const emptyTrim = (session: string): Trim => ({ session, items: new Map(), given: new Set() })

/** A server's name as it stands in its tools' names: `mcp__<key>__tool`. */
export const serverKey = (name: string): string => name.replace(/[^A-Za-z0-9_-]/g, '_')

/** The policy in `raw`, or null for anything malformed, stale, from the future or with nothing to do. */
export function parseTrimPolicy(raw: string, nowS: number): TrimPolicy | null {
  let data: unknown
  try {
    data = JSON.parse(raw)
  } catch {
    return null
  }
  if (typeof data !== 'object' || data === null) return null
  const { v, id, built_at: built, servers, known } = data as Record<string, unknown>
  if (v !== 1 || typeof id !== 'string' || !/^[0-9a-f]{12}$/.test(id)) return null
  if (typeof built !== 'number' || !Number.isFinite(built) || nowS - built > TRIM_MAX_AGE_S || built - nowS > 86_400) return null
  const names = [servers, known].map(list =>
    Array.isArray(list) && list.length <= MAX_NAMES && list.every(x => typeof x === 'string' && x !== '' && x.length <= 200) ? new Set(list as string[]) : null)
  const [s, k] = names
  return s?.size && k ? { id, servers: s, known: k } : null
}

/** The first sentence of the first line, at most `limit` characters. */
export function firstSentence(text: string, limit: number): string {
  const line = text.split('\n', 1)[0]!
  const stop = line.indexOf('. ')
  const head = stop < 0 ? line : line.slice(0, stop + 1)
  return head.length <= limit ? head : `${head.slice(0, limit - 1).replace(/[\uD800-\uDBFF]$/, '')}…`
}

function shortenServers(text: string, policy: TrimPolicy, given: ReadonlySet<string>): { text: string; items: Item[] } {
  if (!text.includes('# MCP Server Instructions') || text.includes('servers have disconnected')) return { text, items: [] }
  const lines = text.split('\n')
  const heads = lines.flatMap((line, i) => (line.startsWith('## ') ? [i] : []))
  const items: Item[] = []
  const out = lines.slice(0, heads[0] ?? lines.length)
  heads.forEach((at, n) => {
    const end = heads[n + 1] ?? lines.length
    const part = lines.slice(at, end)
    const name = lines[at]!.slice(3)
    const key = serverKey(name)
    const isEndKnown = end === lines.length || policy.known.has(serverKey(lines[end]!.slice(3)))
    if (!policy.servers.has(key) || given.has(key) || !isEndKnown) return void out.push(...part)
    const whole = part.join('\n')
    const full = whole.trimEnd()
    const short = `${lines[at]!}\n${firstSentence(full.slice(lines[at]!.length).trimStart(), SERVER_SENTENCE)} ${SERVER_NOTE}`
    if (full.length - short.length < MIN_CUT) return void out.push(...part)
    items.push({ key, name, chars: full.length, short, full })
    out.push(...(short + whole.slice(full.length)).split('\n'))
  })
  return { text: out.join('\n'), items }
}

/** The announcement as it should be sent, and the session as it stands after it. */
export function onListing(trim: Trim, text: string, policy: TrimPolicy): { trim: Trim; text: string } {
  const cut = shortenServers(text, policy, trim.given)
  if (!cut.items.length) return { trim, text }
  const items = new Map(trim.items)
  for (const item of cut.items) items.set(item.key, item)
  return { trim: { ...trim, items }, text: cut.text }
}

/** The tools a call shows are wanted: those a search found, or the one called. */
export function wanted(tool: string, result: unknown): string[] {
  if (tool !== 'ToolSearch') return [tool]
  const found = (result as { matches?: unknown } | undefined)?.matches
  return Array.isArray(found) ? found.filter((x): x is string => typeof x === 'string') : []
}

/** The whole texts this call calls for, each once, and the session after it. */
export function onUse(trim: Trim, tools: readonly string[]): { trim: Trim; texts: string[] } {
  const now = new Set<string>()
  for (const tool of tools) {
    const [, key] = /^mcp__(.+?)__./.exec(tool) ?? []
    if (key) now.add(key)
  }
  // A server's key may itself hold a double underscore: ask the held ones by prefix.
  for (const [id, item] of trim.items) {
    if (tools.some(tool => tool.startsWith(`mcp__${item.key}__`))) now.add(id)
  }
  const fresh = [...now].filter(id => !trim.given.has(id))
  if (!fresh.length) return { trim, texts: [] }
  const items = new Map(trim.items)
  const texts = fresh.flatMap(id => {
    const item = items.get(id)
    if (item?.full === undefined) return []
    const { full, ...rest } = item
    items.set(id, rest)
    // The announcement had its angle brackets escaped by Claude Code, and this text is escaped again.
    return [`Shortened earlier, now in full: the ${item.name} MCP server's full instructions.\n\n${full.replace(/&lt;/g, '<')}`]
  })
  return { trim: { ...trim, items, given: new Set([...trim.given, ...fresh]) }, texts }
}

/** The receipt: what was shortened, from what to what, and the whole texts still owed. */
export function trimReceipt(trim: Trim, policyId: string, nowMs: number): string {
  return JSON.stringify({ v: 1, session: trim.session, policy: policyId, at: Math.floor(nowMs / 1000), items: [...trim.items.values()], given: [...trim.given].sort() })
}

/** A session's receipt read back, for one resumed in a new process; null when it is not this session's. */
export function readTrimReceipt(raw: string, session: string): Trim | null {
  try {
    const data = JSON.parse(raw) as { v: unknown; session: unknown; items: Item[]; given: string[] }
    if (data.v !== 1 || data.session !== session || !Array.isArray(data.items) || !Array.isArray(data.given)) return null
    const sound = data.items.every(x => [x.key, x.name, x.short].every(s => typeof s === 'string') && (x.full === undefined || typeof x.full === 'string'))
    return sound ? { session, items: new Map(data.items.map(x => [x.key, x])), given: new Set(data.given.map(String)) } : null
  } catch {
    return null
  }
}

/** The whole texts still held in `receipts` (newest first), for a session without its own. */
export function lentItems(receipts: readonly (Trim | null)[]): Map<string, Item> {
  const lent = new Map<string, Item>()
  for (const receipt of receipts) {
    for (const item of receipt?.items.values() ?? []) if (item.full !== undefined && !lent.has(item.key)) lent.set(item.key, item)
  }
  return lent
}
