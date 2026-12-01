// Renderer tests for the Hermes Desktop bar. Run: node hermes/desktop/tests/renderer-integration.cjs
const assert = require('node:assert/strict')
const h = require('./plugin-harness.cjs')

const STATUS = {
  quality: { score: 71.4, grade: 'B', band: 'Good' }, dashboard_port: 24844,
  savings: { total_30d_tokens: 1234567.4, total_30d_measured_tokens: 900000, session_tokens: 4321, state: 'fresh' },
  session_details: { started_at: Date.now() / 1000 - 3725, tool_calls: 17, branch: 'feature/bar' }, checkpoint_at: Date.now() / 1000 - 300
}

function setup({ status = STATUS, isError = false, breakdown, sdkPatch, ctxPatch, hostPatch } = {}) {
  const env = h.fakeHost({ breakdown })
  if (hostPatch) hostPatch(env.host)
  const queries = []
  const queryFns = {}
  const fake = h.fakeSdk(env.host, {
    query: opts => {
      queries.push(opts.queryKey[1])
      queryFns[opts.queryKey[1]] = opts.queryFn
      if (opts.queryKey[1] === 'cache-clock') return { data: breakdown ?? { prompt_cache: null }, isError: false }
      return { data: status, isError }
    }
  })
  if (sdkPatch) sdkPatch(fake.sdk)
  const registered = []
  const ctx = h.fakeCtx(env.calls, { registered, ctx: ctxPatch })
  const plugin = h.loadPlugin(fake.sdk)
  plugin.default.register(ctx)
  const root = h.createRoot()
  const render = () => root.render(registered[0].render())
  return { ...env, fake, ctx, plugin, registered, root, render, queries, queryFns }
}

const tests = []
const test = (name, fn) => tests.push([name, fn])

test('ships opt-in and labelled experimental', () => {
  const { plugin, render } = setup()
  assert.equal(plugin.default.defaultEnabled, false)
  assert.match(plugin.default.name, /experimental/i)
  assert.match(h.text(render()), /Experimental/)
})

test('shows quality, context, cache hit and the 30-day savings from the backend unchanged', () => {
  const tree = setup().render()
  const all = h.text(tree)
  assert.match(all, /1,234,567 tokens saved · 30 days/)
  assert.ok(h.byLabel(tree, 'quality: 71. Open details'), 'quality mark')
  assert.ok(h.byLabel(tree, 'context: 42%. Open details'), 'context mark')
  assert.ok(h.byLabel(tree, 'cache hit: 81%. Open details'), 'cache hit mark')
  assert.match(all, /Monitoring active/)
})

test('has no control that spends quota, changes a session or replaces a draft', () => {
  const s = setup()
  const tree = s.render()
  const labels = h.buttons(tree).map(b => b.props['aria-label'] || h.text(b).trim())
  for (const banned of [/clean ?up/i, /start fresh/i, /compact/i, /keep.?warm/i]) assert.ok(!labels.some(l => banned.test(l) && !/layout/.test(l)), `${banned} in ${labels}`)
  assert.doesNotMatch(h.text(tree), /5 hours|weekly|Account/)
  assert.deepEqual([...new Set(s.calls.request.map(c => c[0]))].filter(m => m !== 'session.context_breakdown'), [])
})

test('the bar only reads: every backend call is a GET with no body', async () => {
  const s = setup()
  s.render()
  await s.queryFns.status()
  await h.byLabel(s.render(), 'Show session details').props.onClick()
  await h.buttonByText(s.render(), 'Add checkpoint to draft').props.onClick()
  assert.equal(s.calls.rest.length, 2)
  for (const [path, options] of s.calls.rest) {
    assert.equal(options.method, 'GET', path)
    assert.equal(options.body, undefined, path)
  }
  assert.equal(s.calls.rest[0][0], '/status?session_id=rt-1&stored_session_id=stored-1&model=claude-sonnet-4-5&context_used=84200&context_max=200000')
})

test('readPath leaves out empty values and sends whole token counts', () => {
  const { readPath } = setup().plugin
  assert.equal(readPath('/status', { session_id: '', model: undefined, context_used: null, context_max: NaN }), '/status')
  assert.equal(readPath('/status', { session_id: 'a&b=c', context_used: 12.6, context_max: -1 }), '/status?session_id=a%26b%3Dc&context_used=13')
})

