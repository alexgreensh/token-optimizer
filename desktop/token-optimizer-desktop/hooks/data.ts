// Data gathering and re-keying for the band.
//
// The engine refuses `$` passed across an import ("$ is followed only into a
// function declared in this same file"), and a plugin has exactly one hooks
// module. So this file never sees `$`: it works over `DataIo`, a port that
// register.tsx builds from `$` in one top-level function (`dataIo($)`), each
// member spelled `$.noun.method(...)` there. That keeps every noun call where
// the engine's scan looks for it, and lets this logic run under plain Node.
//
// Every lookup is best effort: a figure that cannot be read is left null and
// the rest still fill. Nothing here registers a hook; register.tsx wires the
// events and the cadence below.
import type { TokenOptimizerDesktopSession } from '../types/index.d.ts'
import type { Limit, Quality } from '../src/contracts.ts'
import type { SummarySample, contextControls, contextReadOrder } from './context.ts'
import {
  contextMeasurementKey,
  parseQualityCache,
  parseStatusBar,
  parseUsage,
  resolveTokenOptimizerRoot,
  smallerCompactWindow,
  type StatusBar,
  type TokenOptimizerRoot,
} from '../src/parse.ts'
import { switchedOff } from '../src/switches.ts'
import { TRIM_POLICY_FILE, parseTrimPolicy, type TrimPolicy } from '../src/listing-trim.ts'
import { newestPolicy, readPolicy, type ToolPolicy } from '../src/tool-loading.ts'

/** Redraw once a second, but only inside the cache warning window. */
export const TICK_WARNING_MS = 1_000
/** Redraw otherwise, beside the event-driven redraws. */
export const TICK_IDLE_MS = 60_000
/** Re-read the quality cache this often, and after each turn. */
export const QUALITY_REFRESH_MS = 60_000
/** Run the status command this long after a turn ends. */
export const STATUS_AFTER_TURN_MS = 5_000
/** The status command answers from its cache in well under a second warm. */
export const STATUS_TIMEOUT_MS = 4_000
/** `git branch --show-current` is local and instant; anything slower is skipped. */
export const GIT_TIMEOUT_MS = 1_000

/** Shown as the savings reason when no Token Optimizer install is found. */
export const NOT_FOUND = 'Token Optimizer not found'
/** No Python 3 launcher starts: Token Optimizer's scripts cannot run. */
export const NO_PYTHON = 'Token Optimizer needs Python 3 to measure savings.'
/** The installed Token Optimizer predates the status command this band reads. */
export const OUTDATED = 'Update Token Optimizer to see savings.'

/**
 * Python launchers in the order tried on macOS and Linux. A launcher that
 * cannot start (or Windows' Store stub, exit 9009) moves on to the next. The
 * first that starts is remembered for the module's life.
 */
export const PYTHON_LAUNCHERS: readonly (readonly string[])[] = [['python3'], ['python'], ['py', '-3']]

/**
 * The order on a Windows install (#261). `py -3` is the python.org launcher in
 * C:\\Windows and is never a Store alias, so it goes first; `python` and
 * `python3` are often the WindowsApps "app execution alias" stubs, which are
 * not an interpreter at all.
 */
export const WINDOWS_PYTHON_LAUNCHERS: readonly (readonly string[])[] = [['py', '-3'], ['python'], ['python3']]

/**
 * What a live Python 3 prints for the proof-of-life probe. The probe holds no
 * spaces or double quotes, so it reaches Python intact through any Windows
 * command-line quoting (and through `py`, which re-quotes for the child).
 */
export const PYTHON_PROOF = 'token-optimizer-python-ok'
export const PYTHON_PROBE = `print(('','${PYTHON_PROOF}')[__import__('sys').version_info[0]>=3])`
/** A cold interpreter start on Windows (Defender scanning it) can take seconds. */
export const PYTHON_PROBE_TIMEOUT_MS = 8_000

/** Windows' "app execution alias" stub for a missing python exits with this. */
const WINDOWS_NOT_FOUND = 9009
// Some Bun Windows runtimes expose only the low byte of the process exit code.
const WINDOWS_NOT_FOUND_LOW_BYTE = WINDOWS_NOT_FOUND & 0xff

/**
 * The names Windows' App Installer claims as Store aliases (python.exe and
 * python3.exe under WindowsApps). `py` is the real launcher in C:\\Windows
 * and is never an alias, so its exit 49 is a real answer.
 */
function isStoreAliasName(launcher: readonly string[] | undefined): boolean {
  return launcher?.[0] === 'python3' || launcher?.[0] === 'python'
}

/** A drive-letter or UNC scripts folder: the install is on Windows. */
function isWindowsRoot(scriptsDir: string): boolean {
  return /^[A-Za-z]:[\\/]/.test(scriptsDir) || scriptsDir.startsWith('\\\\')
}

let launcherIndex = 0
let windowsLauncherIndex = 0
/** The Windows launcher index whose proof-of-life probe passed, or -1. */
let windowsProven = -1

/** Forgets which launcher worked (tests, and nothing else). */
export function resetLauncher(): void {
  launcherIndex = 0
  windowsLauncherIndex = 0
  windowsProven = -1
}

/** No Python 3 interpreter could be found: every launcher was tried. */
export class PythonNotFoundError extends Error {
  constructor() {
    super('python launcher not found')
    this.name = 'PythonNotFoundError'
  }
}

