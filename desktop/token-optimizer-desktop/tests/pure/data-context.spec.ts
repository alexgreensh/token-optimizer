// The context window the band reports: sampling, cooldowns and what wins when they disagree.
import { test } from 'node:test'
import assert from 'node:assert/strict'

import { gather, mergeStored } from '../../hooks/data.ts'
import { contextControls, contextReadOrder, contextSettingsKey, controlsScope, usageSummarySampler } from '../../hooks/context.ts'
import { fakeIo, world, fixtureUsage, fixtureSummary } from './fake-data.ts'

test('the optional summary runs only on deferred measured gathers; no summary delay at startup or before a reply', async () => {
  const io = fakeIo(world())
  let queries = 0
  io.usage = async () => fixtureUsage(320_000)
  io.usageSummary = async () => { queries++; return { kind: 'measured', value: fixtureSummary() } }
  assert.equal((await gather(io, null)).contextBasis, 'model')
  assert.equal((await gather(io, null, { reset: true })).contextBasis, 'model')
  assert.equal(queries, 0)
  const measured = await gather(io, null, { sampleContext: true })
  assert.equal(measured.contextBasis, 'auto-reported')
  assert.equal(measured.contextWindow, 400_000)
  assert.equal(measured.contextPercent, 80)
  assert.equal(queries, 1)
  io.usage = async () => fixtureUsage()
  const noReply = await gather(io, measured, { sampleContext: true })
  assert.equal(noReply.contextBasis, 'unknown')
  assert.equal(noReply.contextPercent, null)
  assert.equal(queries, 1)
})

test('older hosts and summary failures keep explicit settings and use model fill otherwise', async () => {
  const io = fakeIo(world())
  io.usage = async () => fixtureUsage(320_000)
  for (const summary of [async () => ({ kind: 'measured', value: fixtureUsage(320_000) } as const), async () => ({ kind: 'unavailable' } as const), async () => { throw new Error('unsupported') }]) {
    io.usageSummary = summary
    io.envAutoCompactWindow = undefined
    const model = await gather(io, null, { sampleContext: true })
    assert.equal(model.contextPercent, 32)
    assert.equal(model.contextBasis, 'model')
    io.envAutoCompactWindow = async () => '400000'
    const explicit = await gather(io, null, { sampleContext: true })
    assert.equal(explicit.contextPercent, 80)
    assert.equal(explicit.contextBasis, 'auto-configured')
  }
})

test('a timed-out summary cannot overwrite a newer same-session measurement or hold its savings update', async () => {
  const order = contextReadOrder(), sampler = usageSummarySampler()
  const io = fakeIo(world())
  io.usage = async () => fixtureUsage(320_000)
  let fire!: () => void
  let late!: (value: unknown) => void
  let cancelCount = 0
  let scheduled!: () => void
  const ready = new Promise<void>(resolve => { scheduled = resolve })
  const pending = new Promise(resolve => { late = resolve })
  io.usageSummary = async () => sampler(1_000, null, () => pending, (ms, expire) => {
    assert.equal(ms, 750)
    fire = expire
    scheduled()
    return { cancel: () => { cancelCount++ } }
  })
  const a = order.begin()
  const first = gather(io, null, { sampleContext: true })
  await ready
  const later = fakeIo(world())
  later.usage = async () => fixtureUsage(320_000)
  later.usageSummary = async () => ({ kind: 'measured', value: fixtureSummary() })
  const b = order.begin()
  const current = await gather(later, null, { sampleContext: true })
  order.publish(b)
  fire()
  const timedOut = await first
  assert.equal(timedOut.contextPercent, 32)
  assert.equal(timedOut.contextBasis, 'model')
  const independentlyUpdated = { ...timedOut, savingsReason: 'New savings result' }
  const stored = mergeStored(current, independentlyUpdated, false, true, order.older(a))
  assert.equal(stored.contextPercent, 80)
  assert.equal(stored.contextWindow, 400_000)
  assert.equal(stored.contextBasis, 'auto-reported')
  assert.equal(stored.savingsReason, 'New savings result')
  const changedSession = mergeStored(current, { ...independentlyUpdated, sessionId: 'other-session' }, false, true, order.older(a))
  assert.equal(changedSession.contextBasis, 'model')
  late(fixtureSummary())
  assert.equal(cancelCount, 1)
})

