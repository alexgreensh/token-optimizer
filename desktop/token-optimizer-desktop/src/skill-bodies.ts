// After a compaction Claude Code sends the skills used so far once more, whole, and carries them
// from then on. A long one goes out shorter here: its opening, its headings and its rules stay,
// and Claude is told how to get the rest. Pure: ../hooks/skill-bodies.ts hands in the port.
//
// States of one skill in one process:
//   WHOLE     short, just used, on the keep list, or not the same as its file: sent as it came
//   SHORT     sent shortened, and the receipt says by how much
//   REOPENED  Claude opened the file or the skill again: WHOLE from then on (never back to SHORT)
// Invariants:
//   B1  every skill stays, under its full name, in the same place and order
//   B2  only text between "### Skill:" headings that name their own path is touched
//   B3  headings, rule lines and the arguments a skill was given are never dropped without the
//       note that says so; the note names the file that holds the whole text
//   B4  the same input gives the same output, so a repeat does not break the cache
//   B5  no fresh policy file, or any failure to read or parse, leaves the host's text alone

export const POLICY_FILE = 'skill-bodies.json'
export const RECEIPT_DIR = 'skill-bodies-receipts'
/** A skill shorter than this is not worth a second look. */
export const MIN_CHARS = 6000
/** Characters of the opening that stay, up to a whole line. */
export const OPENING = 1500
/** Room for rule lines after the opening, and for a single one. */
export const RULE_ROOM = 2500
export const LINE_ROOM = 300
/** Below this the note and a possible reload cost more than the cut saves. */
export const MIN_GAIN = 3000
export const MAX_KEPT = 500
/** A file older than this means nobody counts any more: nothing is shortened. */
export const POLICY_MAX_AGE_S = 45 * 86_400