/**
 * What the gatherer needs from the engine. register.tsx answers each member
 * with the `$` call named beside it; any member may reject.
 */
export type DataIo = {
  /** `$.clock.now()` (ms) */
  now: () => Promise<number>
  /** `$.session.id()` */
  sessionId: () => Promise<string>
  /** `$.session.cwd()` */
  cwd: () => Promise<string>
  /** `$.env.get('HOME')` (the validator wants a literal variable name) */
  envHome: () => Promise<string | undefined>
  /** `$.env.get('CLAUDE_CONFIG_DIR')`: a relocated Claude folder, as Token Optimizer honours it */
  envConfigDir?: () => Promise<string | undefined>
  /** `$.env.get('CLAUDE_CODE_AUTO_COMPACT_WINDOW')`: the raw auto-compaction window override */
  envAutoCompactWindow?: () => Promise<string | undefined>
  /** `$.env.get('USERPROFILE')`, the Windows home */
  envUserProfile: () => Promise<string | undefined>
  /** Cheap `$.session.usage()`; kept on the startup and clear paths. */
  usage: () => Promise<unknown>
  /** The model identity is separate from its window; only deferred sampling needs it. */
  sessionModel?: () => Promise<string>
  /** Optional local summary for deferred gathers only. */
  usageSummary?: (now: number, identity: string | null) => Promise<SummarySample>
  /** The limits an earlier run of the app last saw, and where new ones are kept. */
  savedLimits?: () => Promise<unknown>
  saveLimits?: (limits: { fiveHour: Limit | null; week: Limit | null }) => Promise<unknown>
  /** `$.fs.list(path)` */
  list: (path: string) => Promise<readonly { name: string }[]>
  /** `$.fs.stat(path)` */
  stat: (path: string) => Promise<{ kind: string; mtimeMs: number }>
  /** `$.fs.read(path)` */
  read: (path: string) => Promise<string>
  /** `$.plugin.root`: this plugin's own folder */
  pluginRoot?: () => string
  /** `$.process.run(argv, init)` */
  run: (argv: string[], init: { cwd?: string; timeoutMs: number; stdin?: string }) => Promise<{ exitCode: number; stdout: string; stderr?: string }>
  /** `$.ui.log(text, { to: 'debug' })`: a line in Claude Code's debug log */
  log?: (text: string) => Promise<void>
}

/** Recover the latest request and a cache-write TTL when the status command is unavailable. */
export function transcriptClock(raw: string): { lastRequestEpoch: number | null; cacheLifetime: '1h' | '5m' | null } {
  let lastRequestEpoch: number | null = null
  let cacheLifetime: '1h' | '5m' | null = null
  for (const line of raw.split('\n').reverse()) {
    try {
      const row = JSON.parse(line)
      if (row.type !== 'assistant' || row.isSidechain || row.agentId || row.message?.model === '<synthetic>' || !row.message?.usage) continue
      const usage = row.message.usage
      const timestamp = Date.parse(row.timestamp) / 1000
      if (lastRequestEpoch === null && Number.isFinite(timestamp) && timestamp > 0) lastRequestEpoch = timestamp
      const creation = usage.cache_creation
      const hour = Number(creation?.ephemeral_1h_input_tokens || usage.ephemeral_1h_input_tokens || 0)
      const five = Number(creation?.ephemeral_5m_input_tokens || usage.ephemeral_5m_input_tokens || 0)
      if (cacheLifetime === null && hour > five) cacheLifetime = '1h'
      else if (cacheLifetime === null && five > hour) cacheLifetime = '5m'
      if (lastRequestEpoch !== null && cacheLifetime !== null) break
    } catch { /* Ignore incomplete transcript lines. */ }
  }
  return { lastRequestEpoch, cacheLifetime }
}

export async function attempt<T>(work: () => Promise<T>, fallback: T): Promise<T> {
  try {
    return await work()
  } catch {
    return fallback
  }
}

/** Session ids become file names; keep only what Token Optimizer's own sanitizer keeps. */
export function cleanId(id: string): string {
  const clean = id.replace(/[^a-zA-Z0-9_-]/g, '')
  // Token Optimizer files an id shorter than 6 under "unknown": read nothing for it either.
  return clean.length >= 6 ? clean : ''
}

/** True when the stored atom belongs to another session (or to none) and must be reset. */
export function shouldReset(stored: TokenOptimizerDesktopSession | null, liveSessionId: string): boolean {
  return stored === null || stored.sessionId !== liveSessionId
}

/** The user's home, as the engine's process sees it. */
export async function readHome(io: Pick<DataIo, 'envHome' | 'envUserProfile'>): Promise<string> {
  return (await attempt(() => io.envHome(), undefined)) || (await attempt(() => io.envUserProfile(), undefined)) || ''
}

/** The Claude folder: CLAUDE_CONFIG_DIR when set (as Token Optimizer's claude_home()), else ~/.claude. */
export async function claudeDir(io: Pick<DataIo, 'envConfigDir'>, home: string): Promise<string> {
  const set = io.envConfigDir ? await attempt(() => io.envConfigDir!(), undefined) : undefined
  const dir = set ? set.trim().replace(/[\\/]+$/, '') : ''
  // Absolute only, as Token Optimizer requires: a relative one would point the band elsewhere.
  const absolute = dir.startsWith('/') || /^[A-Za-z]:[\\/]/.test(dir)
  return absolute ? dir : home ? `${home}/.claude` : ''
}

