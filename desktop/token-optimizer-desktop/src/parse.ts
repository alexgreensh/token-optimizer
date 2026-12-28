// Token Optimizer's files and the engine's usage, read into the band's shapes.
// Pure and forgiving: a half-written or foreign file reads as nothing
// rather than throwing, so one bad read never blanks the band.
import type { ContextBasis, Limit, Quality, Savings, SavingsHeadline } from './contracts.ts'

/** How fresh `measure.py status-bar`'s savings are. */
export type SavingsState = 'fresh' | 'stale' | 'loading' | 'unavailable'

/** The last measured cache-write lifetime on the main thread. */
export type CacheLifetime = '1h' | '5m'

/** `measure.py status-bar --json`, reduced to what the band uses. Epochs in seconds. */
export type StatusBar = {
  savings: Savings | null
  /** The shared savings headline; null on installs that predate it. */
  savingsHeadline: SavingsHeadline | null
  savingsState: SavingsState
  savingsAgeSeconds: number | null
  savingsComputedAt: number | null
  savingsRefreshFailed: boolean
  /** One short reason when savings is null. */
  savingsReason: string | null
  lastRequestEpoch: number | null
  cacheLifetime: CacheLifetime | null
  cacheModel?: string
  keepwarmNote?: string
  /** The user's own compact window (settings, /autocompact, env) as Token Optimizer resolved it; null when there is none. */
  compactWindow: number | null
  /** Claude Code's own 400K window, when nothing is set and the status command is sure it applies. */
  tunedWindow: number | null
  checkpointEpoch: number | null
  /** The earlier session's checkpoint Token Optimizer flagged as resumable for this one. */
  earlierCheckpoint: EarlierCheckpoint
  /** Compactions counted in the transcript; the quality cache can lag one. */
  compactions: number | null
}

export type EarlierCheckpoint = { epoch: number; about: string | null } | null

/** `$.session.usage()`, reduced to fill and limits. */
export type UsageView = {
  contextPercent: number | null
  contextTokens: number | null
  contextWindow: number | null
  contextBasis: ContextBasis
  contextWindowReduced?: boolean
  /** The model's own window, kept when a smaller auto-compact ceiling replaced it. */
  contextModelWindow?: number | null
  fiveHour: Limit | null
  /** When the live session began (ms), from the engine itself. */
  startedAtMs?: number | null
  week: Limit | null
}

/** Where one Token Optimizer install keeps measure.py, and its fast launcher when it has one. */
export type TokenOptimizerRoot = {
  scriptsDir: string
  /** hooks/module_runner.py in a plugin install; null for the skill install. */
  runner: string | null
}

/** Days of savings bars. */
export const SAVINGS_DAYS = 30

/** Epochs this far past now are clock skew or milliseconds, not a real time. */
const FUTURE_SLACK_S = 300

/** The waste signals in a quality cache's breakdown, by the words the band shows. */
const DRAG_PHRASES: Readonly<Record<string, string>> = {
  bloated_results: 'bloated tool results',
  stale_reads: 'stale file reads',
  duplicates: 'repeated system reminders',
  reread_loops: 'files re-read in loops',
}

type Json = Record<string, unknown>

function toRecord(input: unknown): Json | null {
  let value = input

  if (typeof input === 'string') {
    try {
      value = JSON.parse(input)
    } catch {
      return null
    }
  }

  return value !== null && typeof value === 'object' && !Array.isArray(value) ? (value as Json) : null
}

function num(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null
}

function count(value: unknown): number | null {
  const n = num(value)

  return n === null ? null : Math.max(0, Math.floor(n))
}

function text(value: unknown): string | null {
  return typeof value === 'string' && value.trim() !== '' ? value.trim() : null
}

function epoch(value: unknown, nowEpoch: number): number | null {
  const n = num(value)

  return n !== null && n > 0 && n <= nowEpoch + FUTURE_SLACK_S ? n : null
}

/** Token Optimizer's `score_to_grade` bands, for a cache that left the grade out. */
function gradeFor(score: number): string {
  if (score >= 90) return 'S'
  if (score >= 80) return 'A'
  if (score >= 70) return 'B'
  if (score >= 55) return 'C'
  if (score >= 40) return 'D'

  return 'F'
}

/**
 * The signal pulling the score down. Newer caches carry `top_drag`, computed
 * upstream by weighted deficit across fill/waste — that is the true drag.
 * The waste-key scan stays as the fallback for caches written before
 * `top_drag` existed.
 */
