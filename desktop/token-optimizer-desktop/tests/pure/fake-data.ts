// Shared fake engine port and fixtures for the pure data specs.
import type { DataIo } from '../../hooks/data.ts'

export const HOME = '/home/me'

export const NOW_MS = Date.parse('2026-10-03T10:00:00Z')
export const LEGACY_DIR = `${HOME}/.claude/token-optimizer`
export const DATA_DIR = `${HOME}/.claude/plugins/data/token-optimizer-alexgreensh-token-optimizer/token-optimizer`
export const TO_ROOT = `${HOME}/.claude/plugins/cache/alexgreensh-token-optimizer/token-optimizer/5.13.26`
export const SCRIPTS = `${TO_ROOT}/skills/token-optimizer/scripts`
export const RUNNER = `${TO_ROOT}/hooks/module_runner.py`

export const quality = (score: number, compactions: number) =>
  JSON.stringify({ resource_health: score, resource_health_grade: 'B', compactions, tool_calls: 12, last_checkpoint_epoch: NOW_MS / 1000 - 600 })

export const STATUS = JSON.stringify({
  schema: 1,
  savings: { unit: 'tokens', session_tokens: 41_000, total_30d_tokens: 2_400_000, daily: [{ date: '2026-10-03', tokens: 900, usd: 0.01 }] },
  savings_headline: {
    usd_30d: 12.3,
    usd_week: null,
    tokens_30d: 2_400_000,
    display: { kind: 'tokens', short: '2.4M tokens kept out', long: '2.4M tokens kept out of context', url: 'http://localhost:24842/token-optimizer#savings' },
  },
  savings_state: 'fresh',
  savings_reason: null,
  last_request_epoch: NOW_MS / 1000 - 30,
  cache_lifetime: '1h',
  last_checkpoint_epoch: NOW_MS / 1000 - 120,
})

export type World = {
  sessionId: string
  files: Record<string, [mtimeMs: number, contents: string]>
  dataDirs: string[]
  git: 'branch' | 'no-repo' | 'missing'
  status: 'ok' | 'timeout' | 'loading' | 'noisy' | 'removed'
  runs: { argv: string[]; timeoutMs: number }[]
}

export function world(patch: Partial<World> = {}): World {
  return { sessionId: 'sess-1', files: {}, dataDirs: [], git: 'branch', status: 'ok', runs: [], ...patch }
}

export function withTokenOptimizer(w: World): World {
  w.files[`${HOME}/.claude/plugins/installed_plugins.json`] = [
    1,
    JSON.stringify({ version: 2, plugins: { 'token-optimizer@alexgreensh-token-optimizer': [{ scope: 'user', installPath: TO_ROOT }] } }),
  ]
  w.files[`${SCRIPTS}/measure.py`] = [1, '#']
  w.files[RUNNER] = [1, '#']

  return w
}

export function fakeIo(w: World): DataIo {
  const missing = (path: string) => Promise.reject(new Error(`ENOENT: ${path}`))

  return {
    now: async () => NOW_MS,
    sessionId: async () => w.sessionId,
    cwd: async () => '/work/project',
    sessionModel: async () => 'claude-opus-5-6',
    envHome: async () => HOME,
    envUserProfile: async () => undefined,
    usage: async () => ({
      startedAt: 0,
      context: { window: 1_000_000, tokens: 620_000, percent: 62 },
      rateLimits: [
        { kind: 'five_hour', percentUsed: 80, resetsAt: '2026-10-03T12:00:00Z' },
        { kind: 'seven_day', percentUsed: 20 },
      ],
    }),
    list: async path => {
      if (path !== `${HOME}/.claude/plugins/data`) {
        return missing(path)
      }

      return w.dataDirs.map(name => ({ name }))
    },
    stat: async path => {
      const file = w.files[path]

      return file ? { kind: 'file', mtimeMs: file[0] } : missing(path)
    },
    read: async path => {
      const file = w.files[path]

      return file ? file[1] : missing(path)
    },
    run: async (argv, init) => {
      w.runs.push({ argv, timeoutMs: init.timeoutMs })

      if (argv[0] === 'git') {
        if (w.git === 'missing') {
          throw new Error('spawn git ENOENT')
        }

        return w.git === 'branch' ? { exitCode: 0, stdout: 'feat/band\n' } : { exitCode: 128, stdout: '' }
      }

      if (w.status === 'timeout') {
        throw new Error('process.run: timed out')
      }

      if (w.status === 'noisy') {
        // A stray line printed before the JSON (an interpreter warning, say).
        return { exitCode: 0, stdout: `warning: something chatty\n${STATUS}` }
      }

      if (w.status === 'loading') {
        return { exitCode: 0, stdout: JSON.stringify({ savings: null, savings_state: 'loading', savings_reason: 'computing savings' }) }
      }

      if (w.status === 'removed') {
        // The status command checked the files: retention removed this session's checkpoint.
        return { exitCode: 0, stdout: JSON.stringify({ ...JSON.parse(STATUS), last_checkpoint_epoch: null }) }
      }

      return { exitCode: 0, stdout: STATUS }
    },
  }
}

export const fixtureUsage = (tokens?: number) => ({ context: { tokens, window: 1_000_000, percent: tokens === undefined ? undefined : 32 } })
export const fixtureSummary = ({ tokens = 320_000, window = 400_000, source = 'experiment' } = {}) => ({ context: {
  ...fixtureUsage(tokens).context,
  breakdown: { rawMaxTokens: window, maxTokens: window, isAutoCompactEnabled: true, autocompactSource: source },
} })