/** Token Optimizer's data folders: each plugin install's, then the legacy `~/.claude/token-optimizer`. */
export async function dataDirs(io: Pick<DataIo, 'list'>, claude: string): Promise<string[]> {
  const dataRoot = `${claude}/plugins/data`
  const entries = await attempt(() => io.list(dataRoot), [])
  const dirs = entries
    .filter(entry => entry.name.includes('token-optimizer'))
    .map(entry => `${dataRoot}/${entry.name}/token-optimizer`)
  dirs.push(`${claude}/token-optimizer`)
  return dirs
}

/**
 * The freshest `quality-cache-<sid>.json` across Token Optimizer's storage
 * directories: each plugin install's data dir, then the legacy
 * `~/.claude/token-optimizer`. Newest modification time wins.
 */
export async function readQuality(io: DataIo, home: string, sid: string): Promise<Quality | null> {
  if (!home || !sid) {
    return null
  }

  const dirs = await dataDirs(io, await claudeDir(io, home))

  let freshest: { path: string; mtimeMs: number } | null = null

  for (const dir of dirs) {
    const path = `${dir}/quality-cache-${sid}.json`
    const stat = await attempt(() => io.stat(path), null)

    if (stat && stat.kind === 'file' && (!freshest || stat.mtimeMs > freshest.mtimeMs)) {
      freshest = { path, mtimeMs: stat.mtimeMs }
    }
  }

  if (!freshest) {
    return null
  }

  const { path } = freshest
  const raw = await attempt(() => io.read(path), null)
  const nowMs = await attempt(() => io.now(), Date.now())

  return raw === null ? null : parseQualityCache(raw, nowMs / 1000)
}

/**
 * Token Optimizer's scripts: the installed-plugins registry first, then
 * the skill install; the first whose measure.py exists. null when neither does.
 */