function dragFrom(cache: Json): string | null {
  const upstream = text(toRecord(cache.top_drag)?.label)

  if (upstream) {
    return upstream
  }

  const signals = toRecord(cache.breakdown)

  if (!signals) {
    return null
  }

  let worst: { phrase: string; tokens: number } | null = null

  for (const [key, phrase] of Object.entries(DRAG_PHRASES)) {
    const tokens = num(toRecord(signals[key])?.estimated_waste_tokens) ?? 0

    if (tokens > 0 && (!worst || tokens > worst.tokens)) {
      worst = { phrase, tokens }
    }
  }

  return worst?.phrase ?? null
}

/**
 * A `quality-cache-<session>.json`, raw text or parsed. Resource health is the
 * score when present (it is what Token Optimizer headlines), else the legacy
 * score; null when neither is a number.
 */
export function parseQualityCache(json: unknown, nowEpoch: number): Quality | null {
  const cache = toRecord(json)

  if (!cache) {
    return null
  }

  const health = num(cache.resource_health)
  const score = health ?? num(cache.score)

  if (score === null) {
    return null
  }

  const grade = (health !== null ? text(cache.resource_health_grade) : null) ?? text(cache.grade) ?? gradeFor(score)

  return {
    score,
    grade,
    drag: dragFrom(cache),
    toolCalls: count(cache.tool_calls),
    compactions: count(cache.compactions) ?? 0,
    recoveryStatus: text(cache.recovery_status),
    checkpointEpoch: epoch(cache.last_checkpoint_epoch, nowEpoch),
    sessionStartEpoch: epoch(cache.session_start_ts, nowEpoch),
    fillPct: (() => {
      const f = num(cache.fill_pct)
      return f !== null && f >= 0 && f <= 100 ? f : null
    })(),
  }
}

function dailyTokens(daily: unknown): number[] {
  const days = Array.isArray(daily) ? daily.slice(-SAVINGS_DAYS) : []
  const tokens = days.map(entry => Math.max(0, num(toRecord(entry)?.tokens) ?? 0))

  return [...Array<number>(SAVINGS_DAYS - tokens.length).fill(0), ...tokens]
}

function parseSavings(value: unknown): Savings | null {
  const savings = toRecord(value)

  if (!savings) {
    return null
  }

  return {
    sessionTokens: count(savings.session_tokens),
    last30Tokens: count(savings.total_30d_tokens),
    daily: dailyTokens(savings.daily),
  }
}

const HEADLINE_KINDS = ['week', '30d', 'tokens'] as const

/**
 * `savings_headline` from `measure.py status-bar`: absent or malformed reads
 * as null (no pill), a `display` with neither text reads as no display. The
 * numbers are kept for completeness; the band shows only `display`.
 */
export function parseSavingsHeadline(value: unknown): SavingsHeadline | null {
  const headline = toRecord(value)

  if (!headline) {
    return null
  }

  const display = toRecord(headline.display)
  const short = display ? text(display.short) ?? '' : ''
  const long = display ? text(display.long) ?? '' : ''
  const kind = HEADLINE_KINDS.find(k => k === display?.kind) ?? null

  return {
    usd30d: num(headline.usd_30d),
    usdWeek: num(headline.usd_week),
    tokens30d: count(headline.tokens_30d),
    display: display && (short !== '' || long !== '') ? { kind, short, long, url: text(display.url) } : null,
  }
}

const STATES: readonly SavingsState[] = ['fresh', 'stale', 'loading', 'unavailable']

/** `measure.py status-bar --json` stdout, raw text or parsed; null when it is not a JSON object. */
export function parseStatusBar(json: unknown): StatusBar | null {
  const out = toRecord(json)

  if (!out) {
    return null
  }

  const state = STATES.find(s => s === out.savings_state) ?? 'unavailable'
  const lifetime = out.cache_lifetime === '1h' || out.cache_lifetime === '5m' ? out.cache_lifetime : null
  const lastRequest = num(out.last_request_epoch)
  const checkpoint = num(out.last_checkpoint_epoch)

  return {
    savings: parseSavings(out.savings),
    savingsHeadline: parseSavingsHeadline(toRecord(out.savings)?.savings_headline ?? out.savings_headline),
    savingsState: state,
    savingsAgeSeconds: num(out.savings_age_s),
    savingsComputedAt: num(toRecord(out.savings)?.computed_at),
    savingsRefreshFailed: out.savings_refresh_failed === true,
    savingsReason: text(out.savings_reason),
    lastRequestEpoch: lastRequest !== null && lastRequest > 0 ? lastRequest : null,
    cacheLifetime: lifetime,
    ...(text(out.cache_model) ? { cacheModel: text(out.cache_model)! } : {}),
    ...(text(toRecord(out.savings)?.keepwarm_note) ? { keepwarmNote: text(toRecord(out.savings)?.keepwarm_note)! } : {}),
    compactWindow: (() => {
      const n = num(toRecord(out.compactWindow)?.tokens)
      return n !== null && n > 0 ? Math.floor(n) : null
    })(),
    tunedWindow: resolvedWindow(num(toRecord(out.compactWindow)?.tuned)),
    checkpointEpoch: checkpoint !== null && checkpoint > 0 ? checkpoint : null,
    earlierCheckpoint: parseEarlier(out.earlier_checkpoint),
    compactions: (() => {
      const n = num(out.compactions)
      return n !== null && n >= 0 ? Math.floor(n) : null
    })(),
  }
}

