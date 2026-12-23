// The listing-trim hooks: the engine side of ../src/listing-trim.ts, which holds the
// states, the invariants and every decision. Runs on every surface, `-p` too.
//
// Off switch: TOKEN_OPTIMIZER_LISTING_TRIM=0 (also false, off, no). Texts shortened before
// it was set still arrive whole on first use: the conversation says they will.
import type { EngineInterface, On } from 'claude-code'
import {
  SERVER_NOTE, TRIM_RECEIPT_DIR,
  emptyTrim, lentItems, onListing, onUse, readTrimReceipt, trimReceipt, wanted,
  type Item, type Trim, type TrimPolicy,
} from '../src/listing-trim.ts'
import { attempt, cleanId, trimHome } from './data.ts'
import { unlessTrial } from './host.ts'
import { isSent } from './sent-rows.ts'

type Home = { policy: TrimPolicy | null; dir: string; dirs: string[] }

let isRegistered = false
let home: Promise<Home> | null = null
let trim: Trim | null = null
let opening: { id: string; done: Promise<Trim> } | null = null
let writes: Promise<unknown> = Promise.resolve()
let bare: string | null = null // the session with neither a receipt nor an announcement here
let lending: Promise<Map<string, Item>> | null = null
const LENDERS = 20 // receipts asked, newest first

function homeOf($: EngineInterface): Promise<Home> {
  home ??= trimHome({
    now: () => $.clock.now(),
    envHome: () => $.env.get('HOME'),
    envUserProfile: () => $.env.get('USERPROFILE'),
    envConfigDir: () => $.env.get('CLAUDE_CONFIG_DIR'),
    list: path => $.fs.list(path),
    stat: path => $.fs.stat(path),
    read: async path => String(await $.fs.read(path)),
  }, unlessTrial($, $.env.get('TOKEN_OPTIMIZER_LISTING_TRIM')))
  return home
}

/** What the receipt of session `id` says, or a session that shortened nothing yet. */
async function reopen($: EngineInterface, id: string): Promise<Trim> {
  const { dirs } = await homeOf($)
  const found = await Promise.all(dirs.map(dir => attempt(async () => readTrimReceipt(String(await $.fs.read(`${dir}/${TRIM_RECEIPT_DIR}/${id}.json`)), id), null)))
  const own = found.find(x => x !== null)
  if (!own) bare = id
  return own ?? emptyTrim(id)
}

/** What the newest receipts of other sessions still hold: read once, and only for a session without its own. */
function lent($: EngineInterface): Promise<Map<string, Item>> {
  lending ??= homeOf($).then(async ({ dirs }) => {
    const lists = await Promise.all(dirs.map(dir => attempt(async () => (await $.fs.list(`${dir}/${TRIM_RECEIPT_DIR}`)).map(x => ({ ...x, dir })), [])))
    const newest = lists.flat().filter(x => x.kind === 'file' && x.name.endsWith('.json')).sort((a, b) => b.mtimeMs - a.mtimeMs).slice(0, LENDERS)
    return lentItems(await Promise.all(newest.map(x => attempt(async () => readTrimReceipt(String(await $.fs.read(`${x.dir}/${TRIM_RECEIPT_DIR}/${x.name}`)), x.name.slice(0, -5)), null))))
  })
  return lending
}

/** This session's state; one resumed in a new process is read back from its receipt. */
async function current($: EngineInterface): Promise<Trim | null> {
  const id = cleanId(await $.session.id())
  if (!id) return null
  if (trim?.session === id) return trim
  if (opening?.id !== id) opening = { id, done: reopen($, id) }
  const read = await opening.done
  if (trim?.session !== id) trim = read
  return trim
}

/** Writes what `trim` says at its turn; one write at a time, so the last one is the newest. */
function save($: EngineInterface, { policy, dir }: Home): Promise<void> {
  const turn = writes.then(async () => {
    if (trim?.items.size) await $.fs.write(`${dir}/${TRIM_RECEIPT_DIR}/${trim.session}.json`, trimReceipt(trim, policy?.id ?? '', await $.clock.now()))
  })
  writes = turn.catch(() => undefined)
  return turn
}

/** The whole texts this use calls for; from now on they count as given. */
async function owed($: EngineInterface, want: string[]): Promise<string[]> {
  if (!want.length || (await current($)) === null) return []
  const others = bare === trim!.session ? await lent($) : null
  const held = others ? { ...trim!, items: others } : trim!
  const step = onUse(held, want)
  if (step.trim === held) return []
  trim = others ? { ...step.trim, items: trim!.items } : step.trim
  if (step.texts.length && !others) void homeOf($).then(place => save($, place)).catch(() => undefined)
  return step.texts
}

/**
 * Called from session.start, not at load: a Claude Code without these events keeps the rest
 * of the module. Starts the reads a listing will need, so that one waits for its receipt alone.
 */
export function startListingTrim($: EngineInterface, on: On): void {
  void current($).catch(() => undefined)
  if (isRegistered) return
  isRegistered = true

  on('prompt.attachment', { type: 'mcp_instructions_delta' }, async ($, e, next) => {
    if (e.agentId !== undefined) return next(e)
    const text = await attempt(async () => {
      const place = await homeOf($)
      const known = await current($)
      // A row that went out before stays as it is; a fork's short one still has its text coming.
      const isOld = await isSent($)
      if (!isOld || !e.text.includes(SERVER_NOTE)) bare = null
      if (isOld) return e.text
      if (place.policy === null || known === null) return e.text
      const before = trim!
      const step = onListing(before, e.text, place.policy)
      if (step.text === e.text) return e.text
      trim = step.trim
      // Not sent short until the whole text is on disk: a resumed session must be able to give it back.
      await save($, place)
      return step.text
    }, e.text)
    return next({ ...e, text })
  })

  on('tool.call', { tool: ['ToolSearch', /^mcp__/] }, async ($, e, next) => {
    const answer = await next(e)
    if (e.agentId !== undefined || answer.deny !== undefined) return answer
    const texts = await attempt(() => owed($, wanted(e.tool, answer.result)), [])
    return texts.length ? { ...answer, context: [...(answer.context ?? []), texts.join('\n\n')] } : answer
  })
}
