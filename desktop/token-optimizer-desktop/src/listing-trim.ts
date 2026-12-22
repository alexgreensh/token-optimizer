// Shorter MCP instructions and agent descriptions for what this person hardly uses. Pure.
//
// Claude Code announces every MCP server's instructions and every agent type's description
// once, and they ride along in each request after that. Token Optimizer's own measurements
// (_measure/listing_trim.py) name the servers and agent types this person was offered and
// hardly ever used. For those, the announcement keeps the opening sentence, and the whole
// text arrives with the first tool of that server, or the first run of that agent type.
//
// States, per server or agent type, per session:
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
//   - names, tool lists and every line not named by the policy go through untouched
//   - only the main conversation is touched: a subagent's listing is its own
//   - any failure leaves Claude Code's own text

export const TRIM_POLICY_FILE = 'listing-trim.json'
export const TRIM_RECEIPT_DIR = 'listing-trim-receipts'
/** Evidence older than this no longer speaks for the person: the policy lapses. */
export const TRIM_MAX_AGE_S = 45 * 86_400
export const MAX_NAMES = 400
/** Under this many characters a cut is not worth a changed text. */
export const MIN_CUT = 120
export const SERVER_SENTENCE = 160
export const AGENT_SENTENCE = 200
export const SERVER_NOTE = '(Shortened. The full instructions arrive with the first tool of this server you load or call.)'

export type Kind = 'server' | 'agent'
export type TrimPolicy = { id: string; servers: ReadonlySet<string>; known: ReadonlySet<string>; agents: ReadonlySet<string> }
/** One shortened text. `full` is dropped once it was handed over. */
export type Item = { kind: Kind; key: string; name: string; chars: number; short: string; full?: string }
/** What one session knows. `given` holds `kind:key` of everything used or handed over. */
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
  const { v, id, built_at: built, servers, known, agents } = data as Record<string, unknown>
  if (v !== 1 || typeof id !== 'string' || !/^[0-9a-f]{12}$/.test(id)) return null
  if (typeof built !== 'number' || !Number.isFinite(built) || nowS - built > TRIM_MAX_AGE_S || built - nowS > 86_400) return null
  const names = [servers, known, agents].map(list =>
    Array.isArray(list) && list.length <= MAX_NAMES && list.every(x => typeof x === 'string' && x !== '' && x.length <= 200) ? new Set(list as string[]) : null)
  const [s, k, a] = names
  return s && k && a && (s.size || a.size) ? { id, servers: s, known: k, agents: a } : null
}

/** The first sentence of the first line, at most `limit` characters. */
export function firstSentence(text: string, limit: number): string {
  const line = text.split('\n', 1)[0]!
  const stop = line.indexOf('. ')
  const head = stop < 0 ? line : line.slice(0, stop + 1)
  return head.length <= limit ? head : `${head.slice(0, limit - 1).replace(/[\uD800-\uDBFF]$/, '')}…`
}

type Cut = { text: string; items: Item[] }

function shortenServers(text: string, policy: TrimPolicy, given: ReadonlySet<string>): Cut {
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
    if (!policy.servers.has(key) || given.has(`server:${key}`) || !isEndKnown) return void out.push(...part)
    const whole = part.join('\n')
    const full = whole.trimEnd()
    const short = `${lines[at]!}\n${firstSentence(full.slice(lines[at]!.length).trimStart(), SERVER_SENTENCE)} ${SERVER_NOTE}`
    if (full.length - short.length < MIN_CUT) return void out.push(...part)
    items.push({ kind: 'server', key, name, chars: full.length, short, full })
    out.push(...(short + whole.slice(full.length)).split('\n'))
  })
  return { text: out.join('\n'), items }
}

function shortenAgents(text: string, policy: TrimPolicy, given: ReadonlySet<string>): Cut {
  const items: Item[] = []
  const out = text.split('\n').map(line => {
    const [, name, body] = /^- (\S+): (.*)$/.exec(line) ?? []
    if (!name || !body || !policy.agents.has(name) || given.has(`agent:${name}`)) return line
    const tools = body.lastIndexOf(' (Tools: ')
    if (tools < 0) return line
    const short = `- ${name}: ${firstSentence(body.slice(0, tools), AGENT_SENTENCE)}${body.slice(tools)}`
    if (line.length - short.length < MIN_CUT) return line
    items.push({ kind: 'agent', key: name, name, chars: line.length, short, full: line })
    return short
  })
  return items.length ? { text: out.join('\n'), items } : { text, items }
}

/** The announcement as it should be sent, and the session as it stands after it. */
export function onListing(trim: Trim, kind: Kind, text: string, policy: TrimPolicy): { trim: Trim; text: string } {
  const cut = (kind === 'server' ? shortenServers : shortenAgents)(text, policy, trim.given)
  if (!cut.items.length) return { trim, text }
  const items = new Map(trim.items)
  for (const item of cut.items) items.set(`${item.kind}:${item.key}`, item)
  return { trim: { ...trim, items }, text: cut.text }
}

/** The names a call shows are wanted: the tools a search found, the tool called, the agent type run. */
export function wanted(tool: string, input: unknown, result: unknown): { tools: string[]; agent?: string } {
  if (tool === 'Agent') {
    const type = (input as { subagent_type?: unknown } | undefined)?.subagent_type
    return { tools: [], agent: typeof type === 'string' && type ? type : 'general-purpose' }
  }
  if (tool !== 'ToolSearch') return { tools: [tool] }
  const found = (result as { matches?: unknown } | undefined)?.matches
  return { tools: Array.isArray(found) ? found.filter((x): x is string => typeof x === 'string') : [] }
}

/** The whole texts this call calls for, each once, and the session after it. */
export function onUse(trim: Trim, want: { tools: string[]; agent?: string }): { trim: Trim; texts: string[] } {
  const now = new Set<string>()
  for (const tool of want.tools) {
    const [, key] = /^mcp__(.+?)__./.exec(tool) ?? []
    if (key) now.add(`server:${key}`)
  }
  // A server's key may itself hold a double underscore: ask the held ones by prefix.
  for (const [id, item] of trim.items) {
    if (item.kind === 'server' && want.tools.some(tool => tool.startsWith(`mcp__${item.key}__`))) now.add(id)
  }
  if (want.agent) now.add(`agent:${want.agent}`)
  const fresh = [...now].filter(id => !trim.given.has(id))
  if (!fresh.length) return { trim, texts: [] }
  const items = new Map(trim.items)
  const texts = fresh.flatMap(id => {
    const item = items.get(id)
    if (item?.full === undefined) return []
    const { full, ...rest } = item
    items.set(id, rest)
    const whose = item.kind === 'server' ? `the ${item.name} MCP server's full instructions` : `the full description of the ${item.name} agent type`
    // The announcement had its angle brackets escaped by Claude Code, and this text is escaped again.
    return [`Shortened earlier, now in full: ${whose}.\n\n${full.replace(/&lt;/g, '<')}`]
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
    const sound = data.items.every(x => (x.kind === 'server' || x.kind === 'agent') && [x.key, x.name, x.short].every(s => typeof s === 'string') && (x.full === undefined || typeof x.full === 'string'))
    return sound ? { session, items: new Map(data.items.map(x => [`${x.kind}:${x.key}`, x])), given: new Set(data.given.map(String)) } : null
  } catch {
    return null
  }
}