function parseEarlier(value: unknown): EarlierCheckpoint {
  const rec = toRecord(value)
  const at = rec ? num(rec.epoch) : null
  return rec && at !== null && at > 0 ? { epoch: at, about: text(rec.about) } : null
}

function limit(limits: unknown, kind: string): Limit | null {
  if (!Array.isArray(limits)) {
    return null
  }

  const found = limits.map(toRecord).find(entry => entry?.kind === kind)
  const percentUsed = num(found?.percentUsed)

  return found && percentUsed !== null ? { percentUsed, resetsAt: text(found.resetsAt) } : null
}

const HOST_SCI = /^[+-]?(\d+(\.\d*)?|\.\d+)[eE][+-]?\d+$/
const HOST_GROUPED = /^[+-]?\d{1,3}([_,\u00A0\u202F ])\d{3}(?:\1\d{3})*$/

/** Claude Code's env integer parse (Dd/FOo): scientific notation and thousand separators, then a decimal prefix. */
function hostParseInt(raw: string): number {
  const text = raw.trim()
  if (text.length <= 32) {
    if (HOST_SCI.test(text)) {
      const n = Number(text)
      return Number.isInteger(n) ? n : Number.NaN
    }
    if (HOST_GROUPED.test(text)) return Number.parseInt(text.replace(/[_,\u00A0\u202F ]/g, ''), 10)
  }
  return Number.parseInt(text, 10)
}

/**
 * Match Claude Code's CLAUDE_CODE_AUTO_COMPACT_WINDOW handling: an invalid value (NaN or <= 0) is IGNORED
 * (null), a valid one is capped at 1M and floored at 100K. Shared vectors: tests/fixtures/compact_window_env_vectors.json.
 */
function compactWindow(value: unknown): number | null {
  if (typeof value !== 'string' || value.trim() === '') return null
  // "400k" and "1M" count since Claude Code 2.1.304; on an older one the status command's smaller reading wins.
  const suffixed = /^\+?(\d+(?:\.\d+)?)([km])$/i.exec(value.trim())
  const window = suffixed ? Math.floor(Number(suffixed[1]) * (suffixed[2]!.toLowerCase() === 'k' ? 1_000 : 1_000_000)) : hostParseInt(value)
  return Number.isNaN(window) || window <= 0 ? null : Math.max(100_000, Math.min(1_000_000, window))
}

/** Token Optimizer's own resolved window (settings or /autocompact): a number, within the same bounds. */
function resolvedWindow(value: number | null | undefined): number | null {
  return typeof value === 'number' && Number.isFinite(value) && value > 0 ? Math.max(100_000, Math.min(1_000_000, Math.floor(value))) : null
}

/** The smaller of the raw env override and the resolved window; null when neither applies. */
export function smallerCompactWindow(env: unknown, resolved?: number | null): number | null {
  const all = [compactWindow(env), resolvedWindow(resolved)].filter((n): n is number => n !== null)
  return all.length > 0 ? Math.min(...all) : null
}

const REPORTED_COMPACT_SOURCES = new Set(['env', 'settings', 'clientdata', 'experiment'])

/** Check that the optional summary describes the same measured request as the cheap sample. */
function measuredContext(usage: unknown) {
  const context = toRecord(toRecord(usage)?.context)
  const tokens = num(context?.tokens)
  const window = num(context?.window)
  return { context, tokens: tokens !== null && Number.isSafeInteger(tokens) && tokens >= 0 ? tokens : null,
    window: window !== null && Number.isSafeInteger(window) && window > 0 ? window : null }
}