test('details row: session facts and a checkpoint that is appended, never sent', async () => {
  const s = setup()
  await h.byLabel(s.render(), 'Show session details').props.onClick()
  const tree = s.render()
  const row = h.byLabel(tree, 'Session details row')
  assert.match(h.text(row), /Branch: feature\/bar/)
  assert.match(h.text(row), /Session: 1h 2m/)
  assert.match(h.text(row), /Session savings: 4,321 tokens/)
  assert.match(h.text(row), /Checkpoint 5m ago/)
  await h.buttonByText(tree, 'Add checkpoint to draft').props.onClick()
  assert.equal(JSON.stringify(s.calls.rest.map(c => [c[0], c[1].method, c[1].body])), JSON.stringify([['/checkpoint-recovery?session_id=stored-1', 'GET', undefined]]))
  assert.equal(s.calls.insert.length, 1)
  assert.equal(s.calls.insert[0][0], 'rt-1')
  assert.equal(JSON.stringify(s.calls.insert[0][2]), '{"mode":"block"}')
  assert.match(s.calls.insert[0][1], /^\[RECOVERED DATA/)
  assert.equal(s.calls.notify.at(-1).kind, 'success')
})

test('checkpoint is not inserted when focus, profile, gateway or busy state moves during the fetch', async () => {
  for (const change of [
    s => s.state.focusedSessionId.set('rt-2'), s => s.state.focusedStoredSessionId.set('stored-2'),
    s => s.state.focusedSessionProfile.set('work'), s => s.state.gateway.set('closed'),
    s => s.fake.bumpEpoch(), s => s.state.busyBySession.set({ 'rt-1': true })
  ]) {
    let s
    s = setup({ ctxPatch: { rest: async () => { change(s); return { text: 'checkpoint' } } } })
    await h.byLabel(s.render(), 'Show session details').props.onClick()
    await h.buttonByText(s.render(), 'Add checkpoint to draft').props.onClick()
    assert.equal(s.calls.insert.length, 0, change.toString())
    assert.equal(s.calls.notify.at(-1).kind, 'warning')
  }
})

test('a second click while a recovery is pending sends one request', async () => {
  const pending = []
  const s = setup({ ctxPatch: { rest: () => { s.calls.rest.push(['/checkpoint-recovery']); return new Promise(r => { pending.push(r) }) } } })
  await h.byLabel(s.render(), 'Show session details').props.onClick()
  const add = h.buttonByText(s.render(), 'Add checkpoint to draft')
  const first = add.props.onClick(); const second = add.props.onClick()
  for (const resolve of pending) resolve({ text: 'checkpoint' })
  await first; await second
  assert.equal(s.calls.rest.length, 1)
  assert.equal(s.calls.insert.length, 1)
})

test('without host.composer.insertText the checkpoint button is replaced by a plain message', async () => {
  const s = setup({ hostPatch: host => { delete host.composer } })
  await h.byLabel(s.render(), 'Show session details').props.onClick()
  const tree = s.render()
  assert.equal(h.buttonByText(tree, 'Add checkpoint to draft'), undefined)
  assert.match(h.text(tree), /needs a newer Hermes Desktop/)
})

test('a Hermes without the needed host APIs gets a plain message, not a broken bar', () => {
  for (const patch of [sdk => { delete sdk.host.state.focusedUsage }, sdk => { delete sdk.useQuery }, sdk => { delete sdk.PopoverContent }]) {
    const s = setup({ sdkPatch: patch })
    const tree = s.render()
    assert.equal(tree.props.role, 'status')
    assert.match(h.text(tree), /bar \(experimental\) is off: this Hermes Desktop does not provide/)
    assert.equal(h.buttons(tree).length, 0)
  }
  const s = setup({ sdkPatch: sdk => { delete sdk.COMPOSER_AREAS } })
  assert.equal(s.registered.length, 0)
})

test('dashboard link uses the engine-reported port and degrades without it', async () => {
  let s = setup()
  await h.buttonByText(s.render(), 'Dashboard ↗').props.onClick()
  assert.deepEqual(s.calls.open, ['http://127.0.0.1:24844/token-optimizer'])
  for (const port of [null, 0, 70000, '24844', 24844.5]) {
    s = setup({ status: { ...STATUS, dashboard_port: port } })
    const tree = s.render()
    assert.equal(h.buttonByText(tree, 'Dashboard ↗'), undefined, String(port))
    assert.match(h.text(tree), /Dashboard link unavailable/)
  }
  s = setup({ ctxPatch: { os: {} } })
  assert.match(h.text(s.render()), /Dashboard: http:\/\/127\.0\.0\.1:24844\/token-optimizer/)
  assert.equal(s.plugin.dashboardUrl(65535), 'http://127.0.0.1:65535/token-optimizer')
})

test('a refused or failing backend says so and shows no data', () => {
  let tree = setup({ status: { error: 'forbidden' } }).render()
  assert.match(h.text(tree), /Local backend only/)
  assert.match(h.text(tree), /remote backends get no data/)
  assert.doesNotMatch(h.text(tree), /tokens saved/)
  tree = setup({ status: undefined, isError: true }).render()
  assert.match(h.text(tree), /Data unavailable/)
  assert.match(h.text(tree), /Enable token-optimizer-bar/)
})

test('empty data renders dashes, not zeros or NaN', () => {
  const s = setup({ status: {} })
  s.state.focusedUsage.set(null)
  const tree = s.render()
  assert.doesNotMatch(h.text(tree), /NaN|undefined|null/)
  assert.ok(h.byLabel(tree, 'quality: —. Open details'))
  assert.ok(h.byLabel(tree, 'context: —. Open details'))
  assert.match(h.text(tree), /Partial data/)
})

test('stale savings are labelled once, in plain words', async () => {
  const s = setup({ status: { ...STATUS, savings: { ...STATUS.savings, state: 'stale' } } })
  await h.byLabel(s.render(), 'Show session details').props.onClick()
  const row = h.text(h.byLabel(s.render(), 'Session details row'))
  assert.match(row, /30-day savings: 1,234,567 tokens \(includes estimates, stale\)/)
  assert.doesNotMatch(row, /\) \(/)
})

test('compact layout is remembered through ctx.storage', async () => {
  const s = setup()
  await h.byLabel(s.render(), 'Use compact layout').props.onClick()
  assert.equal(s.ctx._store.get('small'), true)
  const tree = s.render()
  assert.ok(h.byLabel(tree, 'Use full layout'))
  assert.doesNotMatch(h.text(tree), /tokens saved/)
})

test('the status query is off while the gateway is not open', () => {
  const s = setup()
  s.state.gateway.set('connecting')
  const tree = s.render()
  assert.deepEqual(s.queries, [], 'no query may run while disconnected')
  assert.match(h.text(tree), /Not connected/)
})

test('cache clock reads the host prompt_cache window', () => {
  const { cacheClock } = setup().plugin
  const event = { confidence: 'declared', guaranteed_until: 100, estimated_until: 200 }
  assert.equal(cacheClock(null, 0).value, '—')
  assert.equal(cacheClock({ confidence: 'unknown' }, 0).value, '—')
  assert.equal(cacheClock(event, 90000).value, '10s')
  assert.equal(cacheClock(event, 150000).value, '≤50s')
  assert.equal(cacheClock(event, 201000).value, 'Cold')
  assert.equal(cacheClock({ ...event, confidence: 'assumed' }, 201000).text, 'cache · estimated')
  const cold = setup({ breakdown: { prompt_cache: { confidence: 'proven', estimated_until: 1 } } }).render()
  assert.ok(h.byLabel(cold, 'cache: Cold. Open details'))
  assert.equal(h.walk(cold).find(n => n.type === 'img').props.alt, 'Hermes is cold')
})

test('mascot animates only while busy, respects reduced motion and stops on unmount', () => {
  const { mascotFrame, mascotShiver } = setup().plugin
  assert.equal(mascotFrame(9, false), 0)
  assert.equal(mascotFrame(9, true), 1)
  assert.equal(mascotShiver(1, true), 1)
  assert.equal(mascotShiver(1, false), 0)
  let started = 0, cleared = 0
  const run = reduced => {
    const env = h.fakeHost()
    const fake = h.fakeSdk(env.host, { query: () => ({ data: STATUS }) })
    const registered = []
    const plugin = h.loadPlugin(fake.sdk, { window: { matchMedia: () => ({ matches: reduced }), setInterval: () => { started++; return started }, clearInterval: () => { cleared++ } } })
    plugin.default.register(h.fakeCtx(env.calls, { registered }))
    const root = h.createRoot()
    root.render(registered[0].render()); root.render(registered[0].render()); root.unmount()
  }
  run(true)
  assert.equal(started, 1, 'reduced motion: only the clock interval runs')
  assert.equal(cleared, 1)
  started = cleared = 0
  run(false)
  assert.equal(started, 2, 'clock + mascot, once each across re-renders')
  assert.equal(cleared, 2)
})

// Fails unless the run reaches the end: a test left awaiting a promise must not pass by exiting.
process.exitCode = 1
;(async () => {
  let failed = 0
  for (const [name, fn] of tests) {
    try { await fn(); console.log(`ok - ${name}`) } catch (error) { failed++; console.log(`not ok - ${name}`); console.error(error) }
  }
  console.log(`${tests.length - failed}/${tests.length} renderer tests passed`)
  process.exitCode = failed ? 1 : 0
})()
