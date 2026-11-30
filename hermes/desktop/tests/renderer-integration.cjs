const fs = require('node:fs')
const vm = require('node:vm')
const path = require('node:path')
const assert = require('node:assert/strict')
;(async () => {
  const code = fs.readFileSync(path.join(__dirname, '../desktop-plugins/token-optimizer-bar/plugin.js'), 'utf8')
  const state = []; let cursor = 0; let root; const calls = []
  let clock = { confidence: 'observed', estimated_until: 1 }; let statusData = {}
  const atom = initial => { let value = initial; return { get: () => value, set: next => { value = next } } }
  const session = atom('test-session'), profile = atom('default'), busy = atom({}), gateway = atom('open')
  let epoch = 1
  const drafts = []; const recoveryCalls = []; const openedSessions = []; let verifyOk = true; let recoveryHandler = async () => ({ text: 'checkpoint fixture', cwd: '/tmp/project' })
  const host = { state: { focusedUsage: atom(null), focusedSessionId: session, focusedStoredSessionId: atom('test-session'), focusedSessionProfile: profile, profile, busyBySession: busy, model: atom('model'), gateway }, composer: { insertText: async (...args) => { drafts.push(args); return true } }, openSession: async (...args) => { openedSessions.push(args) }, request: async (...args) => { calls.push(args); return args[0] === 'session.create' ? { session_id: 'fresh-runtime', stored_session_id: 'fresh-stored' } : { status: 'compressed' } }, notify: () => {}, notifyError: () => {} }
  let runEffects = false, reducedMotion = true, intervalCallback = null, intervalsStarted = 0, intervalsCleared = 0
  const sandbox = vm.createContext({ console, Number, Date, Math, Boolean, window: { crypto: { randomUUID: () => 'fixture-uuid' }, matchMedia: () => ({ matches: reducedMotion }), setInterval: fn => { intervalsStarted++; intervalCallback = fn; return 1 }, clearInterval: () => { intervalsCleared++ } } })
  const module = new vm.SourceTextModule(code, { context: sandbox })
  const mocks = {
    '@hermes/plugin-sdk': { COMPOSER_AREAS: { top: 'top' }, host, useValue: atom => atom.get(), useQuery: options => ({ data: options.queryKey.includes('cache-clock') ? { prompt_cache: clock } : statusData }), gatewayActivationEpoch: () => epoch, Popover: 'Popover', PopoverTrigger: 'PopoverTrigger', PopoverContent: 'PopoverContent' },
    react: { useRef: initial => { const i = cursor++; if (!(i in state)) state[i] = { current: initial }; return state[i] }, useState: initial => { const i = cursor++; if (!(i in state)) state[i] = typeof initial === 'function' ? initial() : initial; return [state[i], v => { state[i] = typeof v === 'function' ? v(state[i]) : v }] }, useEffect: fn => { if (runEffects) { const cleanup = fn(); if (cleanup) cleanup() } } },
    'react/jsx-runtime': { jsx: (type, props) => ({ type, props }), jsxs: (type, props) => ({ type, props }) }
  }
  await module.link(name => new vm.SyntheticModule(Object.keys(mocks[name]), function () { for (const [k,v] of Object.entries(mocks[name])) this.setExport(k,v) }, { context: sandbox }))
  await module.evaluate()
  const { cacheClock, mayCompress, mascotFrame, mascotShiver, Metric, resetDescription, windowUsed, quotaWarning } = module.namespace
  const when = 200000
  assert.match(quotaWarning({ used: 92, reset: 300, stale: false }, null, when), /5-hour limit 92% used.*Resets/)
  assert.match(quotaWarning({ used: 92, reset: 300, stale: false }, { used: 100, reset: 300, stale: false }, when), /Weekly limit reached/)
  assert.equal(quotaWarning({ used: 92, reset: 300, stale: true }, null, when), null)
  assert.equal(quotaWarning({ used: 89, reset: 300, stale: false }, null, when), null)
  assert.equal(windowUsed({ reset: 99, stale: false, used: 42 }, 100000), null)
  assert.equal(windowUsed({ reset: 200, stale: false, used: 42 }, 100000), 42)
  assert.equal(windowUsed({ reset: 200, stale: true, used: 42 }, 100000), null)
  assert.match(resetDescription({ reset: 200, stale: false }, 100000), /reset/i)
  assert.match(resetDescription({ reset: 200, stale: true }, 100000), /stale|outdated/i)
  assert.match(resetDescription(null, 100000), /unavailable/i)
  assert.match(resetDescription({ reset: 99, stale: false }, 100000), /expired|awaiting/i)
  assert.equal(typeof cacheClock, 'function', 'helpers must be imported from the whole module')
  const event = { confidence: 'declared', guaranteed_until: 100, estimated_until: 200 }
  assert.equal(cacheClock(null, 0).value, '—')
  assert.equal(cacheClock(event, 90000).value, '10s')
  assert.equal(cacheClock(event, 150000).value, '≤50s')
  assert.equal(cacheClock(event, 201000).value, 'Cold')
  assert.equal(cacheClock({ ...event, confidence: 'assumed' }, 201000).text, 'cache · estimated')
  assert.equal(cacheClock({ confidence: 'unknown' }, 0).value, '—')
  assert.equal(mayCompress('s1', 's1', false), true)
  assert.equal(mayCompress('s1', 's2', false), false)
  assert.equal(mayCompress('s1', 's1', true), false)
  assert.equal(mayCompress('', '', false), false)
  assert.equal(mascotFrame(0, false), 0)
  assert.equal(mascotFrame(9, false), 0)
  assert.equal(mascotFrame(1, true), 1)
  assert.equal(mascotFrame(9, true), 1)
  assert.equal(mascotShiver(0, true), -1)
  assert.equal(mascotShiver(1, true), 1)
  assert.equal(mascotShiver(1, false), 0)
  const chip = Metric({ value: '85', text: 'quality', grade: 'A', title: 'Quality', children: 'Quality explanation' })
  assert.equal(chip.type, 'Popover')
  assert.equal(chip.props.children[0].type, 'PopoverTrigger')
  assert.equal(chip.props.children[0].props.children.type, 'button')
  assert.equal(chip.props.children[1].type, 'PopoverContent')
  assert.equal(chip.props.children[1].props.side, 'top')
  assert.equal(chip.props.children[1].props.children, 'Quality explanation')
  const saved = {}; const opened = []
  const storage = { get: (key, fallback) => saved[key] ?? fallback, set: (key, value) => { saved[key] = value } }
  module.namespace.default.register({ register: entry => { root = entry.render }, storage, rest: async (...args) => { recoveryCalls.push(args); return args[0] === '/start-fresh-verify' ? { verified: verifyOk } : recoveryHandler() }, os: { openExternal: url => opened.push(url) } })
  const render = () => { cursor = 0; const element = root(); return element.type(element.props) }
  const buttons = node => !node || typeof node !== 'object' ? [] : [ ...(node.type === 'button' ? [node] : []), ...[].concat(node.props?.children || []).flatMap(buttons) ]
  const nodes = node => !node || typeof node !== 'object' ? [] : [node, ...[].concat(node.props?.children || []).flatMap(nodes)]
  const mascot = nodes(render()).find(node => typeof node.type === 'function' && node.type.name === 'Mascot')
  assert.equal(mascot.props.cold, true, 'expired cache marks Hermes cold')
  cursor = 1000
  const coldMascot = mascot.type(mascot.props)
  assert.equal(nodes(coldMascot).find(node => node.type === 'img').props.alt, 'Hermes is cold')
  assert.ok(nodes(coldMascot).some(node => node.props?.children === '❄'), 'cold mascot shows snowflake')
  runEffects = true; reducedMotion = true; cursor = 1000; mascot.type(mascot.props)
  assert.equal(intervalsStarted, 0, 'reduced motion starts no timer')
  reducedMotion = false; cursor = 1000; mascot.type(mascot.props)
  assert.equal(intervalsStarted, 1); assert.equal(intervalsCleared, 1, 'animation timer is cleaned up')
  intervalCallback(); runEffects = false; cursor = 1000
  assert.equal(nodes(mascot.type(mascot.props)).find(node => node.type === 'img').props.style.transform, 'translateX(1px)', 'cold mascot visibly shivers')
  reducedMotion = true
  clock = { confidence: 'observed', guaranteed_until: Math.floor(Date.now() / 1000) + 300, estimated_until: Math.floor(Date.now() / 1000) + 600 }
  assert.equal(nodes(render()).find(node => typeof node.type === 'function' && node.type.name === 'Mascot').props.cold, false, 'warm cache is not marked cold')
  clock = { confidence: 'observed', estimated_until: 1 }
  const toggle = () => buttons(render()).find(x => x.props['aria-label'] === 'Show session details' || x.props['aria-label'] === 'Hide session details')
  assert.ok(toggle(), 'arrow toggles inline session details')
  assert.equal(toggle().props['aria-expanded'], false)
  toggle().props.onClick()
  assert.equal(toggle().props['aria-expanded'], true)
  assert.ok(nodes(render()).some(x => x.props?.['aria-label'] === 'Session details row'))
  statusData = { checkpoint_at: 100 }
  const recovery = buttons(render()).find(x => x.props.children === 'Insert checkpoint into draft')
  assert.ok(recovery, 'explicit checkpoint recovery is available')
  await recovery.props.onClick()
  assert.equal(recoveryCalls[0][0], '/checkpoint-recovery')
  assert.equal(drafts[0][0], 'test-session')
  assert.equal(drafts[0][1], 'checkpoint fixture')
  let releaseRecovery
  recoveryHandler = () => new Promise(resolve => { releaseRecovery = resolve })
  const pendingRecovery = recovery.props.onClick()
  session.set('other-session')
  releaseRecovery({ text: 'must not be inserted' })
  await pendingRecovery
  assert.equal(drafts.length, 1, 'recovery refuses a session switch during the request')
  session.set('test-session')
  for (const [change, restore] of [
    [() => gateway.set('closed'), () => gateway.set('open')],
    [() => profile.set('other-profile'), () => profile.set('default')],
    [() => { epoch++ }, () => {}],
    [() => busy.set({ 'test-session': true }), () => busy.set({})]
  ]) {
    const pending = recovery.props.onClick()
    change()
    releaseRecovery({ text: 'must not be inserted' })
    await pending
    restore()
    assert.equal(drafts.length, 1, 'recovery refuses changed gateway, profile, route or busy state')
  }
  recoveryHandler = async () => ({ text: 'checkpoint fixture', cwd: '/tmp/project' })
  const fresh = () => buttons(render()).find(x => x.props.children === 'Start fresh' || x.props.children === 'Confirm start fresh')
  assert.ok(fresh(), 'start fresh is available')
  await fresh().props.onClick()
  assert.equal(calls.filter(x => x[0] === 'session.create').length, 0, 'first click never creates a session')
  await fresh().props.onClick()
  const creation = calls.find(x => x[0] === 'session.create')
  assert.ok(creation, 'second click creates a session')
  assert.equal(creation[1].cwd, '/tmp/project')
  assert.equal(creation[1].messages[0].display_kind, 'hidden')
  assert.match(creation[1].messages[0].content, /checkpoint fixture/)
  assert.ok(recoveryCalls.some(x => x[0] === '/start-fresh-verify' && x[1].body.session_id === 'fresh-stored' && x[1].body.text === creation[1].messages[0].content), 'the exact durable seed must be verified')
  assert.equal(openedSessions[0][0], 'fresh-stored')
  verifyOk = false
  await fresh().props.onClick(); await fresh().props.onClick()
  assert.equal(openedSessions.length, 1, 'unverified seed must never be opened automatically')
  verifyOk = true
  calls.length = 0
  recoveryHandler = async () => ({ text: null })
  await fresh().props.onClick(); await fresh().props.onClick()
  assert.equal(calls.filter(x => x[0] === 'session.create').length, 0, 'missing checkpoint never creates a session')
  recoveryHandler = () => new Promise(resolve => { releaseRecovery = resolve })
  await fresh().props.onClick()
  const pendingFresh = fresh().props.onClick()
  session.set('other-session')
  releaseRecovery({ text: 'checkpoint fixture', cwd: '/tmp/project' })
  await pendingFresh
  assert.equal(calls.filter(x => x[0] === 'session.create').length, 0, 'session switch cancels fresh creation')
  session.set('test-session')
  recoveryHandler = async () => ({ text: 'checkpoint fixture', cwd: '/tmp/project' })
  calls.length = 0
  statusData = { savings: { total_30d_tokens: 1234, total_30d_measured_tokens: 1000, session_tokens: 42, state: 'stale' } }
  assert.ok(nodes(render()).some(x => x.props?.['aria-label'] === '30-day savings summary' && typeof x.props.children === 'string' && x.props.children.includes('1,234') && x.props.children.includes('stale')), 'savings appear in the title row with freshness')
  assert.ok(nodes(render()).some(x => typeof x.props?.children === 'string' && x.props.children.includes('Session savings: 42') && x.props.children.includes('stale')), 'session savings are visible and labelled stale')
  assert.ok(nodes(render()).some(x => typeof x.props?.children === 'string' && x.props.children.includes('1,234') && x.props.children.includes('stale')), 'savings summary and stale state are visible')
  statusData = {}
  toggle().props.onClick()
  assert.ok(!nodes(render()).some(x => x.props?.['aria-label'] === 'Session details row'))
  buttons(render()).find(x => x.props['aria-label'] === 'Use compact layout').props.onClick()
  assert.equal(saved.small, true, 'compact size survives reload')
  assert.ok(buttons(render()).some(x => x.props['aria-label'] === 'Use full layout'))
  assert.ok(nodes(render()).some(x => x.type === Metric && x.props.title === 'Context quality'), 'compact mode retains metrics')
  buttons(render()).find(x => x.props['aria-label'] === 'Use full layout').props.onClick()
  assert.equal(saved.small, false)
  assert.ok(nodes(render()).some(x => x.type === 'input' && x.props['aria-label'] === 'Dashboard port'), 'dashboard port is configurable')
  nodes(render()).find(x => x.type === 'input' && x.props['aria-label'] === 'Dashboard port').props.onChange({ target: { value: '33333' } })
  assert.equal(saved.dashboardPort, 33333)
  buttons(render()).find(x => x.props.children === 'Dashboard ↗').props.onClick()
  assert.equal(opened[0], 'http://127.0.0.1:33333/')
  nodes(render()).find(x => x.type === 'input' && x.props['aria-label'] === 'Dashboard port').props.onChange({ target: { value: '99999' } })
  assert.equal(buttons(render()).find(x => x.props.children === 'Dashboard ↗').props.disabled, true)
  assert.equal(saved.dashboardPort, 33333)
  const coldAction = buttons(render()).find(x => x.props.children === 'Clean up first')
  assert.ok(coldAction, 'cold cache offers explicit clean-up action')
  await coldAction.props.onClick()
  assert.equal(calls.length, 0, 'first click only requests confirmation')
  const confirm = buttons(render()).find(x => x.props.children === 'Confirm cleanup')
  assert.ok(confirm, 'confirmation is shown')
  await confirm.props.onClick()
  assert.equal(calls.length, 1)
  assert.equal(calls[0][0], 'session.compress')
  assert.equal(calls[0][1].session_id, 'test-session')
  assert.equal(calls[0][1].profile, 'default')
  await buttons(render()).find(x => x.props.children === 'Clean up').props.onClick()
  const changed = buttons(render()).find(x => x.props.children === 'Confirm cleanup')
  session.set('another-session')
  await changed.props.onClick()
  assert.equal(calls.length, 1, 'session change must prevent compaction')
  session.set('test-session')
  await buttons(render()).find(x => x.props.children === 'Clean up').props.onClick()
  const pending = buttons(render()).find(x => x.props.children === 'Confirm cleanup')
  busy.set({ 'test-session': true })
  await pending.props.onClick()
  assert.equal(calls.length, 1, 'busy session must prevent compaction')
  busy.set({})
  await buttons(render()).find(x => x.props.children === 'Clean up').props.onClick()
  let guarded = buttons(render()).find(x => x.props.children === 'Confirm cleanup')
  gateway.set('closed')
  await guarded.props.onClick()
  assert.equal(calls.length, 1, 'disconnected gateway must prevent compaction')
  gateway.set('open')
  await buttons(render()).find(x => x.props.children === 'Clean up').props.onClick()
  guarded = buttons(render()).find(x => x.props.children === 'Confirm cleanup')
  profile.set('other')
  await guarded.props.onClick()
  assert.equal(calls.length, 1, 'profile switch must prevent compaction')
  profile.set('default')
  await buttons(render()).find(x => x.props.children === 'Clean up').props.onClick()
  guarded = buttons(render()).find(x => x.props.children === 'Confirm cleanup')
  epoch++
  await guarded.props.onClick()
  assert.equal(calls.length, 1, 'gateway switch must prevent compaction')
  clock = null
  assert.ok(!buttons(render()).some(x => x.props.children === 'Clean up first'), 'unknown cache must not be presented as cold')
  clock = { confidence: 'observed', estimated_until: Date.now() / 1000 + 3600, guaranteed_until: Date.now() / 1000 + 1800 }
  assert.ok(!buttons(render()).some(x => x.props.children === 'Clean up first'), 'warm cache must not offer cold action')
  console.log('integration: explicit double-click and target passed')
})().catch(e => { console.error(e); process.exitCode = 1 })