test('summary timeout does not release the busy slot and repeated reads are rate-limited', async () => {
  const sampler = usageSummarySampler()
  let finish!: (value: unknown) => void
  let fire!: () => void
  let calls = 0
  const pending = new Promise(resolve => { finish = resolve })
  const after = (_ms: number, callback: () => void) => { fire = callback; return { cancel() {} } }
  const work = () => { calls++; return pending }
  const first = sampler(1_000, 'first', work, after)
  assert.equal((await sampler(1_010, 'different', work, after)).kind, 'skipped')
  fire()
  assert.equal((await first).kind, 'unavailable')
  assert.equal((await sampler(15_000, 'different', work, after)).kind, 'skipped')
  assert.equal(calls, 1)
  finish('late')
  await new Promise(resolve => setImmediate(resolve))
  assert.equal((await sampler(1_999, 'different', work, after)).kind, 'skipped')
  assert.deepEqual(await sampler(3_000, 'different', work, after), { kind: 'measured', value: 'late' })
  assert.equal(calls, 2)
})

test('a repeat gather in the cooldown retains a verified same-sample window via the shared sampler', async () => {
  const sampler = usageSummarySampler(), order = contextReadOrder(), io = fakeIo(world())
  let now = 1_000, calls = 0, model = 'claude-opus-5-6'
  const deferred = { sampleContext: true, contextScope: 'session:turn:configuration' }
  io.now = async () => now
  io.usage = async () => fixtureUsage(320_000)
  io.sessionModel = async () => model
  io.usageSummary = (at, key) => sampler(at, key, async () => { calls++; return fixtureSummary() }, () => ({ cancel() {} }))
  const a = order.begin()
  const first = await gather(io, null, deferred)
  order.publish(a)
  assert.equal(first.contextPercent, 80)
  now += 10
  const b = order.begin()
  const redo = await gather(io, first, deferred)
  const recent = mergeStored(first, redo, false, false, order.older(b))
  assert.equal(recent.contextBasis, 'auto-reported')
  assert.equal(recent.contextPercent, 80)
  assert.equal(calls, 1)
  const newReply = await gather(io, recent, { ...deferred, contextScope: 'session:other-turn:configuration' })
  assert.equal(newReply.contextBasis, 'model')
  model = 'claude-sonnet-5-6'
  const newModel = await gather(io, recent, deferred)
  assert.equal(newModel.contextBasis, 'model')
  model = 'claude-opus-5-6'
  io.envAutoCompactWindow = async () => '640000'
  const configured = await gather(io, recent, deferred)
  assert.equal(configured.contextBasis, 'auto-configured')
  assert.equal(configured.contextPercent, 50)
  assert.equal(calls, 1)
})

test('overlapping same-sample gathers share one pending result, even when the newer context publishes first', async () => {
  const sampler = usageSummarySampler(), order = contextReadOrder(), io = fakeIo(world())
  const deferred = { sampleContext: true, contextScope: 'session:turn:configuration' }
  let now = 1_000, calls = 0
  let finish!: (usage: unknown) => void, secondEntered!: () => void
  const pending = new Promise(resolve => { finish = resolve })
  const ready = new Promise<void>(resolve => { secondEntered = resolve })
  let firstEntered!: () => void
  const begun = new Promise<void>(resolve => { firstEntered = resolve })
  io.now = async () => now
  io.usage = async () => fixtureUsage(320_000)
  let samplerClients = 0
  io.usageSummary = (at, key) => {
    if (++samplerClients === 2) secondEntered()
    return sampler(at, key, () => { calls++; firstEntered(); return pending }, () => ({ cancel() {} }))
  }
  const a = order.begin(), first = gather(io, null, deferred)
  await begun
  now += 10
  const b = order.begin(), second = gather(io, null, deferred)
  await ready
  finish(fixtureSummary())
  const recent = await second
  assert.equal(recent.contextPercent, 80)
  order.publish(b)
  const earlier = { ...(await first), savingsReason: 'Savings from the earlier gather' }
  const stored = mergeStored(recent, earlier, false, true, order.older(a))
  assert.equal(stored.contextBasis, 'auto-reported')
  assert.equal(stored.contextPercent, 80)
  assert.equal(stored.savingsReason, 'Savings from the earlier gather')
  assert.equal(calls, 1)
})

test('the same plain sample can recover and adopt a changed host window after each cooldown', async () => {
  const sampler = usageSummarySampler(), io = fakeIo(world())
  const deferred = { sampleContext: true, contextScope: 'session:turn:configuration' }
  let now = 1_000, reads = 0
  const samples = [fixtureUsage(320_000), fixtureSummary({ window: 640_000 }), fixtureSummary()]
  io.now = async () => now
  io.usage = async () => fixtureUsage(320_000)
  io.usageSummary = (at, identity) => sampler(at, identity, async () => samples[reads++], () => ({ cancel() {} }))
  assert.equal((await gather(io, null, deferred)).contextPercent, 32)
  now += 100
  assert.equal((await gather(io, null, deferred)).contextPercent, 32)
  assert.equal(reads, 1)
  now += 2_000
  assert.equal((await gather(io, null, deferred)).contextPercent, 50)
  now += 2_000
  assert.equal((await gather(io, null, deferred)).contextPercent, 80)
  assert.equal(reads, 3)
})