export function contextMeasurementKey(usage: unknown): readonly [number, number] | null {
  const { tokens, window } = measuredContext(usage)
  return tokens !== null && window !== null ? [tokens, window] : null
}

/**
 * `$.session.usage()`'s `{ context, rateLimits }`; anything missing reads as null.
 * A smaller auto-compaction ceiling (the raw env value, or the window Token Optimizer resolved
 * from settings) changes both the window and its fill. A breakdown measured on the same request
 * can report the ceiling the client is actually applying. With none of those, Claude Code's own
 * window (`tuned`) counts, but never for a session already past it: that one does not compact there.
 */
export function parseUsage(usage: unknown, autoCompactWindow?: unknown, resolved?: number | null, tuned?: number | null, summary?: unknown): UsageView {
  const all = toRecord(usage)
  const { context, tokens, window } = measuredContext(usage)
  const sample = measuredContext(summary)
  const breakdown = tokens !== null && window !== null && sample.tokens === tokens && sample.window === window
    ? toRecord(sample.context?.breakdown) : null
  const off = breakdown?.isAutoCompactEnabled === false
  const reported = num(breakdown?.rawMaxTokens)
  const source = breakdown?.autocompactSource
  const live = !off && breakdown?.isAutoCompactEnabled === true && typeof source === 'string'
    && REPORTED_COMPACT_SOURCES.has(source) && window !== null && reported !== null
    && Number.isSafeInteger(reported) && reported > 0 && reported <= window && breakdown.maxTokens === reported ? reported : null
  const configured = smallerCompactWindow(autoCompactWindow, resolved)
  const tunedCeiling = tuned != null && tokens !== null && tokens <= tuned ? tuned : null
  const ceiling = off ? window : live ?? configured ?? tunedCeiling
  const reduced = window !== null && ceiling !== null && ceiling < window
  const effectiveWindow = reduced ? ceiling : window
  const percent = effectiveWindow !== null && tokens !== null ? (tokens / effectiveWindow) * 100
    : reduced ? null : num(context?.percent)
  const contextBasis: ContextBasis = tokens === null || effectiveWindow === null ? 'unknown'
    : off ? 'model-auto-off' : live !== null ? 'auto-reported' : reduced ? 'auto-configured' : 'model'

  return {
    contextPercent: percent,
    contextTokens: tokens,
    contextWindow: effectiveWindow,
    contextBasis,
    ...(reduced ? { contextWindowReduced: true, contextModelWindow: window } : {}),
    fiveHour: limit(all?.rateLimits, 'five_hour'),
    week: limit(all?.rateLimits, 'seven_day'),
    startedAtMs: (() => {
      const at = num(all?.startedAt)
      return at !== null && at > 0 ? at : null
    })(),
  }
}

function trimSlash(path: string): string {
  return path.replace(/[\\/]+$/, '')
}

/**
 * Where to look for measure.py, in order: every `token-optimizer@<market>`
 * install in `~/.claude/plugins/installed_plugins.json`, newest first, then
 * the skill install `~/.claude/skills/token-optimizer`. The caller keeps the
 * first whose measure.py exists.
 */
/** `claudeDir`: the Claude folder (CLAUDE_CONFIG_DIR, else ~/.claude). */
export function resolveTokenOptimizerRoot(installedPluginsJson: unknown, claudeDir: string): TokenOptimizerRoot[] {
  const plugins = toRecord(toRecord(installedPluginsJson)?.plugins)
  const installs: { path: string; updated: number }[] = []

  for (const [id, entries] of Object.entries(plugins ?? {})) {
    if (!id.startsWith('token-optimizer@') || !Array.isArray(entries)) {
      continue
    }

    for (const entry of entries) {
      const record = toRecord(entry)
      const path = text(record?.installPath)

      if (path) {
        const updated = Date.parse(text(record?.lastUpdated) ?? '')
        installs.push({ path: trimSlash(path), updated: Number.isNaN(updated) ? 0 : updated })
      }
    }
  }

  const roots: TokenOptimizerRoot[] = installs
    .sort((a, b) => b.updated - a.updated)
    .map(({ path }) => ({ scriptsDir: `${path}/skills/token-optimizer/scripts`, runner: `${path}/hooks/module_runner.py` }))

  if (claudeDir) {
    roots.push({ scriptsDir: `${trimSlash(claudeDir)}/skills/token-optimizer/scripts`, runner: null })
  }

  return roots.filter((root, i) => roots.findIndex(other => other.scriptsDir === root.scriptsDir) === i)
}
