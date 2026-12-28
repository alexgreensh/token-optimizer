// Which tools wait behind ToolSearch in this process. Pure: register.tsx hands in a port.
//
// Token Optimizer's own measurements write a policy file after sessions end: the tools this
// person carried in every prompt and hardly ever called. This file reads it once per process.
//
// States, per process (never left backwards, so one thread sees one answer and keeps its cache):
//   IDLE    nothing read yet
//   OFF     switched off, or no fresh, valid policy: no hook is registered, Claude Code is untouched
//   ARMED   a policy is frozen for the life of the process and the hooks are registered
//   MOVED   at least one tool was moved or one name list shortened; a receipt says exactly which
// Invariants:
//   - a tool is only ever moved behind ToolSearch, never removed, and never one in KEEP
//   - a tool is announced by name on the first request that no longer carries its schema
//   - grouping names per MCP server drops no name: the list still spells every one
//   - the receipt lists only tools Claude Code itself had in front (savings are counted from it)
//   - any failure to read, parse or write leaves Claude Code's own behaviour
import type { DataIo } from '../hooks/data.ts'

/** Tools that stay in front whatever a policy says: the daily ones, the loader, and two the host itself calls for. Same set as KEEP in _measure/tool_loading.py. */
export const KEEP: ReadonlySet<string> = new Set(['Bash', 'Read', 'Edit', 'Write', 'Skill', 'ToolSearch', 'ReadNotifications', 'StructuredOutput'])
export const POLICY_FILE = 'tool-loading.json'
export const RECEIPT_DIR = 'tool-loading-receipts'
/** Evidence older than this no longer speaks for the person: the policy lapses. */
export const POLICY_MAX_AGE_S = 45 * 86_400
export const MAX_TOOLS = 400

const TOOL_NAME = /^[A-Za-z][A-Za-z0-9_-]{0,199}$/

export type ToolPolicy = { id: string; tools: ReadonlySet<string>; group: boolean }

/** The policy in `raw`, or null for anything malformed, stale, from the future or with nothing to do. */
export function parsePolicy(raw: string, nowS: number): ToolPolicy | null {
  let data: unknown
  try {
    data = JSON.parse(raw)
  } catch {
    return null
  }
  if (typeof data !== 'object' || data === null) return null
  const { v, id, built_at: built, tools, group } = data as Record<string, unknown>
  if (v !== 1 || typeof id !== 'string' || !/^[0-9a-f]{12}$/.test(id) || !Array.isArray(tools) || tools.length > MAX_TOOLS) return null
  if (typeof built !== 'number' || !Number.isFinite(built) || nowS - built > POLICY_MAX_AGE_S || built - nowS > 86_400) return null
  if (!tools.every(name => typeof name === 'string' && TOOL_NAME.test(name))) return null
  const names = new Set((tools as string[]).filter(name => !KEEP.has(name)))
  return names.size || group === true ? { id, tools: names, group: group === true } : null
}

const ANNOUNCES = /deferred tools are now available via ToolSearch/

/**
 * The announcement with `names` added to its list. Claude Code builds the first list of a
 * process before it asks where each tool goes, so tools moved by this policy are missing from
 * it and named only one request later. Unknown wording comes back unchanged.
 */
export function announce(text: string, names: readonly string[]): string {
  const lines = text.split('\n')
  const head = lines.findIndex(line => ANNOUNCES.test(line))
  if (head < 0) return text
  let end = head + 1
  while (end < lines.length && lines[end] !== '' && !lines[end]!.startsWith('<')) end += 1
  const listed = new Set(lines.slice(head + 1, end).map(line => line.split(':', 1)[0]))
  const missing = [...new Set(names)].filter(name => !listed.has(name)).sort()
  return missing.length ? [...lines.slice(0, end), ...missing, ...lines.slice(end)].join('\n') : text
}

const MCP_NAME = /^(mcp__[A-Za-z0-9_-]+?__)([A-Za-z0-9_-]+)$/

/**
 * The announcement with each MCP server written once: `mcp__mail__read`, `mcp__mail__send`
 * become `mcp__mail__{read,send}` where the first one stood. Every full name is still there
 * to read back; a name listed with a hint, alone on its server, or outside the list stays as it is.
 */
export function groupNames(text: string): string {
  const lines = text.split('\n')
  const head = lines.findIndex(line => ANNOUNCES.test(line))
  if (head < 0) return text
  const servers = new Map<string, string[]>()
  const slots: (string | { server: string })[] = lines.slice(head + 1).map(line => {
    const [, server, tool] = MCP_NAME.exec(line) ?? []
    if (!server || !tool) return line
    servers.set(server, [...(servers.get(server) ?? []), tool])
    return { server }
  })
  const out = slots.flatMap(slot => {
    if (typeof slot === 'string') return [slot]
    const tools = servers.get(slot.server)
    servers.delete(slot.server)
    return !tools ? [] : [tools.length > 1 ? `${slot.server}{${tools.join(',')}}` : slot.server + tools[0]!]
  })
  return [...lines.slice(0, head + 1), ...out].join('\n')
}

/** The announcement this policy sends, given the names in the pool, and how much grouping took off it. */
export function listTools(text: string, pool: readonly string[], { tools, group }: ToolPolicy): { text: string; cut: number } {
  const full = announce(text, pool.filter(name => tools.has(name)))
  const sent = group ? groupNames(full) : full
  return { text: sent, cut: full.length - sent.length }
}

/** The newest of `file` across Token Optimizer's data folders, parsed, with the folder it sits in. */
export async function newestPolicy<P>(io: Pick<DataIo, 'now' | 'stat' | 'read'>, dirs: readonly string[], file: string, parse: (raw: string, nowS: number) => P | null): Promise<{ policy: P; dir: string } | null> {
  const [now, ...files] = await Promise.all([io.now(), ...dirs.map(async dir => {
    const path = `${dir}/${file}`
    const [stat, raw] = await Promise.all([io.stat(path).catch(() => null), io.read(path).catch(() => '')])
    return stat?.kind === 'file' ? { dir, mtimeMs: stat.mtimeMs, raw } : null
  })])
  const newest = files.filter(x => x !== null).sort((a, b) => b.mtimeMs - a.mtimeMs)[0]
  const policy = newest ? parse(newest.raw, now / 1000) : null
  return newest && policy ? { policy, dir: newest.dir } : null
}

export const readPolicy = (io: Pick<DataIo, 'now' | 'stat' | 'read'>, dirs: readonly string[]) => newestPolicy(io, dirs, POLICY_FILE, parsePolicy)

/** What the receipt says; the counting side trusts nothing else about what was moved or shortened. */
export function receipt(sessionId: string, policyId: string, moved: ReadonlyMap<string, number>, listCut: number, nowMs: number): string {
  const tools = [...moved].sort(([a], [b]) => (a < b ? -1 : 1)).map(([name, chars]) => ({ name, description_chars: chars }))
  return JSON.stringify({ v: 1, session: sessionId, policy: policyId, at: Math.floor(nowMs / 1000), tools, list_cut_chars: listCut })
}