test('sampling uses the clock at the optional read, not the earlier gather start', async () => {
  const sampler = usageSummarySampler(), io = fakeIo(world())
  const deferred = { sampleContext: true, contextScope: 'session:turn:configuration' }
  let calls = 0
  const times = [100, 9_000, 9_010, 9_011]
  io.now = async () => times.shift()!
  io.usage = async () => fixtureUsage(320_000)
  io.usageSummary = (at, key) => sampler(at, key, async () => { calls++; return fixtureSummary() }, () => ({ cancel() {} }))
  const one = await gather(io, null, deferred)
  const two = await gather(io, one, deferred)
  assert.equal(two.contextPercent, 80)
  assert.equal(calls, 1)
})

test('a model change in flight or a superseded configuration cannot publish the old effective window', async () => {
  const sampler = usageSummarySampler(), io = fakeIo(world())
  let reads = 0
  io.usage = async () => fixtureUsage(320_000)
  io.sessionModel = async () => ++reads === 1 ? 'claude-opus-5-6' : 'claude-sonnet-5-6'
  io.usageSummary = (at, key) => sampler(at, key, async () => fixtureSummary(), () => ({ cancel() {} }))
  const latest = await gather(io, null, { sampleContext: true, contextScope: 'old-config' })
  assert.equal(latest.contextBasis, 'model')
  assert.equal(latest.contextPercent, 32)
  const stale = { ...latest, contextBasis: 'auto-reported' as const, contextPercent: 80, contextWindow: 400_000, savingsReason: 'Still fresh savings' }
  const invalidated = mergeStored(latest, stale, false, true, false, true)
  assert.equal(invalidated.contextBasis, 'unknown')
  assert.equal(invalidated.contextPercent, null)
  assert.equal(invalidated.savingsReason, 'Still fresh savings')
})

test('configured fallback is confirmed only within one session and settings revision', () => {
  const controls = contextControls()
  const original = controlsScope(1, 0, 'sess-1'), changed = controlsScope(1, 1, 'sess-1')
  assert.equal(controls.cached(original), null)
  controls.confirm(original, 1, 800_000)
  assert.equal(controls.cached(original), 800_000)
  assert.equal(controls.cached(changed), null)
  assert.equal(controls.cached(controlsScope(1, 0, 'sess-2')), null)
  assert.equal(controls.cached(controlsScope(2, 0, 'sess-1')), null)
  controls.confirm(changed, 3, 400_000)
  assert.equal(controls.canConfirm(changed, 2), false)
  assert.equal(controls.cached(changed), 400_000)
})

test('only context-relevant settings changes alter the settings fingerprint', () => {
  const settings = { model: 'opus', modelSettings: { opus: { autoCompactWindow: 400_000 } }, env: { CLAUDE_AUTOCOMPACT_PCT_OVERRIDE: '90' } }
  const initial = contextSettingsKey(settings)
  assert.equal(initial, contextSettingsKey({ ...settings, unrelated: 1 }))
  assert.notEqual(initial, contextSettingsKey({ ...settings, model: 'sonnet' }))
  assert.notEqual(initial, contextSettingsKey({ ...settings, modelSettings: { opus: { autoCompactWindow: 'auto' } } }))
  assert.notEqual(initial, contextSettingsKey({ ...settings, env: {} }))
})

test('a superseded status read cannot restore a stale configured window while merging savings', async () => {
  const io = fakeIo(world())
  io.usage = async () => fixtureUsage(320_000)
  const base = await gather(io, null)
  const superseded = { ...base, compactWindow: 800_000, savingsReason: 'Newly delivered savings' }
  const latest = await gather(io, { ...base, compactWindow: 400_000 })
  const stored = mergeStored(latest, superseded, false, true, true, true)
  assert.equal(stored.savingsReason, 'Newly delivered savings')
  assert.equal(stored.contextPercent, 80)
  assert.equal(stored.compactWindow, 400_000)
  assert.equal((await gather(io, stored)).contextPercent, 80)
  assert.equal(mergeStored(null, superseded, true, true, false, true).compactWindow, null)
})