const HOST = 'The following skills were invoked EARLIER in this session'
const SECTION = /^### Skill: ([^\n]{1,200})\nPath: ([^\n]{1,400})\n\n/gm
const SEPARATOR = '\n\n---\n\n'
const RULE = /\b(?:never|always|must|do not|don['’]t|required?|important|mandatory|forbidden|only (?:if|when|after)|ask (?:first|before)|stop)\b/i
const ON = new Set(['1', 'true', 'on', 'yes'])

export interface Section { name: string; from: number; to: number; body: string }
export interface Short { name: string; gone: number; left: number }
export interface Sent { text: string; short: Short[] }

/** Off unless the person switches it on: Claude opens a needed skill again, and for a typical session that costs what the cut saves. */
export const switchedOn = (value: string | undefined): boolean => ON.has((value ?? '').trim().toLowerCase())

// Characters as Python counts them, so that both sides agree on an emoji.
const size = (text: string): number => [...text].length

export interface BodyPolicy { whole: ReadonlySet<string> }
/** Python's file: which skills stay whole. Null (malformed, stale, from the future, or off as it lost money) shortens nothing. */
export function parsePolicy(raw: string, nowS: number): BodyPolicy | null {
  try {
    const { v, built_at: built, whole, off } = JSON.parse(raw) as { v?: unknown; built_at?: unknown; whole?: unknown; off?: unknown }
    if (v !== 1 || (off !== undefined && off !== false) || typeof built !== 'number' || !Number.isFinite(built) || nowS - built > POLICY_MAX_AGE_S || built - nowS > 86_400) return null
    if (!Array.isArray(whole) || whole.length > MAX_KEPT || !whole.every(name => typeof name === 'string')) return null
    return { whole: new Set(whole as string[]) }
  } catch {
    return null
  }
}

/** The skills in the host's text, newest first, or none when it does not read as we know it. */
export function parseBodies(text: string): Section[] {
  if (!text.trimStart().startsWith(HOST)) return []
  const starts = [...text.matchAll(SECTION)].filter(({ 1: name, 2: path, index }) =>
    (path === name || path!.endsWith(`:${name}`)) && text.slice(0, index).endsWith('\n\n'))
  const out = starts.map((found, i) => {
    const from = found.index + found[0].length
    const next = starts[i + 1]?.index ?? text.length
    const to = text.slice(from, next).endsWith(SEPARATOR) ? next - SEPARATOR.length : next
    return { name: found[1]!, from, to, body: text.slice(from, to) }
  })
  return new Set(out.map(section => section.name)).size === out.length ? out : []
}

const note = (path: string): string =>
  `[Shortened to save room. The opening, headings and rules of this skill are here. The steps, commands, tables and formats between them are left out, and they still apply. Before you do work that this skill covers, read ${path} once. Do not guess what is missing.]`

/** The file a skill's text says it came from, or null for a built-in or a command without one. */
export function sourceOf(body: string): string | null {
  const dir = /^Base directory for this skill: ([^\n]{1,1000})\n/.exec(body)?.[1]?.trim()
  return dir ? `${dir.replace(/[\\/]+$/, '')}/SKILL.md` : null
}

/** Whether the file still holds what Claude was given: all but a few lines, which arguments and paths change. */
export function sameText(body: string, file: string): boolean {
  const there = new Set(file.split('\n').map(line => line.trim()))
  const lines = body.split('\n').slice(1).map(line => line.trim()).filter(line => line !== '' && !line.startsWith('ARGUMENTS: '))
  return lines.length > 0 && lines.filter(line => there.has(line)).length >= 0.95 * lines.length
}

/** The shorter form of one skill's text, or null when it should go out whole. */
export function shorten(path: string, body: string): string | null {
  if (body.length < MIN_CHARS) return null
  const lines = body.split('\n')
  const kept: string[] = []
  let opening = 0
  let rules = 0
  let code = false
  let at = 0
  for (; at < lines.length && opening < OPENING; at += 1) {
    const line = lines[at]!
    if (/^\s*(?:```|~~~)/.test(line)) code = !code
    const room = OPENING - opening
    kept.push(line.length > room + LINE_ROOM ? `${line.slice(0, room)}…` : line)
    opening += line.length + 1
  }
  if (code) kept.push('```')
  let gap = false
  for (; at < lines.length; at += 1) {
    const line = lines[at]!
    if (/^\s*(?:```|~~~)/.test(line)) {
      code = !code
      gap = true
      continue
    }
    const heading = !code && /^#{1,6} /.test(line)
    const given = /^ARGUMENTS: /.test(line)
    const rule = !code && rules < RULE_ROOM && RULE.test(line)
    if (!heading && !given && !rule) {
      gap ||= line.trim() !== ''
      continue
    }
    if (gap) kept.push('[…]')
    gap = false
    const room = given ? 2 * LINE_ROOM : LINE_ROOM
    const text = line.length > room ? `${line.slice(0, room)}…` : line
    if (rule && !heading) rules += text.length + 1
    kept.push(text)
  }
  if (gap) kept.push('[…]')
  const short = `${note(path)}\n\n${kept.join('\n')}`
  return body.length - short.length >= MIN_GAIN ? short : null
}

export interface Memory {
  /** Skills that must go out whole, by bare name: reloaded in this session or lately in another. */
  whole: Set<string>
  /** Skills that came back after an earlier compaction of this process. */
  back: Set<string>
  /** Where the skills that went out short can be read, by bare name. */
  files: Map<string, string>
  /** The last text and what became of it. */
  last: { text: string; sent: Sent } | null
}
export const freshMemory = (whole: Iterable<string> = []): Memory => ({ whole: new Set([...whole].map(bare)), back: new Set(), files: new Map(), last: null })

/** A plugin's skill may be called with or without the plugin's name. */
export const bare = (name: string): string => name.replace(/^\//, '').split(':').pop()!.trim()

/** Skills long enough to shorten, with the file to compare each one with. */
export function candidates(text: string, memory: Memory): { name: string; path: string; body: string }[] {
  return parseBodies(text).flatMap(({ name, body }, i) => {
    // The skill used last stays whole the first time: its work may be half done.
    if (body.length < MIN_CHARS || memory.whole.has(bare(name)) || (i === 0 && !memory.back.has(name))) return []
    const path = sourceOf(body)
    return path === null ? [] : [{ name, path, body }]
  })
}

/** The text to send after a compaction. `paths` holds the candidates whose file is the same. */
export function shortenAll(text: string, memory: Memory, paths: ReadonlyMap<string, string>): Sent {
  const short: Short[] = []
  let out = ''
  let at = 0
  for (const { name, from, to, body } of parseBodies(text)) {
    const path = paths.get(name)
    const cut = path === undefined ? null : shorten(path, body)
    if (cut !== null) {
      out += text.slice(at, from) + cut
      at = to
      short.push({ name, gone: size(body) - size(cut), left: size(cut) })
      memory.files.set(bare(name), path!)
    }
    memory.back.add(name)
  }
  const sent = { text: short.length ? out + text.slice(at) : text, short }
  memory.last = { text, sent }
  return sent
}

/** Notes a tool call that opens a shortened skill again: from the next compaction on it stays whole. */
export function noteCall(memory: Memory, input: unknown): void {
  if (memory.files.size === 0 || typeof input !== 'object' || input === null) return
  const { skill, file_path: file, command } = input as Record<string, unknown>
  if (typeof skill === 'string') memory.whole.add(bare(skill))
  for (const [name, path] of memory.files) {
    if (file === path || (typeof command === 'string' && command.includes(`/${path.split('/').slice(-2).join('/')}`))) memory.whole.add(name)
  }
}

export interface Row { at: number; sent: number; skills: Short[] }
/** What the receipt says; the counting side trusts nothing else about what was left out. */
export function receipt(session: string, rows: readonly Row[]): string {
  return JSON.stringify({ v: 1, session, rows })
}
/** The rows of an earlier process of the same session. */
export function parseReceipt(raw: string, session: string): Row[] {
  try {
    const data = JSON.parse(raw) as { v?: unknown; session?: unknown; rows?: unknown }
    return data?.v === 1 && data.session === session && Array.isArray(data.rows) ? (data.rows as Row[]).slice(-200) : []
  } catch {
    return []
  }
}
export const row = (sent: Sent, nowMs: number): Row => ({ at: Math.floor(nowMs / 1000), sent: size(sent.text), skills: sent.short })
