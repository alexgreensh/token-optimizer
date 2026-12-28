// Small calls on the host that more than one hooks file makes.
import type { EngineInterface } from 'claude-code'
import type { DataIo } from './data.ts'
import { runsTrial } from '../src/switches.ts'
import { usageSummarySampler } from './context.ts'

const CAS_TRIES = 3
/** One sampler per host: it holds the cooldown and the in-flight read. */
const sampleUsage = usageSummarySampler()
/** The store key for the usage limits last seen: they are the account's, so they outlive the session. */
export const LIMITS_KEY = 'rate-limits'

/** Applies `change` to the value stored at `key`, never losing another session's edit; the value it left, or null. */
export async function editStored<T>($: EngineInterface, key: string, shape: (raw: unknown) => T, change: (held: T) => T): Promise<T | null> {
  for (let i = 0; i < CAS_TRIES; i++) {
    const held = await $.store.get(key, { isVersioned: true })
    const value = shape(held.value)
    const next = change(value)
    if (next === value) return value
    if ((await $.store.set(key, next, { ifVersion: held.version })).isSet) return next
  }
  return null
}

/** True while a control-group experiment runs: this mod then changes nothing by itself, in either group. */
export async function isTrial($: EngineInterface): Promise<boolean> {
  try {
    return runsTrial(...await Promise.all([$.env.get('TOKEN_OPTIMIZER_HOLDOUT'), $.env.get('TOKEN_OPTIMIZER_HOLDOUT_JOB')]))
  } catch {
    return false
  }
}

/** What a feature's own switch says, or off while an experiment runs. */
export async function unlessTrial($: EngineInterface, setting: Promise<string | undefined>): Promise<string | undefined> {
  const [value, trial] = await Promise.all([setting, isTrial($)])
  return trial ? '0' : value
}

export function toast($: EngineInterface, text: string): void {
  try {
    $.ui.toast(text)
  } catch {
    // A toast that cannot show is not worth failing a press over.
  }
}

/** The gatherer's port over `$` (data.ts never sees `$`). */
export function dataIo($: EngineInterface): DataIo {
  return {
    now: () => $.clock.now(),
    sessionId: () => $.session.id(),
    cwd: () => $.session.cwd(),
    envHome: () => $.env.get('HOME'),
    envUserProfile: () => $.env.get('USERPROFILE'),
    envConfigDir: () => $.env.get('CLAUDE_CONFIG_DIR'),
    envAutoCompactWindow: () => $.env.get('CLAUDE_CODE_AUTO_COMPACT_WINDOW'),
    usage: () => $.session.usage(), sessionModel: () => $.session.model(),
    usageSummary: (now, identity) => sampleUsage(now, identity, () => $.session.usage({ breakdown: 'summary' }), (ms, expire) => $.clock.after(ms, expire)),
    savedLimits: () => $.store.get(LIMITS_KEY),
    saveLimits: limits => $.store.set(LIMITS_KEY, limits),
    list: path => $.fs.list(path),
    stat: path => $.fs.stat(path),
    read: async path => {
      const text = await $.fs.read(path)
      return typeof text === 'string' ? text : ''
    },
    run: (argv, init) => $.process.run(argv, init),
    pluginRoot: () => $.plugin.root,
    log: async text => {
      await $.ui.log(text, { to: 'debug' })
    },
  }
}
