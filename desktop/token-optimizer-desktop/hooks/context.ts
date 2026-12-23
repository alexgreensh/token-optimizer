// Optional host context measurements, independent of the fast plain usage read.
const DEADLINE_MS = 750
const MIN_INTERVAL_MS = 2_000

type Schedule = (ms: number, callback: () => void) => { cancel: () => void }

export type SummarySample = { kind: 'measured'; value: unknown } | { kind: 'unavailable' | 'skipped' }

/** One actual RPC at a time. Only identical, still-current requests share the bounded read. */
export function usageSummarySampler() {
  let pending = false
  let latest: { now: number; identity: string | null; result: Promise<SummarySample> } | null = null
  return (now: number, identity: string | null, read: () => Promise<unknown>, after: Schedule): Promise<SummarySample> => {
    const cooling = latest !== null && now >= latest.now && now - latest.now < MIN_INTERVAL_MS
    if (identity !== null && latest?.identity === identity && (pending || cooling)) return latest.result
    if (pending || cooling) return Promise.resolve({ kind: 'skipped' })
    let expire!: () => void
    const deadline = new Promise<SummarySample>(resolve => { expire = () => resolve({ kind: 'unavailable' }) })
    let timer: ReturnType<Schedule>
    try { timer = after(DEADLINE_MS, expire) } catch { return Promise.resolve({ kind: 'unavailable' }) }
    pending = true
    const actual = Promise.resolve().then(read).then<SummarySample, SummarySample>(
      value => value == null ? { kind: 'unavailable' } : { kind: 'measured', value }, () => ({ kind: 'unavailable' }),
    ).finally(() => { pending = false })
    const result = Promise.race([deadline, actual]).finally(() => { try { timer.cancel() } catch { /* Keep the measurement. */ } })
    latest = { now, identity, result }
    return result
  }
}

/** A monotonic order by refresh start, independent of the wall clock and savings reads. */
export function contextReadOrder() {
  let started = 0
  let published = 0
  return {
    begin: () => ++started,
    older: (order: number) => order < published,
    publish: (order: number) => { published = Math.max(order, published) },
  }
}

export const controlsScope = (generation: number, revision: number, sid: string): string => `${generation}:${revision}:${sid}`

/** Confirmation is in-memory only: a saved atom cannot prove which settings the host uses now. */
export function contextControls() {
  let confirmed: { scope: string; order: number; window: number | null } | null = null
  let shown = ''
  return {
    revision: 0,
    changing: 0,
    cached: (scope: string) => confirmed?.scope === scope ? confirmed.window : null,
    canConfirm: (scope: string, order: number) => confirmed?.scope !== scope || confirmed.order <= order,
    confirm: (scope: string, order: number, window: number | null) => { confirmed = { scope, order, window } },
    visible: (scope: string) => shown === scope,
    show: (scope: string) => { shown = scope },
  }
}

/** Only settings that could change the interpretation of the active context. */
export function contextSettingsKey(settings: Readonly<Record<string, unknown>>): string {
  const record = (v: unknown): Record<string, unknown> => v && typeof v === 'object' ? v as Record<string, unknown> : {}
  const small = (v: unknown) => typeof v === 'string' || typeof v === 'boolean' || typeof v === 'number' ? v : null
  const overrides = Object.entries(record(settings.modelSettings)).flatMap(([model, entry]) => {
    const window = small(record(entry).autoCompactWindow)
    return window === null ? [] : [[model, window]]
  }).sort(([a], [b]) => String(a).localeCompare(String(b)))
  const env = record(settings.env)
  return JSON.stringify([small(settings.model), small(settings.autoCompact), small(settings.autoCompactEnabled), small(settings.autoCompactWindow), overrides,
    ...['CLAUDE_CODE_AUTO_COMPACT_WINDOW', 'CLAUDE_AUTOCOMPACT_PCT_OVERRIDE', 'DISABLE_AUTO_COMPACT', 'DISABLE_COMPACT'].map(key => small(env[key]))])
}