export async function findTokenOptimizerRoot(io: DataIo, home: string): Promise<TokenOptimizerRoot | null> {
  const claude = await claudeDir(io, home)
  const registry = claude ? await attempt(() => io.read(`${claude}/plugins/installed_plugins.json`), null) : null
  // Shipped inside Token Optimizer, the plugin root is Token Optimizer itself; loaded on its
  // own from a checkout (desktop/<this plugin>), the scripts two folders up are the matching version.
  const root = io.pluginRoot ? await attempt(async () => io.pluginRoot!(), '') : ''
  const sibling = [root.replace(/[\\/]+$/, ''), trimTwo(root)]
    .filter(dir => dir !== '')
    .map(dir => ({ scriptsDir: `${dir}/skills/token-optimizer/scripts`, runner: `${dir}/hooks/module_runner.py` }))

  // Only scripts inside the Claude folder run (or beside this plugin in a checkout): a
  // tampered or stale registry entry pointing elsewhere is skipped, never executed.
  // Compared with one separator and one case of drive letter, so a Windows home
  // (C:\\Users\\me) and a registry path (C:\\Users\\me\\.claude\\...) agree.
  const norm = (p: string) => p.replace(/\\/g, '/').replace(/^([a-zA-Z]):/, (_m: string, d: string) => `${d.toLowerCase()}:`)
  // Windows paths compare without case, as the filesystem does.
  const fold = (p: string) => (/^[a-z]:\//.test(norm(claude)) ? norm(p).toLowerCase() : norm(p))
  const base = fold(claude)
  const inside = (p: string) => base !== '' && (fold(p) === base || fold(p).startsWith(`${base}/`))
  const listed = resolveTokenOptimizerRoot(registry, claude).filter(r => inside(r.scriptsDir))
  for (const root of [...sibling, ...listed]) {
    if (!(await attempt(() => io.stat(`${root.scriptsDir}/measure.py`), null))) {
      continue
    }

    const { runner } = root
    const hasRunner = runner !== null && (await attempt(() => io.stat(runner), null)) !== null

    return { scriptsDir: root.scriptsDir, runner: hasRunner ? runner : null }
  }

  return null
}

function newer(a: number | null, b: number | null): number | null {
  return a === null ? b : b === null ? a : Math.max(a, b)
}

/** A path two folders up, or '' when it has fewer. */
function trimTwo(path: string): string {
  const parts = path.replace(/[\\/]+$/, '').split(/[\\/]/)
  return parts.length > 2 ? parts.slice(0, -2).join('/') : ''
}

/** The argv for `measure.py <args>`, through module_runner when the install has it (bytecode reuse). */
export function measureArgv(root: TokenOptimizerRoot, args: readonly string[], python: readonly string[] = PYTHON_LAUNCHERS[0] ?? ['python3']): string[] {
  const launch = root.runner ? [...python, root.runner, root.scriptsDir, 'measure'] : [...python, `${root.scriptsDir}/measure.py`]

  return [...launch, ...args]
}

/** The arguments of `measure.py status-bar` for one session. */
function statusBarArgs(sid: string, transcript?: string): string[] {
  return ['status-bar', '--session', sid, '--json', ...(transcript ? ['--transcript', transcript] : [])]
}

function isTimeout(error: unknown): boolean {
  const name = error instanceof Error ? error.name : ''
  return name === 'TimeoutError' || /timed? ?out|deadline/i.test(error instanceof Error ? error.message : String(error))
}

/** No Python launcher could start at all (every one was tried). */
function noLauncher(error: unknown): boolean {
  return /no python launcher|python launcher not found|ENOENT|not found/i.test(error instanceof Error ? error.message : String(error))
}

/**
 * Windows only: does this launcher start a real Python 3? The answer is the
 * probe's printed proof, never an exit code or a message, so a Store alias
 * stub fails it in any language and however its exit code arrives, while a
 * real Store-installed Python (also under WindowsApps) passes. Rejects on a
 * spawn failure or a timeout, like any run.
 */
async function provesPython(io: DataIo, launcher: readonly string[]): Promise<boolean> {
  const probe = await io.run([...launcher, '-I', '-c', PYTHON_PROBE], { timeoutMs: PYTHON_PROBE_TIMEOUT_MS })

  return probe.exitCode === 0 && probe.stdout.split(/\r?\n/).some(line => line.trim() === PYTHON_PROOF)
}

/**
 * Runs `measure.py <args>` with the first Python launcher that starts. On a
 * Windows install each launcher must first pass a proof-of-life probe (once,
 * then remembered), the same rule the hook launcher applies to WindowsApps
 * candidates. A timeout is the command's own answer and is never retried, so
 * a slow read costs one timeout, not three. Rejects as the last attempt did,
 * or with PythonNotFoundError when no launcher was a Python 3.
 */
export async function runMeasure(
  io: DataIo,
  root: TokenOptimizerRoot,
  args: readonly string[],
  init: { timeoutMs: number; stdin?: string },
): Promise<{ exitCode: number; stdout: string; stderr?: string }> {
  const windowsRoot = isWindowsRoot(root.scriptsDir)
  const launchers = windowsRoot ? WINDOWS_PYTHON_LAUNCHERS : PYTHON_LAUNCHERS
  let lastError: unknown = new PythonNotFoundError()

  for (let i = windowsRoot ? windowsLauncherIndex : launcherIndex; i < launchers.length; i++) {
    const launcher = launchers[i]
    try {
      if (windowsRoot && windowsProven !== i) {
        if (!(await provesPython(io, launcher ?? []))) {
          lastError = new PythonNotFoundError()
          continue
        }
        windowsProven = i
      }

      const result = await io.run(measureArgv(root, args, launcher), init)

      // The Store alias (AppInstallerPythonRedirector) exits 9009, seen as 49
      // where the runtime keeps the low byte, prints nothing to stdout, and
      // writes its notice in the user's language, or straight to the console
      // and so not to stderr at all. The text is therefore never consulted:
      // on a Windows install, exit 49 with an empty stdout from the python3 or
      // python name is the alias. measure.py never exits 49 of its own, so the
      // one thing this can mistake is a script failure that also printed
      // nothing, and that costs one more launcher attempt, not a wrong answer.
      // The probe above already keeps the alias out on Windows; this stays as
      // the second line of defence.
      const storeAliasMissing = result.exitCode === WINDOWS_NOT_FOUND_LOW_BYTE
        && windowsRoot
        && isStoreAliasName(launcher)
        && result.stdout.trim() === ''

      if ((result.exitCode === WINDOWS_NOT_FOUND || storeAliasMissing) && i < launchers.length - 1) {
        lastError = new PythonNotFoundError()
        continue
      }

      if (windowsRoot) windowsLauncherIndex = i
      else launcherIndex = i
      return result
    } catch (error) {
      if (isTimeout(error)) {
        throw error
      }

      lastError = error
    }
  }

  throw noLauncher(lastError) ? new PythonNotFoundError() : lastError
}

/**
 * `measure.py status-bar --json`; 'outdated' when the install has no
 * such command (it prints usage, not JSON), null when it fails, times out or
 * prints something else.
 */
export async function readStatusBar(
  io: DataIo,
  root: TokenOptimizerRoot,
  sid: string,
  transcript?: string,
  timeoutMs = STATUS_TIMEOUT_MS,
): Promise<StatusBar | 'outdated' | 'nopython' | null> {
  const args = statusBarArgs(sid, transcript)
  let result: { exitCode: number; stdout: string; stderr?: string } | 'nopython' | null = null
  try {
    result = await runMeasure(io, root, args, { timeoutMs })
  } catch (error) {
    result = noLauncher(error) ? 'nopython' : null
  }

  if (result === 'nopython') return 'nopython'
  if (!result) return null
  if (result.exitCode !== 0 && io.log) {
    // Why the status read failed, where `claude --debug` shows it.
    void attempt(() => io.log!(`token-optimizer status bar: status-bar exited ${result.exitCode}: ${(result.stderr ?? '').trim().slice(0, 300)}`), undefined)
  }
  // The JSON is the last line that is one (a stray line printed before it is not a reason to fail).
  const json = result.stdout.split(/\r?\n/).map(l => l.trim()).filter(l => l.startsWith('{')).pop()
  // An install without the command prints its usage instead of JSON (or exits 2).
  // Usage text instead of JSON is an older install; empty output is just a failed read.
  if (!json) return (result.exitCode === 0 || result.exitCode === 2) && result.stdout.trim() !== '' ? 'outdated' : null
  return result.exitCode === 0 ? parseStatusBar(json) : null
}

/** The current git branch; null outside a repository, on a detached HEAD, or without git. */
export async function readBranch(io: DataIo, cwd: string): Promise<string | null> {
  const init = cwd ? { cwd, timeoutMs: GIT_TIMEOUT_MS } : { timeoutMs: GIT_TIMEOUT_MS }
  const result = await attempt(() => io.run(['git', 'branch', '--show-current'], init), null)
  const branch = result && result.exitCode === 0 ? result.stdout.trim() : ''

  return branch === '' ? null : branch
}

export type GatherOptions = {
  /** The live session id when the caller knows it better than `$.session.id()` (a classic SessionStart's `session_id`). */
  sessionId?: string
  /** Start over even when the id matches (a clear). */
  reset?: boolean
  /** Run the status command (start, 5 s after a turn, row opened). */
  savings?: boolean
  /** Also sample the effective context window; set only from deferred refreshes. */
  sampleContext?: boolean
  /** A live session/turn/config revision. It must still match when publishing context. */
  contextScope?: string
  /** The last explicitly configured window verified under the current controls; null means none verified. */
  configuredWindow?: number | null
  /** The session's transcript, so the status command need not look it up. */
  transcript?: string
}

/**
 * The per-session part of a Snapshot. Starts from `previous` only when it
 * belongs to this session, so nothing carries over a clear. Savings and
 * the clock facts come from the status command when asked for; when it is not
 * asked, fails or times out, the last known values stay.
 */
/** Only the context figures of a parsed usage, with the reduced flag always present so a stale one is cleared. */
function contextOf(u: Pick<TokenOptimizerDesktopSession, 'contextPercent' | 'contextTokens' | 'contextWindow' | 'contextBasis' | 'contextWindowReduced' | 'contextModelWindow'>) {
  return { contextPercent: u.contextPercent, contextTokens: u.contextTokens, contextWindow: u.contextWindow,
    contextBasis: u.contextBasis ?? 'unknown', contextWindowReduced: u.contextWindowReduced === true, contextModelWindow: u.contextModelWindow ?? null }
}

export async function gather(
  io: DataIo,
  previous: TokenOptimizerDesktopSession | null,
  options: GatherOptions = {},
): Promise<TokenOptimizerDesktopSession & { compactWindowRead: boolean }> {
  const now = await attempt(() => io.now(), Date.now())
  const sid = cleanId(options.sessionId ?? (await attempt(() => io.sessionId(), '')))
  const base = options.reset || shouldReset(previous, sid) ? null : previous
  const cwd = await attempt(() => io.cwd(), '')
  const home = await readHome(io)
  const autoCompactWindow = io.envAutoCompactWindow ? await attempt(() => io.envAutoCompactWindow!(), undefined) : undefined
  const rawUsage = await attempt(() => io.usage(), null)
  const measured = options.sampleContext ? contextMeasurementKey(rawUsage) : null
  const model = measured && sid && io.sessionModel ? await attempt(() => io.sessionModel!(), '') : ''
  const cachedWindow = options.configuredWindow === undefined ? base?.compactWindow ?? null : options.configuredWindow
  const configured = smallerCompactWindow(autoCompactWindow, cachedWindow)
  const identity = measured && model && options.contextScope ? JSON.stringify([sid, options.contextScope, model, ...measured, autoCompactWindow, configured]) : null
  const sample = measured && io.usageSummary && model ? await attempt(async () => io.usageSummary!(await io.now(), identity), null) : null
  const summary = sample?.kind === 'measured' && model === await attempt(() => io.sessionModel!(), '') ? sample.value : null
  const reported = parseUsage(rawUsage, autoCompactWindow, cachedWindow, base?.tunedWindow, summary)
  // A limit does not vanish mid-session: a refresh that comes back without one (right
  // after a compact, say) keeps the last known value; once that window has renewed, 0%.
  const keep = (fresh: Limit | null, last: Limit | null | undefined): Limit | null => {
    if (fresh) return fresh
    // Kept only until its own renewal: after that the old figure is wrong, and an unreadable
    // renewal time is no renewal time (either could otherwise stay on screen for good).
    if (!last || last.resetsAt === null) return null
    const renews = Date.parse(last.resetsAt)
    return Number.isFinite(renews) && renews > now ? last : null
  }
  // After a restart the engine reports no limit until the next reply: the last run's stands in until it renews.
  const missing = !(reported.fiveHour || base?.fiveHour) || !(reported.week || base?.week)
  const saved = missing && io.savedLimits ? savedLimitsShape(await attempt(() => io.savedLimits!(), null)) : null
  const usage = { ...reported, fiveHour: keep(reported.fiveHour, base?.fiveHour ?? saved?.fiveHour), week: keep(reported.week, base?.week ?? saved?.week) }
  // Written only when a figure moved, and not waited for: a slow store must not hold the band.
  const moved = (fresh: Limit | null, last: Limit | null | undefined) => fresh !== null && (fresh.percentUsed !== last?.percentUsed || fresh.resetsAt !== last?.resetsAt)
  if (io.saveLimits && (moved(reported.fiveHour, base?.fiveHour) || moved(reported.week, base?.week))) void attempt(() => io.saveLimits!({ fiveHour: usage.fiveHour, week: usage.week }), undefined)
  const sawLimits = Boolean(base?.sawLimits || usage.fiveHour || usage.week)
  const branch = await readBranch(io, cwd)
  const quality = await readQuality(io, home, sid)
  const transcriptState = options.transcript ? transcriptClock(await attempt(() => io.read(options.transcript!), '')) : null

  let status: StatusBar | 'outdated' | 'nopython' | null = null
  let notFound = false

  if (options.savings && sid) {
    const root = await findTokenOptimizerRoot(io, home)
    notFound = root === null
    status = root ? await readStatusBar(io, root, sid, options.transcript) : null
  }

  const kept = {
    savings: base?.savings ?? null,
    savingsHeadline: base?.savingsHeadline ?? null,
    savingsState: base?.savingsState ?? ('unavailable' as const),
    savingsAgeSeconds: base?.savingsAgeSeconds ?? null,
    savingsComputedAt: base?.savingsComputedAt ?? null,
    savingsRefreshFailed: base?.savingsRefreshFailed ?? false,
    savingsReason: base?.savingsReason ?? null,
    lastRequestEpoch: newer(base?.lastRequestEpoch ?? null, transcriptState?.lastRequestEpoch ?? null),
    cacheLifetime: transcriptState?.cacheLifetime ?? base?.cacheLifetime ?? null,
    ...(base?.cacheModel ? { cacheModel: base.cacheModel } : {}),
    ...(base?.keepwarmNote ? { keepwarmNote: base.keepwarmNote } : {}),
    compactWindow: cachedWindow,
    tunedWindow: base?.tunedWindow ?? null,
    checkpointEpoch: base?.checkpointEpoch ?? null,
    earlierCheckpoint: base?.earlierCheckpoint ?? null,
    compactions: base?.compactions ?? null,
  }
  const seen = { toolCallsSeen: base?.toolCallsSeen ?? 0, compactionsSeen: base?.compactionsSeen ?? 0 }

  const facts = notFound
    ? { ...kept, savings: null, savingsHeadline: null, savingsState: 'unavailable' as const, savingsReason: NOT_FOUND, checkpointEpoch: null }
    : status === 'outdated'
      ? { ...kept, savings: null, savingsHeadline: null, savingsState: 'unavailable' as const, savingsReason: OUTDATED }
    : status === 'nopython'
      ? { ...kept, savings: null, savingsHeadline: null, savingsState: 'unavailable' as const, savingsReason: NO_PYTHON }
    : status
      ? {
          // While savings load, the last known figures stay on show.
          savings: status.savings ?? kept.savings,
          // The pill's figure follows savings: last-known only while a refresh loads.
          savingsHeadline: status.savingsHeadline ?? (!status.savings ? kept.savingsHeadline : null),
          savingsState: !status.savings && kept.savings && status.savingsState === 'unavailable' ? 'stale' as const : status.savingsState,
          savingsAgeSeconds: status.savingsAgeSeconds ?? kept.savingsAgeSeconds,
          savingsComputedAt: status.savingsComputedAt ?? kept.savingsComputedAt,
          savingsRefreshFailed: status.savingsRefreshFailed,
          savingsReason: status.savings || kept.savings ? null : status.savingsReason,
          lastRequestEpoch: newer(status.lastRequestEpoch, kept.lastRequestEpoch),
          cacheLifetime: status.cacheLifetime ?? kept.cacheLifetime,
          cacheModel: status.cacheModel,
          keepwarmNote: status.keepwarmNote,
          // An answer with no window means the user has none now: a kept one must not linger.
          compactWindow: status.compactWindow,
          tunedWindow: status.tunedWindow,
          checkpointEpoch: status.checkpointEpoch,
          earlierCheckpoint: status.earlierCheckpoint,
          compactions: status.compactions ?? kept.compactions,
        }
      : kept

  // The higher count wins: the quality cache can lag a compaction that just landed.
  // Never lower than the band already knew this session (it may have seen the compaction itself).
  const known = Math.max(
    'compactions' in facts && facts.compactions != null ? facts.compactions : 0,
    base?.quality?.compactions ?? 0,
  )
  const counted = quality && known > quality.compactions ? { ...quality, compactions: known } : quality
  // A status answer has already checked the checkpoint file is still on disk, so it wins
  // over the quality cache, which keeps naming a save after retention removes it.
  const answered = status !== null && typeof status === 'object'
  const checkpointEpoch = notFound ? null : answered ? facts.checkpointEpoch : newer(quality?.checkpointEpoch ?? null, facts.checkpointEpoch)
  const merged = counted && answered ? { ...counted, checkpointEpoch } : counted

  // /autocompact and the autoCompactWindow setting reach the band through Token Optimizer's own
  // resolver (the status command); when its answer differs from what the first parse assumed, the
  // context figures are read again against it.
  const windowNow = smallerCompactWindow(autoCompactWindow, facts.compactWindow)
  const sameWindow = windowNow === configured && facts.tunedWindow === (base?.tunedWindow ?? null)
  const context = sameWindow ? usage : { ...usage, ...contextOf(parseUsage(rawUsage, autoCompactWindow, facts.compactWindow, facts.tunedWindow)) }

  return {
    sessionId: sid,
    compactWindowRead: answered,
    gatheredAt: now,
    quality: merged,
    ...usage,
    ...context,
    branch,
    ...facts,
    // Without a status answer, the newer of the two: the quality cache knows quality saves
    // the moment they land, the status command also knows stop and compaction saves.
    ...seen,
    sawLimits,
    checkpointEpoch,
    sheetOpen: base?.sheetOpen ?? false,
    openMark: base?.openMark ?? null,
  }
}

/**
 * What to store when `fresh` lands on top of `current` (read inside
 * `update`): keeps a row toggle made while gathering, never across sessions
 * or a forced reset.
 */
const noContext = { contextPercent: null, contextTokens: null, contextWindow: null, contextBasis: 'unknown' as const, contextWindowReduced: false, contextModelWindow: null }

export function clearContext(session: TokenOptimizerDesktopSession): TokenOptimizerDesktopSession {
  return { ...session, ...noContext, compactWindow: null }
}

export function mergeStored(
  current: TokenOptimizerDesktopSession | null,
  fresh: TokenOptimizerDesktopSession,
  reset = false,
  savingsRead = true,
  keepNewerContext = false,
  invalidatedContext = false,
): TokenOptimizerDesktopSession {
  const sameSession = !reset && current !== null && current.sessionId === fresh.sessionId

  // A refresh that began before a compaction landed must not write its count back down.
  const counted = sameSession ? Math.max(current.quality?.compactions ?? 0, fresh.quality?.compactions ?? 0) : null
  const quality = fresh.quality && counted !== null && counted > fresh.quality.compactions ? { ...fresh.quality, compactions: counted } : fresh.quality

  // The band's own counts only grow; a refresh that read them earlier cannot undo a later one.
  const seen = sameSession
    ? {
        toolCallsSeen: Math.max(current.toolCallsSeen ?? 0, fresh.toolCallsSeen ?? 0),
        compactionsSeen: Math.max(current.compactionsSeen ?? 0, fresh.compactionsSeen ?? 0),
      }
    : {}

  // A refresh that did not run the status command only carried its older copy of what that
  // command reports: a slower savings refresh that landed meanwhile keeps its figures.
  const statusFacts =
    sameSession && !savingsRead
      ? {
          savings: current.savings,
          savingsHeadline: current.savingsHeadline ?? null,
          savingsState: current.savingsState,
          savingsAgeSeconds: current.savingsAgeSeconds ?? null,
          savingsComputedAt: current.savingsComputedAt ?? null,
          savingsRefreshFailed: current.savingsRefreshFailed ?? false,
          savingsReason: current.savingsReason,
          earlierCheckpoint: current.earlierCheckpoint,
          cacheLifetime: current.cacheLifetime ?? fresh.cacheLifetime,
          ...(current.cacheModel ? { cacheModel: current.cacheModel } : {}),
          ...(current.keepwarmNote ? { keepwarmNote: current.keepwarmNote } : {}),
          lastRequestEpoch: newer(current.lastRequestEpoch, fresh.lastRequestEpoch),
          checkpointEpoch: newer(current.checkpointEpoch, fresh.checkpointEpoch),
          compactions:
            current.compactions == null ? fresh.compactions : fresh.compactions == null ? current.compactions : Math.max(current.compactions, fresh.compactions),
        }
      : {}

  const context = keepNewerContext && current?.sessionId === fresh.sessionId ? contextOf(current)
    : invalidatedContext ? noContext : {}
  // A late savings response, taken under superseded controls, cannot seed the next context read.
  const compactWindow = sameSession && (!savingsRead || invalidatedContext) ? current.compactWindow ?? null : invalidatedContext ? null : fresh.compactWindow
  return { ...fresh, ...statusFacts, ...seen, ...context, compactWindow, quality, sheetOpen: sameSession ? current.sheetOpen : fresh.sheetOpen, openMark: sameSession ? current.openMark : fresh.openMark }
}

/** Build a preview or commit from the same scope and order checks. Only a commit updates confirmation. */
export function mergeRefresh(state: {
  controls: ReturnType<typeof contextControls>; contextOrder: ReturnType<typeof contextReadOrder>
  scope: string; liveScope: string; currentControls: boolean; currentReply: boolean; liveSid: string
  order: number; configuredWindow: number | null; compactWindowRead: boolean; options: GatherOptions
  fresh: TokenOptimizerDesktopSession
}, cur: TokenOptimizerDesktopSession | null, commit: boolean): TokenOptimizerDesktopSession {
  const { controls, contextOrder, scope, liveScope, currentControls, currentReply, liveSid, order, configuredWindow, compactWindowRead, options, fresh } = state
  const confirm = currentControls && compactWindowRead && Boolean(liveSid) && controls.canConfirm(scope, order)
  const cached = controls.cached(liveScope)
  const changed = !confirm && configuredWindow !== cached
  const keep = controls.visible(liveScope) && (!currentControls || contextOrder.older(order) || changed)
  const merged = mergeStored(cur, fresh, options.reset, options.savings === true, keep, !currentControls || !currentReply || changed)
  const compactWindow = confirm ? fresh.compactWindow ?? null : cached
  if (commit) {
    if (confirm) controls.confirm(scope, order, compactWindow)
    if (currentControls) { controls.show(scope); contextOrder.publish(order) }
  }
  return { ...merged, compactWindow }
}

export function snapshotContext(s: TokenOptimizerDesktopSession | null) {
  return {
    contextPercent: s?.contextPercent ?? (s?.contextWindowReduced ? null : s?.quality?.fillPct ?? null),
    contextTokens: s?.contextTokens ?? null,
    contextWindow: s?.contextWindow ?? null, contextBasis: s?.contextPercent == null ? 'unknown' as const : s.contextBasis,
    contextModelWindow: s?.contextWindowReduced ? s.contextModelWindow ?? null : null,
  }
}

export function planDefault(s: TokenOptimizerDesktopSession | null): 3600 | 300 {
  // Rate limits mean a Claude plan: an hour of cache; the API keeps five minutes.
  // A limit seen once this session keeps it a plan, even if usage briefly stops reporting one.
  return s && (s.fiveHour || s.week || s.sawLimits) ? 3600 : 300
}

/** The refusal for a press while our compaction or clear still runs. */
export function stillRunning(kind: 'compact' | 'clear'): string {
  return kind === 'compact' ? 'Still finishing the last clean-up.' : 'Still clearing.'
}

/** Persist one mod action through the installed Token Optimizer CLI. */
export async function bookModAction(io: DataIo, event: Record<string, unknown>, timeoutMs = STATUS_TIMEOUT_MS): Promise<boolean> {
  let root: TokenOptimizerRoot | null = null
  try {
    root = await findTokenOptimizerRoot(io, await readHome(io))
    if (!root) return false
    const result = await runMeasure(io, root, ['mod-action'], { timeoutMs, stdin: JSON.stringify(event) })
    if (result.exitCode === 0 && JSON.parse(result.stdout).ok === true) return true
    await diagnostic(io, root, `booking ${String(event.action)} exited ${result.exitCode}`)
    return false
  } catch (error) {
    if (root) await diagnostic(io, root, `booking ${String(event.action)}: ${error instanceof Error ? error.name : 'Error'}`)
    return false
  }
}

async function diagnostic(io: DataIo, root: TokenOptimizerRoot, reason: string): Promise<void> {
  await attempt(() => runMeasure(io, root, ['mod-action'], { timeoutMs: STATUS_TIMEOUT_MS, stdin: JSON.stringify({ action: 'diagnostic', reason }) }), null)
}

export async function logForkFailure(io: DataIo, reason: string): Promise<void> {
  const root = await attempt(async () => findTokenOptimizerRoot(io, await readHome(io)), null)
  if (root) await diagnostic(io, root, reason)
}

/** The stored limits come back from disk: keep only figures shaped like a Limit, so a damaged entry draws nothing rather than "undefined%". */
export function savedLimitsShape(raw: unknown): { fiveHour: Limit | null; week: Limit | null } | null {
  if (!raw || typeof raw !== 'object') return null
  const limit = (v: unknown): Limit | null => {
    if (!v || typeof v !== 'object') return null
    const { percentUsed, resetsAt } = v as Record<string, unknown>
    if (typeof percentUsed !== 'number' || !Number.isFinite(percentUsed)) return null
    if (resetsAt !== null && typeof resetsAt !== 'string') return null
    return v as Limit
  }
  const r = raw as Record<string, unknown>
  return { fiveHour: limit(r.fiveHour), week: limit(r.week) }
}

/** Whether two readings draw the same band (gatheredAt always differs). */
export function sameShown(a: TokenOptimizerDesktopSession, b: TokenOptimizerDesktopSession): boolean {
  return JSON.stringify({ ...a, gatheredAt: 0 }) === JSON.stringify({ ...b, gatheredAt: 0 })
}

/** The transcript Claude Code named for one session: never handed to another session's read. */
export function transcripts(): { note: (sessionId: unknown, path: unknown) => void; of: (sid: string) => string | undefined } {
  let named: { sessionId: string; path: string } | null = null
  return {
    note: (sessionId, path) => {
      if (typeof path === 'string' && path && typeof sessionId === 'string' && sessionId) named = { sessionId: cleanId(sessionId), path }
    },
    of: sid => (named !== null && sid !== '' && named.sessionId === sid ? named.path : undefined),
  }
}

/** The frozen tool policy this process runs under, or null: switched off, or nothing fresh and valid to read. */
export function toolPolicy(io: DataIo, setting: Promise<string | undefined>): Promise<{ policy: ToolPolicy; dir: string } | null> {
  // Every session waits for this once, so nothing here waits for something it does not need.
  return attempt(async () => {
    const [value, home, set] = await Promise.all([setting, readHome(io), claudeDir(io, '')])
    return switchedOff(value) ? null : readPolicy(io, await dataDirs(io, set || `${home}/.claude`))
  }, null)
}

/** Where listing trims are kept, and the frozen policy, null when switched off or with nothing fresh and valid to read. */
export async function trimHome(io: Pick<DataIo, 'now' | 'envHome' | 'envUserProfile' | 'envConfigDir' | 'list' | 'stat' | 'read'>, setting: Promise<string | undefined>): Promise<{ policy: TrimPolicy | null; dir: string; dirs: string[] }> {
  const [value, home, set] = await Promise.all([setting, readHome(io), claudeDir(io, '')])
  const dirs = await dataDirs(io, set || `${home}/.claude`)
  const found = switchedOff(value) ? null : await newestPolicy(io, dirs, TRIM_POLICY_FILE, parseTrimPolicy)
  return { policy: found?.policy ?? null, dir: found?.dir ?? dirs[0]!, dirs }
}
